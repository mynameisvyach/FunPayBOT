"""Install or update the home-directory copy. Run with Python 3.11+ in an interactive terminal."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

URL = "https://codeload.github.com/mynameisvyach/FunPayBOT/zip/refs/heads/main"


def install():
    if sys.version_info < (3, 11):
        sys.exit("Установите Python 3.11 или новее.")
    if sys.platform.startswith("linux"):
        os.umask(0o077)
        if not Path("/run/systemd/system").is_dir():
            sys.exit("Для службы нужен systemd. Для ручного запуска используйте bash start.sh.")
    dest = Path.home() / "FunPayBOT"
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        sys.exit(f"Путь {dest} занят файлом или ссылкой.")
    print("Скачиваю FunPayBOT с GitHub…", flush=True)
    with urllib.request.urlopen(URL, timeout=90) as response:
        payload = response.read()
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            archive.extractall(tmp)
        source = Path(tmp) / "FunPayBOT-main"
        files = {
            p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in source.rglob("*") if p.is_file()
            and p.name != "config.json" and p.relative_to(source).parts[0] not in {"data", "plugins"}
        }
        (source / ".funpay-install").write_text(json.dumps(files), encoding="utf-8")
        if dest.exists():
            result = subprocess.run(
                [sys.executable, "-B", str(source / "update_bot.py"), str(dest)],
                cwd=source,
            )
            sys.exit(result.returncode)
        source.rename(dest)
    print(f"Папка установки: {dest}")
    command = ["cmd.exe", "/d", "/c", "install.bat"] if os.name == "nt" else ["bash", "install.sh"]
    result = subprocess.run(command, cwd=dest, env=dict(os.environ, PYTHON_BIN=sys.executable, FUNPAY_QUICK_INSTALL="1"))
    sys.exit(result.returncode)


if __name__ == "__main__":
    install()
