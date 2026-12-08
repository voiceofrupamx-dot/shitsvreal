"""Minimal Telegram Bot API client. The token never goes into logs."""
from __future__ import annotations

import logging
import time
from typing import Optional

import requests

log = logging.getLogger("psnbot.telegram")


def parse_chat_ids(raw) -> list[str]:
    """TELEGRAM_CHAT_ID as a comma list: "8892317804, 123,,456" -> three ids.
    Spaces trimmed, blanks and repeats dropped, order kept."""
    out: list[str] = []
    for part in str(raw or "").replace(";", ",").split(","):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


PERMANENT = ("chat not found", "forbidden", "unauthorized", "bot was blocked", "user is deactivated")


class Telegram:
    def __init__(self, token: str, chat_id: str, timeout: float = 15.0):
        self._base = f"https://api.telegram.org/bot{token}"
        self.chat_ids = parse_chat_ids(chat_id)
        self.chat_id = self.chat_ids[0] if self.chat_ids else ""  # first one (kept for older callers)
        self.errors: dict[str, str] = {}
        self.timeout = timeout
        self.session = requests.Session()
        self.last_error: Optional[str] = None

    def _call(self, method: str, http_timeout: Optional[float] = None, **params) -> dict:
        try:
            r = self.session.post(f"{self._base}/{method}", json=params, timeout=http_timeout or self.timeout)
        except requests.RequestException as e:
            # requests puts the URL (with the token) in some messages; keep only the type
            raise RuntimeError(f"network error: {type(e).__name__}") from None
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError(f"HTTP {r.status_code} (non-JSON)") from None
        if not data.get("ok"):
            retry = (data.get("parameters") or {}).get("retry_after")
            err = RuntimeError(f"{data.get('error_code')}: {data.get('description')}")
            err.retry_after = retry  # type: ignore[attr-defined]
            raise err
        return data

    def clone(self) -> "Telegram":
        """Same bot and chat, its own connection (for the alert thread, so
        it never waits behind the /status long poll)."""
        c = Telegram.__new__(Telegram)
        c._base, c.chat_id, c.chat_ids, c.timeout = self._base, self.chat_id, list(self.chat_ids), self.timeout
        c.session, c.last_error, c.errors = requests.Session(), None, {}
        return c

    def warm(self) -> float:
        """Open (or keep open) the HTTPS connection to Telegram so an alert
        does not pay for a fresh TLS handshake. Returns the round trip in s."""
        t = time.monotonic()
        self._call("getMe", http_timeout=10)
        return time.monotonic() - t

    def send_to(self, chat: str, text: str, attempts: int = 4, http_timeout: Optional[float] = None,
                max_wait: float = 30) -> bool:
        """One chat. A refused chat (never pressed Start, blocked the bot)
        gives up at once; the caller retries it later on its own."""
        for i in range(attempts):
            try:
                self._call("sendMessage", http_timeout=http_timeout, chat_id=str(chat), text=text,
                           parse_mode="HTML", disable_web_page_preview=True)
                self.errors.pop(str(chat), None)
                return True
            except RuntimeError as e:
                self.last_error = str(e)
                self.errors[str(chat)] = str(e)
                wait = getattr(e, "retry_after", None) or (2 ** i)
                log.warning("Telegram send to chat ...%s failed (%s); retry in %ss", str(chat)[-4:], e, wait)
                if any(p in str(e).lower() for p in PERMANENT):
                    log.error("Telegram refused chat ...%s. That person must open the bot in Telegram and "
                              "press Start; also check TELEGRAM_CHAT_ID / TELEGRAM_BOT_TOKEN.", str(chat)[-4:])
                    return False
                if i + 1 < attempts:
                    time.sleep(min(wait, max_wait))
        return False

    def send_each(self, text: str, chats=None, **kw) -> dict[str, bool]:
        """Send to every chat (or the given ones). One failure never stops
        the others. Returns {chat id: delivered}."""
        return {str(c): self.send_to(c, text, **kw) for c in (self.chat_ids if chats is None else chats)}

    def send(self, text: str, attempts: int = 4, http_timeout: Optional[float] = None,
             max_wait: float = 30, chats=None) -> bool:
        """True only when every chat got it."""
        res = self.send_each(text, chats=chats, attempts=attempts, http_timeout=http_timeout, max_wait=max_wait)
        if res and all(res.values()):
            self.last_error = None
        return bool(res) and all(res.values())

    def get_updates(self, offset: Optional[int], timeout: int = 30) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", http_timeout=timeout + 10, **params).get("result", [])
