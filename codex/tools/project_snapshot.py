#!/usr/bin/env python3
"""Capture and compare Git working-tree file metadata without storing contents."""

import argparse
import contextlib
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid


SCHEMA_VERSION = 1
EXCLUDED_DIRS = {
    ".aws", ".cache", ".codex", ".git", ".gnupg", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".ssh", ".tox", ".nox", ".venv",
    "__pycache__", "archived_sessions", "build", "dist", "env",
    "node_modules", "secrets", "sessions", "vendor", "venv",
}
EXCLUDED_NAMES = {
    ".git-credentials", ".netrc", ".npmrc", ".pypirc", ".yarnrc",
    ".yarnrc.yml", "credentials", "credentials.json", "id_dsa", "id_ecdsa",
    "id_ed25519", "id_rsa", "secret", "secret.json", "secrets.json", "pyvenv.cfg",
}
EXCLUDED_PATTERNS = (
    "*.key", "*.pem", "*.p12", "*.pfx", "*.ppk", "*.jks",
    "*.keystore", "*credentials*.json", "*secret*.yaml", "*secret*.yml",
    "*.db", "*.db-*", "*.sqlite", "*.sqlite-*", "*.sqlite3", "*.sqlite3-*",
    "*.log", "*.log.*", "*.jsonl", "*.jsonl.*", "*.pyc", ".ds_store",
)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
GLOBAL_ERRORS = {"git_list_warning", "git_recheck_failed"}
FILE_ERRORS = {"changed", "file_list_changed", "read_error", "unsupported_file"}


class SnapshotError(Exception):
    """An operation that cannot produce a usable result."""


class ExcludedPath(Exception):
    """A file belongs to a virtual environment or a nested repository."""


def git(directory, *args):
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
        GIT_DISCOVERY_ACROSS_FILESYSTEM="1", LC_ALL="C",
    )
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", directory, *args], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, check=False,
    )


def repository_root(directory):
    result = git(directory, "rev-parse", "--show-toplevel")
    if result.returncode:
        raise SnapshotError("Git не нашёл рабочую директорию репозитория")
    return Path(os.fsdecode(result.stdout.removesuffix(b"\n"))).resolve()


def valid_path(path):
    return isinstance(path, str) and "\0" not in path and all(
        part not in ("", ".", "..") for part in path.split("/")
    )


def excluded(path):
    parts = path.lower().split("/")
    return (
        any(part in EXCLUDED_DIRS or part.startswith((".env", ".venv-", "venv-")) for part in parts)
        or parts[-1] in EXCLUDED_NAMES
        or any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in EXCLUDED_PATTERNS)
    )


def candidates(root, root_fd):
    listing = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listing.returncode:
        raise SnapshotError("Git не смог перечислить файлы")
    ignored = git(root, "ls-files", "-z", "--cached", "--ignored", "--exclude-standard")
    if ignored.returncode:
        raise SnapshotError("Git не смог проверить правила исключения")
    # Git prints nested untracked repositories as directory entries ending in '/'.
    paths = {
        os.fsdecode(name) for name in set(listing.stdout.split(b"\0")) - set(ignored.stdout.split(b"\0"))
        if name and not name.endswith(b"/")
    }
    if any(not valid_path(path) for path in paths):
        raise SnapshotError("Git вернул недопустимый относительный путь")
    eligible = set()
    for path in paths:
        if excluded(path):
            continue
        if "/" in path:
            try:
                with inspect_path(root_fd, path, project_scope=True):
                    pass
            except ExcludedPath:
                continue
            except OSError:
                # Capture reports the read error with the file's relative path.
                pass
        eligible.add(path)
    return eligible, bool(listing.stderr or ignored.stderr)


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def excluded_directory(fd):
    for marker in (".git", "pyvenv.cfg"):
        try:
            mode = os.stat(marker, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISREG(mode) or (marker == ".git" and (stat.S_ISDIR(mode) or stat.S_ISLNK(mode))):
            return True
    return False


@contextlib.contextmanager
def inspect_path(root_fd, path, *, project_scope=False):
    """Hold each directory open and resolve the next component relative to it."""
    parent = root_fd
    parts = path.split("/")
    with contextlib.ExitStack() as stack:
        for part in parts[:-1]:
            try:
                info = os.stat(part, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                yield None, None, None
                return
            if not stat.S_ISDIR(info.st_mode):
                yield None, None, None
                return
            parent = os.open(part, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
            if project_scope and excluded_directory(parent):
                raise ExcludedPath
        name = parts[-1]
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        yield parent, name, info


def capture_file(root_fd, path, files, observed, errors):
    try:
        with inspect_path(root_fd, path, project_scope=True) as (parent, name, info):
            observed[path] = fingerprint(info) if info else None
            if info is None or stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode):
                return
            if not stat.S_ISREG(info.st_mode):
                errors[path] = "unsupported_file"
                return
            digest = hashlib.sha256()
            with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=parent), "rb") as source:
                if fingerprint(os.fstat(source.fileno())) != observed[path]:
                    errors[path] = "changed"
                    return
                size = 0
                while size <= info.st_size:
                    chunk = source.read(min(1024 * 1024, info.st_size - size + 1))
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                if size != info.st_size or fingerprint(os.fstat(source.fileno())) != observed[path]:
                    errors[path] = "changed"
                    return
            files[path] = {"size": size, "sha256": digest.hexdigest()}
    except ExcludedPath:
        errors[path] = "changed"
    except OSError:
        errors[path] = "read_error"


def create_snapshot(root):
    files, observed, errors = {}, {}, {}
    root_fd = os.open(root, DIR_FLAGS)
    try:
        paths, warning = candidates(root, root_fd)
        if warning:
            errors[None] = "git_list_warning"
        for path in sorted(paths):
            capture_file(root_fd, path, files, observed, errors)
        try:
            current, warning = candidates(root, root_fd)
            if warning:
                errors[None] = "git_list_warning"
            for path in paths ^ current:
                files.pop(path, None)
                errors.setdefault(path, "file_list_changed")
        except (OSError, SnapshotError):
            errors[None] = "git_recheck_failed"
        for path, before in observed.items():
            if path in errors:
                continue
            try:
                with inspect_path(root_fd, path, project_scope=True) as (_, __, info):
                    if (fingerprint(info) if info else None) != before:
                        errors[path] = "changed"
            except ExcludedPath:
                errors[path] = "changed"
            except OSError:
                errors[path] = "read_error"
            if path in errors:
                files.pop(path, None)
        if not os.path.samestat(os.fstat(root_fd), root.stat()):
            raise SnapshotError("Рабочая директория сменилась во время создания снимка")
    finally:
        os.close(root_fd)
    return {
        "kind": "project_snapshot",
        "version": SCHEMA_VERSION,
        "complete": not errors,
        "files": files,
        "errors": [{"path": path, "code": errors[path]} for path in sorted(errors, key=lambda path: path or "")],
    }


def unique_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("повторяющийся ключ JSON")
        values[key] = value
    return values


def load_snapshot(path):
    try:
        with os.fdopen(os.open(path, FILE_FLAGS), encoding="utf-8") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise SnapshotError("Снимок должен быть обычным файлом")
            snapshot = json.load(source, object_pairs_hook=unique_keys)
        if (
            not isinstance(snapshot, dict)
            or set(snapshot) != {"kind", "version", "complete", "files", "errors"}
            or snapshot["kind"] != "project_snapshot"
            or type(snapshot["version"]) is not int
            or snapshot["version"] != SCHEMA_VERSION
            or type(snapshot["complete"]) is not bool
            or not isinstance(snapshot["files"], dict)
            or not isinstance(snapshot["errors"], list)
            or snapshot["complete"] != (not snapshot["errors"])
        ):
            raise ValueError("неподдерживаемая схема")
        for name, entry in snapshot["files"].items():
            if (
                not valid_path(name)
                or excluded(name)
                or not isinstance(entry, dict)
                or set(entry) != {"size", "sha256"}
                or type(entry["size"]) is not int
                or entry["size"] < 0
                or not isinstance(entry["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
            ):
                raise ValueError("неверная запись о файле")
        seen = set()
        for error in snapshot["errors"]:
            if not isinstance(error, dict) or set(error) != {"path", "code"}:
                raise ValueError("неверная запись об ошибке")
            name, code = error["path"], error["code"]
            if (
                not isinstance(code, str)
                or code not in (GLOBAL_ERRORS if name is None else FILE_ERRORS)
                or (name is not None and (not valid_path(name) or excluded(name)))
                or name in seen
                or name in snapshot["files"]
            ):
                raise ValueError("неверная запись об ошибке")
            seen.add(name)
    except (ValueError, RecursionError):
        raise SnapshotError("Повреждённый или неподдерживаемый снимок") from None
    return snapshot


def compare_snapshots(before, after):
    old, new = before["files"], after["files"]
    groups = {name: [] for name in ("added", "modified", "deleted", "unchanged", "unknown")}
    failed = {
        error["path"] for report in (before, after) for error in report["errors"]
        if error["path"] is not None
    }
    for path in sorted(old.keys() | new.keys() | failed):
        if path in failed:
            category = "unknown"
        elif path not in old:
            category = "added" if before["complete"] else "unknown"
        elif path not in new:
            category = "deleted" if after["complete"] else "unknown"
        else:
            category = "unchanged" if old[path]["sha256"] == new[path]["sha256"] else "modified"
        groups[category].append(path)
    return {
        "kind": "project_snapshot_comparison",
        "version": SCHEMA_VERSION,
        "complete": before["complete"] and after["complete"],
        "counts": {category: len(paths) for category, paths in groups.items()},
        **groups,
        "errors": {"before": before["errors"], "after": after["errors"]},
    }


def format_text(report):
    if report["kind"] == "project_snapshot":
        lines = [f'Снимок: {len(report["files"])} файлов']
        errors = {"снимок": report["errors"]}
    else:
        labels = {
            "added": "Добавлено", "modified": "Изменено", "deleted": "Удалено",
            "unchanged": "Без изменений", "unknown": "Не определено",
        }
        lines = [f"{label}: {report['counts'][category]}" for category, label in labels.items()]
        for category in ("added", "modified", "deleted", "unknown"):
            lines.extend(f"  {labels[category]} {path!r}" for path in report[category])
        errors = report["errors"]
    if not report["complete"]:
        lines.insert(0, "НЕПОЛНЫЕ ДАННЫЕ. Итоги относятся только к доступным записям.")
    for side, entries in errors.items():
        for entry in entries:
            path = repr(entry["path"]) if entry["path"] is not None else "(список файлов)"
            lines.append(f"  {side}: {path}: {entry['code']}")
    return "\n".join(lines) + "\n"


def write_output(path, payload):
    parent = path.parent.resolve(strict=True)
    if not path.name:
        raise SnapshotError("Укажите имя нового файла отчёта")
    # Pin the destination directory before asking Git about its location.
    root_fd = os.open(parent.anchor, DIR_FLAGS)
    try:
        relative = "/".join((*parent.parts[1:], path.name))
        with inspect_path(root_fd, relative) as (parent_fd, name, _):
            if parent_fd is None:
                raise SnapshotError("Каталог для отчёта сместился или недоступен")
            pinned = os.fstat(parent_fd)
            if not os.path.samestat(pinned, parent.stat()):
                raise SnapshotError("Каталог для отчёта изменился")
            result = git(parent, "rev-parse", "--is-inside-work-tree")
            outside = b"fatal: not a git repository (or any of the parent directories): .git"
            if result.returncode != 128 or result.stderr.strip() != outside:
                raise SnapshotError("Для отчёта нужен подтверждённый каталог вне репозитория Git")
            if not os.path.samestat(pinned, parent.stat()):
                raise SnapshotError("Каталог для отчёта изменился")
            temporary = f".project-snapshot-{uuid.uuid4().hex}.tmp"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    output.write(payload)
                os.link(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=parent_fd)
    finally:
        os.close(root_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="сохранить снимок рабочего дерева")
    create.add_argument("project", nargs="?", default=".", type=Path)
    create.add_argument("--format", choices=("json", "text"), default="json")
    compare = commands.add_parser("compare", help="сравнить два снимка JSON")
    compare.add_argument("before", type=Path)
    compare.add_argument("after", type=Path)
    compare.add_argument("--format", choices=("json", "text"), default="text")
    for command in (create, compare):
        command.add_argument("--output", type=Path, help="новый файл отчёта вне рабочего дерева Git")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            report = create_snapshot(repository_root(args.project))
        else:
            report = compare_snapshots(load_snapshot(args.before), load_snapshot(args.after))
        payload = json.dumps(report, indent=2, ensure_ascii=True) + "\n" if args.format == "json" else format_text(report)
        if args.output is None:
            sys.stdout.write(payload)
        else:
            write_output(args.output, payload)
    except SnapshotError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("Ошибка: файл уже существует", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Ошибка ввода-вывода: {error.strerror or type(error).__name__}", file=sys.stderr)
        return 1
    return 0 if report["complete"] else 2


if __name__ == "__main__":
    sys.exit(main())
