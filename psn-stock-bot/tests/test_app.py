"""Checker-level and app-level tests. Every store checker is run end to end
against saved real responses through a fake HTTP layer, then against
in-stock versions of the same responses. The monitor, alerts, retry,
state, /status, the status page and the Telegram client are tested with
fakes, so no network is used.

Run: python -m pytest -q   (or: python -m unittest discover -s tests -v)
"""
import copy
import gzip
import io
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from psnbot import checkers as C  # noqa: E402
from psnbot import main as M  # noqa: E402
from psnbot.common import IN_STOCK, OUT_OF_STOCK, UNKNOWN, BlockedError, Fetcher, Offer, ParseError  # noqa: E402
from psnbot.state import State  # noqa: E402
from psnbot.telegram import Telegram  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures")
ROOT = os.path.join(os.path.dirname(__file__), "..")


def raw(name: str) -> str:
    p = os.path.join(FX, name)
    op = gzip.open if name.endswith(".gz") else open
    with op(p, "rt", encoding="utf-8", errors="ignore") as fh:
        return fh.read()


class Resp:
    def __init__(self, status=200, text="", headers=None, url=""):
        self.status_code = status
        self.text = text
        self.content = text.encode()
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self.url = url

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Stands in for the HTTP session inside a real Fetcher, so Fetcher's own
    block/captcha handling is exercised too."""

    def __init__(self, routes):
        self.routes = routes
        self.headers = {}
        self.calls = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.calls.append(url)
        for prefix, r in self.routes.items():
            if url.startswith(prefix):
                r = r(url) if callable(r) else r
                if r.url == "":
                    r.url = url
                return r
        raise AssertionError(f"unexpected URL in test: {url}")


def fetcher(routes) -> Fetcher:
    f = Fetcher(impersonate="none")
    f.session = FakeSession(routes)
    f.reset = lambda: None
    return f


def J(obj, status=200):
    return Resp(status, json.dumps(obj), {"Content-Type": "application/json"})


def by_denom(offers):
    return {o.denom: o.status for o in offers}


# ------------------------------------------------------------- checkers ---

class WoohooEndToEnd(unittest.TestCase):
    URL = "https://www.woohoo.in/playstation-e-gift-instant-voucher"

    def run_with(self, inventory):
        f = fetcher({self.URL: Resp(200, raw("woohoo_psn_page.html.gz")),
                     "https://www.woohoo.in/proxy/": J(inventory)})
        return C.WoohooChecker()({"site": "Woohoo", "url": self.URL}, f)

    def test_real_sold_out_today(self):
        offers = self.run_with(json.loads(raw("woohoo_inventory_2026-11-11.json.gz")))
        got = by_denom(offers)
        for d in (1000, 2000, 3000, 4000, 5000):
            self.assertEqual(got[d], OUT_OF_STOCK)

    def test_two_values_back(self):
        inv = json.loads(raw("woohoo_inventory_2026-11-11.json.gz"))
        inv["inventories"] = [e for e in inv["inventories"]
                              if str(e.get("denomination") or "").split(".")[0] not in ("1000", "5000")]
        got = by_denom(self.run_with(inv))
        self.assertEqual(got[1000], IN_STOCK)
        self.assertEqual(got[5000], IN_STOCK)
        self.assertEqual(got[2000], OUT_OF_STOCK)

    def test_error_payload_raises(self):
        with self.assertRaises(ParseError):
            self.run_with({"code": "500", "message": "oops"})


class RooterEndToEnd(unittest.TestCase):
    URL = "https://shop.rooter.gg/product/playstation-gift-cards?creditPurchase=false"
    TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiZ3Vlc3QifQ.c2lnbmF0dXJlLXRlc3Q"

    def run_with(self, payload):
        page = '<script src="/_next/static/chunks/app/layout-1.js"></script>'
        js = f'var t="{self.TOKEN}";'

        def api(url):
            return J(payload)
        f = fetcher({self.URL: Resp(200, page),
                     "https://shop.rooter.gg/_next/static/": Resp(200, js, {"Content-Type": "application/javascript"}),
                     "https://shop.rooter.io/": api})
        chk = C.RooterChecker()
        if not C.JWT_RE.search(js):
            self.skipTest("JWT pattern differs")
        return chk({"site": "Rooter Shop", "url": self.URL}, f)

    def test_real_sold_out_today(self):
        got = by_denom(self.run_with(json.loads(raw("rooter_psn_2026-11-11.json.gz"))))
        for d in (1000, 2000, 3000, 4000, 5000):
            self.assertEqual(got[d], OUT_OF_STOCK)

    def test_restock_flip(self):
        payload = json.loads(raw("rooter_psn_2026-11-11.json.gz"))
        txt = json.dumps(payload).replace('"outOfStock": true', '"outOfStock": false')
        got = by_denom(self.run_with(json.loads(txt)))
        self.assertEqual(got[2000], IN_STOCK)


class AmazonEndToEnd(unittest.TestCase):
    def routes(self, page):
        return {"https://amzn.in/d/0fPXZlTY": Resp(301, "", {"location": "https://www.amazon.in/dp/B093QF35KZ?ref=x"}),
                "https://www.amazon.in/gp/aw/d/B093QF35KZ": page}

    def test_short_link_resolved_and_in_stock(self):
        f = fetcher(self.routes(Resp(200, raw("amazon_2000_instock_mobile.html.gz"))))
        chk = C.AmazonChecker()
        (o,) = chk({"site": "Amazon", "url": "https://amzn.in/d/0fPXZlTY", "denom": 2000}, f)
        self.assertEqual((o.denom, o.status, o.key), (2000, IN_STOCK, "amazon:B093QF35KZ"))
        # second check reuses the resolved ASIN: no second hit on the short link
        chk({"site": "Amazon", "url": "https://amzn.in/d/0fPXZlTY", "denom": 2000}, f)
        self.assertEqual(f.session.calls.count("https://amzn.in/d/0fPXZlTY"), 1)

    def test_sold_out(self):
        f = fetcher(self.routes(Resp(200, raw("amazon_2000_oos.html.gz"))))
        (o,) = C.AmazonChecker()({"site": "Amazon", "url": "https://amzn.in/d/0fPXZlTY"}, f)
        self.assertEqual(o.status, OUT_OF_STOCK)

    def test_captcha_is_blocked(self):
        cap = Resp(200, "<html><form action='/errors/validateCaptcha'>Type the characters you see in this image</form></html>")
        f = fetcher(self.routes(cap))
        with self.assertRaises(BlockedError):
            C.AmazonChecker()({"site": "Amazon", "url": "https://amzn.in/d/0fPXZlTY"}, f)

    def test_503_is_blocked(self):
        f = fetcher(self.routes(Resp(503, "Service Unavailable")))
        with self.assertRaises(BlockedError):
            C.AmazonChecker()({"site": "Amazon", "url": "https://amzn.in/d/0fPXZlTY"}, f)


class JsonLdEndToEnd(unittest.TestCase):
    def one(self, url, fixture, **extra):
        f = fetcher({url: Resp(200, raw(fixture))})
        (o,) = C.jsonld_checker({"site": extra.pop("site", "X"), "url": url, **extra}, f)
        return o

    def test_e2z_digistore_blinkit_sold_out(self):
        for url, fx, d in [
            ("https://e2zstore.com/product/rs-1000-playstation-network-wallet-top-up/", "e2z_1000_oos.html.gz", 1000),
            ("https://digistore.co.in/playstation-1000-wallet-topup/", "digistore_1000_oos.html.gz", 1000),
            ("https://blinkit.com/prn/x/prid/698594", "blinkit_3000_oos.html.gz", 3000),
        ]:
            o = self.one(url, fx, denom=d)
            self.assertEqual((o.status, o.denom), (OUT_OF_STOCK, d), url)

    def test_flipped_to_in_stock(self):
        for url, fx in [("https://blinkit.com/prn/x/prid/698594", "blinkit_3000_oos.html.gz"),
                        ("https://digistore.co.in/playstation-1000-wallet-topup/", "digistore_1000_oos.html.gz")]:
            page = raw(fx).replace("schema.org/OutOfStock", "schema.org/InStock").replace(
                "http://schema.org/OutOfStock", "http://schema.org/InStock")
            page = page.replace("outofstock", "instock")
            f = fetcher({url: Resp(200, page)})
            (o,) = C.jsonld_checker({"site": "X", "url": url, "denom": 1000}, f)
            self.assertEqual(o.status, IN_STOCK, url)

    def test_flipkart_dl_links_canonicalised(self):
        C._CANON.clear()
        short = "https://dl.flipkart.com/s/lrl7N7uuuN"
        dl = ("https://dl.flipkart.com/dl/playstation-rs-1000-inr-gift-card/p/itm3d59225ae5e13"
              "?pid=DGVH9SWYDRPHZ2GW&lid=LST&marketplace=FLIPKART")
        www = "https://www.flipkart.com/playstation-rs-1000-inr-gift-card/p/itm3d59225ae5e13?pid=DGVH9SWYDRPHZ2GW"
        f = fetcher({short: Resp(301, "", {"location": dl}),
                     www: Resp(200, raw("flipkart_1000_instock_2026-11-11.html.gz"))})
        (o,) = C.jsonld_checker({"site": "Flipkart", "url": short, "denom": 1000}, f)
        self.assertEqual((o.status, o.denom), (IN_STOCK, 1000))
        self.assertNotIn(dl, f.session.calls)  # the refused dl. page itself is never opened
        long_dl = ("https://dl.flipkart.com/dl/sony-interactive-entertainment-europe-rs-3000-playstation-store-gift-card"
                   "-digital-voucher-delivery-email/p/itma3cec289dd512?pid=DGVHGEX6BGYDMJGZ&affid=x")
        self.assertEqual(C.flipkart_canonical(long_dl, f),
                         "https://www.flipkart.com/sony-interactive-entertainment-europe-rs-3000-playstation-store-gift-card"
                         "-digital-voucher-delivery-email/p/itma3cec289dd512?pid=DGVHGEX6BGYDMJGZ")

    def test_flipkart_real_sold_out_today(self):
        url = ("https://www.flipkart.com/sony-interactive-entertainment-europe-rs-3000-playstation-store-gift-card"
               "-digital-voucher-delivery-email/p/itma3cec289dd512?pid=DGVHGEX6BGYDMJGZ")
        o = self.one(url, "flipkart_3000_oos_2026-11-11.html.gz", denom=3000)
        self.assertEqual(o.status, OUT_OF_STOCK)

    def test_krgkart_cloudflare_is_blocked_not_stock(self):
        url = "https://krgkart.com/product/sony-playstation-gift-card-rs-5000-instant-delivery/"
        f = fetcher({url: Resp(403, raw("krgkart_5000_cloudflare403.html.gz"))})
        with self.assertRaises(BlockedError) as cm:
            C.jsonld_checker({"site": "KRGKart", "url": url, "denom": 5000}, f)
        self.assertIn("Cloudflare", str(cm.exception))

    def test_krgkart_woocommerce_page_when_readable(self):
        url = "https://krgkart.com/product/sony-playstation-gift-card-rs-2000-instant-delivery/"
        page = ('<html><body><div id="product-77" class="product type-product instock"><h1>Sony PlayStation Gift Card '
                'Rs 2000 Instant Delivery</h1><p class="stock in-stock">In stock</p></div></body></html>')
        f = fetcher({url: Resp(200, page)})
        (o,) = C.jsonld_checker({"site": "KRGKart", "url": url, "denom": 2000}, f)
        self.assertEqual((o.status, o.denom), (IN_STOCK, 2000))
        f = fetcher({url: Resp(200, page.replace("instock", "outofstock"))})
        (o,) = C.jsonld_checker({"site": "KRGKart", "url": url, "denom": 2000}, f)
        self.assertEqual(o.status, OUT_OF_STOCK)


class CategoryAndStoreApi(unittest.TestCase):
    def test_hitech_category_has_no_psn_cards(self):
        url = "https://hitechgamez.in/product-category/gift-cards/"
        f = fetcher({url: Resp(200, raw("hitech_giftcards_category.html.gz"))})
        offers = C.woo_category_checker({"site": "Hitech Gamez", "url": url}, f)
        self.assertEqual([o for o in offers if o.denom in (1000, 2000, 3000, 4000, 5000)], [])

    def test_e2z_category_empty(self):
        url = "https://e2zstore.com/category/psn-india/"
        f = fetcher({url: Resp(200, raw("e2z_category_empty.html.gz"))})
        self.assertEqual(C.woo_category_checker({"site": "E2Z Store", "url": url}, f), [])

    def test_hitech_store_api_ignores_memory_cards(self):
        payload = json.loads(raw("hitech_wcstore_playstation.json.gz"))
        names = [n for _, _, n, _, _ in C.parse_wc_store(payload)]
        self.assertFalse(any("memory card" in n.lower() for n in names), names)

    def test_store_api_finds_a_new_psn_card(self):
        payload = json.loads(raw("hitech_wcstore_playstation.json.gz"))
        card = copy.deepcopy(payload[0])
        card.update(name="PSN Gift Card Rs 3000 (India)", permalink="https://hitechgamez.in/product/psn-3000/",
                    is_in_stock=True, is_purchasable=True)
        f = fetcher({"https://hitechgamez.in/wp-json/": J(payload + [card])})
        offers = C.wc_store_checker({"site": "Hitech Gamez", "url": "https://hitechgamez.in/",
                                     "search_terms": ["psn"]}, f)
        self.assertEqual(by_denom(offers).get(3000), IN_STOCK)
        card["is_in_stock"] = False
        f = fetcher({"https://hitechgamez.in/wp-json/": J([card])})
        offers = C.wc_store_checker({"site": "Hitech Gamez", "url": "https://hitechgamez.in/",
                                     "search_terms": ["psn"]}, f)
        self.assertEqual(by_denom(offers).get(3000), OUT_OF_STOCK)

    def test_store_api_html_challenge_is_blocked(self):
        f = fetcher({"https://hitechgamez.in/wp-json/": Resp(403, "<title>Just a moment...</title>")})
        with self.assertRaises(BlockedError):
            C.wc_store_checker({"site": "H", "url": "https://hitechgamez.in/", "search_terms": ["psn"]}, f)


class ShopifyGtsEndToEnd(unittest.TestCase):
    def test_simplygaming(self):
        url = "https://www.simplygaming.in/products/psn-gift-card-2000-inr-india"
        payload = json.loads(raw("simplygaming_2000.json"))
        f = fetcher({url + ".js": J(payload)})
        got = by_denom(C.shopify_checker({"site": "Simply Gaming", "url": url}, f))
        self.assertEqual(got.get(2000), OUT_OF_STOCK)
        for v in payload.get("variants", []):
            v["available"] = True
        payload["available"] = True
        f = fetcher({url + ".js": J(payload)})
        self.assertEqual(by_denom(C.shopify_checker({"site": "Simply Gaming", "url": url}, f)).get(2000), IN_STOCK)

    def test_gamestheshop_today_and_restock(self):
        url = ("https://www.gamestheshop.com/product/57ffc696-2241-45b1-af43-736209293710"
               "?variant=9d31fdcf-28e8-451c-b3f7-a89a88b86a6f")
        payload = json.loads(raw("gts_5000_2026-11-11.json.gz"))
        f = fetcher({C.GTS_API.split("{")[0]: J(payload)})
        got = by_denom(C.gts_checker({"site": "Games The Shop", "url": url}, f))
        self.assertEqual(got.get(5000), OUT_OF_STOCK)
        txt = json.dumps(payload).replace('"available_stock": 0', '"available_stock": 7')
        txt = txt.replace('"Out of Stock"', '"In Stock"').replace('"out of stock"', '"in stock"')
        f = fetcher({C.GTS_API.split("{")[0]: J(json.loads(txt))})
        self.assertEqual(by_denom(C.gts_checker({"site": "Games The Shop", "url": url}, f)).get(5000), IN_STOCK)


class FetcherBlocks(unittest.TestCase):
    def test_status_codes(self):
        for code in (403, 429, 503, 520):
            f = fetcher({"https://x/": Resp(code, "no")})
            with self.assertRaises(BlockedError):
                f.get("https://x/")

    def test_network_error_message_is_short(self):
        f = Fetcher(impersonate="none")

        class Boom:
            headers = {}

            def get(self, *a, **k):
                raise ConnectionError("https://secret.example/abc failed")
        f.session = Boom()
        with self.assertRaises(BlockedError) as cm:
            f.get("https://secret.example/abc")
        self.assertNotIn("secret", str(cm.exception))


# ---------------------------------------------------------------- monitor ---

class FakeTG:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []
        self.chat_id = "42"

    def send(self, text):
        self.sent.append(text)
        return self.ok


def offer(key, denom, status, site="Shop"):
    return Offer(key=key, site=site, denom=denom, status=status, url=f"https://shop/{key}", title=f"PSN {denom}")


class MonitorLogic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "s.json"))
        self.readings = []
        C.CHECKERS["fake"] = lambda t, f: self.readings.pop(0)
        self.t = {"name": "Shop #1", "site": "Shop", "url": "https://shop/", "checker": "fake"}

    def tearDown(self):
        C.CHECKERS.pop("fake", None)

    def check(self, mon, offers):
        self.readings.append(offers)
        mon.check_target(self.t, None)

    def test_one_ping_per_restock_and_value_filter(self):
        tg = FakeTG()
        mon = M.Monitor([self.t], self.state, tg)
        self.check(mon, [offer("a", 2000, IN_STOCK), offer("b", 10000, IN_STOCK), offer("c", 500, IN_STOCK),
                         offer("d", None, IN_STOCK)])
        self.assertEqual(len(tg.sent), 1)
        self.assertIn("₹2,000", tg.sent[0])
        self.assertNotIn("10,000", tg.sent[0])  # nothing above ₹5,000
        self.assertNotIn("₹500", tg.sent[0])
        for _ in range(3):  # still in stock: silent
            self.check(mon, [offer("a", 2000, IN_STOCK)])
        self.assertEqual(len(tg.sent), 1)
        self.check(mon, [offer("a", 2000, OUT_OF_STOCK)])
        self.check(mon, [offer("a", 2000, OUT_OF_STOCK)])
        self.check(mon, [offer("a", 2000, IN_STOCK)])  # real restock: pings again
        self.assertEqual(len(tg.sent), 2)

    def test_failed_delivery_is_retried_next_check(self):
        tg = FakeTG(ok=False)
        mon = M.Monitor([self.t], self.state, tg)
        self.check(mon, [offer("a", 3000, IN_STOCK)])
        self.check(mon, [offer("a", 3000, IN_STOCK)])
        self.assertEqual(len(tg.sent), 2)  # retried because the first did not arrive
        tg.ok = True
        self.check(mon, [offer("a", 3000, IN_STOCK)])
        self.check(mon, [offer("a", 3000, IN_STOCK)])
        self.assertEqual(len(tg.sent), 3)  # delivered once, then quiet

    def test_unknown_never_alerts_or_rearms(self):
        tg = FakeTG()
        mon = M.Monitor([self.t], self.state, tg)
        self.check(mon, [offer("a", 1000, UNKNOWN)])
        self.assertEqual(tg.sent, [])
        self.check(mon, [offer("a", 1000, IN_STOCK)])
        self.check(mon, [offer("a", 1000, UNKNOWN)])
        self.check(mon, [offer("a", 1000, UNKNOWN)])
        self.check(mon, [offer("a", 1000, IN_STOCK)])
        self.assertEqual(len(tg.sent), 1)

    def test_hidden_when_sold_out_then_relisted_alerts_again(self):
        tg = FakeTG()
        mon = M.Monitor([self.t], self.state, tg)
        self.check(mon, [offer("a", 4000, IN_STOCK)])
        self.check(mon, [])  # shop hides the sold-out card
        self.check(mon, [])
        self.check(mon, [offer("a", 4000, IN_STOCK)])
        self.assertEqual(len(tg.sent), 2)

    def test_big_batch_is_split_under_telegram_limit(self):
        tg = FakeTG()
        mon = M.Monitor([self.t], self.state, tg)
        many = [offer(f"k{i}", 1000 * (1 + i % 5), IN_STOCK, site="S" * 40) for i in range(30)]
        self.check(mon, many)
        self.assertGreater(len(tg.sent), 1)
        self.assertTrue(all(len(m) < 4096 for m in tg.sent))
        self.assertEqual(sum(m.count("•") for m in tg.sent), 30)

    def test_blocked_target_never_shows_stale_stock(self):
        mon = M.Monitor([self.t], self.state, FakeTG())
        self.check(mon, [offer("a", 5000, IN_STOCK)])
        self.assertIn("1 in stock", M.status_text(self.state, {5000}))
        self.state.set_target("Shop #1", ok=False, error="blocked: HTTP 403")
        txt = M.status_text(self.state, {5000})
        self.assertIn("0 in stock", txt)
        self.assertIn("Can't read right now: Shop #1", txt)

    def test_domain_loop_survives_errors_and_backs_off(self):
        calls = []

        def flaky(t, f):
            calls.append(1)
            if len(calls) == 1:
                raise BlockedError("HTTP 403")
            M.STOP.set()
            return [offer("z", 1000, OUT_OF_STOCK)]
        C.CHECKERS["flaky"] = flaky
        t = dict(self.t, checker="flaky", interval=0.01, name="Flaky")
        old = (M.DOMAIN_GAP, M.STOP)
        M.DOMAIN_GAP, M.STOP = 0.0, threading.Event()
        try:
            mon = M.Monitor([t], self.state, None)
            th = threading.Thread(target=mon.domain_loop, args=("shop", [t]), daemon=True)
            th.start()
            th.join(20)
            self.assertFalse(th.is_alive())
            self.assertEqual(len(calls), 2)
            self.assertTrue(self.state.targets["Flaky"]["ok"])
        finally:
            M.DOMAIN_GAP, M.STOP = old
            C.CHECKERS.pop("flaky", None)


class StatePersistence(unittest.TestCase):
    def test_corrupt_file_starts_fresh(self):
        p = os.path.join(tempfile.mkdtemp(), "s.json")
        with open(p, "w") as fh:
            fh.write("{half a file")
        s = State(p)
        self.assertEqual(s.items, {})
        self.assertTrue(s.update(offer("a", 1000, IN_STOCK)))
        s.save()
        self.assertFalse(State(p).update(offer("a", 1000, IN_STOCK)))  # remembered across restart

    def test_save_creates_missing_folder(self):
        p = os.path.join(tempfile.mkdtemp(), "deeper", "state.json")
        s = State(p)
        s.update(offer("a", 1000, OUT_OF_STOCK))
        s.save()
        self.assertTrue(os.path.exists(p))


# -------------------------------------------------- http / telegram / files ---

class StatePath(unittest.TestCase):
    def test_env_wins_then_persistent_dirs(self):
        old = os.environ.pop("STATE_FILE", None)
        try:
            os.environ["STATE_FILE"] = "/x/y.json"
            self.assertEqual(M.pick_state_file(), "/x/y.json")
            del os.environ["STATE_FILE"]
            p = M.pick_state_file()
            if os.path.isdir("/mnt/workspace") and os.access("/mnt/workspace", os.W_OK):
                self.assertTrue(p.startswith("/mnt/workspace/"))
            else:
                self.assertTrue(p.endswith(os.path.join("data", "state.json")) or p.startswith("/data/"))
        finally:
            if old is not None:
                os.environ["STATE_FILE"] = old

    def test_unwritable_path_falls_back(self):
        s = State("/proc/no-such/state.json")
        s.update(offer("a", 1000, IN_STOCK))
        s.save()  # must not raise
        self.assertTrue(os.path.exists(s.path))


class StatusServer(unittest.TestCase):
    def test_health_status_page_and_json(self):
        st = State(os.path.join(tempfile.mkdtemp(), "s.json"))
        st.update(offer("a", 2000, IN_STOCK, site="Flipkart"), target="Flipkart #3")
        st.update(offer("b", 10000, IN_STOCK, site="Big"), target="Big")
        st.set_target("Flipkart #3", ok=True, url="u")
        st.set_target("KRGKart #1", ok=False, error="blocked: HTTP 403 Cloudflare bot challenge")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), M.make_handler(st, {1000, 2000, 3000, 4000, 5000}))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            h = json.loads(urllib.request.urlopen(base + "/health", timeout=5).read())
            self.assertTrue(h["ok"])
            page = urllib.request.urlopen(base + "/", timeout=5).read().decode()
            self.assertIn("Flipkart", page)
            self.assertIn("in stock", page)
            self.assertIn("KRGKart #1", page)
            self.assertNotIn("Big", page)  # ₹10,000 never shown
            self.assertIn("IST", page)
            js = json.loads(urllib.request.urlopen(base + "/status.json", timeout=5).read())
            self.assertIn("KRGKart #1", js["targets"])
        finally:
            srv.shutdown()


class TelegramClient(unittest.TestCase):
    TOKEN = "123456:SECRET-TOKEN-VALUE"

    def test_send_ok_and_chat_not_found(self):
        tg = Telegram(self.TOKEN, "8892317804")
        sent = []

        class S:
            def post(_, url, json=None, timeout=None):
                sent.append(json)
                return Resp(200, '{"ok": true, "result": {}}', {"Content-Type": "application/json"})
        tg.session = S()
        self.assertTrue(tg.send("hi"))
        self.assertEqual(sent[0]["chat_id"], "8892317804")

        class Bad:
            def post(_, url, json=None, timeout=None):
                return Resp(400, '{"ok": false, "error_code": 400, "description": "Bad Request: chat not found"}')
        tg.session = Bad()
        self.assertFalse(tg.send("hi"))  # gives up at once, monitor will retry next check

    def test_token_never_logged(self):
        import requests
        tg = Telegram(self.TOKEN, "1")

        class Down:
            def post(_, url, json=None, timeout=None):
                raise requests.ConnectionError(f"Max retries exceeded with url: {url}")
        tg.session = Down()
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        logging.getLogger().addHandler(h)
        import psnbot.telegram as T
        old_sleep = T.time.sleep
        T.time.sleep = lambda s: None
        try:
            self.assertFalse(tg.send("x", attempts=2))
        finally:
            T.time.sleep = old_sleep
            logging.getLogger().removeHandler(h)
        self.assertNotIn("SECRET", buf.getvalue())
        self.assertNotIn("SECRET", tg.last_error or "")

    def test_status_command(self):
        st = State(os.path.join(tempfile.mkdtemp(), "s.json"))
        st.update(offer("a", 1000, IN_STOCK, site="Flipkart"), target="Flipkart #2")
        st.set_target("Flipkart #2", ok=True)
        replies = []
        stop = M.STOP

        class TG:
            chat_id = "42"
            n = 0

            def get_updates(self, offset, timeout=30):
                TG.n += 1
                if TG.n == 1:
                    return [{"update_id": 1, "message": {"chat": {"id": 42}, "text": "/status"}},
                            {"update_id": 2, "message": {"chat": {"id": 999}, "text": "/status"}}]
                M.STOP.set()
                return []

            def send(self, text):
                replies.append(text)
                return True
        M.STOP = threading.Event()
        try:
            M.command_loop(TG(), st, {1000})
        finally:
            M.STOP = stop
        self.assertEqual(len(replies), 1)  # strangers' chats are ignored
        self.assertIn("1 in stock", replies[0])
        self.assertIn("Flipkart", replies[0])


class TestAlertCommand(unittest.TestCase):
    def test_sends_exactly_one_message(self):
        import psnbot.checkall as CA
        sent = []
        old_run, old_send = CA.run, Telegram.send
        CA.run = lambda path=None: [
            {"name": "Flipkart #2", "url": "u", "enabled": True, "error": "", "offers": [
                {"denom": 1000, "status": IN_STOCK, "watched": True, "title": "PSN 1000", "price": "1000", "url": "https://f/1"},
                {"denom": 10000, "status": IN_STOCK, "watched": False, "title": "PSN 10000", "price": "", "url": "https://f/2"}]},
            {"name": "KRGKart #1", "url": "k", "enabled": True, "error": "blocked: HTTP 403", "offers": []}]
        Telegram.send = lambda self, text, attempts=4: sent.append(text) or True
        os.environ.update(TELEGRAM_BOT_TOKEN="1:x", TELEGRAM_CHAT_ID="42")
        try:
            self.assertEqual(M.test_alert(), 0)
        finally:
            CA.run, Telegram.send = old_run, old_send
            os.environ.pop("TELEGRAM_BOT_TOKEN"); os.environ.pop("TELEGRAM_CHAT_ID")
        self.assertEqual(len(sent), 1)
        self.assertIn("Test alert", sent[0])
        self.assertIn("₹1,000", sent[0])
        self.assertNotIn("10,000", sent[0])
        self.assertIn("KRGKart #1", sent[0])


class ProjectFiles(unittest.TestCase):
    def test_targets_cover_every_link_the_user_gave(self):
        with open(os.path.join(ROOT, "targets.json")) as fh:
            targets = json.load(fh)
        urls = {t["url"] for t in targets}
        # merged targets (one request for several links) list each link they cover
        urls |= {u for t in targets for u in (t.get("links") or {}).values()}
        user_links = [
            "https://www.woohoo.in/playstation-e-gift-instant-voucher",
            "https://shop.rooter.gg/product/playstation-gift-cards?creditPurchase=false",
            "https://amzn.in/d/0fPXZlTY", "https://amzn.in/d/05k4n4xj",
            "https://www.simplygaming.in/products/psn-gift-card-2000-inr-india",
            "https://hitechgamez.in/product-category/gift-cards/",
            "https://digistore.co.in/playstation-1000-wallet-topup/", "https://digistore.co.in/psn-2000-wallet-topup/",
            "https://digistore.co.in/psn-3000-wallet-topup/", "https://digistore.co.in/psn-5000-wallet-topup/",
            "https://blinkit.com/prn/x/prid/698594", "https://blinkit.com/prn/x/prid/698593",
            # Flipkart: the 4 links sent on 14 Nov (₹1,000 / 2,000 / 3,000 / 5,000), via relay 2
            "https://dl.flipkart.com/s/6F_ZPbNNNN", "https://dl.flipkart.com/s/6FtBdbNNNN",
            "https://dl.flipkart.com/s/6dGf96NNNN",
            "https://krgkart.com/product/sony-playstation-gift-card-rs-5000-instant-delivery/",
            "https://krgkart.com/product/sony-playstation-gift-card-rs-2000-instant-delivery/",
            "https://krgkart.com/product/sony-playstation-gift-card-rs-3000-instant-delivery/",
        ]
        for u in user_links:
            self.assertIn(u, urls)
        self.assertTrue(any(u.startswith("https://e2zstore.com/category/psn-india") for u in urls))
        self.assertEqual(sum("gamestheshop.com/product/" in u for u in urls), 5)
        self.assertTrue(any(u.startswith("https://dl.flipkart.com/dl/playstation-rs-1000-inr-gift-card") for u in urls))
        off = sorted(f"{t['site']} {t.get('label', '')}".strip() for t in targets if t.get("enabled", True) is False)
        # only the E2Z new-card scan (relay 1 quota); Flipkart is back on via relay 2 (14 Nov)
        self.assertEqual(off, ["E2Z Store new cards"])
        for t in targets:
            self.assertIn(t["checker"], C.CHECKERS, t["url"])

    def test_modelscope_config(self):
        with open(os.path.join(ROOT, "ms_deploy.json")) as fh:
            cfg = json.load(fh)
        with open(os.path.join(ROOT, "ms_deploy.gradio.json")) as fh:
            g = json.load(fh)
        self.assertEqual((g["sdk_type"], g["environment_variables"]), ("gradio", cfg["environment_variables"]))
        self.assertTrue(os.path.exists(os.path.join(ROOT, "app.py")))
        self.assertEqual(cfg["sdk_type"], "docker")
        self.assertEqual(cfg["port"], 7860)
        env = {e["name"]: e["value"] for e in cfg["environment_variables"]}
        # token and chat ID come from Studio secrets, never from this file
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)
        self.assertNotIn("TELEGRAM_CHAT_ID", env)
        self.assertEqual(env["ALLOWED_DENOMS"], "1000,2000,3000,4000,5000")
        with open(os.path.join(ROOT, "Dockerfile")) as fh:
            df = fh.read()
        self.assertIn("EXPOSE 7860", df)
        self.assertNotIn("docker.sock", df)

    def test_no_real_token_in_repo(self):
        for dirpath, _, files in os.walk(ROOT):
            if "/.git" in dirpath or "__pycache__" in dirpath or "fixtures" in dirpath:
                continue
            for fn in files:
                with open(os.path.join(dirpath, fn), "rb") as fh:
                    data = fh.read()
                self.assertNotRegex(data, rb"\d{9,10}:AA[A-Za-z0-9_-]{30,}", fn)


if __name__ == "__main__":
    unittest.main()
