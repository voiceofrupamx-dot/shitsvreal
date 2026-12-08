"""Offline tests against real pages saved on 9 and 11 Nov 2026, plus in-stock
variants made by flipping the stock fields where no real in-stock page existed.
Run: python -m unittest discover -s tests -v
"""
import copy
import gzip
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from psnbot.checkers import (parse_amazon, parse_gts, parse_jsonld_product, parse_rooter, parse_shopify,  # noqa: E402
                          parse_woohoo_inventories, parse_woohoo_page)
from psnbot.common import IN_STOCK, OUT_OF_STOCK, UNKNOWN, BlockedError, Offer, parse_denom  # noqa: E402
from psnbot.state import State  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name):
    p = os.path.join(FX, name)
    if name.endswith(".gz"):
        with gzip.open(p, "rt", encoding="utf-8", errors="ignore") as fh:
            return fh.read()
    with open(p, encoding="utf-8") as fh:
        return json.load(fh) if name.endswith(".json") else fh.read()


class Woohoo(unittest.TestCase):
    def test_page_gives_product_id_and_values(self):
        upc, denoms = parse_woohoo_page(load("woohoo_psn_page.html.gz"))
        self.assertEqual(upc, "7864")
        for d in (1000, 2000, 3000, 4000, 5000):
            self.assertIn(d, denoms)

    def test_real_sold_out(self):
        r = parse_woohoo_inventories(load("woohoo_psn_inventory.json"), [1000, 2000, 3000, 4000, 5000])
        self.assertTrue(all(v == OUT_OF_STOCK for v in r.values()), r)

    def test_empty_out_of_stock_list_means_buyable(self):
        r = parse_woohoo_inventories(load("woohoo_instock_inventory.json"), [1000, 2000])
        self.assertEqual(r, {1000: IN_STOCK, 2000: IN_STOCK})

    def test_one_value_restocked(self):
        p = load("woohoo_psn_inventory.json")
        p["inventories"] = [i for i in p["inventories"] if i["denomination"] != "2000"]
        r = parse_woohoo_inventories(p, [1000, 2000, 3000])
        self.assertEqual(r[2000], IN_STOCK)
        self.assertEqual(r[1000], OUT_OF_STOCK)

    def test_bad_response_is_not_stock(self):
        with self.assertRaises(Exception):
            parse_woohoo_inventories({"code": "500", "message": "error"}, [1000])


class Rooter(unittest.TestCase):
    def test_real_sold_out(self):
        rows = parse_rooter(load("rooter_psn.json"))
        got = {d: s for d, s, _, _ in rows}
        for d in (1000, 2000, 3000, 4000, 5000):
            self.assertEqual(got[d], OUT_OF_STOCK)

    def test_restock(self):
        p = load("rooter_psn.json")
        for v in p["selectedProduct"]["variations"]:
            if v["name"].startswith("Rs.3000"):
                v["outOfStock"] = False
                v["sellers"][0]["outOfStock"] = False
        got = {d: s for d, s, _, _ in parse_rooter(p)}
        self.assertEqual(got[3000], IN_STOCK)
        self.assertEqual(got[2000], OUT_OF_STOCK)


class Amazon(unittest.TestCase):
    def test_real_sold_out_pages(self):
        for name, denom in (("amazon_2000_oos.html.gz", 2000), ("amazon_4000_oos.html.gz", 4000)):
            status, title, _, _ = parse_amazon(load(name))
            self.assertEqual(status, OUT_OF_STOCK)
            self.assertEqual(parse_denom(title), denom)

    def test_real_in_stock_mobile_pages(self):
        # saved 11 Nov 2026 from amazon.in/gp/aw/d/<ASIN>, when both were really in stock
        for name, denom in (("amazon_2000_instock_mobile.html.gz", 2000), ("amazon_4000_instock_mobile.html.gz", 4000)):
            status, title, price, _ = parse_amazon(load(name))
            self.assertEqual(status, IN_STOCK)
            self.assertEqual(parse_denom(title), denom)
            self.assertIn(f"{denom:,}", price)

    def test_sold_out_text_beats_a_buy_button(self):
        page = load("amazon_2000_oos.html.gz").replace("</body>", '<input id="add-to-cart-button" type="submit"></body>', 1)
        self.assertEqual(parse_amazon(page)[0], OUT_OF_STOCK)

    def test_in_stock_page_flipped_to_sold_out(self):
        page = load("amazon_2000_instock_mobile.html.gz")
        page = page.replace('id="add-to-cart-button"', 'id="gone1"').replace('id="buy-now-button"', 'id="gone2"')
        self.assertNotEqual(parse_amazon(page)[0], IN_STOCK)

    def test_captcha_is_blocked_not_stock(self):
        with self.assertRaises(BlockedError):
            parse_amazon("<html><form action='/errors/validateCaptcha'></form></html>")


class JsonLd(unittest.TestCase):
    def test_e2z_sold_out(self):
        url = "https://e2zstore.com/product/rs-3000-playstation-network-wallet-top-up/"
        status, title, _ = parse_jsonld_product(load("e2z_3000_oos.html.gz"), url)
        self.assertEqual(status, OUT_OF_STOCK)
        self.assertEqual(parse_denom(title), 3000)

    def test_e2z_real_in_stock_product(self):
        status, _, _ = parse_jsonld_product(load("e2z_instock_game.html.gz"),
                                            "https://e2zstore.com/product/forza-horizon-6-ps5/")
        self.assertEqual(status, IN_STOCK)

    def test_digistore_sold_out(self):
        status, title, _ = parse_jsonld_product(load("digistore_2000_oos.html.gz"),
                                                "https://digistore.co.in/psn-2000-wallet-topup/")
        self.assertEqual(status, OUT_OF_STOCK)
        self.assertEqual(parse_denom(title), 2000)

    def test_flipkart_real_in_stock_and_sold_out(self):
        # saved 9 Nov 2026: the Rs.1000 card was buyable, the Rs.3000 one sold out
        st, title, _ = parse_jsonld_product(load("flipkart_1000_instock.html.gz"))
        self.assertEqual((st, parse_denom(title)), (IN_STOCK, 1000))
        st, title, _ = parse_jsonld_product(load("flipkart_3000_oos.html.gz"))
        self.assertEqual((st, parse_denom(title)), (OUT_OF_STOCK, 3000))

    def test_page_without_signal_is_unknown(self):
        self.assertEqual(parse_jsonld_product("<html><h1>PSN 2000</h1>In stock soon!</html>")[0], UNKNOWN)


class ShopifyAndGTS(unittest.TestCase):
    def test_simplygaming(self):
        rows = parse_shopify(load("simplygaming_2000.json"))
        self.assertEqual(rows[0][0], 2000)
        p = load("simplygaming_2000.json")
        p["variants"][0]["available"] = True
        self.assertEqual(parse_shopify(p)[0][1], IN_STOCK)

    def test_gamestheshop(self):
        p = load("gts_1000.json")
        vid = p["data"]["variants"][0]["id"]
        d, s, _, _, _ = parse_gts(p, vid)[0]
        self.assertEqual((d, s), (1000, OUT_OF_STOCK))
        p2 = copy.deepcopy(p)
        p2["data"]["variants"][0]["inventory"]["available_stock"] = 5
        self.assertEqual(parse_gts(p2, vid)[0][1], IN_STOCK)


class Dedup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "state.json")

    def offer(self, status):
        return Offer(key="woohoo:7864:2000", site="Woohoo", denom=2000, status=status, url="u")

    def test_alerts_once_per_restock(self):
        s = State(self.path)
        seq = [OUT_OF_STOCK, IN_STOCK, IN_STOCK, UNKNOWN, IN_STOCK, OUT_OF_STOCK, IN_STOCK,
               OUT_OF_STOCK, OUT_OF_STOCK, IN_STOCK, IN_STOCK]
        fired = [s.update(self.offer(x)) for x in seq]
        # first restock alerts; staying in stock, a blocked read, and a single flaky
        # out-of-stock read do not; two confirmed sold-out reads re-arm it.
        self.assertEqual(fired, [False, True, False, False, False, False, False,
                                 False, False, True, False])

    def test_undelivered_alert_retries(self):
        s = State(self.path)
        self.assertTrue(s.update(self.offer(IN_STOCK)))
        s.rearm("woohoo:7864:2000")  # Telegram send failed
        self.assertTrue(s.update(self.offer(IN_STOCK)))

    def test_survives_restart(self):
        s = State(self.path)
        self.assertTrue(s.update(self.offer(IN_STOCK)))
        s.save()
        s2 = State(self.path)
        self.assertFalse(s2.update(self.offer(IN_STOCK)))


class Denoms(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_denom("Rs.2000 Sony PlayStation"), 2000)
        self.assertEqual(parse_denom("₹ 5,000 card"), 5000)
        self.assertEqual(parse_denom(None, "/psn-3000-wallet-topup/"), 3000)


if __name__ == "__main__":
    unittest.main()
