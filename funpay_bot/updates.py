"""One startup check and owner-approved updates from the project's main branch."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import urllib.request

from setup_github import REVISION, download
from update_bot import MARKER, digest, target, update, update_lock
from .metadata import API_TAG, LOG, ROOT
from .framework import plugin_capability
from .storage import atomic_write

REF = "https://api.github.com/repos/mynameisvyach/FunPayBOT/git/ref/heads/main"
CARDINAL_TREE = "https://api.github.com/repos/sidor0912/FunPayCardinal/git/trees/main"
API_HISTORY = "https://github.com/sidor0912/FunPayCardinal/commits/main/FunPayAPI"


def latest_api_tree():
    # A Git tree identifies only the contents of the corresponding directory.
    request = urllib.request.Request(
        CARDINAL_TREE, headers={"User-Agent": "FunPayBOT-updater"}
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        payload = json.loads(response.read(262144))
    if payload.get("truncated"):
        raise ValueError("GitHub вернул неполное дерево Cardinal")
    for item in payload["tree"]:
        if item.get("path") == "FunPayAPI" and item.get("type") == "tree":
            sha = item.get("sha")
            if isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha):
                return sha
    raise ValueError("Не найдена ревизия каталога FunPayAPI")


async def check_api_once(app):
    try:
        if not app.cfg.c.getboolean("General", "check_updates", fallback=True):
            return
        installed = json.loads((ROOT / "vendor/api-lock.json").read_text(encoding="utf-8"))["tree"]
        latest_tree = await asyncio.to_thread(latest_api_tree)
        key = "funpay_api_notified_tree"
        if latest_tree == installed:
            if app.state.d.pop(key, None) is not None:
                app.state.save()
            return
        if app.restart_requested or app.state.d.get(key) == latest_tree:
            return
        await app.say(
            "main",
            f"⬆️ В Cardinal изменилась FunPayAPI. Установлена версия {API_TAG}.\n"
            "Попросите агента проверить совместимость и обновить API в FunPay BOT.",
            reply_markup={"inline_keyboard": [[{"text": "Изменения FunPayAPI", "url": API_HISTORY}]]},
        )
        app.state.d[key] = latest_tree
        app.state.save()
    except Exception as error:
        LOG.warning("Проверка обновлений FunPayAPI недоступна (%s)", type(error).__name__)


def latest():
    request = urllib.request.Request(REF, headers={"User-Agent": "FunPayBOT-updater"})
    with urllib.request.urlopen(request, timeout=8) as response:
        obj = json.loads(response.read(16384))["object"]
    if obj["type"] != "commit" or not re.fullmatch("[a-f0-9]{40}", obj["sha"]):
        raise ValueError("Неверная ревизия GitHub")
    return obj["sha"]


def available():
    head = latest()
    stamp = target(ROOT, REVISION)
    if stamp.is_file():
        return None if stamp.read_text(encoding="ascii").strip() == head else head
    if (ROOT / ".git").exists():
        # A Git checkout tracks its own revision and should stay under Git control.
        import subprocess

        current = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=5, text=True
        ).strip()
        return None if current == head else head

    # A manually unpacked ZIP has no install receipt. Compare once before adopting it.
    with tempfile.TemporaryDirectory(dir=ROOT.parent) as tmp:
        source = download(Path(tmp), head)
        manifest = (source / MARKER).read_text(encoding="utf-8")
        for name, expected in json.loads(manifest).items():
            if name == REVISION:
                continue
            if digest(target(ROOT, name)) != expected:
                return head
        atomic_write(target(ROOT, MARKER), manifest)
        atomic_write(stamp, head)
    return None


async def check_once(app):
    result = os.environ.pop("FUNPAYBOT_UPDATE_RESULT", "")
    if result:
        try:
            await app.say(
                "main",
                "✅ FunPay BOT обновлён и запущен."
                if result == "ok"
                else "⚠️ Обновление не завершено. Проверьте data/log.log.",
            )
        except Exception:
            LOG.exception("Не отправлен результат обновления")
    try:
        if not app.cfg.c.getboolean("General", "check_updates", fallback=True):
            return
        revision = await asyncio.to_thread(available)
        if not revision or app.restart_requested:
            return
        nonce = secrets.token_hex(8)
        text = f"⬆️ Доступно обновление FunPay BOT · {revision[:8]}\nБот перезапустится. При необходимости выгрузите копию через /backup до установки."
        buttons = [
            {"text": "Установить", "callback_data": "upgrade:install:" + nonce},
            {"text": "Позже", "callback_data": "upgrade:later:" + nonce},
        ]
        if (
            not (ROOT / MARKER).is_file()
            or (ROOT / ".git").exists()
            or app.cfg.path != ROOT / "config.json"
        ):
            text = "⬆️ Код отличается от GitHub. Для сохранения локальных правок обновите проект через терминал."
            buttons = [
                {
                    "text": "Инструкция",
                    "url": "https://github.com/mynameisvyach/FunPayBOT#начать-работу",
                }
            ]
        message = await app.tg.call(
            "send_message",
            chat_id=app.group,
            message_thread_id=app.state.d["topics"]["main"],
            text=text,
            reply_markup={"inline_keyboard": [buttons]},
        )
        if "callback_data" in buttons[0]:
            app.upgrade_offer = (message["message_id"], nonce, revision)
    except Exception as error:
        LOG.warning("Проверка обновлений недоступна (%s)", type(error).__name__)


async def upgrade_callback(app, data, user, topic, message):
    offer = getattr(app, "upgrade_offer", None)
    if (
        user != app.cfg.owner_id
        or topic != "main"
        or not offer
        or app.restart_requested
        or message.get("message_id") != offer[0]
    ):
        return
    mid, nonce, revision = offer
    if data not in ("upgrade:install:" + nonce, "upgrade:later:" + nonce):
        return

    async def status(text):
        try:
            await app.tg.call(
                "edit_message_text", chat_id=app.group, message_id=mid, text=text
            )
        except Exception:
            LOG.warning("Не удалось обновить сообщение установщика")

    app.upgrade_offer = None
    if data == "upgrade:later:" + nonce:
        await status("Обновление отложено до следующего запуска.")
        return

    def busy():
        if app.cash_lock.locked():
            return True
        for plugin in app.plugins.values():
            commerce = plugin_capability(plugin, "commerce") or plugin
            lock = getattr(commerce, "purchase_lock", None)
            if lock and lock.locked():
                return True
        return False

    if busy():
        app.upgrade_offer = offer
        await app.say(
            "main", "Идёт операция. Повторите обновление после её завершения."
        )
        return
    await status("Загружаю обновление…")
    staging = None
    try:
        staging = tempfile.TemporaryDirectory(dir=ROOT.parent)
        source = await asyncio.to_thread(download, Path(staging.name), revision)
        async with app.lock:
            if busy():
                await status(
                    "Обновление отложено из-за активной операции. Повторите после перезапуска."
                )
                return
            app.state.prepared_update = (staging, source)
            staging = None
            app.restart_requested = True
        await status("Обновление загружено. Перезапускаю бота…")
    except Exception:
        LOG.exception("Не удалось подготовить обновление")
        await status("⚠️ Не удалось загрузить обновление. Бот продолжает работать.")
    finally:
        if staging:
            staging.cleanup()


def apply_prepared(state):
    """Run after the Telegram session and plugins close, still holding process.lock."""
    staging, source = state.prepared_update
    os.environ["FUNPAYBOT_UPDATE_RESULT"] = "error"
    try:
        with staging, update_lock(ROOT):
            update(ROOT, prepared=source)
            LOG.info("Обновление установлено.")
            os.environ["FUNPAYBOT_UPDATE_RESULT"] = "ok"
    except Exception:
        LOG.exception("Не удалось установить обновление")
