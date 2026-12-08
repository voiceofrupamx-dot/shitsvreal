"""Second Cloudflare relay (RELAY2_URL / RELAY2_KEY): a Worker on another
Cloudflare account, with its own free 100,000 requests a day, used only for
Flipkart. Everything else keeps the first relay or goes direct."""
import json
import os
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from psnbot import checkers as C  # noqa: E402
from psnbot import main as M  # noqa: E402
from psnbot.common import (IN_STOCK, OUT_OF_STOCK, RELAY2_HOSTS, BlockedError, Fetcher, Offer,  # noqa: E402
                           Relay, relay_host_ok, relay_id)
from psnbot.state import State  # noqa: E402
from test_app import FakeSession, Resp, raw  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
R1 = "https://psn-relay.example.workers.dev"
R2 = "https://psn-relay2.example2.workers.dev"
WWW_1000 = "https://www.flipkart.com/playstation-rs-1000-inr-gift-card/p/itm3d59225ae5e13?pid=DGVH9SWYDRPHZ2GW"


def relay2(**kw):
    return Relay(R2, "k2", hosts=RELAY2_HOSTS, label="Cloudflare relay 2 (Flipkart)", env="RELAY2", **kw)


def relay2_fetcher(routes, relay=None, name="Flipkart #1"):
    relay = relay or relay2(budget=95000)
    seen = []

    class S(FakeSession):
        def get(self, url, headers=None, timeout=None, allow_redirects=True):
            assert url.startswith(R2 + "/?url="), url  # never the first relay, never direct
            assert headers["X-Relay-Key"] == "k2"
            assert allow_redirects is False
            q = parse_qs(urlparse(url).query)
            seen.append((q["url"][0], q.get("redirect", [""])[0]))
            return FakeSession.get(self, q["url"][0], headers, timeout, allow_redirects)

    f = Fetcher(impersonate="none", relay=relay, name=name)
    f.session = S(routes)
    f.reset = lambda: None
    return f, relay, seen


class EnvOff:
    KEYS = ("RELAY_URL", "RELAY_KEY", "RELAY2_URL", "RELAY2_KEY", "RELAY2_DAILY_BUDGET")

    def __enter__(self):
        self.old = {k: os.environ.pop(k, None) for k in self.KEYS}
        return self

    def __exit__(self, *a):
        for k, v in self.old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


class Relay2Config(unittest.TestCase):
    def test_relay_id_reads_targets_json(self):
        self.assertEqual(relay_id({"relay": True}), 1)
        self.assertEqual(relay_id({"relay": 1}), 1)
        self.assertEqual(relay_id({"relay": 2}), 2)
        self.assertIsNone(relay_id({}))
        self.assertIsNone(relay_id({"relay": False}))

    def test_from_env_2_reads_its_own_secrets(self):
        with EnvOff():
            os.environ["RELAY_URL"], os.environ["RELAY_KEY"] = R1, "k1"
            self.assertIsNone(Relay.from_env(2))  # relay 1's secrets don't turn on relay 2
            os.environ["RELAY2_URL"] = R2 + "/"
            self.assertIsNone(Relay.from_env(2))
            os.environ["RELAY2_KEY"] = " k2 "
            r = Relay.from_env(2)
            self.assertEqual((r.url, r.key, r.env), (R2, "k2", "RELAY2"))
            self.assertEqual(r.hosts, ("flipkart.com",))
            self.assertEqual(Relay.from_env(1).url, R1)

    def test_relay2_budget_has_its_own_env(self):
        with EnvOff():
            os.environ["RELAY2_URL"], os.environ["RELAY2_KEY"] = R2, "k2"
            os.environ["RELAY2_DAILY_BUDGET"] = "90000"
            self.assertEqual(Relay.from_env(2).budget, 90000)

    def test_allowlists_match_both_workers(self):
        for ok in ("https://dl.flipkart.com/s/6dGf96NNNN", "https://www.flipkart.com/x/p/itm1?pid=A"):
            self.assertTrue(relay_host_ok(ok, RELAY2_HOSTS), ok)
            self.assertFalse(relay_host_ok(ok), ok)  # relay 1 stays without Flipkart
        for bad in ("http://www.flipkart.com/", "https://evilflipkart.com/", "https://flipkart.com.evil.io/",
                    "https://www.amazon.in/", "https://www.woohoo.in/"):
            self.assertFalse(relay_host_ok(bad, RELAY2_HOSTS), bad)
        w2 = open(os.path.join(ROOT, "worker", "relay_flipkart.js")).read()
        self.assertIn('const ALLOW = ["flipkart.com"];', w2)
        self.assertIn("x-relay-key", w2)
        self.assertNotIn("RELAY_KEY =", w2)  # key is a Worker secret, never in code
        self.assertIn('main = "relay_flipkart.js"', open(os.path.join(ROOT, "worker", "wrangler2.toml")).read())


class Relay2Fetch(unittest.TestCase):
    def setUp(self):
        C._CANON.clear()

    def test_flipkart_short_link_and_page_go_through_relay2(self):
        short = "https://dl.flipkart.com/s/6F_ZPbNNNN"
        dl = ("https://dl.flipkart.com/dl/playstation-rs-1000-inr-gift-card/p/itm3d59225ae5e13"
              "?pid=DGVH9SWYDRPHZ2GW&lid=X")
        f, relay, seen = relay2_fetcher({short: Resp(301, "", {"Location": dl}),
                                         WWW_1000: Resp(200, raw("flipkart_1000_instock_2026-11-11.html.gz"))})
        (o,) = C.jsonld_checker({"site": "Flipkart", "url": short, "denom": 1000}, f)
        self.assertEqual(o.status, IN_STOCK)
        self.assertEqual(seen, [(short, "manual"), (WWW_1000, "")])
        self.assertEqual(relay.used_today(), 2)
        # the short link is resolved once; later checks are one request each
        C.jsonld_checker({"site": "Flipkart", "url": short, "denom": 1000}, f)
        self.assertEqual(relay.used_today(), 3)

    def test_short_link_is_resolved_without_accept_language(self):
        short = "https://dl.flipkart.com/s/6dGf96NNNN"
        sent = []
        f, relay, _ = relay2_fetcher({short: lambda u: Resp(301, "", {"Location": WWW_1000})})
        orig = f.session.get

        def spy(url, headers=None, **kw):
            sent.append(dict(headers or {}))
            return orig(url, headers, **kw)
        f.session.get = spy
        C.flipkart_canonical(short, f)
        self.assertIn("Accept-Language", sent[0])
        self.assertIsNone(sent[0]["Accept-Language"])  # None = header dropped by the HTTP client

    def test_flipkart_429_through_relay2_is_blocked_never_stock(self):
        f, relay, _ = relay2_fetcher({"https://www.flipkart.com/": Resp(429, "Too Many Requests")})
        with self.assertRaises(BlockedError):
            C.jsonld_checker({"site": "Flipkart", "url": WWW_1000, "denom": 1000}, f)
        self.assertEqual(relay.used_today(), 1)

    def test_relay2_refuses_other_stores_without_calling(self):
        f, relay, seen = relay2_fetcher({})
        for u in ("https://www.amazon.in/dp/B0", "https://www.woohoo.in/x"):
            with self.assertRaises(BlockedError) as cm:
                f.get(u)
            self.assertIn("flipkart.com", str(cm.exception))
        self.assertEqual((seen, relay.used_today()), ([], 0))

    def test_bad_key_names_relay2_secret(self):
        f, relay, _ = relay2_fetcher({"https://www.flipkart.com/": Resp(401, "bad relay key",
                                                                        {"x-relay-error": "bad relay key"})})
        with self.assertRaises(BlockedError) as cm:
            f.get(WWW_1000)
        self.assertIn("RELAY2_KEY", str(cm.exception))


class Relay2Monitor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "s.json"))
        self.old_stop = M.STOP
        M.STOP = threading.Event()

    def tearDown(self):
        M.STOP.set()
        M.STOP = self.old_stop
        C.CHECKERS.pop("r2script", None)

    def targets(self):
        return [{"site": "Woohoo", "name": "Woohoo", "url": "https://www.woohoo.in/x", "checker": "r2script",
                 "relay": True, "fast_interval": 0.02},
                {"site": "Flipkart", "name": "Flipkart #1", "url": WWW_1000, "checker": "r2script",
                 "relay": 2, "fast_interval": 0.02}]

    def test_each_listing_uses_its_own_relay_and_quota(self):
        got = {}

        def ck(t, f):
            got.setdefault(t["name"], []).append(f.relay)
            f.relay.count(f.name)
            if all(len(v) >= 3 for v in got.values()) and len(got) == 2:
                M.STOP.set()
            return [Offer(key=t["name"], site=t["site"], denom=1000, status=OUT_OF_STOCK, url=t["url"])]
        C.CHECKERS["r2script"] = ck
        r1, r2 = Relay(R1, "k1", budget=95000), relay2(budget=95000)
        ts = self.targets()
        mon = M.Monitor(ts, self.state, None, r1, r2)
        self.assertEqual((r1.listings, r2.listings), (1, 1))
        ths = [threading.Thread(target=mon.fast_loop, args=(t,), daemon=True) for t in ts]
        for th in ths:
            th.start()
        for th in ths:
            th.join(5)
        self.assertTrue(all(r is r1 for r in got["Woohoo"]))
        self.assertTrue(all(r is r2 for r in got["Flipkart #1"]))
        self.assertEqual(set(self.state.meta["relay"]["by_target"]), {"Woohoo"})
        self.assertEqual(set(self.state.meta["relay2"]["by_target"]), {"Flipkart #1"})
        self.assertEqual(self.state.targets["Flipkart #1"]["relay"], 2)
        page = M.render_status_html(self.state, {1000})
        self.assertIn("Cloudflare relay today", page)
        self.assertIn("Cloudflare relay 2 (Flipkart) today", page)
        self.assertIn("Cloudflare relay 2</td>", page)

    def test_flipkart_without_relay2_secrets_is_not_checked(self):
        C.CHECKERS["r2script"] = lambda t, f: self.fail("must not fetch Flipkart directly or via relay 1")
        t = self.targets()[1]
        mon = M.Monitor([t], self.state, None, Relay(R1, "k1"), None)
        mon.fast_loop(t)
        self.assertIn("RELAY2_URL", self.state.targets["Flipkart #1"]["error"])

    def test_relay2_near_its_limit_slows_only_flipkart(self):
        clock = lambda: 1_794_355_200 + 12 * 3600  # noqa: E731  midday UTC
        r1, r2 = Relay(R1, "k1", budget=95000, clock=clock), relay2(budget=95000, clock=clock)
        r2.used = 90000
        self.assertGreater(r2.min_interval(4), 30)  # Flipkart stretched to ~35 s
        self.assertLess(r1.min_interval(4), 4.0)    # Woohoo / E2Z / Amazon untouched

    def test_quota_counts_survive_restart_separately(self):
        r2 = relay2()
        for _ in range(7):
            r2.count("Flipkart #2")
        self.state.set_meta("relay2", r2.snapshot())
        n1, n2 = Relay(R1, "k1"), relay2()
        M.Monitor(self.targets(), self.state, None, n1, n2)
        self.assertEqual((n1.used_today(), n2.used_today()), (0, 7))


if __name__ == "__main__":
    unittest.main()
