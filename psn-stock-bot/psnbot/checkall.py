"""One-off live check of every link in targets.json, without Telegram.

    python -m psnbot.checkall            # table of every listing and its stock
    python -m psnbot.checkall --json     # same, as JSON

Nothing is sent anywhere and no state is written.
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from urllib.parse import urlparse

from .checkers import CHECKERS
from .common import BlockedError, Fetcher, ParseError, Relay, allowed_denoms, relay_id


def run(path: str = None) -> list[dict]:
    import os
    path = path or os.path.join(os.path.dirname(__file__), "..", "targets.json")
    with open(path) as fh:
        targets = json.load(fh)
    denoms = allowed_denoms()
    fetchers: dict[str, Fetcher] = defaultdict(Fetcher)
    relays = {1: Relay.from_env(1), 2: Relay.from_env(2)}
    rows = []
    for t in targets:
        name = f"{t['site']} {t.get('label', '')}".strip()
        row = {"name": name, "url": t["url"], "enabled": t.get("enabled", True), "offers": [], "error": ""}
        if row["enabled"] is False:
            row["error"] = "disabled in targets.json"
            rows.append(row)
            continue
        rid = relay_id(t)
        if rid is not None and relays.get(rid) is None:
            env = "RELAY" if rid == 1 else f"RELAY{rid}"
            row["error"] = f"needs Cloudflare relay {rid} ({env}_URL / {env}_KEY not set)"
            rows.append(row)
            continue
        f = (Fetcher(relay=relays[rid], name=name) if rid is not None
             else fetchers[urlparse(t["url"]).netloc.replace("www.", "")])
        try:
            for o in CHECKERS[t["checker"]](t, f):
                row["offers"].append({"denom": o.denom, "status": o.status, "watched": o.denom in denoms,
                                      "title": o.title, "price": o.price, "url": o.url})
        except BlockedError as e:
            row["error"] = f"blocked: {e}"
        except ParseError as e:
            row["error"] = f"can't read: {e}"
        except Exception as e:  # noqa: BLE001
            row["error"] = f"error: {type(e).__name__}: {str(e)[:120]}"
        rows.append(row)
        time.sleep(1.5)
    return rows


def main() -> None:
    rows = run()
    if "--json" in sys.argv:
        print(json.dumps(rows, indent=1, ensure_ascii=False))
        return
    for r in rows:
        if r["error"]:
            print(f"{r['name']:<22} {r['error']}")
            continue
        watched = [o for o in r["offers"] if o["watched"]]
        if not watched:
            print(f"{r['name']:<22} read OK, no Rs 1000-5000 PSN card listed")
        for o in watched:
            print(f"{r['name']:<22} Rs {o['denom']:<5} {o['status']:<13} {o['price'] or '':>7}  {o['title'][:60]}")


if __name__ == "__main__":
    main()
