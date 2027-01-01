"""Install a background runner only after interactive configuration succeeds."""

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "funpaybot.service"


def systemd():
    system = os.geteuid() == 0
    directory = Path("/etc/systemd/system") if system else (
        Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    )
    return ["systemctl"] + ([] if system else ["--user"]), directory / NAME


def unit_text(system, directory=None):
    root = str(directory or ROOT)
    if any(c in root for c in '\n\r"\\$'):
        raise ValueError("Перенесите проект в каталог без специальных символов")
    path = root.replace("%", "%%")
    target = "multi-user.target" if system else "default.target"
    return f"""# FunPayBOT managed unit
[Unit]
Description=FunPay BOT
After=network.target

[Service]
Type=exec
WorkingDirectory={path}
ExecStart="{path}/.venv/bin/python" -u main.py --run
Restart=on-failure
RestartSec=15
UMask=0077

[Install]
WantedBy={target}
"""


def linux(remove=False, *, enable=False, restart=False):
    ctl, unit = systemd()
    system = len(ctl) == 1
    content = unit_text(system)
    if unit.is_symlink() or (unit.exists() and unit.read_text() != content):
        raise RuntimeError(f"Файл {unit} изменён или занят другой установкой")
    if remove:
        if unit.exists():
            subprocess.run([*ctl, "disable", "--now", NAME], check=True)
            unit.unlink()
            subprocess.run([*ctl, "daemon-reload"], check=True)
        return
    subprocess.run([*ctl, "show-environment"], stdout=subprocess.DEVNULL, check=True)
    if not (ROOT / ".venv/bin/python").is_file():
        raise RuntimeError("Создайте окружение через bash install.sh")
    unit.parent.mkdir(parents=True, exist_ok=True)
    if not unit.exists():
        with unit.open("x") as f:
            f.write(content)
    subprocess.run([*ctl, "daemon-reload"], check=True)
    subprocess.run([*ctl, "restart" if restart else "start", NAME], check=True)
    time.sleep(2)
    print("Команды управления службой:")
    for action, label in [
        ("status", "Состояние"), ("start", "Запуск"), ("stop", "Остановка"),
        ("restart", "Перезапуск"), ("enable", "Автозапуск"),
        ("disable", "Отключить автозапуск"),
    ]:
        print(f"{label}: {' '.join(ctl)} {action} {NAME}")
    print(f"Журнал: {ROOT / 'data/log.log'}")
    subprocess.run([*ctl, "is-active", NAME], check=True)
    quick_yes = os.getenv("FUNPAY_QUICK_YES") == "1"
    if subprocess.run([*ctl, "is-enabled", "--quiet", NAME]).returncode == 0:
        print("Автозапуск уже включён.")
    elif quick_yes or enable or input("Включить автозапуск сейчас? [д/Н] ").strip().lower() in {"да", "д", "yes", "y"}:
        subprocess.run([*ctl, "enable", NAME], check=True)
    else:
        return
    if system:
        return
    import pwd
    username = pwd.getpwuid(os.getuid()).pw_name
    if not (Path("/var/lib/systemd/linger") / username).exists():
        print("Сейчас служба запускается при входе. Для запуска при загрузке "
              "и работы после выхода нужно включить linger для всех служб пользователя.")
        if quick_yes or input("Включить linger через sudo? [д/Н] ").strip().lower() in {"да", "д", "yes", "y"}:
            subprocess.run(["sudo", "loginctl", "enable-linger", username], check=True)
        else:
            print('Позже выполните sudo loginctl enable-linger "$USER"')


def manage(remove=False, *, enable=False):
    if sys.platform == "win32":
        subprocess.run(["powershell.exe", "-NoProfile", "-File", str(ROOT / "task.ps1"),
                        "Remove" if remove else "Install"], check=True)
    elif sys.platform.startswith("linux"):
        linux(remove, enable=enable)
    else:
        raise RuntimeError("Фоновый запуск поддерживается на Windows и Linux с systemd")


def install_service(*, enable=False):
    try:
        manage(enable=enable)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Ошибка настройки фонового запуска: {error}", file=sys.stderr)
        print("Проверьте службу и data/log.log. Для ручного запуска после остановки "
              "службы используйте start.bat или bash start.sh.", file=sys.stderr)
        raise SystemExit(1)
    print("Фоновый процесс запущен. Для проверки отправьте /menu в группе Telegram.")
