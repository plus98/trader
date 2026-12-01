"""Where channel posts come from. Add a class + factory entry to support a new platform.

* ``file``     - JSONL inbox; works today, also a bridge for any platform (one JSON object per
                 line: {"channel": "...", "id": "...", "ts": 1733000000, "text": "..."}).
* ``telegram`` - reads channels your Telegram *user account* can see (Telethon). Needs
                 TELEGRAM_API_ID / TELEGRAM_API_HASH from https://my.telegram.org and a one-time
                 login (`tradebot signals-login`). Install: `uv pip install telethon`.
* ``bale``     - Bale (Iranian messenger) Bot API; add the bot to the channel as admin.
                 Needs BALE_BOT_TOKEN. Bot API is Telegram-compatible (getUpdates).
* ``telegram_web`` - PUBLIC channels through Telegram's own web preview (t.me/s/<channel>).
                 No login and no credentials; one page (~20 newest posts) per channel per poll.
                 Only works for channels that keep the preview enabled.

Every source has a ``role``: ``signals`` (trade calls -> SignalService) or ``macro`` (news and
commentary -> MacroService).
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import time
from datetime import datetime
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


def text_hash(text: str) -> str:
    """Hash of the words only, so a repost with different spacing/emoji counts as a duplicate."""
    words = re.findall(r"\w+", text.lower())
    return hashlib.sha1(" ".join(words).encode()).hexdigest()[:16]


class SignalSource(ABC):
    kind = "base"
    role = "signals"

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

    # ---- non-interactive two-step login (works from scripts and `!` commands) ----
    def send_code(self, phone: str) -> None:
        client = self._client()
        client.connect()
        try:
            sent = client.send_code_request(phone)
            pending = self.state_file.with_name("telegram_login_pending.json")
            pending.write_text(json.dumps({"phone": phone, "hash": sent.phone_code_hash}))
            os.chmod(pending, 0o600)
        finally:
            client.disconnect()
        self._protect()

    def sign_in(self, code: str, password: str | None = None) -> str:
        from telethon.errors import SessionPasswordNeededError
        pending = self.state_file.with_name("telegram_login_pending.json")
        if not pending.exists():
            raise RuntimeError("run `tradebot signals-login --phone <number>` first")
        p = json.loads(pending.read_text())
        client = self._client()
        client.connect()
        try:
            try:
                client.sign_in(phone=p["phone"], code=code, phone_code_hash=p["hash"])
            except SessionPasswordNeededError:
                if not password:
                    raise RuntimeError("this account has two-step verification: add --password")
                client.sign_in(password=password)
            me = client.get_me()
            pending.unlink(missing_ok=True)
            return getattr(me, "username", None) or str(me.id)
        finally:
            client.disconnect()
            self._protect()

    def is_authorized(self) -> bool:
        client = self._client()
        client.connect()
        try:
            return client.is_user_authorized()
        finally:
            client.disconnect()

    def _protect(self) -> None:
        """The session file is a full login to the Telegram account: owner-only permissions."""
        for f in self.state_file.parent.glob("telegram.session*"):
            os.chmod(f, 0o600)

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


_POST_RE = re.compile(r'<div class="tgme_widget_message_wrap')
_ID_RE = re.compile(r'data-post="[^"/]+/(\d+)"')
_TIME_RE = re.compile(r'<time datetime="([^"]+)"')
_TEXT_RE = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)


def parse_preview(page: str, channel: str) -> list[RawPost]:
    """Posts from a t.me/s/<channel> page. Photo-only posts (no text) are skipped."""
    out = []
    for chunk in _POST_RE.split(page)[1:]:
        i, t, b = _ID_RE.search(chunk), _TIME_RE.search(chunk), _TEXT_RE.search(chunk)
        if not (i and b):
            continue
        text = re.sub(r"<br\s*/?>", "\n", b.group(1))
        text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        if not text:
            continue
        ts = int(datetime.fromisoformat(t.group(1)).timestamp()) if t else int(time.time())
        out.append(RawPost("telegram_web", channel, i.group(1), ts, text))
    return out


class TelegramWebSource(SignalSource):
    kind = "telegram_web"

    def __init__(self, channels: list[str], state_dir: Path, transport=None, **_):
        self.channels = [c.lstrip("@") for c in channels]
        self.state_file = state_dir / "telegram_web_last_ids.json"
        self.http = httpx.Client(timeout=30, follow_redirects=False, transport=transport,
                                 headers={"User-Agent": "Mozilla/5.0 (compatible; tradebot/0.1)"})

    def fetch(self) -> list[RawPost]:
        last = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        out = []
        for ch in self.channels:
            r = self.http.get(f"https://t.me/s/{ch}")
            if r.status_code != 200:
                log.warning("telegram_web %s: HTTP %s (preview disabled?)", ch, r.status_code)
                continue
            posts = [p for p in parse_preview(r.text, ch) if int(p.message_id) > int(last.get(ch, 0))]
            if posts:
                last[ch] = max(int(p.message_id) for p in posts)
            out.extend(posts)
        self.state_file.write_text(json.dumps(last))
        return out


SOURCES = {c.kind: c for c in (FileSource, TelegramSource, BaleSource, TelegramWebSource)}


def build_sources(specs: list[dict], state_dir: Path) -> list[SignalSource]:
    out = []
    for spec in specs:
        spec = dict(spec)
        kind = spec.pop("type")
        role = spec.pop("role", "signals")
        if kind not in SOURCES:
            raise ValueError(f"unknown signal source '{kind}'. Available: {sorted(SOURCES)}")
        if role not in ("signals", "macro"):
            raise ValueError(f"source role must be 'signals' or 'macro', got '{role}'")
        src = SOURCES[kind](state_dir=state_dir, **spec)
        src.role = role
        out.append(src)
    return out
