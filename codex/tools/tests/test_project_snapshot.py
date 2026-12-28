import contextlib
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "project_snapshot.py"
sys.path.insert(0, str(SCRIPT.parent))
import project_snapshot as snapshot


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        staging = tempfile.TemporaryDirectory()
        self.addCleanup(staging.cleanup)
        self.area = Path(staging.name).resolve()
        self.repo = self.area / "рабочий проект"
        self.repo.mkdir()
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
            capture_output=True, check=True,
        ).stdout

    def put(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def cli(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *map(str, args)],
            capture_output=True, encoding="utf-8", cwd=self.area, timeout=15,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def create(self, name):
        path = self.area / name
        self.cli("create", self.repo, "--output", path)
        return path

    def test_create_from_subdirectory_in_repo_without_commits(self):
        self.put("папка с пробелом/файл.txt", b"test")
        self.put("staged", b"abc")
        self.git("add", "staged")
        self.put("staged", b"ABC")
        result = json.loads(self.cli("create", self.repo / "папка с пробелом").stdout)
        self.assertTrue(result["complete"])
        self.assertEqual(result["files"], {
            "папка с пробелом/файл.txt": {"size": 4, "sha256": hashlib.sha256(b"test").hexdigest()},
            "staged": {"size": 3, "sha256": hashlib.sha256(b"ABC").hexdigest()},
        })
        self.assertEqual(self.git("rev-list", "--all"), b"")

    def test_empty_repository(self):
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertEqual(report["files"], {})
        self.assertTrue(report["complete"])

    def test_compare_all_classes_and_same_size_and_mtime(self):
        changed = self.put("changed", b"abc")
        deleted = self.put("deleted", b"delete")
        self.put("unchanged", b"keep")
        self.git("add", "--all")
        before = self.create("before.json")
        original = changed.stat()
        changed.write_bytes(b"ABC")
        os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
        deleted.unlink()
        self.put("новый файл", b"add")
        after = self.create("after.json")
        report = json.loads(self.cli("compare", before, after, "--format", "json").stdout)
        self.assertTrue(report["complete"])
        groups = {
            "added": ["новый файл"], "modified": ["changed"],
            "deleted": ["deleted"], "unchanged": ["unchanged"], "unknown": [],
        }
        self.assertEqual({key: report[key] for key in groups}, groups)
        self.assertEqual(report["counts"], {key: len(value) for key, value in groups.items()})
        self.assertIn("Добавлено: 1", self.cli("compare", before, after).stdout)

    def test_ignored_and_sensitive_files_including_tracked(self):
        keep = self.put("src/code.py", b"safe")
        tracked = [
            "ignored-tracked.txt", ".ENV.local", ".ssh/config", "nested/id_ed25519",
            "var/state.sqlite3-wal", "keys/private.pem", "sessions/rollout.jsonl",
            "CREDENTIALS.JSON", ".venv/bin/python", "node_modules/library/index.js",
            "custom-runtime/bin/python", "custom-runtime/pyvenv.cfg",
        ]
        for name in tracked:
            self.put(name, b"sensitive contents")
        self.git("add", "--force", *tracked)
        self.put(".gitignore", b"ignored*.txt\n!ignored-keep.txt\n")
        self.put("ignored-untracked.txt", b"ignored")
        self.put("ignored-keep.txt", b"keep")
        self.put("nested/database.db", b"database")
        self.put("debug.log", b"log")
        self.put(".git/info/exclude", b"local-only.txt\n")
        self.put("local-only.txt", b"ignored locally")
        result = self.cli("create", self.repo).stdout
        self.assertNotIn("sensitive contents", result)
        self.assertEqual(set(json.loads(result)["files"]), {
            ".gitignore", "ignored-keep.txt", keep.relative_to(self.repo).as_posix(),
        })

    def test_venv_marker_uses_current_tree_even_when_git_ignores_it(self):
        marker = self.put("app/pyvenv.cfg", b"old")
        self.git("add", "app/pyvenv.cfg")
        marker.unlink()
        self.put(".gitignore", b"*.cfg\n")
        self.put("app/main.py", b"source")
        self.put("custom/pyvenv.cfg", b"home = /usr/bin")
        self.put("custom/bin/python", b"runtime")
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertEqual(set(report["files"]), {".gitignore", "app/main.py"})

    def test_nested_repository_excluded_even_with_outer_index_entries(self):
        self.put("inner/tracked-by-outer.txt", b"outer")
        self.git("add", "inner/tracked-by-outer.txt")
        self.git("init", "-q", "inner")
        self.put("inner/private.txt", b"inner")
        self.put("outer.txt", b"outer")
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertEqual(set(report["files"]), {"outer.txt"})

    def test_symlinks_and_tracked_parent_replaced_by_link(self):
        outside = self.area / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"outside")
        self.put("inside.txt", b"inside")
        original = self.put("folder/secret.txt", b"tracked")
        self.git("add", "folder/secret.txt")
        original.unlink()
        original.parent.rmdir()
        original.parent.symlink_to(outside, target_is_directory=True)
        (self.repo / "external.txt").symlink_to(outside / "secret.txt")
        (self.repo / "internal.txt").symlink_to("inside.txt")
        (self.repo / "broken.txt").symlink_to("missing.txt")
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertTrue(report["complete"])
        self.assertEqual(set(report["files"]), {"inside.txt"})

    def test_non_utf8_and_control_characters_in_paths(self):
        raw_name = b"control\n\t.txt"
        if sys.platform != "darwin":
            raw_name = b"raw-\xff\n\t.txt"
        with open(os.fsencode(self.repo) + b"/" + raw_name, "wb") as target:
            target.write(b"test")
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertIn(os.fsdecode(raw_name), report["files"])

    def test_git_pathspec_like_names(self):
        self.put(":!README.md", b"test")
        self.put(":(glob)file", b"test")
        report = json.loads(self.cli("create", self.repo).stdout)
        self.assertEqual(set(report["files"]), {":!README.md", ":(glob)file"})

    def test_git_enumeration_warning_is_incomplete(self):
        self.put("restricted/file", b"test")
        directory = self.repo / "restricted"
        self.addCleanup(directory.chmod, 0o700)
        directory.chmod(0)
        if os.access(directory, os.R_OK):
            self.skipTest("права запуска позволяют читать каталог с режимом 000")
        report = json.loads(self.cli("create", self.repo, status=2).stdout)
        self.assertEqual(report["errors"], [{"path": None, "code": "git_list_warning"}])

    def test_read_error_and_uncertain_comparison(self):
        self.put("restricted", b"abc")
        self.put("unchanged", b"keep")
        before = self.create("before.json")
        real_open = os.open

        def deny_open(name, flags, *args, **kwargs):
            if name == "restricted" and flags == snapshot.FILE_FLAGS:
                raise PermissionError(13, "permission denied")
            return real_open(name, flags, *args, **kwargs)

        with mock.patch.object(snapshot.os, "open", side_effect=deny_open):
            after = snapshot.create_snapshot(self.repo)
        self.assertEqual(after["errors"], [{"path": "restricted", "code": "read_error"}])
        self.assertFalse(after["complete"])
        self.assertEqual(snapshot.compare_snapshots(after, after)["unknown"], ["restricted"])
        after_path = self.area / "after.json"
        after_path.write_text(json.dumps(after), encoding="utf-8")
        report = json.loads(self.cli("compare", before, after_path, "--format", "json", status=2).stdout)
        self.assertFalse(report["complete"])
        self.assertEqual(report["deleted"], [])
        self.assertEqual(report["unknown"], ["restricted"])
        self.assertEqual(report["unchanged"], ["unchanged"])
        self.assertIn("НЕПОЛНЫЕ ДАННЫЕ", self.cli("compare", before, after_path, status=2).stdout)

    def test_permission_error_in_creation_cli(self):
        path = self.put("restricted.txt", b"abc")
        path.chmod(0)
        if os.access(path, os.R_OK):
            self.skipTest("права запуска позволяют читать файл с режимом 000")
        report = json.loads(self.cli("create", self.repo, status=2).stdout)
        self.assertFalse(report["complete"])
        self.assertEqual(report["errors"], [{"path": "restricted.txt", "code": "read_error"}])

    def test_file_changes_during_reads(self):
        changed = self.put("changed", b"abc")
        real_digest = snapshot.hashlib.sha256

        def change_on_hash():
            digest = real_digest()
            proxy = mock.Mock(wraps=digest)

            def update(chunk):
                changed.write_bytes(b"XYZ")
                digest.update(chunk)

            proxy.update.side_effect = update
            return proxy

        with mock.patch.object(snapshot.hashlib, "sha256", side_effect=change_on_hash):
            report = snapshot.create_snapshot(self.repo)
        self.assertFalse(report["complete"])
        self.assertEqual(report["files"], {})
        self.assertEqual(report["errors"], [{"path": "changed", "code": "changed"}])

    def test_new_file_during_capture_is_reported(self):
        self.put("original", b"before")
        capture = snapshot.capture_file

        def add_file(*args):
            capture(*args)
            self.put("late", b"added")

        with mock.patch.object(snapshot, "capture_file", side_effect=add_file):
            report = snapshot.create_snapshot(self.repo)
        self.assertFalse(report["complete"])
        self.assertEqual(report["errors"], [{"path": "late", "code": "file_list_changed"}])

    def test_fifo_does_not_block(self):
        self.put("pipe", b"")
        self.git("add", "pipe")
        (self.repo / "pipe").unlink()
        os.mkfifo(self.repo / "pipe")
        report = json.loads(self.cli("create", self.repo, status=2).stdout)
        self.assertEqual(report["errors"], [{"path": "pipe", "code": "unsupported_file"}])

    def test_invalid_snapshots(self):
        valid_path = self.create("before.json")
        valid = json.loads(valid_path.read_text(encoding="utf-8"))
        entry = {"size": 0, "sha256": "a" * 64}
        cases = [
            "{",
            "[]",
            '{"version":1,"version":1}',
            json.dumps(dict(valid, version=True)),
            json.dumps(dict(valid, complete=False)),
            json.dumps(dict(valid, files={"../escape": entry})),
            json.dumps(dict(valid, files={"/absolute": entry})),
            json.dumps(dict(valid, files={".env": entry})),
            json.dumps(dict(valid, files={"file": dict(entry, sha256="invalid")})),
            json.dumps(dict(valid, files={"file": dict(entry, size=True)})),
            json.dumps(dict(valid, complete=False, errors=[{"path": [], "code": []}])),
        ]
        broken = self.area / "broken.json"
        for payload in cases:
            with self.subTest(payload=payload):
                broken.write_text(payload, encoding="utf-8")
                result = self.cli("compare", valid_path, broken, status=1)
                self.assertIn("снимок", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_output_cannot_overwrite_files_or_follow_final_link(self):
        before = self.create("before.json")
        saved = before.read_bytes()
        self.cli("create", self.repo, "--output", before, status=1)
        self.cli("compare", before, before, "--output", before, status=1)
        self.assertEqual(before.read_bytes(), saved)
        link = self.area / "link.json"
        target = self.area / "missing.json"
        link.symlink_to(target)
        self.cli("create", self.repo, "--output", link, status=1)
        self.assertTrue(link.is_symlink())
        self.assertFalse(target.exists())

    def test_compare_rejects_fifo_without_blocking(self):
        before = self.create("before.json")
        fifo = self.area / "fifo"
        os.mkfifo(fifo)
        result = self.cli("compare", before, fifo, status=1)
        self.assertIn("обычным файлом", result.stderr)

    def test_failed_write_does_not_publish_or_leave_a_temp_file(self):
        target = self.area / "report.json"
        real_fdopen = os.fdopen

        @contextlib.contextmanager
        def fail_after_writing(fd, *args, **kwargs):
            with real_fdopen(fd, *args, **kwargs) as stream:
                stream.write("partial")
                raise OSError(errno.ENOSPC, "no space")

        with mock.patch.object(snapshot.os, "fdopen", side_effect=fail_after_writing):
            with self.assertRaises(OSError):
                snapshot.write_output(target, "full")
        self.assertFalse(target.exists())
        self.assertEqual(list(self.area.glob(".project-snapshot-*")), [])

    def test_report_directory_replaced_after_git_check(self):
        destination = self.area / "destination"
        destination.mkdir()
        saved = self.area / "saved"
        real_git = snapshot.git

        def replace_parent(*args, **kwargs):
            result = real_git(*args, **kwargs)
            destination.rename(saved)
            destination.symlink_to(self.repo, target_is_directory=True)
            return result

        with mock.patch.object(snapshot, "git", side_effect=replace_parent):
            with self.assertRaises(snapshot.SnapshotError):
                snapshot.write_output(destination / "report.json", "payload")
        self.assertFalse((self.repo / "report.json").exists())
        self.assertEqual(list(saved.iterdir()), [])

    def test_report_git_check_discovers_repositories_across_mounts(self):
        target = self.area / "report.json"
        with mock.patch.object(snapshot.subprocess, "run", wraps=subprocess.run) as git_run:
            snapshot.write_output(target, "report")
        self.assertEqual(target.read_text(encoding="utf-8"), "report")
        self.assertEqual(git_run.call_args.kwargs["env"]["GIT_DISCOVERY_ACROSS_FILESYSTEM"], "1")

    def test_report_never_created_in_working_tree(self):
        alias = self.area / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.cli("create", self.repo, "--output", alias / "report.json", status=1)
        self.assertFalse((self.repo / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
