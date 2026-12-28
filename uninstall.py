"""Remove only a managed GitHub installation, keeping local files."""
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from funpay_bot.service import manage
from funpay_bot.storage import SingleProcess

ROOT = Path(__file__).resolve().parent


def uninstall():
    marker = ROOT / ".funpay-install"
    directories = {(Path.home() / "FunPayBOT").resolve()}
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        directories.add(Path("/home/FunPayBOT"))
    if ROOT not in directories or not marker.is_file() or marker.is_symlink():
        sys.exit("Нет метки установки с GitHub. Файлы не удалены.")
    files = json.loads(marker.read_text(encoding="utf-8"))
    if not {"main.py", "uninstall.py", "funpay_bot/service.py"} <= files.keys():
        sys.exit("Повреждён список файлов установки.")
    print(f"Остановить бот, удалить службу или задачу, .venv и исходные файлы в {ROOT}?")
    if input("Настройки, data, plugins и изменённые исходники останутся. [д/Н] ").strip().lower() not in {"д", "да", "yes", "y"}:
        return
    manage(remove=True)
    guard = SingleProcess(ROOT / "data")
    try:
        venv = ROOT / ".venv"
        if venv.exists() and not venv.is_symlink() and (venv / "pyvenv.cfg").is_file():
            shutil.rmtree(venv)
        directories = set()
        for name, digest in files.items():
            path = ROOT / name
            if (not path.is_file() or not path.resolve().is_relative_to(ROOT)
                    or path.resolve() != path or path.name.lower() == "config.json"
                    or path.relative_to(ROOT).parts[0].lower() in {"plugins", "data", ".git"}):
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                path.unlink()
                directories.update(p for p in path.parents if p != ROOT and p.is_relative_to(ROOT))
        for folder in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            if not any(folder.iterdir()):
                folder.rmdir()
        marker.unlink()
    finally:
        guard.file.close()
    print(f"Удаление завершено. Личные файлы остались в {ROOT}. "
          "Перед новой установкой переименуйте эту папку.")


if __name__ == "__main__":
    uninstall()
