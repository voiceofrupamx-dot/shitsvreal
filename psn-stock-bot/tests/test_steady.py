"""4-5 s mode for the slower stores: Digistore in one Store API request,
E2Z's and Hitech Gamez's category scans through the Store API, per-listing
jitter / back-off in the fast loop, KRGKart's long back-off, and the shipped
targets.json settings. No network is used."""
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
TARGETS = json.load(open(os.path.join(ROOT, "targets.json"), encoding="utf-8"))
DIGI = next(t for t in TARGETS if t["site"] == "Digistore")
E2Z_NEW = next(t for t in TARGETS if t["site"] == "E2Z Store" and t["checker"] == "wc_store")
E2Z_IDS = next(t for t in TARGETS if t["site"] == "E2Z Store" and t["checker"] == "wc_store_ids")
HITECH_CAT = next(t for t in TARGETS if t["site"] == "Hitech Gamez" and t.get("categories"))


class DigistoreOneRequest(unittest.TestCase):
    def run_with(self, payload):
        f = fetcher({"https://digistore.co.in/wp-json/wc/store/v1/products?": J(payload)})
        return C.CHECKERS["wc_store_ids"](DIGI, f), f.session.calls

    def test_real_answer_four_links_one_request(self):
        offers, calls = self.run_with(json.loads(raw("digistore_storeapi_ids_2026-11-11.json.gz")))
        self.assertEqual(len(calls), 1)
        self.assertIn("include=26,3477,3479,3481", calls[0])
        self.assertEqual(by_denom(offers), {d: OUT_OF_STOCK for d in (1000, 2000, 3000, 5000)})
        urls = {o.denom: o.url for o in offers}
        self.assertEqual(urls[1000], "https://digistore.co.in/playstation-1000-wallet-topup/")
        self.assertEqual(urls[3000], "https://digistore.co.in/psn-3000-wallet-topup/")

    def test_restock_and_missing_product(self):
        data = json.loads(raw("digistore_storeapi_ids_2026-11-11.json.gz"))
        for p in data:
            if p["id"] == 3479:
                p["is_in_stock"] = True
        data = [p for p in data if p["id"] != 26]
        got = by_denom(self.run_with(data)[0])
        self.assertEqual(got[3000], IN_STOCK)
        self.assertEqual(got[1000], UNKNOWN)
        self.assertEqual(got[2000], OUT_OF_STOCK)

    def test_bot_check_page_is_blocked(self):
        f = fetcher({"https://digistore.co.in/wp-json/": Resp(403, "<html>Access denied</html>")})
        with self.assertRaises(BlockedError):
            C.CHECKERS["wc_store_ids"](DIGI, f)

    def test_same_alert_keys_as_one_target(self):
        offers, _ = self.run_with(json.loads(raw("digistore_storeapi_ids_2026-11-11.json.gz")))
        self.assertEqual(len({o.key for o in offers}), 4)


class StoreApiCategoryScans(unittest.TestCase):
    def test_query_urls(self):
        u = C.wc_store_queries("https://e2zstore.com", E2Z_NEW)
        self.assertEqual(len(u), 1)  # one call, no search terms
        self.assertIn("category=psn-india", u[0])
        self.assertIn("stock_status%5B%5D=outofstock", u[0])
        self.assertIn("exclude=8673,8590,8626,8677,383915", u[0])
        h = C.wc_store_queries("https://hitechgamez.in", HITECH_CAT)
        self.assertEqual(len(h), 1)
        self.assertIn("category=109", h[0])
        # an old-style target with no categories still searches the defaults
        old = C.wc_store_queries("https://x.in", {"url": "https://x.in/"})
        self.assertEqual(len(old), 2)
        self.assertIn("search=psn", old[0])

    def test_e2z_excludes_cards_the_2s_target_watches(self):
        self.assertEqual(sorted(E2Z_NEW["exclude"]), sorted(E2Z_IDS["products"].values()))

    def test_e2z_real_answer_only_other_values(self):
        payload = json.loads(raw("e2z_storeapi_category_excl_2026-11-11.json.gz"))
        f = fetcher({"https://e2zstore.com/wp-json/wc/store/v1/products?": J(payload)})
        offers = C.CHECKERS["wc_store"](E2Z_NEW, f)
        self.assertEqual(len(f.session.calls), 1)
        self.assertEqual(sorted(o.denom for o in offers), [7000, 8000, 9000])
        self.assertNotIn(IN_STOCK, by_denom(offers).values())

    def test_e2z_new_card_in_stock_is_found(self):
        payload = json.loads(raw("e2z_storeapi_category_excl_2026-11-11.json.gz"))
        new = dict(payload[0], id=999001, name="Rs. 1000 Sony PlayStation Store Gift Card (new)",
                   permalink="https://e2zstore.com/product/new-1000/", is_in_stock=True, is_purchasable=True)
        f = fetcher({"https://e2zstore.com/wp-json/wc/store/v1/products?": J(payload + [new])})
        got = {o.denom: o for o in C.CHECKERS["wc_store"](E2Z_NEW, f)}
        self.assertEqual(got[1000].status, IN_STOCK)
        self.assertEqual(got[1000].url, "https://e2zstore.com/product/new-1000/")

    def test_hitech_empty_category_is_fine(self):
        f = fetcher({"https://hitechgamez.in/wp-json/": J([])})
        self.assertEqual(C.CHECKERS["wc_store"](HITECH_CAT, f), [])

    def test_html_instead_of_json_is_blocked(self):
        f = fetcher({"https://hitechgamez.in/wp-json/": Resp(200, "<html>Just a moment...</html>",
                                                            headers={"Content-Type": "text/html"})})
        with self.assertRaises(BlockedError):
            C.CHECKERS["wc_store"](HITECH_CAT, f)


class PerListingLoopSettings(unittest.TestCase):
    def setUp(self):
        self.state = State(os.path.join(tempfile.mkdtemp(), "s.json"))
        self.old_stop = M.STOP
        M.STOP = threading.Event()

    def tearDown(self):
        M.STOP.set()
        M.STOP = self.old_stop
        C.CHECKERS.pop("script", None)

    def run_script(self, script, **extra):
        calls = []

        def ck(t, f):
            calls.append(time.monotonic())
            if len(calls) > len(script):
                M.STOP.set()
                return []
            step = script[len(calls) - 1]
            if isinstance(step, Exception):
                raise step
            return [Offer(key="d:1000", site="Digistore", denom=1000, status=step, url="https://d/1000")]
        C.CHECKERS["script"] = ck
        t = {"site": "Digistore", "name": "Digistore", "url": "https://d/", "checker": "script",
             "fast": True, **extra}
        mon = M.Monitor([t], self.state, None)
        th = threading.Thread(target=mon.fast_loop, args=(t,), daemon=True)
        th.start()
        th.join(15)
        self.assertFalse(th.is_alive())
        return [b - a for a, b in zip(calls, calls[1:])]

    def test_narrow_jitter_keeps_gaps_in_band(self):
        gaps = self.run_script([OUT_OF_STOCK] * 10, fast_interval=0.2, jitter=0.1)
        # the first gap includes thread start-up; the rest stay within 0.18-0.22 s plus scheduling slack
        self.assertTrue(all(0.17 < g < 0.26 for g in gaps[1:]), gaps)

    def test_per_listing_backoff_and_cap(self):
        script = [OUT_OF_STOCK] + [BlockedError("HTTP 403 challenge")] * 4 + [OUT_OF_STOCK, OUT_OF_STOCK]
        gaps = self.run_script(script, fast_interval=0.05, jitter=0.0, block_backoff=0.1, max_backoff=0.25)
        self.assertGreater(gaps[1], 0.08)    # 0.1
        self.assertGreater(gaps[2], 0.18)    # 0.2
        self.assertLess(gaps[3], 0.32)       # capped at 0.25
        self.assertLess(gaps[5], 0.15)       # back to normal after a good read
        self.assertEqual(self.state.targets["Digistore"]["blocks"], 4)


class ShippedSettings(unittest.TestCase):
    def test_two_and_three_second_stores_untouched(self):
        # Rooter keeps its 2 s; Woohoo, E2Z and Amazon moved to the relay at 4 s
        # (11 Nov, user's choice); Flipkart is switched off
        for t in TARGETS:
            if t["site"] == "Rooter Shop":
                self.assertTrue(t.get("fast"))
                self.assertNotIn("jitter", t)
                self.assertEqual(float(t.get("fast_interval", 2)), 2)
            if t["site"] in ("Woohoo", "Amazon") or (t["site"] == "E2Z Store" and t["checker"] != "wc_store"):
                self.assertTrue(t.get("relay"), t["site"])
                self.assertEqual(float(t["fast_interval"]), 4, t["site"])
            if t["site"] == "Flipkart":  # back on 14 Nov, only through relay 2 at 4 s
                self.assertEqual(t.get("relay"), 2)
                self.assertEqual(float(t["fast_interval"]), 4)

    def test_every_slower_store_checks_every_4_to_5_seconds(self):
        slow_sites = {"Digistore", "Games The Shop", "Blinkit", "Simply Gaming", "Hitech Gamez"}
        seen = set()
        for t in TARGETS:
            if t["site"] in slow_sites or t is E2Z_NEW:
                seen.add(t["site"])
                self.assertTrue(t.get("fast"), t)
                lo = t["fast_interval"] * (1 - t["jitter"])
                hi = t["fast_interval"] * (1 + t["jitter"])
                self.assertGreaterEqual(lo, 4.0, t["site"])
                self.assertLessEqual(hi, 5.0, t["site"])
        self.assertEqual(seen, slow_sites | {"E2Z Store"})

    def test_digistore_is_one_target_covering_all_four_links(self):
        digi = [t for t in TARGETS if t["site"] == "Digistore"]
        self.assertEqual(len(digi), 1)
        self.assertEqual(sorted(digi[0]["products"]), ["1000", "2000", "3000", "5000"])

    def test_games_the_shop_stays_under_its_rate_limit(self):
        gts = [t for t in TARGETS if t["site"] == "Games The Shop"]
        per_min = sum(60 / (t["fast_interval"] * (1 - t["jitter"])) for t in gts)
        self.assertLess(per_min, 90)  # the API allows 100 a minute per address

    def test_krgkart_backs_off_far_while_blocked(self):
        for t in (t for t in TARGETS if t["site"] == "KRGKart"):
            self.assertTrue(t["fast"])
            self.assertLessEqual(t["fast_interval"] * (1 + t["jitter"]), 5.5)
            self.assertGreaterEqual(t["block_backoff"], 30)
            self.assertGreaterEqual(t["max_backoff"], 900)


if __name__ == "__main__":
    unittest.main()
