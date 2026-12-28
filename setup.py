"""Install and verify the portable bundle without accessing the network."""

import argparse
import copy
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass

BUNDLE = Path(__file__).resolve().parent
CONFIG = Path(".codex/config.toml")
AGENTS = "architect backend developer devops frontend reviewer scout security tester ui_ux".split()
SKILLS = "project-init feature-dev bug-fix session-handoff".split()
TEMPLATES = ".gitignore AGENTS.md ARCHITECTURE.md DECISIONS.md PLAN.md PROGRESS.md README.md".split()
TOOLS = (
    "README.md",
    "codex_usage.py",
    "project_snapshot.py",
    "tests/test_codex_usage.py",
    "tests/test_project_snapshot.py",
)


def payload():
    paths = ["codex/AGENTS.md"]
    paths.extend(f"codex/agents/{name}.toml" for name in AGENTS)
    paths.extend(f"codex/tools/{name}" for name in TOOLS)
    return {
        **{Path(name): Path(f".{name}") for name in paths},
        **{Path(f"skills/{name}/SKILL.md"): Path(f".agents/skills/{name}/SKILL.md") for name in SKILLS},
        **{Path(f"templates/base-project/{name}"): Path(f"AI-Development/templates/base-project/{name}")
           for name in TEMPLATES},
    }


def file_state(root, relative):
    """Reject symlinks and special files anywhere below the trusted root."""
    path = root
    for part in relative.parts[:-1]:
        path /= part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Ожидался обычный каталог: {path}")
    path = root / relative
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"Ожидался обычный файл: {path}")
    return path.read_bytes(), stat.S_IMODE(mode)


def bundle_contents(files):
    required = set(files) | set(map(Path, (
        "config.example.toml", "INSTALL.md", "SYSTEM.md", "VERIFY-LIVE.md",
        "install.sh", "verify.sh", "setup.py",
    )))
    manifest = file_state(BUNDLE, Path("MANIFEST.sha256"))
    if manifest is None:
        raise ValueError("Отсутствует MANIFEST.sha256.")
    entries = {}
    for line in manifest[0].decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9._/-]+)", line)
        if not match:
            raise ValueError("Некорректная запись MANIFEST.sha256.")
        digest, raw_name = match.groups()
        name = Path(raw_name)
        if raw_name != name.as_posix() or name not in required or name in entries:
            raise ValueError("Недопустимый или повторяющийся путь в MANIFEST.sha256.")
        data = file_state(BUNDLE, name)
        if data is None or hashlib.sha256(data[0]).hexdigest() != digest:
            raise ValueError(f"Не совпала контрольная сумма: {name}")
        entries[name] = data[0]
    if entries.keys() != required:
        raise ValueError("MANIFEST.sha256 не покрывает все файлы комплекта.")
    print("Контрольные суммы комплекта совпали.")
    return entries


def parse_toml(data, name):
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ValueError(f"Некорректный TOML: {name}. Проверьте файл вручную.") from None


def same_toml(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_toml(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_toml(a, b) for a, b in zip(left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


def config_plan(current, example):
    expected = parse_toml(example, "config.example.toml")
    if current is None:
        return example, []
    original = parse_toml(current, CONFIG)
    merged = copy.deepcopy(original)
    root_lines = []
    server_lines = []
    conflicts = []
    for key in ("model", "model_reasoning_effort", "service_tier"):
        if key not in original:
            merged[key] = expected[key]
            root_lines.append(f'{key} = "{expected[key]}"\n')
        elif original[key] != expected[key]:
            conflicts.append(key)
    servers = original.get("mcp_servers", {})
    if not isinstance(servers, dict):
        return current, ["mcp_servers. Сверьте файл с config.example.toml вручную."]
    for name, server in expected["mcp_servers"].items():
        if name not in servers:
            merged.setdefault("mcp_servers", {})[name] = server
            server_lines.append(f'\n[mcp_servers.{name}]\nurl = "{server["url"]}"\n')
            continue
        existing = servers[name]
        if (not isinstance(existing, dict) or existing.get("url") != server["url"]
                or "command" in existing or existing.get("enabled", True) is not True):
            conflicts.append(f"mcp_servers.{name}")
    if not root_lines and not server_lines:
        return current, conflicts
    prefix = ("".join(root_lines) + "\n").encode() if root_lines else b""
    candidate = prefix + current + "".join(server_lines).encode()
    try:
        if same_toml(tomllib.loads(candidate.decode("utf-8")), merged):
            return candidate, conflicts
    except ValueError:
        pass
    return current, [*conflicts, "структура config.toml. Объедините параметры вручную."]


def install_mode(relative):
    return 0o700 if relative.name in {"codex_usage.py", "project_snapshot.py"} else 0o600


@dataclass(frozen=True)
class Change:
    path: Path
    old: tuple[bytes, int] | None
    new: bytes


def make_plan(home, files, entries, replace):
    changes = []
    conflicts = []
    for source, target in files.items():
        old = file_state(home, target)
        if old is not None and old[0] == entries[source]:
            if install_mode(target) == 0o700 and not old[1] & stat.S_IXUSR:
                conflicts.append(f"{target} — требуется chmod u+x")
            continue
        if old is not None and not replace:
            conflicts.append(str(target))
        else:
            changes.append(Change(target, old, entries[source]))
    old = file_state(home, CONFIG)
    before = old[0] if old else None
    candidate, config_conflicts = config_plan(before, entries[Path("config.example.toml")])
    conflicts.extend(f"{CONFIG} — {key}" for key in config_conflicts)
    if candidate != before:
        changes.append(Change(CONFIG, old, candidate))
    return changes, conflicts


def publish(home, change):
    destination = home / change.path
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if file_state(home, change.path) != change.old:
        raise ValueError(f"Файл изменился после предпросмотра: {change.path}")
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".multiagent-", delete=False) as staged:
        temp_path = Path(staged.name)
        try:
            staged.write(change.new)
            staged.flush()
            os.fchmod(staged.fileno(), install_mode(change.path))
            os.fsync(staged.fileno())
            if file_state(home, change.path) != change.old:
                raise ValueError(f"Файл изменился во время установки: {change.path}")
            if change.old is None:
                os.link(temp_path, destination)
            else:
                os.replace(temp_path, destination)
        finally:
            temp_path.unlink(missing_ok=True)


def apply_changes(home, changes):
    config_dir = home / ".codex"
    config_dir.mkdir(mode=0o700, exist_ok=True)
    lock = config_dir / ".multiagent-install.lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError(f"Уже идёт установка или остался каталог блокировки: {lock}") from None
    try:
        for change in changes:
            if file_state(home, change.path) != change.old:
                raise ValueError(f"Файл изменился после предпросмотра: {change.path}")
        backups = [change for change in changes if change.old is not None]
        if backups:
            backup = Path(tempfile.mkdtemp(prefix="multiagent-backup-", dir=config_dir))
            for change in backups:
                target = backup / change.path
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(change.old[0])
            print(f"Резервная копия: {backup}", flush=True)
        for change in changes:
            publish(home, change)
            print(f"Установлено: ~/{change.path}", flush=True)
    finally:
        lock.rmdir()


def main():
    parser = argparse.ArgumentParser(description="Локальная установка и проверка Codex MultiAgent.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="показать план без записи (по умолчанию)")
    action.add_argument("--apply", action="store_true", help="применить показанный план")
    action.add_argument("--verify", action="store_true", help="проверить локальную установку")
    parser.add_argument("--replace-files", action="store_true", help="предложить замену отличающихся файлов")
    parser.add_argument("--test-python", action="append", metavar="PYTHON", help="интерпретатор для тестов")
    args = parser.parse_args()
    if (args.verify and args.replace_files) or (args.test_python and not args.verify):
        parser.error("--replace-files предназначен для установки, --test-python — для проверки.")
    home = Path.home().resolve(strict=True)
    configured_home = os.environ.get("CODEX_HOME")
    if configured_home and Path(configured_home).expanduser().resolve() != home / ".codex":
        raise ValueError("Комплект рассчитан на стандартный CODEX_HOME (~/.codex).")
    for command in ("git", "codex"):
        if shutil.which(command) is None:
            raise ValueError(f"Команда {command} отсутствует в PATH. См. INSTALL.md.")
    if subprocess.run(["git", "--version"], capture_output=True, check=False).returncode:
        raise ValueError("Git недоступен. Проверьте инструменты командной строки macOS.")
    files = payload()
    entries = bundle_contents(files)
    for name in AGENTS:
        path = Path(f"codex/agents/{name}.toml")
        agent = parse_toml(entries[path], path)
        if agent.get("name") != name or any(not agent.get(key) for key in (
            "description", "developer_instructions", "model", "model_reasoning_effort",
        )):
            raise ValueError(f"Некорректное описание агента: {name}")
    changes, conflicts = make_plan(home, files, entries, args.replace_files)
    for message in conflicts:
        print(f"Требуется ручная сверка: ~/{message}", file=sys.stderr)
    if args.verify:
        for change in changes:
            print(f"Ожидается обновление или установка: ~/{change.path}", file=sys.stderr)
        if changes or conflicts:
            return 1
        print("Установленные файлы и переносимые параметры совпали.", flush=True)
        status = 0
        for interpreter in args.test_python or [sys.executable]:
            python = shutil.which(interpreter)
            if python is None:
                raise ValueError(f"Интерпретатор для тестов недоступен: {interpreter}")
            python = os.path.abspath(python)
            subprocess.run([python, "-I", "--version"], check=True)
            for name in ("test_codex_usage.py", "test_project_snapshot.py"):
                command = [python, "-I", "-B", "-m", "unittest", "discover",
                           "-s", str(home / ".codex/tools/tests"), "-p", name]
                if subprocess.run(command, cwd=BUNDLE, check=False).returncode:
                    status = 1
        return status
    for change in changes:
        action_name = "добавить" if change.old is None else "обновить с резервной копией"
        print(f"~/{change.path} — {action_name}")
    if args.apply and changes:
        if args.replace_files and any(change.old is not None and change.path != CONFIG for change in changes):
            if input("Введите ЗАМЕНИТЬ для подтверждения плана: ") != "ЗАМЕНИТЬ":
                print("Установка отменена.", file=sys.stderr)
                return 1
        apply_changes(home, changes)
    elif not changes:
        print("Доступных автоматических изменений нет.")
    else:
        print("Предпросмотр. Для установки используйте --apply.")
    return int(bool(conflicts))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, EOFError, subprocess.CalledProcessError) as error:
        print(f"Проверка или установка прервана: {error}", file=sys.stderr)
        sys.exit(1)
