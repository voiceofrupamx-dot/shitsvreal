"""Persistent per-listing state, so alerts fire once per restock, across restarts."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from typing import Optional

from .common import IN_STOCK, OUT_OF_STOCK, UNKNOWN, Offer

# A listing is re-armed (allowed to alert again) only after this many
# consecutive confirmed out-of-stock readings. One flaky read can't cause a
# second alert, and 'unknown' (blocked, page changed) never re-arms.
REARM_AFTER_OOS_READS = int(os.environ.get("REARM_AFTER_OOS_READS", "2"))


class State:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.items: dict[str, dict] = {}
        self.targets: dict[str, dict] = {}
        self.meta: dict = {}  # e.g. today's relay count, so a restart doesn't forget it
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    data = json.load(fh)
                self.items = data.get("items", {})
                self.meta = data.get("meta", {}) or {}
            except (ValueError, OSError):
                self.items = {}

    def save(self) -> None:
        with self.lock:
            data = json.dumps({"items": self.items, "meta": self.meta, "saved_at": time.time()}, indent=1)
        try:
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".state-")
            with os.fdopen(fd, "w") as fh:
                fh.write(data)
            os.replace(tmp, self.path)
        except OSError as e:  # read-only or full disk: keep running from memory
            fallback = os.path.join(tempfile.gettempdir(), "psn-stock-bot-state.json")
            if self.path != fallback:
                logging.getLogger("state").warning("can't write %s (%s); using %s", self.path, e.strerror, fallback)
                self.path = fallback
                self.save()

    def set_meta(self, key: str, value) -> None:
        with self.lock:
            self.meta[key] = value

    def is_in_stock(self, key: str) -> bool:
        with self.lock:
            return (self.items.get(key) or {}).get("status") == IN_STOCK

    def update(self, offer: Offer, now: Optional[float] = None, target: Optional[str] = None) -> bool:
        """Record one reading. Returns True when this reading should alert."""
        now = now or time.time()
        with self.lock:
            it = self.items.get(offer.key)
            if it is None:
                it = {"status": UNKNOWN, "armed": True, "oos_streak": 0, "changed_at": now,
                      "alerted_at": None}
                self.items[offer.key] = it
            prev = it["status"]
            it.update(offer.to_dict())
            it["status"] = offer.status
            it["checked_at"] = now
            if target:
                it["target"] = target
            if offer.status != prev:
                it["changed_at"] = now
            fire = False
            if offer.status == IN_STOCK:
                it["oos_streak"] = 0
                if it.get("armed", True):
                    fire = True
                    it["armed"] = False
                    it["alerted_at"] = now
            elif offer.status == OUT_OF_STOCK:
                it["oos_streak"] = it.get("oos_streak", 0) + 1
                if it["oos_streak"] >= REARM_AFTER_OOS_READS:
                    it["armed"] = True
            return fire

    def mark_missing(self, target: str, seen: set, now: Optional[float] = None) -> None:
        """A listing this target reported before but no longer shows (some shops
        hide sold-out cards) counts as an out-of-stock reading, so it can alert
        again when it comes back."""
        now = now or time.time()
        with self.lock:
            for key, it in self.items.items():
                if it.get("target") != target or key in seen:
                    continue
                if it.get("status") != OUT_OF_STOCK:
                    it["changed_at"] = now
                it["status"] = OUT_OF_STOCK
                it["note"] = "no longer listed"
                it["checked_at"] = now
                it["oos_streak"] = it.get("oos_streak", 0) + 1
                if it["oos_streak"] >= REARM_AFTER_OOS_READS:
                    it["armed"] = True

    def rearm(self, key: str) -> None:
        """Undo an alert that could not be delivered, so the next check tries again."""
        with self.lock:
            if key in self.items:
                self.items[key]["armed"] = True
                self.items[key]["alerted_at"] = None

    def set_target(self, name: str, **info) -> None:
        with self.lock:
            self.targets.setdefault(name, {}).update(info)

    def snapshot(self) -> tuple[dict, dict]:
        with self.lock:
            return json.loads(json.dumps(self.items)), json.loads(json.dumps(self.targets))
