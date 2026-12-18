"""Update an existing installation from a freshly unpacked GitHub archive."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from funpay_bot import service
from funpay_bot.storage import SingleProcess

SOURCE = Path(__file__).resolve().parent
MARKER = ".funpay-install"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


class Runner:
    def __init__(self, root):
        self.root = root
        if os.name == "nt":
            self.command = [
                "powershell.exe",
                "-NoProfile",
                "-File",
                str(SOURCE / "task.ps1"),
            ]
        else:
            self.command, self.unit = service.systemd()

    def status(self):
        if os.name == "nt":
            return subprocess.check_output(
                [*self.command, "Status", str(self.root)], text=True
            ).strip()
        if not self.unit.exists():
            return "absent"
        if self.unit.is_symlink() or self.unit.read_text() != service.unit_text(
            len(self.command) == 1, self.root
        ):
            raise RuntimeError("Служба изменена или принадлежит другой папке.")
        state = subprocess.check_output(
            [*self.command, "show", service.NAME, "-p", "ActiveState", "--value"],
            text=True,
        ).strip()
        if state == "activating":
            return "activating"
        if state == "active":
            return "running"
        if state in ("inactive", "failed"):
            return "stopped"
        raise RuntimeError("Дождитесь завершения переключения службы.")

    def action(self, mode):
        args = (
            [mode, str(self.root)] if os.name == "nt" else [mode.lower(), service.NAME]
        )
        subprocess.run([*self.command, *args], check=True)

    def start(self):
        self.action("Start")
        time.sleep(3)
        if self.status() != "running":
            raise RuntimeError("Бот остановился при запуске. Проверьте data/log.log.")


def target(root, name):
    path = root / name
    if (
        path.resolve() != path
        or not path.is_relative_to(root)
        or ".." in Path(name).parts
        or Path(name).is_absolute()
        or Path(name).parts[0].lower() in {"data", "plugins", ".git", ".venv", ".env"}
        or path.name.lower() == "config.json"
        or (path.exists() and not path.is_file())
    ):
        raise RuntimeError(f"Недопустимый путь обновления: {name}")
    return path


def replace(source, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        shutil.copy2(source, temp)
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def update_lock(root):
    lock = root.parent / ".funpaybot-update"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise RuntimeError("Уже выполняется обновление FunPayBOT.") from None
    try:
        yield
    finally:
        lock.rmdir()


def update(root, *, prepared=None):
    # The Telegram caller owns process.lock and has joined all workers.
    source = prepared if prepared is not None else SOURCE
    if root.is_symlink() or root.resolve() != root or root == source:
        raise RuntimeError("Для обновления нужна отдельная папка без ссылок.")
    for name in (
        "main.py",
        "config.json",
        "funpay_bot/bootstrap.py",
        "requirements.txt",
    ):
        path = root / name
        if not path.is_file() or path.resolve() != path:
            raise RuntimeError(f"Папка не распознана как установка FunPayBOT: {root}")
    if "funpay_bot.bootstrap" not in (root / "main.py").read_text(encoding="utf-8-sig"):
        raise RuntimeError("Неизвестный формат main.py. Файлы оставлены без изменений.")
    if any(
        (root / p).is_symlink()
        for p in ("data", "data/process.lock", ".venv", "plugins")
    ):
        raise RuntimeError("Обнаружена ссылка в рабочих каталогах. Обновите вручную.")
    marker = target(root, MARKER)
    old = json.loads(marker.read_text()) if marker.exists() else {}
    new = json.loads((source / MARKER).read_text())
    changed = []
    modified = []
    for name, expected in new.items():
        current = digest(target(root, name))
        if current != expected:
            changed.append(name)
            if current and old and current != old.get(name):
                modified.append(name)
    # Only retire unchanged program modules previously installed by this tool.
    removed = [
        name
        for name in old.keys() - new.keys()
        if name.startswith(("funpay_bot/", "vendor/"))
        and name.endswith(".py")
        and digest(target(root, name)) == old[name]
        and old[name]
    ]
    if not changed and not removed and old == new:
        print("Уже установлена актуальная версия. Перезапуск не требуется.")
        return
    print(
        f"Обновление {root}. Новых и изменённых файлов: {len(changed)}, удаляемых: {len(removed)}."
    )
    if not old:
        print(
            "Ручная установка. Одноимённые файлы программы будут заменены, включая локальные правки."
        )
    if modified:
        print("Будут заменены локальные правки:", ", ".join(sorted(modified)))
    print(
        "Сохраняю config.json, data и plugins. Перед заменой будет создана резервная копия."
    )
    if prepared is not None and modified:
        raise RuntimeError(
            "Обнаружены локальные правки. Используйте установку из терминала."
        )
    if prepared is None and input("Обновить FunPayBOT? [д/Н] ").strip().lower() not in {
        "да",
        "д",
        "yes",
        "y",
    }:
        print("Обновление отменено.")
        return
    runner = Runner(root)
    status = "internal" if prepared is not None else runner.status()
    if status not in {"running", "activating", "absent", "stopped", "internal"}:
        raise RuntimeError("Не удалось определить состояние службы.")
    running = status in {"running", "activating"}
    backup = Path(tempfile.mkdtemp(prefix="FunPayBOT-backup-", dir=root.parent))
    print(f"Резервная копия: {backup}. Не публикуйте её.")
    applied = []
    moved_env = False
    created_env = False
    attempted = False
    try:
        if running:
            runner.action("Stop")
        guard = None
        if prepared is None:
            for retry in range(11):
                try:
                    guard = SingleProcess(root / "data")
                    break
                except RuntimeError:
                    if not running or retry == 10:
                        raise
                    time.sleep(0.3)
        try:

            def ignore(directory, names):
                skip = {"__pycache__"}
                if Path(directory) == root:
                    skip.update({".venv", ".git"})
                if Path(directory) == root / "data":
                    skip.add("process.lock")
                return skip

            # Keep the private permissions created by mkdtemp on the backup root.
            for item in root.iterdir():
                if item.name in ignore(root, []):
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.copytree(
                        item, backup / item.name, symlinks=True, ignore=ignore
                    )
                else:
                    shutil.copy2(item, backup / item.name, follow_symlinks=False)
            for name in changed + removed + [MARKER]:
                if name in removed:
                    (root / name).unlink()
                else:
                    replace(source / name, root / name)
                applied.append(name)
            if "requirements.txt" in changed:
                env = root / ".venv"
                if env.exists():
                    env.rename(backup / ".venv")
                    moved_env = True
                created_env = True
                base_python = getattr(sys, "_base_executable", None) or sys.executable
                subprocess.run([base_python, "-m", "venv", str(env)], check=True)
                python = env / (
                    "Scripts/python.exe" if os.name == "nt" else "bin/python"
                )
                subprocess.run(
                    [str(python), "-m", "pip", "install", "-r", "requirements.txt"],
                    cwd=root,
                    check=True,
                )
                subprocess.run(
                    [str(python), "-m", "pip", "check"], cwd=root, check=True
                )
            if prepared is not None:
                # Check the updated modules before replacing the running interpreter.
                check_python = python if created_env else sys.executable
                subprocess.run(
                    [
                        str(check_python),
                        "-B",
                        "-c",
                        "from funpay_bot.app import App; from funpay_bot.bootstrap import verify_api; "
                        "from funpay_bot.updates import check_once; verify_api()",
                    ],
                    cwd=root,
                    check=True,
                    timeout=90,
                )
        finally:
            if guard is not None:
                guard.file.close()
        if running:
            attempted = True
            runner.start()
    except BaseException:
        if attempted:
            runner.action("Stop")
        for name in reversed(applied):
            if (backup / name).is_file():
                replace(backup / name, root / name)
            else:
                (root / name).unlink(missing_ok=True)
        if created_env and (root / ".venv").exists():
            (root / ".venv").rename(backup / "failed-venv")
        if moved_env:
            (backup / ".venv").rename(root / ".venv")
        print("Обновление прервано. Возвращены прежние файлы программы.")
        if running:
            runner.start()
        raise
    if prepared is not None:
        return backup
    print("Обновление завершено.")
    if running:
        print("Бот перезапущен. Проверьте /menu в группе.")
    elif status == "absent":
        print(
            "Служба не зарегистрирована. Для её настройки запустите install.bat или bash install.sh."
        )
    else:
        print("Служба оставлена остановленной.")


if __name__ == "__main__":
    try:
        root = Path(sys.argv[1])
        with update_lock(root):
            update(root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Ошибка обновления: {error}")
