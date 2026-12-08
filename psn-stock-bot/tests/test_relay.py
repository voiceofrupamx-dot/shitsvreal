"""Cloudflare relay routing, the daily request budget, several Telegram
recipients, and Flipkart switched off. No network is used."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from psnbot import checkers as C  # noqa: E402
from psnbot import main as M  # noqa: E402
from psnbot import telegram as T  # noqa: E402
from psnbot.common import (IN_STOCK, OUT_OF_STOCK, RELAY2_HOSTS, BlockedError, Fetcher, Offer, Relay,  # noqa: E402
                           relay_host_ok, relay_id)
from psnbot.state import State  # noqa: E402
from test_app import J, FakeSession, Resp, by_denom, raw  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
RELAY = "https://psn-relay.example.workers.dev"
E2Z_IDS = {"1000": 8673, "2000": 8590, "3000": 8626, "4000": 8677, "5000": 383915}


def relay_fetcher(routes, relay=None, name="t"):
    """A real Fetcher in relay mode. `routes` are keyed by the TARGET url the
    relay is asked for; the fake session checks the relay call itself."""
    relay = relay or Relay(RELAY, "k3y", budget=95000)
    seen = []

    class RelaySession(FakeSession):
        def get(self, url, headers=None, timeout=None, allow_redirects=True):
            assert url.startswith(RELAY + "/?url="), url
            assert headers["X-Relay-Key"] == "k3y"
            assert "Mozilla" in headers["User-Agent"]
            assert allow_redirects is False  # the Worker follows redirects itself
            q = parse_qs(urlparse(url).query)
            seen.append((q["url"][0], q.get("redirect", [""])[0]))
            return FakeSession.get(self, q["url"][0], headers, timeout, allow_redirects)

    f = Fetcher(impersonate="none", relay=relay, name=name)
    f.session = RelaySession(routes)
    f.reset = lambda: None
    return f, relay, seen


class RelayRouting(unittest.TestCase):
    def test_host_allowlist_matches_worker(self):
        for ok in ("https://www.woohoo.in/x", "https://e2zstore.com/wp-json/", "https://www.amazon.in/gp/aw/d/B0",
                   "https://amzn.in/d/abc"):
            self.assertTrue(relay_host_ok(ok), ok)
        for bad in ("http://www.woohoo.in/", "https://evilwoohoo.in/", "https://woohoo.in.evil.com/",
                    "https://www.flipkart.com/", "https://example.com/?u=woohoo.in"):
            self.assertFalse(relay_host_ok(bad), bad)
        worker = open(os.path.join(ROOT, "worker", "relay.js")).read()
        self.assertIn('const ALLOW = ["woohoo.in", "e2zstore.com", "amazon.in", "amzn.in"]', worker)
        self.assertIn("x-relay-key", worker)
        self.assertNotIn("RELAY_KEY =", worker)  # the key is a Worker secret, never in code

    def test_e2z_reads_through_relay_and_counts(self):
        payload = json.loads(raw("e2z_storeapi_ids_2026-11-11.json.gz"))
        f, relay, seen = relay_fetcher({"https://e2zstore.com/wp-json/wc/store/v1/products?": J(payload)},
                                       name="E2Z Store ₹1000–5000")
        t = {"site": "E2Z Store", "url": "https://e2zstore.com/category/psn-india/", "products": E2Z_IDS}
        offers = C.CHECKERS["wc_store_ids"](t, f)
        self.assertEqual(len(seen), 1)
        self.assertIn("include=8673,8590,8626,8677,383915", seen[0][0])
        self.assertEqual(by_denom(offers), {d: OUT_OF_STOCK for d in (1000, 2000, 3000, 4000, 5000)})
        self.assertEqual(relay.used_today(), 1)
        self.assertEqual(relay.snapshot()["by_target"], {"E2Z Store ₹1000–5000": 1})

    def test_amazon_short_link_resolves_through_relay_without_following(self):
        f, relay, seen = relay_fetcher({
            "https://amzn.in/d/xyz": Resp(301, "", {"Location": "https://www.amazon.in/dp/B093QF35KZ?ref=x"}),
            "https://www.amazon.in/gp/aw/d/B093QF35KZ": Resp(200, "<html>captcha</html>")})
        ck = C.AmazonChecker()
        asin = ck._resolve("https://amzn.in/d/xyz", f)
        self.assertEqual(asin, "B093QF35KZ")
        self.assertEqual(seen[0], ("https://amzn.in/d/xyz", "manual"))

    def test_store_block_through_relay_is_blocked_never_stock(self):
        f, relay, _ = relay_fetcher({"https://e2zstore.com/": Resp(403, "<title>Just a moment...</title>")})
        with self.assertRaises(BlockedError):
            f.get("https://e2zstore.com/wp-json/wc/store/v1/products?include=1")
        self.assertEqual(relay.used_today(), 1)  # a blocked call still counts against the quota

    def test_worker_refusal_is_blocked_with_clear_reason(self):
        f, relay, _ = relay_fetcher({"https://www.woohoo.in/": Resp(401, "bad relay key",
                                                                     {"x-relay-error": "bad relay key"})})
        with self.assertRaises(BlockedError) as cm:
            f.get("https://www.woohoo.in/x")
        self.assertIn("RELAY_KEY", str(cm.exception))
        self.assertIn("RELAY_KEY", relay.last_error)

    def test_cloudflare_daily_limit_page_is_blocked(self):
        f, relay, _ = relay_fetcher({"https://www.woohoo.in/": Resp(429, "error code: 1027")})
        with self.assertRaises(BlockedError):
            f.get("https://www.woohoo.in/x")

    def test_relay_refuses_hosts_off_the_list_without_calling(self):
        f, relay, seen = relay_fetcher({})
        with self.assertRaises(BlockedError):
            f.get("https://www.flipkart.com/x")
        self.assertEqual(seen, [])
        self.assertEqual(relay.used_today(), 0)

    def test_key_never_in_the_relay_url(self):
        r = Relay(RELAY + "/", "s3cret")
        self.assertNotIn("s3cret", r.wrap("https://www.woohoo.in/a?b=1&c=2"))
        self.assertEqual(r.wrap("https://amzn.in/d/x", False), RELAY + "/?url=https%3A%2F%2Famzn.in%2Fd%2Fx&redirect=manual")

    def test_from_env_needs_both(self):
        old = {k: os.environ.pop(k, None) for k in ("RELAY_URL", "RELAY_KEY")}
        try:
            os.environ["RELAY_URL"] = RELAY
            self.assertIsNone(Relay.from_env())
            os.environ["RELAY_KEY"] = " k "
            r = Relay.from_env()
            self.assertEqual((r.url, r.key), (RELAY, "k"))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class Budget(unittest.TestCase):
    def clock_at(self, hh, mm=0):
        return lambda: 1_794_355_200 + hh * 3600 + mm * 60  # a UTC midnight + offset

    def test_four_listings_at_4s_fit_under_budget(self):
        r = Relay(RELAY, "k", budget=95000, clock=self.clock_at(0))
        self.assertEqual(4 * 86400 // 4, 86400)
        self.assertLess(r.min_interval(4), 4.0)  # fresh day: the 4 s checks are untouched
        self.assertLess(86400, 95000)
        self.assertLess(95000, 100000)

    def test_overspend_stretches_the_gap(self):
        r = Relay(RELAY, "k", budget=95000, clock=self.clock_at(12))
        r.used = 90000  # half the day left, 5,000 calls left
        self.assertAlmostEqual(r.min_interval(4), 43200 * 4 / 5000, places=3)  # ~34.6 s

    def test_budget_spent_waits_for_utc_midnight(self):
        r = Relay(RELAY, "k", budget=100, clock=self.clock_at(23, 30))
        r.used = 100
        self.assertGreaterEqual(r.min_interval(4), 1800)

    def test_count_resets_on_a_new_utc_day_and_survives_restart(self):
        now = [1_794_355_200 + 3600]
        r = Relay(RELAY, "k", clock=lambda: now[0])
        for _ in range(5):
            r.count("Woohoo")
        snap = r.snapshot()
        r2 = Relay(RELAY, "k", clock=lambda: now[0])
        r2.load(snap)
        self.assertEqual(r2.used_today(), 5)
        now[0] += 86400
        self.assertEqual(r2.used_today(), 0)
        r3 = Relay(RELAY, "k", clock=lambda: now[0])
        r3.load(snap)  # yesterday's count is ignored
        self.assertEqual(r3.used_today(), 0)


class RelayFastLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "s.json"))
        self.old_stop = M.STOP
        M.STOP = threading.Event()

    def tearDown(self):
        M.STOP.set()
        M.STOP = self.old_stop
        C.CHECKERS.pop("rscript", None)

    def test_loop_uses_relay_fetcher_and_records_usage(self):
        got = []

        def ck(t, f):
            got.append(f.relay)
            f.relay.count(f.name)
            if len(got) >= 3:
                M.STOP.set()
            return [Offer(key="w:1000", site="Woohoo", denom=1000, status=OUT_OF_STOCK, url="https://w")]
        C.CHECKERS["rscript"] = ck
        relay = Relay(RELAY, "k", budget=95000)
        t = {"site": "Woohoo", "name": "Woohoo", "url": "https://www.woohoo.in/x", "checker": "rscript",
             "relay": True, "fast_interval": 0.02}
        mon = M.Monitor([t], self.state, None, relay)
        self.assertEqual(relay.listings, 1)
        th = threading.Thread(target=mon.fast_loop, args=(t,), daemon=True)
        th.start()
        th.join(5)
        self.assertTrue(all(r is relay for r in got))
        self.assertEqual(self.state.meta["relay"]["used"], 3)
        self.assertTrue(self.state.targets["Woohoo"]["relay"])
        self.assertIn("Cloudflare relay today", M.render_status_html(self.state, {1000}))

    def test_relay_listing_without_secrets_is_not_checked(self):
        C.CHECKERS["rscript"] = lambda t, f: self.fail("must not fetch directly")
        t = {"site": "Woohoo", "name": "Woohoo", "url": "https://www.woohoo.in/x", "checker": "rscript",
             "relay": True, "fast_interval": 0.02}
        mon = M.Monitor([t], self.state, None, None)
        mon.fast_loop(t)
        self.assertIn("RELAY_URL", self.state.targets["Woohoo"]["error"])

    def test_relay_listings_get_a_fast_loop_even_without_fast_flag(self):
        src = open(os.path.join(ROOT, "psnbot", "main.py")).read()
        self.assertIn('if (FAST_MODE and t.get("fast")) or t.get("relay"):', src)


class ShippedTargetsRelay(unittest.TestCase):
    def setUp(self):
        self.all = json.load(open(os.path.join(ROOT, "targets.json")))
        old = M.TARGETS_FILE
        M.TARGETS_FILE = os.path.join(ROOT, "targets.json")
        self.live = M.load_targets()
        M.TARGETS_FILE = old

    def test_flipkart_four_links_on_relay2_at_4s(self):
        fk = [t for t in self.live if t["site"] == "Flipkart"]
        self.assertEqual(len(fk), 4)
        self.assertEqual(sorted(t["denom"] for t in fk), [1000, 2000, 3000, 5000])
        for t in fk:
            self.assertEqual(relay_id(t), 2)
            self.assertEqual(t["fast_interval"], 4)
            self.assertTrue(relay_host_ok(t["url"], RELAY2_HOSTS))
            self.assertFalse(relay_host_ok(t["url"]))  # relay 1 would refuse it
        # 4 x 21,600 = 86,400 a day, under the second account's free 100,000
        self.assertEqual(sum(86400 / t["fast_interval"] for t in fk), 86400)

    def test_exactly_four_relay_listings_at_4s(self):
        rel = [t for t in self.live if relay_id(t) == 1]
        self.assertEqual(sorted(t["name"] for t in rel),
                         ["Amazon #1", "Amazon #2", "E2Z Store ₹1000–5000", "Woohoo"])
        for t in rel:
            self.assertEqual(t["fast_interval"], 4)
            self.assertTrue(relay_host_ok(t["url"]))
        self.assertLessEqual(sum(86400 / t["fast_interval"] for t in rel), 90000)
        self.assertEqual({t["asin"] for t in rel if t["site"] == "Amazon"}, {"B093QF35KZ", "B07K6RYVJ5"})

    def test_e2z_new_card_scan_is_off_and_krgkart_not_relayed(self):
        e2z_new = [t for t in self.all if t["site"] == "E2Z Store" and t.get("label") == "new cards"][0]
        self.assertIs(e2z_new["enabled"], False)
        self.assertFalse([t for t in self.all if t["site"] == "KRGKart" and t.get("relay")])


class ChatIds(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(T.parse_chat_ids("8892317804, 123,,456 ,123"), ["8892317804", "123", "456"])
        self.assertEqual(T.parse_chat_ids("67,67,67"), ["67"])
        self.assertEqual(T.parse_chat_ids(" , "), [])
        self.assertEqual(T.parse_chat_ids("-100123"), ["-100123"])
        tg = T.Telegram("tok", "1, 2")
        self.assertEqual((tg.chat_ids, tg.chat_id), (["1", "2"], "1"))


class FakeCallTG(T.Telegram):
    """Real Telegram class; only the HTTP call is faked."""

    def __init__(self, chats, bad=()):
        super().__init__("tok", chats)
        self.bad = set(bad)
        self.delivered = []

    def _call(self, method, http_timeout=None, **params):
        if params["chat_id"] in self.bad:
            raise RuntimeError("Telegram error: Bad Request: chat not found")
        self.delivered.append(params["chat_id"])
        return {}

    def warm(self):
        return 0.0


class MultiRecipient(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "s.json"))
        self.old = (M.STOP, M.Notifier.RETRY_GAPS)
        M.STOP = threading.Event()
        M.Notifier.RETRY_GAPS = (0.2, 0.2, 0.2)

    def tearDown(self):
        M.STOP.set()
        M.STOP, M.Notifier.RETRY_GAPS = self.old

    def stock(self, key="w:2000", status=IN_STOCK):
        o = Offer(key=key, site="Woohoo", denom=2000, status=status, url="https://w/2000")
        self.state.update(o)
        return o

    def test_send_reaches_everyone_and_bad_chat_does_not_block(self):
        tg = FakeCallTG("1,2,3", bad={"2"})
        res = tg.send_each("hi", attempts=2, max_wait=0)
        self.assertEqual(res, {"1": True, "2": False, "3": True})
        self.assertEqual(tg.delivered, ["1", "3"])
        self.assertFalse(tg.send("hi", attempts=1, max_wait=0))  # not everyone got it

    def test_failed_recipient_retried_alone_while_in_stock(self):
        tg = FakeCallTG("1,2,3", bad={"2"})
        n = M.Notifier(tg, self.state, warm_every=999).start()
        o = self.stock()
        n.submit([o], {})
        time.sleep(0.15)
        self.assertEqual(tg.delivered, ["1", "3"])
        tg.bad.clear()  # chat 2 presses Start
        time.sleep(0.5)
        self.assertEqual(tg.delivered, ["1", "3", "2"])  # only 2 again, nobody pinged twice

    def test_no_retry_after_it_sold_out(self):
        tg = FakeCallTG("1,2", bad={"2"})
        n = M.Notifier(tg, self.state, warm_every=999).start()
        o = self.stock()
        n.submit([o], {})
        time.sleep(0.1)
        self.stock(status=OUT_OF_STOCK)
        tg.bad.clear()
        time.sleep(0.5)
        self.assertEqual(tg.delivered, ["1"])

    def test_nobody_got_it_rearms_for_next_check(self):
        tg = FakeCallTG("1,2", bad={"1", "2"})
        n = M.Notifier(tg, self.state, warm_every=999).start()
        o = self.stock()
        self.state.items[o.key]["armed"] = False
        n.submit([o], {})
        time.sleep(0.2)
        self.assertTrue(self.state.items[o.key]["armed"])
        self.assertEqual(n.retries, [])

    def test_status_answers_only_listed_chats_and_only_the_asker(self):
        tg = FakeCallTG("1,2")
        updates = [{"update_id": 1, "message": {"chat": {"id": 2}, "text": "/status"}},
                   {"update_id": 2, "message": {"chat": {"id": 99}, "text": "/status"}}]

        def get_updates(offset=None, timeout=0):
            if updates:
                out = list(updates)
                updates.clear()
                return out
            M.STOP.set()
            return []
        tg.get_updates = get_updates
        M.command_loop(tg, self.state, {2000})
        self.assertEqual(tg.delivered, ["2"])

    def test_status_page_shows_recipient_count(self):
        self.state.set_meta("recipients", 3)
        self.assertIn("Alerts go to 3 Telegram chats", M.render_status_html(self.state, {1000}))


if __name__ == "__main__":
    unittest.main()
