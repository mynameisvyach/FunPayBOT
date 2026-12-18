"""Install or update the home-directory copy. Run with Python 3.11+ in an interactive terminal."""

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

URL = "https://codeload.github.com/mynameisvyach/FunPayBOT/zip/refs/heads/main"


REVISION = ".funpay-revision"


def download(directory, revision=None):
    """Fetch main or the exact commit approved in Telegram, never a URL from chat."""
    if revision is not None and not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Некорректная ревизия GitHub.")
    url = URL if revision is None else URL.replace("refs/heads/main", revision)
    prefix = "FunPayBOT-" + (revision or "main")
    with tempfile.TemporaryFile(dir=directory) as stream:
        with urllib.request.urlopen(url, timeout=30) as response:
            while chunk := response.read(128 * 1024):
                if stream.tell() + len(chunk) > 64 * 1024 * 1024:
                    raise ValueError("Слишком большой архив обновления.")
                stream.write(chunk)
        with zipfile.ZipFile(stream) as archive:
            commit = archive.comment.decode("ascii")
            if not re.fullmatch(r"[a-f0-9]{40}", commit) or (
                revision and commit != revision
            ):
                raise ValueError("GitHub вернул другую ревизию.")
            if sum(item.file_size for item in archive.infolist()) > 256 * 1024 * 1024:
                raise ValueError("Слишком большой объём распаковки.")
            for name in archive.namelist():
                if (
                    not name.startswith(prefix + "/")
                    or ".." in name.split("/")
                    or "\\" in name
                ):
                    raise ValueError("Некорректное имя в архиве.")
            archive.extractall(directory)
    source = directory / prefix
    for name in (
        "main.py",
        "update_bot.py",
        "funpay_bot/bootstrap.py",
        "requirements.txt",
    ):
        if not (source / name).is_file():
            raise ValueError("Неполный архив программы.")
    (source / REVISION).write_text(commit, encoding="ascii")
    files = {}
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if (
            path.is_file()
            and path.name != "config.json"
            and relative.parts[0]
            not in {"data", "plugins", ".git", ".venv", ".env", ".funpay-install"}
        ):
            with path.open("rb") as stream:
                files[relative.as_posix()] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    (source / ".funpay-install").write_text(json.dumps(files), encoding="utf-8")
    return source


def install():
    if sys.version_info < (3, 11):
        sys.exit("Установите Python 3.11 или новее.")
    if sys.platform.startswith("linux"):
        os.umask(0o077)
        if not Path("/run/systemd/system").is_dir():
            sys.exit(
                "Для службы нужен systemd. Для ручного запуска используйте bash start.sh."
            )
    dest = Path.home() / "FunPayBOT"
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        sys.exit(f"Путь {dest} занят файлом или ссылкой.")
    print("Скачиваю FunPayBOT с GitHub…", flush=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        source = download(Path(tmp))
        if dest.exists():
            result = subprocess.run(
                [sys.executable, "-B", str(source / "update_bot.py"), str(dest)],
                cwd=source,
            )
            sys.exit(result.returncode)
        source.rename(dest)
    print(f"Папка установки: {dest}")
    command = (
        ["cmd.exe", "/d", "/c", "install.bat"]
        if os.name == "nt"
        else ["bash", "install.sh"]
    )
    result = subprocess.run(
        command,
        cwd=dest,
        env=dict(os.environ, PYTHON_BIN=sys.executable, FUNPAY_QUICK_INSTALL="1"),
    )
    sys.exit(result.returncode)


if __name__ == "__main__":
    install()
