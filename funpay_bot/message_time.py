"""Preserve original FunPay times without modifying the pinned API."""
from datetime import datetime
from html.parser import HTMLParser
import re
from zoneinfo import ZoneInfo


class TimedMessages:
    # Account's private parser drops everything except the message body and IDs.
    def _Account__parse_messages(self, json_messages, *args, **kwargs):
        messages = super()._Account__parse_messages(json_messages, *args, **kwargs)
        rows = {row["id"]: row for row in json_messages}
        for message in messages:
            row = rows.get(message.id, {})
            message.original_time = next(
                (row[k] for k in ("created_at", "timestamp", "time", "date", "ts")
                 if row.get(k)), None
            )
        return messages


class MessageClock(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = []
        self.read_text = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        self.read_text = tag == "time" or any(
            c in ("chat-msg-date", "chat-msg-time", "chat-message-date", "chat-msg-datetime")
            for c in classes
        )
        for field in ("data-timestamp", "data-time", "data-ts", "datetime", "data-date"):
            if attrs.get(field):
                self.values.append(attrs[field])
        if self.read_text and attrs.get("title"):
            self.values.append(attrs["title"])

    def handle_data(self, data):
        if self.read_text:
            self.values.append(data.strip())

    def handle_endtag(self, tag):
        self.read_text = False


def message_time(message, cfg):
    """Never use the import time as the original time of a message."""
    zone = ZoneInfo(cfg.get("General", "timezone", "Europe/Moscow"))
    clock = MessageClock()
    clock.values.append(getattr(message, "original_time", None))
    fallback = None
    for source in ("json", "html"):
        if source == "html":
            clock.values.clear()
            clock.feed(getattr(message, "html", "") or "")
        for value in clock.values:
            raw = str(value or "").strip()
            if not raw:
                continue
            try:
                if re.fullmatch(r"\d{10}(?:\.\d+)?|\d{13}", raw):
                    dt = datetime.fromtimestamp(float(raw) / (1000 if len(raw) == 13 and raw.isdigit() else 1), zone)
                else:
                    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if not dt.tzinfo:
                        dt = dt.replace(tzinfo=ZoneInfo("Europe/Moscow"))
                return dt.astimezone(zone).strftime("%d.%m.%Y %H:%M")
            except (ValueError, OverflowError, OSError):
                pass
            if len(raw) < 80 and re.search(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", raw):
                fallback = fallback or raw
    return fallback or "время неизвестно"
