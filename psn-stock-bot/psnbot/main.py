"""Entry point. Fast targets (targets.json "fast": true) each get their own
polling thread every FAST_POLL_SECONDS; every other store shares one slower
thread per domain. Alerts go out from a separate sender thread so a slow
Telegram call never delays the next check. Status page on :7860 and an
optional /status command in Telegram."""
from __future__ import annotations

import html
import json
import logging
import os
import random
import signal
import sys
import threading
import queue
import statistics
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .checkers import CHECKERS
from .common import (CF_FREE_DAILY, IN_STOCK, OUT_OF_STOCK, UNKNOWN, BlockedError, Fetcher, Offer, ParseError,
                     Relay, allowed_denoms, relay_id)
from .state import State
from .telegram import Telegram

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("psnbot")

ENV = os.environ.get
POLL_PRIORITY = float(ENV("POLL_PRIORITY_SECONDS", "45"))
POLL_NORMAL = float(ENV("POLL_NORMAL_SECONDS", "120"))
DOMAIN_GAP = float(ENV("DOMAIN_GAP_SECONDS", "8"))
MAX_BACKOFF = float(ENV("MAX_BACKOFF_SECONDS", "1800"))
# Fast mode: the stores where cards sell out in seconds
FAST_MODE = ENV("FAST_MODE", "1") == "1"
FAST_POLL = float(ENV("FAST_POLL_SECONDS", "2"))
FAST_TIMEOUT = float(ENV("FAST_TIMEOUT_SECONDS", "5"))
FAST_BLOCK_BACKOFF = float(ENV("FAST_BLOCK_BACKOFF_SECONDS", "5"))
FAST_MAX_BACKOFF = float(ENV("FAST_MAX_BACKOFF_SECONDS", "60"))
FAST_JITTER = float(ENV("FAST_JITTER", "0.15"))
SAVE_EVERY = float(ENV("STATE_SAVE_SECONDS", "10"))
TARGETS_FILE = ENV("TARGETS_FILE", os.path.join(os.path.dirname(__file__), "..", "targets.json"))
def pick_state_file() -> str:
    """STATE_FILE if set; else ModelScope's persistent /mnt/workspace (kept
    across restarts there); else /data (Docker volume); else ./data."""
    if ENV("STATE_FILE"):
        return ENV("STATE_FILE")
    for d in ("/mnt/workspace", "/data"):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, "psn-stock-bot", "state.json")
    return os.path.join(os.getcwd(), "data", "state.json")


STATE_FILE = pick_state_file()
PORT = int(ENV("PORT", "7860"))
STOP = threading.Event()
STARTED = time.time()


def rupees(d) -> str:
    return f"₹{d:,}" if isinstance(d, int) else "?"


def load_targets() -> list[dict]:
    with open(TARGETS_FILE) as fh:
        targets = json.load(fh)
    out = []
    for t in targets:
        if t.get("enabled", True) is False:
            continue
        if t.get("checker") not in CHECKERS:
            log.warning("skipping %s: unknown checker %s", t.get("url"), t.get("checker"))
            continue
        t.setdefault("name", f"{t['site']} {t.get('label', '')}".strip())
        out.append(t)
    return out


def alert_text(offers, header: str | None = None) -> str:
    """Short on purpose: the phone's notification shows the first line, and
    the buy link is one tap away."""
    if header is None:
        header = (f"🟢 <b>{html.escape(offers[0].site)} {rupees(offers[0].denom)} IN STOCK</b>"
                  if len(offers) == 1 else f"🟢 <b>{len(offers)} PSN cards IN STOCK</b>")
    lines = [header]
    for o in offers:
        price = ""
        if o.price and o.price not in ("None", "0"):
            try:
                p = float(str(o.price).replace(",", "").replace("₹", ""))
                price = "" if o.denom and abs(p - o.denom) < 1 else f" (pay ₹{p:,.0f})"
            except ValueError:
                price = f" ({html.escape(o.price)})"
        lines.append(f"• {html.escape(o.site)} {rupees(o.denom)}{price}: "
                     f"<a href=\"{html.escape(o.url, quote=True)}\">BUY NOW</a>")
    return "\n".join(lines)


class Notifier:
    """Sends alerts from its own thread, so polling never waits on Telegram.
    Keeps the HTTPS connection to Telegram warm between alerts."""

    def __init__(self, tg: Telegram, state: State, warm_every: float = 50.0):
        self.tg = tg
        self.state = state
        self.q: queue.Queue = queue.Queue()
        self.warm_every = warm_every
        self.last_send_s: float | None = None
        self.sent = 0
        self.retries: list = []  # (due, attempt, offers, meta, chats)
        self.thread = threading.Thread(target=self._run, name="alerts", daemon=True)

    def start(self) -> "Notifier":
        self.thread.start()
        return self

    def submit(self, offers, meta: dict) -> None:
        self.q.put((offers, meta))

    # one recipient that didn't get an alert is retried on its own, after these
    # gaps (s), while the card is still in stock; the others are never pinged twice
    RETRY_GAPS = tuple(float(x) for x in ENV("ALERT_RETRY_GAPS", "3,10,30,60,120,300").split(","))

    def _send_each(self, text: str, chats=None) -> dict:
        kw = dict(attempts=3, http_timeout=6, max_wait=1)  # a late alert is worth little
        if hasattr(self.tg, "send_each"):
            return self.tg.send_each(text, chats=chats, **kw)
        return {str(getattr(self.tg, "chat_id", "")): self.tg.send(text, **kw)}

    def _deliver(self, chunk, meta: dict, chats=None, attempt: int = 0) -> None:
        t0 = time.monotonic()
        res = self._send_each(alert_text(chunk), chats)
        self.last_send_s = time.monotonic() - t0
        got = [c for c, ok in res.items() if ok]
        failed = [c for c, ok in res.items() if not ok]
        if got:
            self.sent += 1
            total = time.time() - meta.get("fetch_started", time.time())
            log.info("ALERT sent to %d chat(s)%s: %s | fetch %.2fs, telegram %.2fs, fetch start to delivered %.2fs",
                     len(got), " (retry)" if attempt else "", "; ".join(f"{o.site} {o.denom}" for o in chunk),
                     meta.get("fetch_s", 0), self.last_send_s, total)
        if not failed:
            return
        if not got and attempt == 0:
            for o in chunk:  # nobody got it: the next check alerts again
                self.state.rearm(o.key)
            return
        if attempt < len(self.RETRY_GAPS):
            self.retries.append((time.monotonic() + self.RETRY_GAPS[attempt], attempt + 1, chunk, meta, failed))
        else:
            log.warning("gave up re-sending to %d chat(s) after %d tries", len(failed), attempt)

    def _due_retries(self) -> None:
        now = time.monotonic()
        due = [r for r in self.retries if r[0] <= now]
        self.retries = [r for r in self.retries if r[0] > now]
        for _, attempt, chunk, meta, chats in due:
            live = [o for o in chunk if self.state.is_in_stock(o.key)]
            if live:  # sold out meanwhile: no late ping
                self._deliver(live, meta, chats=chats, attempt=attempt)

    def _run(self) -> None:
        last = 0.0
        while not STOP.is_set():
            self._due_retries()
            try:
                offers, meta = self.q.get(timeout=0.5 if self.retries else 1)
            except queue.Empty:
                if not self.retries and time.monotonic() - last > self.warm_every:
                    last = time.monotonic()
                    try:
                        self.tg.warm()
                    except Exception as e:  # noqa: BLE001
                        log.debug("telegram warm-up: %s", type(e).__name__)
                continue
            for i in range(0, len(offers), 8):  # Telegram caps a message at 4096 characters
                self._deliver(offers[i:i + 8], meta)
            last = time.monotonic()
            try:
                self.state.save()
            except OSError:
                pass


def relay_meta_key(n: int) -> str:
    """State key for a relay's daily count: "relay" (first, kept as before) or "relay2"."""
    return "relay" if n == 1 else f"relay{n}"


def route_name(r) -> str:
    if r is True or r == 1:
        return "Cloudflare relay"
    if r:
        return f"Cloudflare relay {r}"
    return "direct"


class Monitor:
    def __init__(self, targets: list[dict], state: State, tg: Telegram | None, relay: Relay | None = None,
                 relay2: Relay | None = None):
        self.targets = targets
        self.state = state
        self.tg = tg
        self.relay = relay
        self.relays: dict[int, Relay | None] = {1: relay, 2: relay2}  # each its own Cloudflare account and quota
        for n, r in self.relays.items():
            if r is not None:
                r.listings = sum(1 for t in targets if relay_id(t) == n)
                r.load(state.meta.get(relay_meta_key(n)))
        self.denoms = allowed_denoms()
        self.fetchers: dict[str, Fetcher] = {}
        self.notifier: Notifier | None = None  # set by run(); tests use the direct path
        self.timings: dict[str, deque] = defaultdict(lambda: deque(maxlen=300))

    def notify(self, offers, header: str | None = None) -> bool:
        ok = True
        for i in range(0, len(offers), 8):  # Telegram caps a message at 4096 characters
            ok = self._notify_chunk(offers[i:i + 8], header) and ok
        return ok

    def _notify_chunk(self, offers, header: str | None = None) -> bool:
        text = alert_text(offers, header)
        log.info("ALERT: %s", "; ".join(f"{o.site} {o.denom}" for o in offers))
        if self.tg:
            return self.tg.send(text)
        return True

    def check_target(self, t: dict, f: Fetcher) -> None:
        t0 = time.time()
        offers = CHECKERS[t["checker"]](t, f)
        fetch_s = time.time() - t0
        self.timings[t["name"]].append(fetch_s)
        to_alert = []
        watched = 0
        for o in offers:
            if o.denom not in self.denoms:
                continue  # only ₹1000–₹5000 per the user's ask; anything else is ignored
            watched += 1
            if self.state.update(o, target=t["name"]):
                to_alert.append(o)
        if to_alert and self.notifier is not None:
            log.info("IN STOCK: %s (read in %.2fs)", "; ".join(f"{o.site} {o.denom}" for o in to_alert), fetch_s)
            self.notifier.submit(to_alert, {"fetch_started": t0, "fetch_s": fetch_s})
        elif to_alert and not self.notify(to_alert):
            for o in to_alert:  # not delivered: try again on the next check
                self.state.rearm(o.key)
        self.state.mark_missing(t["name"], {o.key for o in offers})
        summary = defaultdict(int)
        for o in offers:
            if o.denom in self.denoms:
                summary[o.status] += 1
        self.state.set_target(t["name"], url=t["url"], ok=True, error="", checked_at=time.time(),
                              watched=watched, summary=dict(summary), **self.timing_info(t["name"]))

    def timing_info(self, name: str) -> dict:
        ts = list(self.timings.get(name) or [])
        if not ts:
            return {}
        srt = sorted(ts)
        return {"fetch_last_ms": round(ts[-1] * 1000), "fetch_median_ms": round(statistics.median(ts) * 1000),
                "fetch_p95_ms": round(srt[min(len(srt) - 1, int(len(srt) * 0.95))] * 1000)}

    def fast_interval(self, t: dict) -> float:
        return float(t.get("fast_interval", FAST_POLL))

    def fast_loop(self, t: dict) -> None:
        """One fast target, its own thread and keep-alive session. Start-to-start
        timing, so a slow read doesn't stretch the gap. A block backs off for
        seconds (5, 10, 20, 40, 60 by default), then it goes straight back to
        full speed; a blocked page is never read as stock."""
        rid = relay_id(t)
        via_relay = rid is not None
        relay = self.relays.get(rid) if via_relay else None
        if via_relay and relay is None:
            env = "RELAY" if rid == 1 else f"RELAY{rid}"
            msg = f"needs Cloudflare relay {rid}: set the {env}_URL and {env}_KEY secrets"
            log.error("%s %s; not checked", t["name"], msg)
            self.state.set_target(t["name"], url=t["url"], ok=False, error=msg, checked_at=time.time(),
                                  fast=True, relay=rid, interval_s=self.fast_interval(t))
            return
        f = Fetcher(timeout=float(t.get("timeout", FAST_TIMEOUT)), relay=relay, name=t["name"])
        interval = self.fast_interval(t)
        # per-listing overrides (targets.json): the 4-5 s stores use a narrower
        # jitter so every gap stays inside 4-5 s; KRGKart uses a long max back-off
        jitter = float(t.get("jitter", FAST_JITTER))
        block_backoff = float(t.get("block_backoff", FAST_BLOCK_BACKOFF))
        max_backoff = float(t.get("max_backoff", FAST_MAX_BACKOFF))
        fails = 0
        blocks = 0
        last_save = 0.0
        STOP.wait(random.uniform(0, min(interval, 2)))
        log.info("fast: %s every %.1fs", t["name"], interval)
        while not STOP.is_set():
            start = time.monotonic()
            try:
                self.check_target(t, f)
                fails = 0
                delay = interval * random.uniform(1 - jitter, 1 + jitter)
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                fails += 1
                kind = "blocked" if isinstance(e, BlockedError) else "parse" if isinstance(e, ParseError) else "error"
                if kind == "blocked" and "network error" not in str(e):
                    blocks += 1
                msg = f"{kind}: {str(e)[:160]}"
                # a dropped connection or timeout: just try again at normal speed, twice
                transient = "network error" in str(e) and fails <= 2
                delay = interval if transient else min(max_backoff, block_backoff * 2 ** min(fails - 1, 20))
                log.warning("%s: %s; next try in %.1fs", t["name"], msg, delay)
                self.state.set_target(t["name"], url=t["url"], ok=False, error=msg, checked_at=time.time())
            if via_relay:
                # keep the day's calls on THIS relay's account under budget (stretches the gap only when needed)
                delay = max(delay, relay.min_interval())
                self.state.set_meta(relay_meta_key(rid), relay.snapshot())
            self.state.set_target(t["name"], fast=True, interval_s=interval, blocks=blocks,
                                  relay=rid if via_relay else False)
            if time.monotonic() - last_save > SAVE_EVERY:
                last_save = time.monotonic()
                try:
                    self.state.save()
                except OSError as e:
                    log.warning("could not save state: %s", e)
            STOP.wait(max(0.05, delay - (time.monotonic() - start)))

    def domain_loop(self, domain: str, targets: list[dict]) -> None:
        f = self.fetchers.setdefault(domain, Fetcher())
        next_due = {t["name"]: time.time() + random.uniform(0, 5) for t in targets}
        fails = defaultdict(int)
        while not STOP.is_set():
            t = min(targets, key=lambda x: next_due[x["name"]])
            wait = next_due[t["name"]] - time.time()
            if wait > 0 and STOP.wait(wait):
                return
            interval = POLL_PRIORITY if t.get("priority") else POLL_NORMAL
            interval = float(t.get("interval", interval))
            try:
                self.check_target(t, f)
                fails[t["name"]] = 0
                delay = interval * random.uniform(0.8, 1.2)
            except (BlockedError, ParseError, Exception) as e:  # noqa: BLE001 - keep the loop alive
                fails[t["name"]] += 1
                kind = "blocked" if isinstance(e, BlockedError) else "parse" if isinstance(e, ParseError) else "error"
                msg = f"{kind}: {str(e)[:160]}"
                log.warning("%s: %s", t["name"], msg)
                self.state.set_target(t["name"], url=t["url"], ok=False, error=msg, checked_at=time.time())
                delay = min(MAX_BACKOFF, interval * (2 ** min(fails[t["name"]], 6))) * random.uniform(0.8, 1.2)
            next_due[t["name"]] = time.time() + delay
            try:
                self.state.save()
            except OSError as e:
                log.warning("could not save state: %s", e)
            STOP.wait(DOMAIN_GAP * random.uniform(0.8, 1.3))

    def run(self) -> list[threading.Thread]:
        if self.tg and self.notifier is None:
            tg = self.tg.clone() if hasattr(self.tg, "clone") else self.tg
            self.notifier = Notifier(tg, self.state).start()
        by_domain: dict[str, list[dict]] = defaultdict(list)
        threads = []
        for t in self.targets:
            if (FAST_MODE and t.get("fast")) or t.get("relay"):
                th = threading.Thread(target=self.fast_loop, args=(t,), name=f"fast:{t['name']}", daemon=True)
                th.start()
                threads.append(th)
                continue
            by_domain[urlparse(t["url"]).netloc.replace("www.", "")].append(t)
        for dom, ts in by_domain.items():
            th = threading.Thread(target=self.domain_loop, args=(dom, ts), name=dom, daemon=True)
            th.start()
            threads.append(th)
        return threads


def status_text(state: State, denoms: set[int]) -> str:
    items, targets = state.snapshot()
    bad = [n for n, t in targets.items() if not t.get("ok")]
    live = [i for i in items.values() if i.get("status") == IN_STOCK and i.get("denom") in denoms
            and i.get("target") not in bad]
    lines = [f"Watching {len(targets)} listings, {len(live)} in stock now."]
    for i in sorted(live, key=lambda x: (x.get("denom") or 0, x.get("site"))):
        lines.append(f"• {i['site']} {rupees(i.get('denom'))}: {i['url']}")
    if bad:
        lines.append("Can't read right now: " + ", ".join(bad))
    return "\n".join(lines)


def command_loop(tg: Telegram, state: State, denoms: set[int]) -> None:
    allowed = set(getattr(tg, "chat_ids", None) or [str(tg.chat_id)])
    offset = None
    while not STOP.is_set():
        try:
            for upd in tg.get_updates(offset, timeout=30):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = str((msg.get("chat") or {}).get("id"))
                if chat not in allowed:
                    continue  # only the chats in TELEGRAM_CHAT_ID
                text = (msg.get("text") or "").strip().lower()
                if text.startswith("/status") or text.startswith("/start"):
                    reply = html.escape(status_text(state, denoms))
                    if hasattr(tg, "send_to"):
                        tg.send_to(chat, reply)  # answer only the chat that asked
                    else:
                        tg.send(reply)
        except RuntimeError as e:
            log.warning("getUpdates: %s", e)
            if "conflict" in str(e).lower():
                # another copy (or an old container during a restart) is polling;
                # alerts still work, /status answers again once it is gone
                log.warning("another copy of the bot is reading Telegram commands; retrying in 60 s")
                STOP.wait(60)
                continue
            STOP.wait(15)
        except Exception as e:  # noqa: BLE001 - never let the command thread die
            log.warning("command loop: %s", type(e).__name__)
            STOP.wait(15)


def ist(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime((ts or 0) + 19800)) + " IST"


def render_status_html(state: State, denoms: set[int]) -> str:
    """Body of the status page (used by the plain web server and the Gradio app)."""
    items, targets = state.snapshot()
    bad = {n for n, t in targets.items() if not t.get("ok")}
    rows = []
    for i in sorted(items.values(), key=lambda x: (x.get("site", ""), x.get("denom") or 0)):
        if i.get("denom") not in denoms:
            continue
        status = i["status"]
        if i.get("target") in bad:
            status = "unknown"  # last reading is stale while the page can't be read
        colour = {"in_stock": "#1b7f3b", "out_of_stock": "#999", "unknown": "#b26b00"}.get(status, "#000")
        label = status.replace("_", " ") + (" (can't read now)" if i.get("target") in bad else "")
        rows.append(f"<tr><td>{html.escape(i.get('site',''))}</td><td>{rupees(i.get('denom'))}</td>"
                    f"<td style='color:{colour}'><b>{html.escape(label)}</b></td>"
                    f"<td><a href='{html.escape(i['url'],quote=True)}' target=_blank>"
                    f"{html.escape((i.get('title') or '')[:70])}</a></td>"
                    f"<td>{ist(i.get('checked_at', 0))}</td></tr>")
    errs = "".join(f"<li>{html.escape(n)}: {html.escape(t.get('error',''))}</li>"
                   for n, t in sorted(targets.items()) if not t.get("ok"))
    fast = "".join(
        f"<tr><td>{html.escape(n)}</td><td>{t.get('interval_s', 0):g} s</td>"
        f"<td>{t.get('fetch_median_ms', '-')} ms</td><td>{t.get('fetch_p95_ms', '-')} ms</td>"
        f"<td>{t.get('blocks', 0)}</td><td>{route_name(t.get('relay'))}</td></tr>"
        for n, t in sorted(targets.items()) if t.get("fast"))
    fast_html = ("<h3>Fast checks</h3><table border=1 cellpadding=4 style='border-collapse:collapse'>"
                 "<tr><th>Link</th><th>Every</th><th>Read time (median)</th><th>Read time (95%)</th>"
                 f"<th>Blocks so far</th><th>Route</th></tr>{fast}</table>") if fast else ""
    meta = dict(state.meta)
    rcpt = meta.get("recipients")
    rcpt_html = (f" Alerts go to {rcpt} Telegram chat{'s' if rcpt != 1 else ''}." if rcpt is not None
                 else " Telegram is not set up: alerts only go to the log.")
    relay_html = ""
    for n in (1, 2):
        rl = meta.get(relay_meta_key(n))
        if not rl:
            continue
        per = "".join(f"<li>{html.escape(k)}: {c:,}</li>" for k, c in sorted((rl.get("by_target") or {}).items()))
        h, m = divmod(int(rl.get("reset_in_s", 0)) // 60, 60)
        title = "Cloudflare relay today" if n == 1 else "Cloudflare relay 2 (Flipkart) today"
        relay_html += (f"<h3>{title}</h3><p>{rl.get('used', 0):,} of {rl.get('budget', 0):,} "
                       f"requests used (Cloudflare's free limit is {CF_FREE_DAILY:,} a day"
                       + (", on its own account" if n > 1 else "") + f"). Resets in {h} h {m} min "
                       f"(midnight UTC, 5:30 AM IST). {rl.get('listings', 0)} listings use it."
                       + (f" Last relay error: {html.escape(rl['last_error'])}." if rl.get("last_error") else "")
                       + f"</p><ul>{per}</ul>")
    return (f"<h2>PSN stock monitor</h2><p>{len(targets)} listings checked so far, up "
            f"{int(time.time()-STARTED)}s. Values watched: {', '.join(rupees(d) for d in sorted(denoms))}."
            f"{rcpt_html}</p>"
            "<table border=1 cellpadding=4 style='border-collapse:collapse'>"
            "<tr><th>Store</th><th>Value</th><th>Status</th><th>Listing</th><th>Checked</th></tr>"
            + "".join(rows) + "</table>"
            + (f"<h3>Not readable right now</h3><ul>{errs}</ul>" if errs else "") + fast_html + relay_html)


def start_bot(serve_http: bool = True):
    """Starts the monitor threads (and the :7860 status server unless the host
    app, e.g. Gradio, serves the page). Returns (state, denoms, server)."""
    token = ENV("TELEGRAM_BOT_TOKEN", "").strip()
    chat = ENV("TELEGRAM_CHAT_ID", "").strip()
    if token.startswith("PASTE_"):
        log.error("TELEGRAM_BOT_TOKEN is still the placeholder: set your real token as the TELEGRAM_BOT_TOKEN secret in the Studio settings")
        token = ""
    tg = Telegram(token, chat) if token and chat else None
    if tg and not tg.chat_ids:
        tg = None
    if not tg:
        log.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: alerts only go to the log")
    targets = load_targets()
    state = State(STATE_FILE)
    state.set_meta("recipients", len(tg.chat_ids) if tg else None)
    if tg:
        log.info("alerts go to %d Telegram chat(s)", len(tg.chat_ids))
    relay = Relay.from_env(1)
    if relay:
        log.info("Cloudflare relay on for %d listing(s), daily budget %d",
                 sum(1 for t in targets if relay_id(t) == 1), relay.budget)
    elif any(relay_id(t) == 1 for t in targets):
        log.warning("RELAY_URL / RELAY_KEY not set: the relay listings (Woohoo, E2Z, Amazon) are not checked")
    relay2 = Relay.from_env(2)
    if relay2:
        log.info("Cloudflare relay 2 on for %d listing(s), daily budget %d",
                 sum(1 for t in targets if relay_id(t) == 2), relay2.budget)
    elif any(relay_id(t) == 2 for t in targets):
        log.warning("RELAY2_URL / RELAY2_KEY not set: the relay 2 listings (Flipkart) are not checked")
    denoms = allowed_denoms()
    log.info("watching %d targets for values %s; state in %s", len(targets), sorted(denoms), STATE_FILE)
    server = None
    if serve_http:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), make_handler(state, denoms))
        threading.Thread(target=server.serve_forever, daemon=True, name="http").start()
        log.info("status page on port %d", PORT)
    if tg and ENV("STARTUP_MESSAGE", "1") == "1":
        tg.send(f"PSN stock monitor started: watching {len(targets)} listings for "
                f"{', '.join(rupees(d) for d in sorted(denoms))}. Send /status any time.")
    if tg and ENV("TELEGRAM_COMMANDS", "1") == "1":
        threading.Thread(target=command_loop, args=(tg, state, denoms), daemon=True, name="tg").start()
    Monitor(targets, state, tg, relay, relay2).run()
    return state, denoms, server


def make_handler(state: State, denoms: set[int]):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the console for monitor logs
            pass

        def _send(self, code: int, body: str, ctype: str) -> None:
            b = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            items, targets = state.snapshot()
            if self.path.startswith("/health"):
                return self._send(200, json.dumps({"ok": True, "uptime_s": int(time.time() - STARTED),
                                                   "targets": len(targets)}), "application/json")
            if self.path.startswith("/status.json"):
                return self._send(200, json.dumps({"targets": targets, "items": items}, indent=1),
                                  "application/json")
            page = ("<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=30>"
                    "<title>PSN stock monitor</title><body style='font-family:sans-serif'>"
                    + render_status_html(state, denoms))
            return self._send(200, page, "text/html; charset=utf-8")

    return Handler


def test_alert() -> int:
    """python -m psnbot.main --test-alert : checks every listing once and sends
    ONE Telegram message with what is in stock right now (or says nothing is).
    It does not touch the saved state, so the real bot still alerts as usual."""
    from .checkall import run as check_all
    token, chat = ENV("TELEGRAM_BOT_TOKEN", "").strip(), ENV("TELEGRAM_CHAT_ID", "").strip()
    if not token or token.startswith("PASTE_") or not chat:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        return 2
    tg = Telegram(token, chat)
    rows = [r for r in check_all(TARGETS_FILE) if r.get("enabled", True) is not False]  # switched-off listings left out
    live = [Offer(key=o["url"], site=r["name"].split(" #")[0].split(" ₹")[0], denom=o["denom"], status=IN_STOCK,
                  url=o["url"], title=o["title"], price=o["price"])
            for r in rows for o in r["offers"] if o["watched"] and o["status"] == IN_STOCK]
    unread = [r["name"] for r in rows if r["error"]]
    header = (f"🧪 <b>Test alert</b> from your PSN stock bot: {len(rows) - len(unread)} of {len(rows)} "
              f"listings read, {len(live)} watched card(s) in stock right now")
    if unread:
        header += "\nCan't read now: " + html.escape(", ".join(unread))
    if live:
        ok = Monitor([], State(os.path.join("/tmp", "psn-test-alert.json")), tg).notify(live[:8], header)
    else:
        ok = tg.send(header)
    print("delivered" if ok else f"NOT delivered: {tg.last_error}")
    return 0 if ok else 1


def main() -> None:
    if "--test-alert" in sys.argv:
        raise SystemExit(test_alert())
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    state, _, server = start_bot(serve_http=True)
    try:
        while not STOP.wait(1):
            pass
    except KeyboardInterrupt:
        STOP.set()
    state.save()
    server.shutdown()


if __name__ == "__main__":
    main()
