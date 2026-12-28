#!/usr/bin/env python3
"""Aggregate local Codex rollout metadata without exposing journal contents."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

# The field mapping, token normalization and record schema come from the
# experimental codex_usage.py. Ownership and root turns follow the 13.8 audit.
TOKEN_FIELDS = {
    "input": "input_tokens",
    "cached": "cached_input_tokens",
    "output": "output_tokens",
    "reasoning": "reasoning_output_tokens",
    "total": "total_tokens",
}
METRICS = (*TOKEN_FIELDS, "uncached")
MODEL_NAME = re.compile(
    r"(?:codex-auto-review|(?:gpt-[0-9]{1,2}(?:\.[0-9]{1,2})?|o[1-9])"
    r"(?:-(?:sol|astra|terra|luna|mini|nano|turbo|preview|codex|chat-latest|pro|"
    r"mini-codex|codex-mini|codex-max|realtime|audio|transcribe))?"
    r"(?:-20[0-9]{2}-[0-9]{2}-[0-9]{2})?)", re.ASCII,
)
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
IDENTIFIER = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I | re.ASCII)
ROLES = {
    "architect", "backend", "default", "developer", "devops", "explorer",
    "frontend", "reviewer", "scout", "security", "tester", "ui_ux", "worker",
}
TOOL_CALLS = {
    "function_call", "custom_tool_call", "local_shell_call", "shell_call",
    "web_search_call", "image_generation_call", "computer_call", "mcp_call",
    "code_interpreter_call", "file_search_call",
}
BOUNDARIES = {"task_started", "task_complete", "turn_aborted"}
LIMIT_ERRORS = {"usage_limit_exceeded", "rate_limit_exceeded", "quota_exceeded", "rate_limit"}
ZERO = dict.fromkeys(METRICS, 0)


class UsageError(Exception):
    """A static, log-content-free diagnostic suitable for the CLI."""


def obj(value):
    return value if isinstance(value, dict) else {}


def key(value):
    return value if isinstance(value, str) and value else None


def public_id(value):
    return value.lower() if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def token_values(value):
    counts = {}
    for name, field_name in TOKEN_FIELDS.items():
        count = obj(value).get(field_name)
        if type(count) is int and count >= 0:
            counts[name] = count
    return counts


def complete_counts(counts):
    result = {name: counts.get(name) for name in METRICS}
    incoming, cached, output = (result[name] for name in ("input", "cached", "output"))
    if result["total"] is None and incoming is not None and output is not None:
        result["total"] = incoming + output
    if incoming is not None and cached is not None and cached <= incoming:
        result["uncached"] = incoming - cached
    return result


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
            return parsed if parsed.utcoffset() is not None else None
        except (ValueError, OverflowError):
            pass
    return None


def record_time(record, payload, event):
    observed = timestamp(record.get("timestamp"))
    if observed is not None:
        return observed
    seconds = payload.get("started_at" if event == "task_started" else "completed_at")
    if type(seconds) in (int, float):
        try:
            return datetime.fromtimestamp(seconds, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return None


def records(path, issues=None):
    with path.open("rb") as source:
        for line in source:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (UnicodeError, ValueError, RecursionError):
                record = None
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                if issues is not None:
                    issues["invalid_records"] += 1
                continue
            yield record


@dataclass(frozen=True)
class Metadata:
    session_id: str = None
    parent_id: str = None
    role: str = "unknown"


def metadata(payload):
    source = obj(obj(payload.get("source")).get("subagent"))
    spawn = obj(source.get("thread_spawn"))
    session = public_id(payload.get("id")) or public_id(payload.get("session_id"))
    parent = public_id(payload.get("parent_thread_id")) or public_id(spawn.get("parent_thread_id"))
    role = spawn.get("agent_role")
    if payload.get("thread_source") == "guardian_review" or source.get("other") == "guardian":
        role = "guardian_review"
    elif parent or source or payload.get("thread_source") == "subagent":
        role = role if isinstance(role, str) and role in ROLES else "agent"
    else:
        role = "orchestrator"
    return Metadata(session, parent, role)


def get_metadata(path):
    with closing(records(path)) as stream:
        for record in stream:
            if record.get("type") == "session_meta":
                return metadata(record["payload"])
            # A standalone legacy file may lack a session header.
            if record.get("type") in ("turn_context", "event_msg", "token_usage_record"):
                break
    return Metadata()


@dataclass
class Turn:
    turn_id: str
    root_turn_id: str = None
    model: str = None
    effort: str = None
    start: datetime = None
    end: datetime = None
    duration_hint: float = None
    status: str = "open"
    started: bool = False
    responses: list = field(default_factory=list)
    turn_snapshot: tuple = (0, None)
    thread_snapshot: tuple = (0, None)
    legacy_snapshot: tuple = (0, None)
    tools: int = 0
    issues: Counter = field(default_factory=Counter)


def terminal_status(payload):
    error = payload.get("error")
    code = obj(error).get("codex_error_info")
    if (isinstance(code, str) and code in LIMIT_ERRORS
            or isinstance(payload.get("reason"), str) and payload["reason"] in LIMIT_ERRORS):
        return "usage_limit_exceeded"
    if payload.get("type") == "turn_aborted":
        return "aborted"
    return "failed" if error else "completed"


def measured_usage(payload, issues):
    values = complete_counts(token_values(payload))
    incoming, cached, output, reasoning, total = (
        values[name] for name in ("input", "cached", "output", "reasoning", "total")
    )
    if ((incoming is not None and cached is not None and cached > incoming)
            or (output is not None and reasoning is not None and reasoning > output)
            or (incoming is not None and output is not None and total != incoming + output)):
        issues["inconsistent_usage"] += 1
    return {name: value for name, value in values.items() if value is not None}


def remember_snapshot(payload, existing, turn):
    values = measured_usage(payload, turn.issues)
    if not values:
        return existing
    old = existing[1] or {}
    if any(values[k] < n for k, n in old.items() if k in values):
        turn.issues["decreasing_snapshots"] += 1
        return existing
    return len(turn.responses), values


def response_sums(rows):
    sums, coverage = Counter(), Counter()
    for values in rows:
        if values is None:
            continue
        sums.update(values)
        coverage.update(values.keys())
    return sums, coverage


def snapshot_values(turn, snapshot, baseline, diagnostic):
    position, values = snapshot
    if not values:
        return {}
    prefix, seen = response_sums(turn.responses[:position])
    suffix, suffix_seen = response_sums(turn.responses[position:])
    result = {}
    for name, value in values.items():
        if name not in baseline:
            continue
        delta = value - baseline[name]
        if delta < prefix[name]:
            turn.issues[diagnostic] += 1
            continue
        if position and seen[name] == position and delta != prefix[name]:
            turn.issues[diagnostic] += 1
        result[name] = delta + suffix[name], suffix_seen[name] == len(turn.responses) - position
    return result


def build_turn(turn, baseline, session_issues):
    issues = turn.issues
    sums, seen = response_sums(turn.responses)
    counts = dict(sums)
    covered = {name for name in sums if seen[name] == len(turn.responses)}
    # Legacy events lack a response ID. Their order relative to modern
    # records cannot show which responses they include.
    thread_snapshot = turn.thread_snapshot if turn.responses else turn.legacy_snapshot
    if not thread_snapshot[1] and not turn.responses:
        thread_snapshot = turn.thread_snapshot
    if turn.responses and turn.legacy_snapshot[1]:
        legacy = turn.legacy_snapshot[1]
        modern = turn.thread_snapshot[1] if turn.thread_snapshot[0] == len(turn.responses) else None
        if modern is None and turn.started:
            modern = {name: baseline[name] + sums[name] for name in covered if name in baseline}
        if modern and any(modern[k] != legacy[k] for k in modern.keys() & legacy.keys()):
            issues["legacy_snapshot_mismatches"] += 1
    if not turn.started:
        baseline = {}
    if not issues["conflicting_response_ids"]:
        by_turn = snapshot_values(turn, turn.turn_snapshot, ZERO, "turn_snapshot_mismatches")
        by_thread = snapshot_values(turn, thread_snapshot, baseline, "thread_snapshot_mismatches")
        for name in by_turn.keys() | by_thread.keys():
            direct, cumulative = by_turn.get(name), by_thread.get(name)
            candidates = [v for v in (direct, cumulative) if v is not None]
            candidate, complete = max(candidates)
            if any(is_complete and value != candidate for value, is_complete in candidates):
                issues["snapshot_sources_disagree"] += 1
                continue
            if name in covered:
                continue
            if candidate >= counts.get(name, 0):
                counts[name] = candidate
                if complete:
                    covered.add(name)
    if not counts:
        issues["missing_usage"] += 1

    next_baseline = {}
    if turn.started and not any(issues[name] for name in (
        "thread_snapshot_mismatches", "decreasing_snapshots",
        "conflicting_response_ids", "snapshot_sources_disagree", "legacy_snapshot_mismatches",
    )):
        if turn.status in ("completed", "aborted", "failed"):
            next_baseline = {name: baseline[name] + counts[name]
                             for name in covered if name in baseline}
        position, values = thread_snapshot
        if values:
            suffix, suffix_seen = response_sums(turn.responses[position:])
            next_baseline.update({
                name: value + suffix[name] for name, value in values.items()
                if suffix_seen[name] == len(turn.responses) - position
            })
    tokens = {name: counts.get(name) for name in METRICS}
    duration = None
    if turn.start is not None and turn.end is not None:
        if turn.end >= turn.start:
            duration = round((turn.end - turn.start).total_seconds(), 6)
        else:
            issues["invalid_duration"] += 1
    if duration is None and turn.status != "open":
        duration = turn.duration_hint
    if duration is None:
        issues["missing_duration"] += 1
    if not turn.started:
        issues["missing_turn_start"] += 1
    session_issues.update(issues)
    known = covered
    complete = (turn.status == "completed" and set(METRICS) <= known
                and not any(value for name, value in issues.items() if name != "duplicate_response_ids"))
    return {
        "turn_id": public_id(turn.turn_id),
        "root_turn_id": public_id(turn.root_turn_id),
        "status": turn.status,
        "model": turn.model,
        "reasoning_effort": turn.effort,
        "duration_seconds": duration,
        "model_responses": sum(row is not None for row in turn.responses) or None,
        "tool_calls": turn.tools,
        "tokens": tokens,
        "observed_fields": sorted(known),
        "usage_complete": complete,
        "diagnostics": dict(+issues),
    }, next_baseline


def turn_ownership(path):
    """Resolve ownership before counting records without an explicit thread ID."""
    owners = defaultdict(set)
    for record in records(path):
        if record.get("type") not in ("event_msg", "token_usage_record", "response_item"):
            continue
        p = record["payload"]
        tid = key(p.get("turn_id"))
        owner = public_id(p.get("thread_id")) or public_id(p.get("session_id"))
        if tid and owner:
            owners[tid].add(owner)
    return owners


def parse_session(path, meta, inherited_turns, inherited_calls, response_ids):
    issues = Counter()
    turns = {}
    contexts = {}
    seen_calls = set()
    copied_calls = set()
    active = None
    copied = False
    have_header = False
    owners = turn_ownership(path) if meta.parent_id else {}
    last_response = {}

    def get_turn(tid, payload):
        turn = turns.setdefault(tid, Turn(tid))
        turn.root_turn_id = key(payload.get("root_turn_id")) or turn.root_turn_id
        return turn

    for record in records(path, issues):
        record_type = record.get("type")
        p = record["payload"]
        event = key(p.get("type"))
        if record_type == "session_meta":
            session = metadata(p).session_id
            if not turns and not copied and session == meta.session_id:
                have_header = True
            if meta.session_id and session and meta.session_id != session:
                copied = True
                active = None
            continue
        owner = public_id(p.get("thread_id")) or public_id(p.get("session_id"))
        tid = key(p.get("turn_id"))
        candidates = owners.get(tid, set())
        if not owner and len(candidates) == 1:
            owner = next(iter(candidates))
        foreign = owner and meta.session_id and owner != meta.session_id
        cid = key(p.get("call_id")) or key(p.get("id"))
        if record_type == "event_msg" and event == "task_started":
            if foreign or tid in inherited_turns or (copied and not owner):
                if copied and not owner and tid not in inherited_turns:
                    issues["unattributed_copied_turns"] += 1
                copied = True
                active = None
                continue
            copied = False
            active = tid or f"legacy-{len(turns)}"
            turn = get_turn(active, p)
            turn.start = record_time(record, p, event)
            turn.started = True
            continue
        if foreign or copied or (tid is not None and tid in inherited_turns):
            if record_type == "response_item" and event in TOOL_CALLS:
                issues["inherited_tool_calls"] += 1
                if cid:
                    copied_calls.add(cid)
            elif record_type == "token_usage_record":
                issues["foreign_usage_records"] += 1
            continue
        if record_type == "turn_context":
            if tid or active:
                model = key(p.get("model"))
                effort = key(p.get("effort"))
                contexts[tid or active] = (
                    model if model and len(model) <= 64 and MODEL_NAME.fullmatch(model) else None,
                    effort if effort in REASONING_EFFORTS else None,
                    key(p.get("root_turn_id")),
                )
        elif record_type == "event_msg" and event in ("task_complete", "turn_aborted"):
            turn = get_turn(tid or active or f"legacy-{len(turns)}", p)
            turn.end = record_time(record, p, event)
            status = terminal_status(p)
            if turn.status != "usage_limit_exceeded" or status == "usage_limit_exceeded":
                turn.status = status
            ms = p.get("duration_ms")
            if type(ms) is int and 0 <= ms <= 2**53:
                turn.duration_hint = ms / 1000
            if active == turn.turn_id:
                active = None
        elif record_type == "event_msg" and event == "error":
            code = key(p.get("codex_error_info"))
            if code in LIMIT_ERRORS and (tid or active):
                get_turn(tid or active, p).status = "usage_limit_exceeded"
        elif record_type == "token_usage_record":
            turn = get_turn(tid or active or "unattributed", p)
            rid = key(p.get("response_id"))
            values = measured_usage(p.get("usage"), turn.issues)
            if rid is None:
                turn.issues["missing_response_id"] += 1
                turn.responses.append(None)
            elif rid in response_ids:
                turn.issues["duplicate_response_ids"] += 1
                if response_ids[rid] != (meta.session_id, turn.turn_id, values):
                    turn.issues["conflicting_response_ids"] += 1
                continue
            else:
                response_ids[rid] = meta.session_id, turn.turn_id, values
                turn.responses.append(values)
                last_response = values
            turn.turn_snapshot = remember_snapshot(
                p.get("turn_token_usage"), turn.turn_snapshot, turn)
            turn.thread_snapshot = remember_snapshot(
                p.get("thread_token_usage"), turn.thread_snapshot, turn)
        elif record_type == "event_msg" and event == "token_count":
            info = obj(p.get("info"))
            snapshot = token_values(info.get("total_token_usage"))
            last = token_values(info.get("last_token_usage"))
            if snapshot or last:
                turn = get_turn(tid or active or "unattributed", p)
                turn.legacy_snapshot = remember_snapshot(info.get("total_token_usage"), turn.legacy_snapshot, turn)
                if last and not turn.responses:
                    last_response = last
        elif record_type == "response_item" and event in TOOL_CALLS:
            if cid in inherited_calls or cid in copied_calls:
                issues["inherited_tool_calls"] += 1
            elif not (tid or active):
                issues["unattributed_tool_calls"] += 1
            elif cid not in seen_calls:
                get_turn(tid or active, p).tools += 1
                if cid:
                    seen_calls.add(cid)

    selected = []
    baseline = ZERO if have_header and not issues["invalid_records"] else {}
    for turn in turns.values():
        if turn.turn_id in contexts:
            turn.model, turn.effort, root = contexts[turn.turn_id]
            turn.root_turn_id = turn.root_turn_id or root
        result, baseline = build_turn(turn, baseline, issues)
        selected.append(result)
    result = {
        "session_id": meta.session_id,
        "parent_session_id": meta.parent_id,
        "role": meta.role,
        "status": selected[-1]["status"] if selected else "unknown",
        **aggregate(selected),
        "turns": selected,
        "usage_complete": bool(selected) and all(r["usage_complete"] for r in selected)
                          and not any(issues[name] for name in (
                              "invalid_records", "unattributed_tool_calls", "unattributed_copied_turns",
                          )),
        "last_response_tokens": complete_counts(last_response),
        "diagnostics": dict(+issues),
    }
    return result, set(turns), seen_calls


def sum_observed(values):
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def aggregate(rows):
    return {
        "tokens": {name: sum_observed(r["tokens"][name] for r in rows) for name in METRICS},
        "model_responses": sum_observed(r["model_responses"] for r in rows),
        "tool_calls": sum(r["tool_calls"] for r in rows),
        "duration_seconds": (
            round(sum(r["duration_seconds"] for r in rows), 6)
            if rows and all(r["duration_seconds"] is not None for r in rows) else None),
        "usage_complete": bool(rows) and all(r["usage_complete"] for r in rows),
    }


def build_index(directories):
    index = defaultdict(list)
    for root in dict.fromkeys(directories):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            if not path.is_file():
                continue
            meta = get_metadata(path)
            if meta.session_id:
                entry = path.resolve(), meta
                if entry not in index[meta.session_id]:
                    index[meta.session_id].append(entry)
    return index


def select(reference, index):
    path = Path(reference).expanduser()
    if path.is_file():
        return path.resolve(), get_metadata(path)
    choices = index.get(public_id(reference), [])
    if len(choices) != 1:
        raise UsageError("Журнал не найден или UUID относится к нескольким файлам. Укажите путь.")
    return choices[0]


def hierarchy(root, index):
    if root[1].session_id is None:
        raise UsageError("Для обхода иерархии нужен журнал с UUID сессии.")
    children = defaultdict(set)
    for sid, entries in index.items():
        for _, meta in entries:
            if meta.parent_id:
                children[meta.parent_id].add(sid)
    result = []
    visited = set()
    pending = [root]
    while pending:
        entry = pending.pop()
        sid = entry[1].session_id
        if sid in visited:
            raise UsageError("Обнаружен цикл или неоднозначная связь сессий.")
        visited.add(sid)
        result.append(entry)
        for child in sorted(children[sid], reverse=True):
            if len(index[child]) != 1:
                raise UsageError("Несколько журналов для одной дочерней сессии.")
            pending.append(index[child][0])
    return result


def report(entries):
    sessions = []
    lineage = {}
    responses = {}
    for path, meta in entries:
        turns, calls = lineage.get(meta.parent_id, (set(), set()))
        result, own_turns, own_calls = parse_session(path, meta, turns, calls, responses)
        if meta.session_id:
            lineage[meta.session_id] = turns | own_turns, calls | own_calls
        sessions.append(result)
    groups = defaultdict(list)
    roles = defaultdict(list)
    models = defaultdict(list)
    stages = defaultdict(list)
    for session in sessions:
        role = session["role"]
        group = role if role in ("orchestrator", "guardian_review") else "specialists"
        groups[group].append(session)
        roles[role].append(session)
        for turn in session["turns"]:
            models[turn["model"] or "unknown"].append(turn)
            stages[turn["root_turn_id"] or "unknown"].append(turn)
    return {
        "schema_version": 1,
        "total": aggregate(sessions),
        "groups": {name: aggregate(rows) for name, rows in sorted(groups.items())},
        "roles": {name: aggregate(rows) for name, rows in sorted(roles.items())},
        "models": {name: aggregate(rows) for name, rows in sorted(models.items())},
        "root_turns": {name: aggregate(rows) for name, rows in stages.items()},
        "sessions": sessions,
    }


def legacy_summary(session):
    latest = session["turns"][-1] if session["turns"] else {}
    return {
        "model": latest.get("model"),
        "reasoning_effort": latest.get("reasoning_effort"),
        "model_responses": session["model_responses"],
        "tool_calls": session["tool_calls"],
        "duration_seconds": session["duration_seconds"],
        "last_turn_status": latest.get("status"),
        "tokens": session["tokens"],
        "last_response_tokens": session["last_response_tokens"],
        "usage_complete": session["usage_complete"],
        "diagnostics": session["diagnostics"],
    }


def summarize(path):
    """Return the experimental utility's single-session summary shape."""
    path = Path(path).expanduser()
    return legacy_summary(report([(path, get_metadata(path))])["sessions"][0])


def render(result):
    def number(value):
        return "—" if value is None else f"{value:,}".replace(",", " ")

    def row(label, entry):
        t = entry["tokens"]
        values = " / ".join(number(t[k]) for k in ("input", "cached", "uncached", "output", "reasoning"))
        suffix = "" if entry["usage_complete"] else "  [неполные данные]"
        return (f"{label}: {number(t['total'])} ток.; {values}; "
                f"ответы {number(entry['model_responses'])}, вызовы {entry['tool_calls']}{suffix}")

    lines = ["Вход / кеш / без кеша / выход / рассуждение", row("Всего", result["total"])]
    for name, entry in result["groups"].items():
        lines.append(row(name, entry))
    lines.append("Сессии")
    for entry in result["sessions"]:
        sid = entry["session_id"] or "без UUID"
        lines.append(row(f"{entry['role']} {sid} [{entry['status']}]", entry))
    return "\n".join(lines)


def default_directories():
    home = Path.home() / ".codex"
    return [home / "sessions", home / "archived_sessions"]


def save_report(path, data, directories):
    destination = Path(path).expanduser().resolve()
    # Protect the standard locations even when discovery is redirected.
    if any(destination.is_relative_to(root.resolve()) for root in directories + default_directories()):
        raise UsageError("Нельзя сохранить отчёт внутри каталога журналов.")
    try:
        with destination.open("x", encoding="utf-8") as stream:
            stream.write(data)
    except FileExistsError:
        raise UsageError("Файл отчёта уже существует.") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальная статистика по журналам Codex.")
    selectors = parser.add_mutually_exclusive_group(required=True)
    selectors.add_argument("--session", metavar="UUID_OR_PATH", help="одна сессия")
    selectors.add_argument("--tree", metavar="UUID_OR_PATH", help="сессия и все её потомки")
    selectors.add_argument("--parent", metavar="UUID_OR_PATH", help="иерархия или родитель в парном режиме")
    parser.add_argument("--child", metavar="UUID_OR_PATH", help="явный второй журнал для --parent")
    parser.add_argument("--sessions-dir", type=Path, action="append", help="каталог поиска, можно повторить")
    parser.add_argument("--format", choices=("text", "json"), help="формат вывода")
    parser.add_argument("--output", type=Path, help="сохранить в новый файл")
    args = parser.parse_args(argv)
    if args.child and not args.parent:
        parser.error("--child требует --parent")
    pair = bool(args.child)
    tree = bool(args.tree or args.parent and not pair)
    reference = args.session or args.tree or args.parent
    directories = [p.expanduser() for p in args.sessions_dir or default_directories()]
    try:
        index = build_index(directories) if tree or any(
            public_id(value) for value in (reference, args.child)
        ) else {}
        root = select(reference, index)
        entries = hierarchy(root, index) if tree else [root]
        if pair:
            child = select(args.child, index)
            if child[0] == root[0] or (
                root[1].session_id and root[1].session_id == child[1].session_id
            ):
                raise UsageError("Для парного режима нужны разные сессии.")
            entries.append(child)
        result = report(entries)
        if (args.format or ("json" if pair else "text")) == "json":
            value = result
            if pair:
                value = dict(zip(("parent", "child"), map(legacy_summary, result["sessions"])))
            data = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
        else:
            data = render(result) + "\n"
        if args.output:
            save_report(args.output, data, directories + [path.parent for path, _ in entries])
        else:
            sys.stdout.write(data)
    except UsageError as error:
        parser.exit(2, f"{error}\n")
    except (OSError, RuntimeError):
        parser.exit(2, "Не удалось прочитать журнал, каталог или сохранить отчёт.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
