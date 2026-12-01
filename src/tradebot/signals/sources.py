"""Where channel posts come from. Add a class + factory entry to support a new platform.

* ``file``     - JSONL inbox; works today, also a bridge for any platform (one JSON object per
                 line: {"channel": "...", "id": "...", "ts": 1733000000, "text": "..."}).
* ``telegram`` - reads channels your Telegram *user account* can see (Telethon). Needs
                 TELEGRAM_API_ID / TELEGRAM_API_HASH from https://my.telegram.org and a one-time
                 login (`tradebot signals-login`). Install: `uv pip install telethon`.
* ``bale``     - Bale (Iranian messenger) Bot API; add the bot to the channel as admin.
                 Needs BALE_BOT_TOKEN. Bot API is Telegram-compatible (getUpdates).
"""
from __future__ import annotations

import json
import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger(__name__)


@dataclass
class RawPost:
    source: str
    channel: str
    message_id: str
    ts: int
    text: str


class SignalSource(ABC):
    kind = "base"

    @abstractmethod
    def fetch(self) -> list[RawPost]:
        """New posts since the last call (duplicates are fine; the DB de-duplicates)."""


class FileSource(SignalSource):
    kind = "file"

    def __init__(self, path: str, state_dir: Path, **_):
        self.path = Path(path)
        self.offset_file = state_dir / f"inbox_offset_{self.path.name}"

    def fetch(self) -> list[RawPost]:
        if not self.path.exists():
            return []
        offset = int(self.offset_file.read_text()) if self.offset_file.exists() else 0
        out = []
        with self.path.open("rb") as f:
            f.seek(offset)
            for line in f:
                line = line.decode("utf-8").strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    out.append(RawPost("file", str(d.get("channel", "inbox")),
                                       str(d.get("id") or hash(d["text"])),
                                       int(d.get("ts") or time.time()), d["text"]))
                except (ValueError, KeyError) as e:
                    log.warning("bad inbox line skipped: %s", e)
            self.offset_file.write_text(str(f.tell()))
        return out


class TelegramSource(SignalSource):
    kind = "telegram"

    def __init__(self, channels: list[str], state_dir: Path, limit: int = 30, **_):
        self.channels = channels
        self.limit = limit
        self.session = str(state_dir / "telegram")
        self.state_file = state_dir / "telegram_last_ids.json"

    def _client(self):
        try:
            from telethon.sync import TelegramClient  # optional dependency
        except ImportError as e:
            raise RuntimeError("telegram source needs `uv pip install telethon`") from e
        api_id, api_hash = os.environ.get("TELEGRAM_API_ID"), os.environ.get("TELEGRAM_API_HASH")
        if not api_id or not api_hash:
            raise RuntimeError("set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env")
        return TelegramClient(self.session, int(api_id), api_hash)

    def login(self) -> None:
        with self._client() as client:   # interactive phone/code prompt on first run
            me = client.get_me()
            print(f"logged in to Telegram as {getattr(me, 'username', None) or me.id}")

    def fetch(self) -> list[RawPost]:
        last = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        out = []
        client = self._client()
        client.connect()
        try:
            if not client.is_user_authorized():
                raise RuntimeError("Telegram not logged in - run `tradebot signals-login`")
            for ch in self.channels:
                min_id = int(last.get(ch, 0))
                for m in client.iter_messages(ch, limit=self.limit, min_id=min_id):
                    if m.message:
                        out.append(RawPost("telegram", ch, str(m.id), int(m.date.timestamp()),
                                           m.message))
                    last[ch] = max(int(last.get(ch, 0)), m.id)
        finally:
            client.disconnect()
        self.state_file.write_text(json.dumps(last))
        return out


class BaleSource(SignalSource):
    kind = "bale"

    def __init__(self, state_dir: Path, channels: list[str] | None = None, **_):
        token = os.environ.get("BALE_BOT_TOKEN")
        if not token:
            raise RuntimeError("set BALE_BOT_TOKEN in .env")
        self.url = f"https://tapi.bale.ai/bot{token}/getUpdates"
        self.channels = set(channels or [])
        self.state_file = state_dir / "bale_offset"

    def fetch(self) -> list[RawPost]:
        offset = int(self.state_file.read_text()) if self.state_file.exists() else 0
        r = httpx.get(self.url, params={"offset": offset, "timeout": 0}, timeout=20).json()
        out = []
        for u in r.get("result", []):
            offset = max(offset, u["update_id"] + 1)
            post = u.get("channel_post") or {}
            chat = post.get("chat", {})
            name = chat.get("username") or str(chat.get("id"))
            if post.get("text") and (not self.channels or name in self.channels):
                out.append(RawPost("bale", name, str(post["message_id"]), int(post["date"]),
                                   post["text"]))
        self.state_file.write_text(str(offset))
        return out


SOURCES = {c.kind: c for c in (FileSource, TelegramSource, BaleSource)}


def build_sources(specs: list[dict], state_dir: Path) -> list[SignalSource]:
    out = []
    for spec in specs:
        spec = dict(spec)
        kind = spec.pop("type")
        if kind not in SOURCES:
            raise ValueError(f"unknown signal source '{kind}'. Available: {sorted(SOURCES)}")
        out.append(SOURCES[kind](state_dir=state_dir, **spec))
    return out
