"""Install or update FunPayBOT from GitHub with platform-specific files."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote
import urllib.request

REPOSITORY = "mynameisvyach/FunPayBOT"
API = f"https://api.github.com/repos/{REPOSITORY}"
RAW = f"https://raw.githubusercontent.com/{REPOSITORY}"
SERVER_DIR = Path("/home/FunPayBOT")
REVISION = ".funpay-revision"
PERSONAL_DATA = ("funpay_cursors.json", "funpay_orders_10455100.json", "state.json")
MAX_BYTES = 64 * 1024 * 1024


def fetch(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "FunPayBOT installer"})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("GitHub вернул слишком большой ответ.")
    return payload


def include_file(path):
    if path.parts[0].lower() in {"assets", "data", "plugins", ".git", ".venv", ".env"}:
        return False
    excluded = {".sh"} if os.name == "nt" else {".bat", ".cmd", ".ps1"}
    return path.suffix.lower() not in excluded


def download(directory, revision=None):
    """Fetch only the selected platform's files from one approved commit."""
    commit = revision
    if commit is None:
        commit = json.loads(fetch(f"{API}/git/ref/heads/main", 1024 * 1024))["object"]["sha"]
    if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Некорректная ревизия GitHub.")
    tree = json.loads(fetch(f"{API}/git/trees/{commit}?recursive=1", 4 * 1024 * 1024))
    if tree.get("sha") != commit or tree.get("truncated"):
        raise ValueError("GitHub вернул неполный список файлов или другую ревизию.")
    files = []
    size = 0
    for item in tree["tree"]:
        path = PurePosixPath(item["path"])
        if path.is_absolute() or ".." in path.parts or "\\" in item["path"] or not path.parts:
            raise ValueError("Некорректное имя файла GitHub.")
        if item["type"] == "tree" or not include_file(path):
            continue
        if item["type"] != "blob" or item["mode"] not in {"100644", "100755"}:
            raise ValueError("Необычный тип файла GitHub.")
        size += item["size"]
        if size > MAX_BYTES:
            raise ValueError("Слишком большой объём обновления.")
        files.append((path, item["size"], item["sha"], item["mode"]))

    source = directory / f"FunPayBOT-{commit}"
    source.mkdir(mode=0o700)

    def download_file(entry):
        path, expected_size, expected_sha, mode = entry
        data = fetch(f"{RAW}/{commit}/{quote(path.as_posix())}", expected_size)
        git_blob = f"blob {len(data)}\0".encode() + data
        if len(data) != expected_size or hashlib.sha1(git_blob).hexdigest() != expected_sha:
            raise ValueError(f"GitHub вернул изменённый файл: {path}")
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if mode == "100755" and os.name != "nt":
            target.chmod(target.stat().st_mode | 0o100)
        return path.as_posix(), hashlib.sha256(data).hexdigest()

    with ThreadPoolExecutor(max_workers=4) as pool:
        manifest = dict(pool.map(download_file, files))
    if not {"main.py", "update_bot.py", "funpay_bot/bootstrap.py", "requirements.txt"} <= manifest.keys():
        raise ValueError("Неполная поставка FunPayBOT.")
    manifest.pop("config.json", None)
    (source / REVISION).write_text(commit, encoding="ascii")
    manifest[REVISION] = hashlib.sha256(commit.encode("ascii")).hexdigest()
    (source / ".funpay-install").write_text(json.dumps(manifest), encoding="utf-8")
    return source


def seed_personal_files(seed, target, *, fresh=False):
    if seed is None or not seed.is_dir():
        return False
    candidates = [seed / "config.json", *(seed / "data" / name for name in PERSONAL_DATA)]
    candidates.extend(path for path in (seed / "plugins").rglob("*") if path.is_file())
    changed = False
    for source in candidates:
        if not source.is_file():
            continue
        relpath = source.relative_to(seed)
        dest = target / relpath
        if source.resolve() != source or dest.resolve() != dest:
            raise ValueError(f"Ссылка в файлах FPB: {relpath}")
        if dest.exists() and not (fresh and relpath == Path("config.json")):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent) as temp:
            with source.open("rb") as stream:
                shutil.copyfileobj(stream, temp)
            temp.flush()
            # Existing installations may be active. Publish only a complete file.
            if fresh and dest.exists():
                shutil.copyfile(temp.name, dest)
            else:
                try:
                    os.link(temp.name, dest)
                except FileExistsError:
                    continue
        os.chmod(dest, 0o600)
        changed = True
    return changed


def default_directory():
    home = Path.home() / "FunPayBOT"
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        if SERVER_DIR.exists() or not (home / "main.py").is_file():
            return SERVER_DIR
    return home


def install():
    parser = argparse.ArgumentParser(description="Установка или обновление FunPayBOT")
    parser.add_argument("--directory", type=Path, default=default_directory())
    parser.add_argument("--seed-directory", type=Path)
    parser.add_argument("--enable-service", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        sys.exit("Установите Python 3.11 или новее.")
    if sys.platform.startswith("linux"):
        os.umask(0o077)
        if not Path("/run/systemd/system").is_dir():
            sys.exit("Для службы нужен systemd. Для ручного запуска используйте bash start.sh.")
    elif args.enable_service:
        parser.error("--enable-service предназначен для Linux с systemd.")

    dest = args.directory.expanduser().absolute()
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        sys.exit(f"Путь {dest} занят файлом или ссылкой.")
    dest = dest.resolve()
    seed = args.seed_directory.resolve() if args.seed_directory else None
    existing = dest.exists()
    print("Скачиваю FunPayBOT с GitHub…", flush=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        source = download(Path(tmp))
        if existing:
            command = [sys.executable, "-B", str(source / "update_bot.py"), str(dest)]
            if args.enable_service or os.getenv("FUNPAY_QUICK_YES") == "1":
                command.append("--yes")
            subprocess.run(command, cwd=source, check=True)
            seeded = seed_personal_files(seed, dest)
            if not args.enable_service:
                return
            unit = Path("/etc/systemd/system/funpaybot.service") if os.geteuid() == 0 else (
                Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user/funpaybot.service"
            )
            if unit.exists() and (dest / ".venv/bin/python").is_file():
                subprocess.run(
                    [str(dest / ".venv/bin/python"), "-c",
                     f"from funpay_bot.service import linux; linux(enable=True, restart={seeded})"],
                    cwd=dest, check=True,
                )
                return
        else:
            seed_personal_files(seed, source, fresh=True)
            source.rename(dest)
    print(f"Папка установки: {dest}")
    command = ["cmd.exe", "/d", "/c", "install.bat"] if os.name == "nt" else ["bash", "install.sh"]
    if args.enable_service:
        command.append("--enable-service")
    subprocess.run(command, cwd=dest, check=True, env=dict(
        os.environ, PYTHON_BIN=sys.executable, FUNPAY_QUICK_INSTALL="1"
    ))


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Ошибка установки: {error}")
