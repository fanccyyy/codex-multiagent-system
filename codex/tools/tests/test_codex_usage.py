import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_usage as usage


def uid(n):
    return str(UUID(int=n))


def rec(kind, sec=0, **payload):
    return {"type": kind, "timestamp": f"2026-11-29T00:00:{sec:02d}Z", "payload": payload}


def event(name, turn, sec=0, **payload):
    return rec("event_msg", sec, type=name, turn_id=turn, **payload)


def header(sid, parent=None, role="backend"):
    props = {"id": sid, "cwd": "PRIVATE_WORKSPACE"}
    if role == "guardian_review":
        props.update(parent_thread_id=parent, thread_source=role)
    elif parent:
        props["source"] = {"subagent": {"thread_spawn": {
            "parent_thread_id": parent, "agent_role": role, "agent_nickname": "PRIVATE_NAME",
        }}}
    return rec("session_meta", **props)


def values(n):
    return dict(input_tokens=n, cached_input_tokens=n//2,
                output_tokens=2*n, reasoning_output_tokens=n, total_tokens=3*n)


def answer(sid, turn, rid, n, turn_total=None, thread_total=None, **kwargs):
    return rec("token_usage_record", thread_id=sid, turn_id=turn, response_id=rid,
               usage=values(n), turn_token_usage=values(turn_total) if turn_total is not None else {},
               thread_token_usage=values(thread_total) if thread_total is not None else {}, **kwargs)


def context(tid, model, root=None):
    return rec("turn_context", turn_id=tid, root_turn_id=root or tid, model=model, effort="medium")


def call(cid, **kwargs):
    return rec("response_item", type="function_call", call_id=cid, name="PRIVATE_TOOL",
               arguments="PRIVATE_ARGUMENT", **kwargs)


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.logs = self.directory / "logs"
        self.logs.mkdir()

    def write(self, name, *rows):
        path = self.logs / f"{name}.jsonl"
        with path.open("wb") as stream:
            for row in rows:
                stream.write((json.dumps(row).encode() if isinstance(row, dict) else row) + b"\n")
        return path

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", usage.__file__, "--sessions-dir", str(self.logs), *map(str, args)],
            text=True, capture_output=True, check=False,
        )

    def cli_json(self, *args):
        p = self.run_cli(*args, "--format", "json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("PRIVATE", p.stdout)
        return json.loads(p.stdout)

    def test_modern_turns_snapshots_duplicates_models_and_duration(self):
        sid, first, second = map(uid, (1, 2, 3))
        duplicated = answer(sid, first, "r1", 10, 10, 10)
        path = self.write("rollout", header(sid),
                          event("task_started", first, 1),
                          context(first, "gpt-6.2-sol"), call("c1"), call("c1"),
                          duplicated, duplicated, answer(sid, first, "r2", 8, 18, 18),
                          event("task_complete", first, 4),
                          event("task_started", second, 50), context(second, "gpt-6.2-astra"),
                          answer(sid, second, "r3", 12, 12, 30),
                          event("task_complete", second, 55))
        r = self.cli_json("--session", path)
        s = r["sessions"][0]
        self.assertEqual(s["tokens"], {"input": 30, "cached": 15, "uncached": 15,
                                      "output": 60, "reasoning": 30, "total": 90})
        self.assertEqual((s["model_responses"], s["tool_calls"], s["duration_seconds"]), (3, 1, 8))
        self.assertTrue(s["usage_complete"])
        self.assertEqual(s["diagnostics"], {"duplicate_response_ids": 1})
        self.assertEqual({k: v["tokens"]["total"] for k, v in r["models"].items()},
                         {"gpt-6.2-sol": 54, "gpt-6.2-astra": 36})

    def test_tree_guardian_fork_and_foreign_records(self):
        root, child, guard, tr, tc, tg = map(uid, range(1, 7))
        self.write("root", header(root), event("task_started", tr), context(tr, "gpt-6.2-sol"),
                   call("c-parent"), answer(root, tr, "r1", 10), event("task_complete", tr, 4))
        child_log = self.write("child", header(child, root), header(root),
                   event("task_started", tr, root_turn_id=tr), call("c-parent"),
                   answer(root, tr, "r1", 10), event("turn_aborted", tr),
                   event("task_started", tc, 1, root_turn_id=tr),
                   context(tc, "gpt-6.2-sol", tr), call("c-parent"), call("c-child"),
                   call("foreign", thread_id=root, turn_id=tr), answer(child, tc, "r2", 8),
                   event("task_complete", tc, 4))
        self.write("guardian", header(guard, child, "guardian_review"),
                   event("task_started", tg, 1, root_turn_id=tr), context(tg, "codex-auto-review", tr),
                   answer(guard, tg, "r3", 2), event("task_complete", tg, 4))
        self.write("unrelated", header(uid(20), uid(99)))
        result = self.cli_json("--tree", root)
        self.assertEqual([s["session_id"] for s in result["sessions"]], [root, child, guard])
        self.assertEqual(result["sessions"][1]["tool_calls"], 1)
        self.assertEqual(result["sessions"][1]["diagnostics"]["inherited_tool_calls"], 3)
        self.assertEqual(result["groups"]["guardian_review"]["tokens"]["total"], 6)
        self.assertEqual(result["groups"]["specialists"]["tokens"]["total"], 24)
        self.assertEqual(result["root_turns"][tr]["tokens"]["total"], 60)
        standalone = self.cli_json("--session", child_log)["sessions"][0]
        self.assertEqual(standalone["tokens"]["total"], 24)
        self.assertEqual(standalone["tool_calls"], 1)
        self.assertEqual(self.cli_json("--parent", root, "--child", child)["child"]["tokens"]["total"], 24)

    def test_standalone_guardian_excludes_copied_parent_turn_with_other_root(self):
        root, child, guard, tr, tc, tg = map(uid, range(1, 7))
        self.write("root", header(root), event("task_started", tr, root_turn_id=tr),
                   answer(root, tr, "r1", 4), event("task_complete", tr))
        child_header = header(child, root)
        child_turn = [event("task_started", tc, 1, root_turn_id=tr), call("c-child"),
                      answer(child, tc, "r2", 10), event("task_complete", tc, 4)]
        self.write("child", child_header, *child_turn)
        guardian = self.write("guardian", header(guard, child, "guardian_review"),
                              child_header, *child_turn, event("task_started", tg, 5, root_turn_id=tr),
                              call("c-guardian"), answer(guard, tg, "r3", 2), event("task_complete", tg, 9))
        standalone = self.cli_json("--session", guardian)["sessions"][0]
        in_tree = self.cli_json("--tree", root)["sessions"][2]
        for s in (standalone, in_tree):
            self.assertEqual([t["turn_id"] for t in s["turns"]], [tg])
            self.assertEqual((s["tool_calls"], s["duration_seconds"], s["tokens"]["total"]), (1, 4, 6))

    def test_cross_session_conflicting_response_does_not_leak_from_snapshots(self):
        root, child, tr, tc = map(uid, range(1, 5))
        self.write("root", header(root), event("task_started", tr), answer(root, tr, "shared", 10),
                   event("task_complete", tr))
        self.write("child", header(child, root), event("task_started", tc, root_turn_id=tr),
                   answer(child, tc, "shared", 10, 10, 10), event("task_complete", tc))
        r = self.cli_json("--tree", root)
        self.assertEqual(r["total"]["tokens"]["total"], 30)
        self.assertEqual(r["total"]["model_responses"], 1)
        self.assertEqual(r["sessions"][1]["diagnostics"]["conflicting_response_ids"], 1)
        self.assertFalse(r["total"]["usage_complete"])

    def test_legacy_cumulative_deltas_without_response_counts(self):
        sid, t1, t2 = map(uid, (1, 2, 3))
        def legacy(n):
            return rec("event_msg", type="token_count", info={"total_token_usage": values(n)})
        path = self.write("legacy", header(sid), event("task_started", t1),
                          legacy(8), legacy(10), legacy(10), event("task_complete", t1, 9),
                          event("task_started", t2, 20), legacy(17), event("task_complete", t2, 27))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertEqual([t["tokens"]["total"] for t in s["turns"]], [30, 21])
        self.assertIsNone(s["model_responses"])

    def test_corruption_limit_interruption_open_and_missing_fields(self):
        sid, t1, t2, t3 = map(uid, (1, 2, 3, 4))
        partial = answer(sid, t3, "r3", 2)
        del partial["payload"]["usage"]["cached_input_tokens"]
        path = self.write("corrupt", header(sid), event("task_started", t1),
                          b"{broken", b"\xff", b"[]", answer(sid, t1, "r1", 10),
                          event("task_complete", t1, 5, error={"codex_error_info": "usage_limit_exceeded",
                                                              "message": "PRIVATE_ERROR"}),
                          event("task_started", t2, 10), event("turn_aborted", t2, 12),
                          event("task_started", t3, 50), partial)
        s = self.cli_json("--session", sid)["sessions"][0]
        self.assertEqual([t["status"] for t in s["turns"]], ["usage_limit_exceeded", "aborted", "open"])
        self.assertEqual(s["diagnostics"]["invalid_records"], 3)
        self.assertIsNone(s["turns"][1]["tokens"]["total"])
        self.assertIsNone(s["turns"][2]["tokens"]["uncached"])
        self.assertIsNone(s["duration_seconds"])
        self.assertFalse(s["usage_complete"])

    def test_bad_snapshots_and_missing_response_id(self):
        sid, tid = uid(1), uid(2)
        path = self.write("bad", header(sid), event("task_started", tid),
                          answer(sid, tid, None, 4, 4, 4), answer(sid, tid, "1", 5, 9, 9),
                          event("task_complete", tid))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertFalse(s["usage_complete"])
        self.assertEqual(s["diagnostics"]["missing_response_id"], 1)
        self.assertEqual(s["tokens"]["total"], 27)
        self.assertEqual(s["model_responses"], 1)

    def test_older_snapshot_does_not_cover_a_later_partial_response(self):
        sid, tid = uid(1), uid(2)
        first = rec("token_usage_record", thread_id=sid, turn_id=tid, response_id="r1",
                    usage={"input_tokens": 8, "cached_input_tokens": 4},
                    turn_token_usage={"input_tokens": 8, "cached_input_tokens": 4})
        second = rec("token_usage_record", thread_id=sid, turn_id=tid, response_id="r2",
                     usage={"input_tokens": 10})
        path = self.write("stale", header(sid), event("task_started", tid),
                          first, second, event("task_complete", tid))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertEqual(s["tokens"]["input"], 18)
        self.assertEqual(s["tokens"]["uncached"], 4)
        self.assertNotIn("uncached", s["turns"][0]["observed_fields"])
        self.assertFalse(s["usage_complete"])

    def test_legacy_snapshot_in_mixed_turn_never_adds_same_response_twice(self):
        sid, tid = uid(1), uid(2)
        legacy = rec("event_msg", type="token_count", info={"total_token_usage": values(10)})
        modern = answer(sid, tid, "r1", 10)
        for i, pair in enumerate(((legacy, modern), (modern, legacy))):
            path = self.write(f"mixed{i}", header(sid), event("task_started", tid),
                              *pair, event("task_complete", tid))
            s = self.cli_json("--session", path)["sessions"][0]
            self.assertEqual(s["tokens"]["total"], 30)
            self.assertEqual(s["model_responses"], 1)
            self.assertTrue(s["usage_complete"])

    def test_conflicting_snapshot_does_not_replace_complete_detail(self):
        sid, tid = uid(1), uid(2)
        path = self.write("conflict", header(sid), event("task_started", tid),
                          answer(sid, tid, "r1", 10, turn_total=1000),
                          event("task_complete", tid))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertEqual(s["tokens"]["total"], 30)
        self.assertIn("turn_snapshot_mismatches", s["turns"][0]["diagnostics"])
        self.assertFalse(s["usage_complete"])

    def test_do_not_derive_fields_from_disjoint_records(self):
        sid, tid = uid(1), uid(2)
        records = [rec("token_usage_record", thread_id=sid, turn_id=tid, response_id=f"r{i}", usage=v)
                   for i, v in enumerate([{"input_tokens": 100}, {"cached_input_tokens": 20, "output_tokens": 15}])]
        path = self.write("disjoint", header(sid), event("task_started", tid),
                          *records, event("task_complete", tid))
        totals = self.cli_json("--session", path)["total"]["tokens"]
        self.assertIsNone(totals["uncached"])
        self.assertIsNone(totals["total"])

    def test_later_complete_snapshot_supersedes_older_partial_lower_bound(self):
        sid, tid = uid(1), uid(2)
        first = answer(sid, tid, "r1", 10, turn_total=10, thread_total=10)
        second = answer(sid, tid, "r2", 10, thread_total=20)
        del second["payload"]["usage"]["cached_input_tokens"]
        path = self.write("snapshot-coverage", header(sid), event("task_started", tid),
                          first, second, event("task_complete", tid))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertEqual(s["tokens"]["cached"], 10)
        self.assertEqual(s["tokens"]["uncached"], 10)
        self.assertTrue(s["usage_complete"])

    def test_mismatching_boundary_not_used_for_later_legacy_delta(self):
        sid, t1, t2 = uid(1), uid(2), uid(3)
        def legacy(n):
            return rec("event_msg", type="token_count", info={"total_token_usage": values(n)})
        path = self.write("mixed-boundary", header(sid), event("task_started", t1),
                          answer(sid, t1, "r1", 10), legacy(20), event("task_complete", t1),
                          event("task_started", t2), legacy(30), event("task_complete", t2))
        s = self.cli_json("--session", path)["sessions"][0]
        self.assertEqual(s["turns"][0]["tokens"]["total"], 30)
        self.assertIsNone(s["turns"][1]["tokens"]["total"])
        self.assertFalse(s["turns"][1]["usage_complete"])

    def test_unanchored_legacy_snapshot_not_attributed_to_turn(self):
        path = self.write("fragment", rec("event_msg", type="token_count",
                          info={"total_token_usage": values(1000)}))
        result = self.cli_json("--session", path)
        self.assertIsNone(result["total"]["tokens"]["total"])
        self.assertFalse(result["total"]["usage_complete"])

    def test_unknown_model_label_is_private(self):
        sid, tid = uid(1), uid(2)
        path = self.write("secret-model", header(sid), event("task_started", tid),
                          context(tid, "gpt-private-client-name"),
                          answer(sid, tid, "r1", 2), event("task_complete", tid))
        result = self.cli_json("--session", path)
        self.assertEqual(list(result["models"]), ["unknown"])
        self.assertIsNone(result["sessions"][0]["turns"][0]["model"])

    def test_selected_path_outside_search_directory_is_protected(self):
        path = self.directory / "outside.jsonl"
        path.write_text(json.dumps(header(uid(1))) + "\n")
        self.assertEqual(self.run_cli("--session", path, "--output",
                                     self.directory / "new.json").returncode, 2)
        self.assertFalse((self.directory / "new.json").exists())

    def test_ambiguous_duplicate_log_id_needs_explicit_path(self):
        sid, tid = uid(1), uid(2)
        path = self.write("a", header(sid), event("task_started", tid))
        self.write("b", header(sid), event("task_started", tid))
        self.assertEqual(self.run_cli("--session", sid).returncode, 2)
        self.assertEqual(self.cli_json("--session", path)["sessions"][0]["session_id"], sid)

    def test_save_exclusive_and_journal_read_only(self):
        sid, tid = uid(1), uid(2)
        path = self.write("session", header(sid), event("task_started", tid),
                          answer(sid, tid, "id", 4), event("task_complete", tid))
        before = path.read_bytes()
        dest = self.directory / "result.json"
        proc = self.run_cli("--session", sid, "--format", "json", "--output", dest)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(json.loads(dest.read_text())["total"]["tokens"]["total"], 12)
        self.assertEqual(self.run_cli("--session", sid, "--output", dest).returncode, 2)
        self.assertEqual(self.run_cli("--session", sid, "--output", path).returncode, 2)
        self.assertEqual(self.run_cli("--session", sid, "--output", self.logs / "new.json").returncode, 2)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.run_cli("--session", sid, "--child", sid).returncode, 2)


if __name__ == "__main__":
    unittest.main()
