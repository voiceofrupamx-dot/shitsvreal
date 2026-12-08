"""Shared types, HTTP fetching and small parsing helpers."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, asdict
from typing import Iterable, Optional
from urllib.parse import quote, urlparse

import requests

log = logging.getLogger("psnbot")

IN_STOCK = "in_stock"
OUT_OF_STOCK = "out_of_stock"
UNKNOWN = "unknown"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def allowed_denoms() -> set[int]:
    raw = os.environ.get("ALLOWED_DENOMS", "1000,2000,3000,4000,5000")
    return {int(x) for x in re.findall(r"\d+", raw)}


@dataclass
class Offer:
    """One purchasable thing: a denomination on one listing of one store."""

    key: str
    site: str
    denom: Optional[int]
    status: str
    url: str
    title: str = ""
    price: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class BlockedError(Exception):
    """The store refused us (403/429/503, bot challenge, captcha)."""


class ParseError(Exception):
    """The page loaded but did not contain the stock signal we rely on."""


CHALLENGE_MARKERS = (
    "just a moment...",
    "cf-chl-",
    "/errors/validatecaptcha",
    "type the characters you see in this image",
    "enter the characters you see below",
    "are you a robot",
)


try:  # browser-like TLS fingerprint; many shops refuse plain python-requests
    from curl_cffi import requests as cffi_requests  # type: ignore
except Exception:  # pragma: no cover - fallback when the wheel is missing
    cffi_requests = None


def _new_session(impersonate: str):
    if cffi_requests is not None and impersonate and impersonate != "none":
        return cffi_requests.Session(impersonate=impersonate), True
    s = requests.Session()
    s.headers.update({"User-Agent": os.environ.get("USER_AGENT", DEFAULT_UA)})
    return s, False


# ------------------------------------------------------------ relay ---

RELAY_HOSTS = ("woohoo.in", "e2zstore.com", "amazon.in", "amzn.in")  # same list as worker/relay.js
RELAY2_HOSTS = ("flipkart.com",)  # same list as worker/relay_flipkart.js (second Cloudflare account)
CF_FREE_DAILY = 100_000  # Cloudflare Workers free plan: requests per day PER ACCOUNT, reset at 00:00 UTC


def relay_host_ok(url: str, hosts: Iterable[str] = RELAY_HOSTS) -> bool:
    u = urlparse(url)
    h = (u.hostname or "").lower()
    return u.scheme == "https" and any(h == d or h.endswith("." + d) for d in hosts)


def relay_id(target: dict) -> Optional[int]:
    """Which relay a listing uses (targets.json "relay"): true or 1 = the first
    Worker (Woohoo / E2Z / Amazon), 2 = the second Worker (Flipkart), absent or
    false = fetched directly from ModelScope."""
    r = target.get("relay")
    if r is True or r == 1 or r == "1":
        return 1
    if r == 2 or r == "2":
        return 2
    return None


class Relay:
    """The Cloudflare Worker that fetches Woohoo / E2Z / Amazon for the bot
    (worker/relay.js). Counts every call per UTC day (Cloudflare's day) and
    paces the relay listings so the day's total stays under `budget`."""

    def __init__(self, url: str, key: str, budget: Optional[int] = None, clock=time.time,
                 hosts: Iterable[str] = RELAY_HOSTS, label: str = "Cloudflare relay", env: str = "RELAY"):
        self.url = (url or "").strip().rstrip("/")
        self.key = (key or "").strip()
        self.hosts = tuple(hosts)
        self.label = label
        self.env = env  # RELAY or RELAY2: the names of its secrets
        self.budget = int(budget if budget is not None else os.environ.get(f"{env}_DAILY_BUDGET", "95000"))
        self.clock = clock
        self.lock = threading.Lock()
        self.day = self._day()
        self.used = 0
        self.by_target: dict[str, int] = {}
        self.listings = 0  # how many listings share the relay (set by the monitor)
        self.last_error = ""

    @classmethod
    def from_env(cls, n: int = 1) -> Optional["Relay"]:
        """n=1: RELAY_URL / RELAY_KEY (Woohoo, E2Z, Amazon).
        n=2: RELAY2_URL / RELAY2_KEY (Flipkart, a second Cloudflare account
        with its own free 100,000 requests a day)."""
        env = "RELAY" if n == 1 else f"RELAY{n}"
        url, key = os.environ.get(f"{env}_URL", ""), os.environ.get(f"{env}_KEY", "")
        if not url.strip() or not key.strip():
            return None
        if n == 1:
            return cls(url, key)
        return cls(url, key, hosts=RELAY2_HOSTS, label=f"Cloudflare relay {n} (Flipkart)", env=env)

    def _day(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock()))

    def _roll(self) -> None:
        d = self._day()
        if d != self.day:
            self.day, self.used, self.by_target = d, 0, {}

    def load(self, saved: Optional[dict]) -> None:
        """Pick up today's count after a restart (from the state file)."""
        if not saved:
            return
        with self.lock:
            self._roll()
            if saved.get("day") == self.day:
                self.used = max(self.used, int(saved.get("used", 0)))
                self.by_target = dict(saved.get("by_target") or {})

    def snapshot(self) -> dict:
        with self.lock:
            self._roll()
            return {"day": self.day, "used": self.used, "budget": self.budget, "label": self.label,
                    "by_target": dict(self.by_target), "listings": self.listings,
                    "reset_in_s": round(self.seconds_to_reset()), "last_error": self.last_error}

    def count(self, name: str = "") -> None:
        with self.lock:
            self._roll()
            self.used += 1
            if name:
                self.by_target[name] = self.by_target.get(name, 0) + 1

    def used_today(self) -> int:
        with self.lock:
            self._roll()
            return self.used

    def seconds_to_reset(self) -> float:
        now = self.clock()
        return 86400 - (now % 86400)

    def min_interval(self, listings: Optional[int] = None) -> float:
        """Shortest gap between two checks of ONE relay listing that still keeps
        the day under budget: time left today x listings / requests left.
        With 4 listings at 4 s a whole day is 86,400 calls, so under the 95,000
        default this stays below 4 s and changes nothing; after a burst (tests,
        restarts) it stretches the gaps just enough. Budget spent: wait for
        the reset at midnight UTC (5:30 AM IST)."""
        n = max(1, listings or self.listings or 1)
        left = self.budget - self.used_today()
        secs = self.seconds_to_reset()
        if left <= 0:
            return secs + 1
        return secs * n / left

    def wrap(self, url: str, follow_redirects: bool = True) -> str:
        q = f"{self.url}/?url={quote(url, safe='')}"
        return q if follow_redirects else q + "&redirect=manual"


class Fetcher:
    """One HTTP session per store. Uses curl_cffi (Chrome fingerprint) when
    installed, else plain requests. Raises BlockedError for refusals and bot
    challenges so a blocked page is never mistaken for a stock reading."""

    def __init__(self, timeout: float = 20.0, impersonate: Optional[str] = None,
                 relay: Optional[Relay] = None, name: str = ""):
        self.impersonate = impersonate or os.environ.get("HTTP_IMPERSONATE", "chrome")
        self.timeout = timeout
        self.relay = relay  # set: every allowed URL goes through the Cloudflare Worker
        self.name = name
        self.reset()

    def reset(self) -> None:
        """Fresh session (new cookies), e.g. after a captcha."""
        self.session, self.is_cffi = _new_session(self.impersonate)
        self.session.headers.update({"Accept-Language": "en-IN,en;q=0.9"})

    def raw(self, url: str, *, headers: Optional[dict] = None, allow_redirects: bool = True):
        if self.relay is not None:
            return self._via_relay(url, headers or {}, allow_redirects)
        try:
            return self.session.get(url, headers=headers or {}, timeout=self.timeout,
                                    allow_redirects=allow_redirects)
        except Exception as e:  # network errors: keep the message short and token-free
            raise BlockedError(f"network error: {type(e).__name__}") from None

    def _via_relay(self, url: str, headers: dict, allow_redirects: bool):
        if not relay_host_ok(url, self.relay.hosts):
            raise BlockedError(f"this relay only fetches {', '.join(self.relay.hosts)}")
        h = {"User-Agent": os.environ.get("USER_AGENT", DEFAULT_UA)}  # E2Z challenges a non-browser agent
        h.update(headers)
        h["X-Relay-Key"] = self.relay.key
        self.relay.count(self.name)
        try:
            resp = self.session.get(self.relay.wrap(url, allow_redirects), headers=h, timeout=self.timeout,
                                    allow_redirects=False)
        except Exception as e:  # never log the relay key or the full URL
            raise BlockedError(f"relay network error: {type(e).__name__}") from None
        why = resp.headers.get("x-relay-error") or resp.headers.get("X-Relay-Error")
        if why:
            if resp.status_code == 401:
                why = f"{self.relay.env}_KEY doesn't match the Worker's secret"
            self.relay.last_error = why
            raise BlockedError(f"relay refused: {why}")
        if resp.status_code in (429, 500, 503) and "error code: 10" in (resp.text or "")[:200].lower():
            # Cloudflare's own page (e.g. 1027: the free daily limit is used up)
            self.relay.last_error = (resp.text or "")[:40].strip()
            raise BlockedError(f"relay unavailable ({self.relay.last_error})")
        return resp

    def get(self, url: str, *, accept: str = "text/html,application/xhtml+xml,*/*;q=0.8",
            headers: Optional[dict] = None, check_challenge: bool = True):
        h = {"Accept": accept}
        if headers:
            h.update(headers)
        resp = self.raw(url, headers=h)
        if check_challenge and resp.status_code in (403, 503):
            head = resp.text[:60000].lower()
            if "just a moment" in head or "cf-chl" in head or "cloudflare" in head:
                raise BlockedError(f"HTTP {resp.status_code} Cloudflare bot challenge")
        if resp.status_code in (403, 429, 503, 529) or resp.status_code >= 520:
            raise BlockedError(f"HTTP {resp.status_code}")
        if check_challenge and "html" in resp.headers.get("Content-Type", "").lower():
            head = resp.text[:60000].lower()
            for marker in CHALLENGE_MARKERS:
                if marker in head:
                    raise BlockedError(f"bot challenge ({marker.strip('./')})")
        return resp


DENOM_RE = re.compile(r"(?:rs\.?|₹|inr)\s*([1-9][0-9,]{2,6})", re.I)
BARE_DENOM_RE = re.compile(r"(?<![\d.])([1-9],?000|[1-9][0-9],?000)(?![\d])")


def parse_denom(*texts: Optional[str]) -> Optional[int]:
    """Pull a face value like 2000 out of 'Rs.2000 PSN card' / '₹ 2,000' / 'psn-2000-wallet'."""
    for text in texts:
        if not text:
            continue
        m = DENOM_RE.search(text)
        if m:
            return int(m.group(1).replace(",", ""))
    for text in texts:
        if not text:
            continue
        m = BARE_DENOM_RE.search(text)
        if m:
            return int(m.group(1).replace(",", ""))
    return None


def iter_jsonld(html_text: str) -> Iterable[dict]:
    """Yield every JSON-LD object on a page, flattening @graph and lists."""
    for m in re.finditer(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html_text, re.S | re.I):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                if "@graph" in node:
                    stack.append(node["@graph"])


def schema_availability(values: Iterable[str]) -> str:
    vals = [str(v).rsplit("/", 1)[-1].lower() for v in values if v]
    if not vals:
        return UNKNOWN
    if any(v in ("instock", "limitedavailability", "onlineonly", "instoreonly") for v in vals):
        return IN_STOCK
    if all(v in ("outofstock", "soldout", "discontinued") for v in vals):
        return OUT_OF_STOCK
    return UNKNOWN
