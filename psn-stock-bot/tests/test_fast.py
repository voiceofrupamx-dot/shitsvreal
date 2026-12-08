"""Fast mode: the one-request E2Z checker, Woohoo's CDN cache-buster, the
short alert, the async sender, and the per-target fast loop (speed, short
block back-off, one alert per restock). No network is used."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from psnbot import checkers as C  # noqa: E402
from psnbot import main as M  # noqa: E402
from psnbot.common import IN_STOCK, OUT_OF_STOCK, UNKNOWN, BlockedError, Offer  # noqa: E402
from psnbot.state import State  # noqa: E402
from test_app import J, Resp, by_denom, fetcher, raw  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
E2Z_IDS = {"1000": 8673, "2000": 8590, "3000": 8626, "4000": 8677, "5000": 383915}
E2Z = {"site": "E2Z Store", "url": "https://e2zstore.com/category/psn-india/", "products": E2Z_IDS}


class E2ZOneRequest(unittest.TestCase):
    def run_with(self, payload):
        f = fetcher({"https://e2zstore.com/wp-json/wc/store/v1/products?": J(payload)})
        offers = C.CHECKERS["wc_store_ids"](E2Z, f)
        return offers, f.session.calls

    def test_real_answer_all_sold_out_in_one_request(self):
        offers, calls = self.run_with(json.loads(raw("e2z_storeapi_ids_2026-11-11.json.gz")))
        self.assertEqual(len(calls), 1)
        self.assertIn("include=8673,8590,8626,8677,383915", calls[0])
        self.assertEqual(by_denom(offers), {d: OUT_OF_STOCK for d in (1000, 2000, 3000, 4000, 5000)})
        o = {x.denom: x for x in offers}
        self.assertEqual(o[1000].url, "https://e2zstore.com/product/rs-1000-playstation-network-wallet-top-up/")
        self.assertEqual(o[5000].price, "5000")

    def test_restock_and_missing_id(self):
        data = json.loads(raw("e2z_storeapi_ids_2026-11-11.json.gz"))
        for p in data:
            if p["id"] == 8590:
                p["is_in_stock"] = True
        data = [p for p in data if p["id"] != 8677]  # shop stopped returning the Rs 4,000 card
        offers, _ = self.run_with(data)
        got = by_denom(offers)
        self.assertEqual(got[2000], IN_STOCK)
        self.assertEqual(got[4000], UNKNOWN)  # missing is never read as sold out or in stock
        self.assertEqual(got[1000], OUT_OF_STOCK)

    def test_in_stock_but_not_purchasable_is_not_an_alert(self):
        data = json.loads(raw("e2z_storeapi_ids_2026-11-11.json.gz"))
        for p in data:
            p["is_in_stock"], p["is_purchasable"] = True, False
        offers, _ = self.run_with(data)
        self.assertNotIn(IN_STOCK, by_denom(offers).values())

    def test_html_bot_check_is_blocked_not_stock(self):
        f = fetcher({"https://e2zstore.com/wp-json/": Resp(200, "<html>Just a moment...</html>")})
        with self.assertRaises(BlockedError):
            C.CHECKERS["wc_store_ids"](E2Z, f)


class WoohooCacheBust(unittest.TestCase):
    URL = "https://www.woohoo.in/playstation-e-gift-instant-voucher"

    def test_inventory_call_skips_the_cdn_copy(self):
        inv = json.loads(raw("woohoo_inventory_2026-11-11.json.gz"))
        f = fetcher({self.URL: Resp(200, raw("woohoo_psn_page.html.gz")), "https://www.woohoo.in/proxy/": J(inv)})
        ck = C.WoohooChecker()
        ck({"site": "Woohoo", "url": self.URL}, f)
        time.sleep(0.002)
        ck({"site": "Woohoo", "url": self.URL}, f)
        inv_calls = [u for u in f.session.calls if "/proxy/" in u]
        self.assertEqual(len(inv_calls), 2)
        self.assertTrue(all("&_=" in u for u in inv_calls))
        self.assertNotEqual(inv_calls[0], inv_calls[1])
        # the product page itself is read once, then only the small feed
        self.assertEqual(sum(1 for u in f.session.calls if u == self.URL), 1)


class ShortAlert(unittest.TestCase):
    def test_one_card(self):
        o = Offer(key="k", site="Flipkart", denom=2000, status=IN_STOCK, url="https://www.flipkart.com/x?a=1&b=2",
                  title="Long product title here", price="2000")
        txt = M.alert_text([o])
        self.assertTrue(txt.startswith("🟢 <b>Flipkart ₹2,000 IN STOCK</b>"))
        self.assertIn('<a href="https://www.flipkart.com/x?a=1&amp;b=2">BUY NOW</a>', txt)
        self.assertNotIn("Long product title", txt)
        self.assertNotIn("pay", txt)  # price equal to face value isn't repeated
        self.assertLess(len(txt), 200)

    def test_discount_shown_and_several_cards(self):
        a = Offer(key="a", site="E2Z Store", denom=1000, status=IN_STOCK, url="https://e/1", price="950")
        b = Offer(key="b", site="E2Z Store", denom=5000, status=IN_STOCK, url="https://e/5", price="5000")
        txt = M.alert_text([a, b])
        self.assertIn("2 PSN cards IN STOCK", txt)
        self.assertIn("(pay ₹950)", txt)
        self.assertEqual(txt.count("BUY NOW"), 2)


class SlowTG:
    """A Telegram that takes a while to answer."""

    def __init__(self, delay=0.6, ok=True):
        self.delay, self.ok, self.sent = delay, ok, []
        self.chat_id = "42"

    def send(self, text, **kw):
        time.sleep(self.delay)
        self.sent.append(text)
        return self.ok

    def warm(self):
        return 0.0


class FastLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "s.json"))
        self.old = (M.STOP, M.FAST_BLOCK_BACKOFF, M.FAST_MAX_BACKOFF)
        M.STOP = threading.Event()

    def tearDown(self):
        M.STOP.set()
        M.STOP, M.FAST_BLOCK_BACKOFF, M.FAST_MAX_BACKOFF = self.old
        C.CHECKERS.pop("script", None)

    def run_script(self, script, interval=0.05, tg=None, timeout=15):
        """Each call to the checker takes the next step of `script`: a status
        for one Rs 1,000 card, or an exception to raise. Stops at the end."""
        calls = []

        def ck(t, f):
            calls.append(time.monotonic())
            step = script[len(calls) - 1] if len(calls) <= len(script) else None
            if step is None:
                M.STOP.set()
                return []
            if isinstance(step, Exception):
                raise step
            return [Offer(key="fk:1000", site="Flipkart", denom=1000, status=step, url="https://fk/1000")]
        C.CHECKERS["script"] = ck
        t = {"site": "Flipkart", "name": "Flipkart #2", "url": "https://fk/1000", "checker": "script",
             "fast": True, "fast_interval": interval}
        mon = M.Monitor([t], self.state, tg)
        if tg:
            mon.notifier = M.Notifier(tg, self.state, warm_every=999).start()
        th = threading.Thread(target=mon.fast_loop, args=(t,), daemon=True)
        th.start()
        th.join(timeout)
        self.assertFalse(th.is_alive(), "fast loop did not stop")
        return calls, mon

    def test_polls_at_the_fast_interval(self):
        calls, _ = self.run_script([OUT_OF_STOCK] * 8, interval=0.1)
        gaps = [b - a for a, b in zip(calls[1:], calls[2:])]
        self.assertTrue(all(0.07 < g < 0.3 for g in gaps), gaps)

    def test_block_backs_off_seconds_then_returns_to_fast(self):
        M.FAST_BLOCK_BACKOFF, M.FAST_MAX_BACKOFF = 0.3, 0.5
        script = [OUT_OF_STOCK, BlockedError("HTTP 429"), BlockedError("Amazon captcha"),
                  BlockedError("HTTP 403"), OUT_OF_STOCK, OUT_OF_STOCK, OUT_OF_STOCK]
        calls, _ = self.run_script(script, interval=0.05)
        gaps = [b - a for a, b in zip(calls, calls[1:])]
        self.assertGreater(gaps[1], 0.25)            # first block: 0.3 s
        self.assertGreater(gaps[2], 0.45)            # then doubled, capped at 0.5 s
        self.assertLess(gaps[3], 0.55)               # never past the cap
        self.assertLess(gaps[5], 0.2)                # back to full speed after a good read
        self.assertEqual(self.state.targets["Flipkart #2"]["blocks"], 3)
        self.assertNotIn("fk:1000", [k for k, v in self.state.items.items() if v["status"] == IN_STOCK])

    def test_network_blip_retries_at_full_speed(self):
        M.FAST_BLOCK_BACKOFF = 5
        calls, _ = self.run_script([OUT_OF_STOCK, BlockedError("network error: Timeout"), OUT_OF_STOCK],
                                   interval=0.05)
        self.assertLess(calls[2] - calls[1], 0.3)

    def test_blocked_never_alerts_and_one_ping_per_restock(self):
        M.FAST_BLOCK_BACKOFF = 0.05
        tg = SlowTG(delay=0.0)
        script = [OUT_OF_STOCK, BlockedError("Amazon captcha"), IN_STOCK, IN_STOCK, IN_STOCK,
                  BlockedError("HTTP 403"), IN_STOCK, OUT_OF_STOCK, OUT_OF_STOCK, IN_STOCK]
        self.run_script(script, interval=0.03, tg=tg)
        time.sleep(0.5)
        self.assertEqual(len(tg.sent), 2, tg.sent)   # first restock, then again after it sold out
        self.assertIn("BUY NOW", tg.sent[0])

    def test_alert_does_not_hold_up_polling(self):
        tg = SlowTG(delay=1.0)
        calls, mon = self.run_script([IN_STOCK, IN_STOCK, IN_STOCK, IN_STOCK], interval=0.05, tg=tg)
        # four reads finished inside the 1 s Telegram is still busy with
        self.assertLess(calls[-1] - calls[0], 0.8)
        time.sleep(1.3)
        self.assertEqual(len(tg.sent), 1)

    def test_failed_send_rearms_for_next_check(self):
        tg = SlowTG(delay=0.0, ok=False)
        self.run_script([IN_STOCK], interval=0.05, tg=tg)
        time.sleep(0.3)
        self.assertTrue(self.state.items["fk:1000"]["armed"])


class RunSplitsFastAndSlow(unittest.TestCase):
    def test_fast_targets_get_own_threads(self):
        state = State(os.path.join(tempfile.mkdtemp(), "s.json"))
        started = []
        old = (M.Monitor.fast_loop, M.Monitor.domain_loop, M.FAST_MODE)
        M.Monitor.fast_loop = lambda self, t: started.append(("fast", t["name"]))
        M.Monitor.domain_loop = lambda self, d, ts: started.append(("slow", d, len(ts)))
        M.FAST_MODE = True
        try:
            ts = [{"name": "A", "url": "https://fk.com/1", "fast": True}, {"name": "B", "url": "https://fk.com/2", "fast": True},
                  {"name": "C", "url": "https://slow.com/1"}, {"name": "D", "url": "https://slow.com/2"}]
            for th in M.Monitor(ts, state, None).run():
                th.join(5)
            self.assertIn(("fast", "A"), started)
            self.assertIn(("fast", "B"), started)
            self.assertIn(("slow", "slow.com", 2), started)
            self.assertEqual(len(started), 3)
        finally:
            M.Monitor.fast_loop, M.Monitor.domain_loop, M.FAST_MODE = old


class ShippedTargets(unittest.TestCase):
    def test_fast_set_and_e2z_ids(self):
        with open(os.path.join(ROOT, "targets.json")) as fh:
            ts = json.load(fh)
        fast = {(t["site"], t.get("label", "")) for t in ts if t.get("fast")}
        sites = {s for s, _ in fast}
        self.assertTrue({"Woohoo", "E2Z Store", "Rooter Shop", "Flipkart"} <= sites, sites)
        e2z = [t for t in ts if t.get("checker") == "wc_store_ids" and t["site"] == "E2Z Store"]
        self.assertEqual(len(e2z), 1)
        self.assertEqual({int(k) for k in e2z[0]["products"]}, {1000, 2000, 3000, 4000, 5000})
        # the old one-page-per-card E2Z targets are gone, so a restock can't ping twice
        self.assertFalse([t for t in ts if t["site"] == "E2Z Store" and t.get("checker") == "jsonld"])
        for t in ts:
            if "fast_interval" in t:
                self.assertGreaterEqual(float(t["fast_interval"]), 1.0)


if __name__ == "__main__":
    unittest.main()
