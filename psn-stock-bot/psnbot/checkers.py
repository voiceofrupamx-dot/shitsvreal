"""One checker per kind of store. Each returns a list of Offers.

A checker never guesses: if the stock signal it relies on is missing, the
listing comes back as UNKNOWN (or the checker raises), never as in stock.
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse, quote

from lxml import html as lhtml

from .common import (
    IN_STOCK, OUT_OF_STOCK, UNKNOWN, BlockedError, Fetcher, Offer, ParseError,
    iter_jsonld, parse_denom, schema_availability, log,
)


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.text_content()).strip() if node is not None else ""


# ---------------------------------------------------------------- Woohoo ---

WOOHOO_INV = (
    "https://www.woohoo.in/proxy/locale/en-in/product/inventories?"
    "searchCriteria%5Bfilter_groups%5D%5B0%5D%5Bfilters%5D%5B0%5D%5Bfield%5D=universalProductCodes.entityId"
    "&searchCriteria%5Bfilter_groups%5D%5B0%5D%5Bfilters%5D%5B0%5D%5Bcondition_type%5D=eq"
    "&searchCriteria%5Bfilter_groups%5D%5B0%5D%5Bfilters%5D%5B0%5D%5Bvalue%5D={upc}"
    "&searchCriteria%5BpageSize%5D=2000&searchCriteria%5BcurrentPage%5D=0"
)


def parse_woohoo_inventories(payload: dict, denoms: list[int]) -> dict[int, str]:
    """Woohoo's inventory API lists what is OUT of stock.

    An entry with a denomination means that value is sold out; an entry with
    an empty denomination means the whole product is sold out. A value the
    product offers that is not in the list can be bought (this mirrors the
    logic in Woohoo's own product page script).
    """
    if str(payload.get("code")) != "0" or "inventories" not in payload:
        raise ParseError(f"unexpected inventory response: {str(payload)[:120]}")
    oos: set[int] = set()
    whole_product_oos = False
    for entry in payload.get("inventories") or []:
        d = str(entry.get("denomination") or "").strip()
        if d:
            try:
                oos.add(int(float(d)))
            except ValueError:
                continue
        else:
            whole_product_oos = True
    return {d: (OUT_OF_STOCK if whole_product_oos or d in oos else IN_STOCK) for d in denoms}


def parse_woohoo_page(html_text: str) -> tuple[Optional[str], list[int]]:
    upc = re.search(r'"upc":\{"id":"(\d+)"\}', html_text)
    den = re.search(r'"denominations":\[([^\]]*)\]', html_text)
    denoms = [int(x) for x in re.findall(r"\d+", den.group(1))] if den else []
    return (upc.group(1) if upc else None), denoms


class WoohooChecker:
    PAGE_REFRESH = 1800  # re-read product page (upc id, offered values) every 30 min

    def __init__(self):
        self._cache: dict[str, tuple[float, str, list[int]]] = {}

    def __call__(self, target: dict, f: Fetcher) -> list[Offer]:
        url = target["url"]
        cached = self._cache.get(url)
        if not cached or time.time() - cached[0] > self.PAGE_REFRESH:
            page = f.get(url).text
            upc, denoms = parse_woohoo_page(page)
            upc = upc or target.get("upc_id")
            denoms = denoms or target.get("denominations") or []
            if not upc or not denoms:
                raise ParseError("could not find product id / values on Woohoo page")
            cached = (time.time(), str(upc), denoms)
            self._cache[url] = cached
        _, upc, denoms = cached
        inv_url = WOOHOO_INV.format(upc=upc)
        if target.get("cache_bust", True):
            # Woohoo's CDN (CloudFront) caches this feed; a unique query value
            # gets the live answer from Woohoo's own server instead of a copy
            # that can be a while old.
            inv_url += f"&_={time.time_ns() // 1_000_000}"
        resp = f.get(inv_url, accept="application/json",
                     headers={"Referer": url}, check_challenge=False)
        try:
            payload = resp.json()
        except ValueError:
            raise ParseError("inventory API did not return JSON")
        result = parse_woohoo_inventories(payload, denoms)
        return [
            Offer(key=f"woohoo:{upc}:{d}", site="Woohoo", denom=d, status=s, url=url,
                  title=f"PlayStation e-gift voucher ₹{d}")
            for d, s in result.items()
        ]


# ---------------------------------------------------------------- Rooter ---

ROOTER_API = "https://shop.rooter.io/v1/products/product/tabs?slug={slug}"
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")


def parse_rooter(payload: dict) -> list[tuple[Optional[int], str, str, str]]:
    prod = (payload or {}).get("selectedProduct")
    if not isinstance(prod, dict) or not isinstance(prod.get("variations"), list):
        raise ParseError("Rooter response has no variations")
    out = []
    for v in prod["variations"]:
        name = str(v.get("name") or "")
        sellers = v.get("sellers") or []
        denom = parse_denom(name) or (int(sellers[0]["costPrice"]) if sellers and sellers[0].get("costPrice") else None)
        flag = v.get("outOfStock")
        if flag is None:
            status = UNKNOWN
        elif flag is False:
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        live = [s for s in sellers if s.get("outOfStock") is False]
        price = str(live[0].get("sellPrice")) if live else (str(sellers[0].get("sellPrice")) if sellers else "")
        out.append((denom, status, name, price))
    return out


class RooterChecker:
    """Rooter Shop's product data comes from its public API, which wants the
    same anonymous guest token its own website ships in its JavaScript. We read
    that token from the site when we start and again if it stops working."""

    def __init__(self):
        self._token: Optional[str] = None

    def _discover_token(self, page_url: str, f: Fetcher, slug: str) -> str:
        page = f.get(page_url).text
        chunks = sorted(set(re.findall(r'/_next/static/[^"\\ ]+?\.js', page)))
        # the token lives in the app's own chunks; look there first, stop at the first that works
        chunks.sort(key=lambda c: (0 if "/app/" in c or "layout" in c else 1, c))
        base = f"{urlparse(page_url).scheme}://{urlparse(page_url).netloc}"
        tried: set[str] = set()
        for c in chunks:
            try:
                js = f.get(urljoin(base, c), accept="*/*", check_challenge=False).text
            except Exception:
                continue
            for tok in JWT_RE.findall(js):
                if tok in tried:
                    continue
                tried.add(tok)
                r = f.raw(ROOTER_API.format(slug=quote(slug)), headers=self._headers(tok))
                if r.status_code == 200:
                    return tok
        raise ParseError("could not find a working Rooter guest token")

    @staticmethod
    def _headers(tok: str) -> dict:
        return {"authorization": f"Bearer {tok}", "device-type": "web", "app-version": "1.0.0",
                "Origin": "https://shop.rooter.gg", "Accept": "application/json"}

    def __call__(self, target: dict, f: Fetcher) -> list[Offer]:
        url = target["url"]
        slug = target.get("slug") or urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        if not self._token:
            self._token = self._discover_token(url, f, slug)
        r = f.raw(ROOTER_API.format(slug=quote(slug)), headers=self._headers(self._token))
        if r.status_code in (401, 403):
            self._token = self._discover_token(url, f, slug)
            r = f.raw(ROOTER_API.format(slug=quote(slug)), headers=self._headers(self._token))
        if r.status_code == 429 or r.status_code >= 500:
            raise BlockedError(f"HTTP {r.status_code}")
        if r.status_code != 200:
            raise ParseError(f"Rooter API HTTP {r.status_code}")
        offers = []
        for denom, status, name, price in parse_rooter(r.json()):
            offers.append(Offer(key=f"rooter:{slug}:{denom or name}", site="Rooter Shop", denom=denom,
                                status=status, url=url, title=name, price=price))
        return offers


# ---------------------------------------------------------------- Amazon ---

def parse_amazon(html_text: str) -> tuple[str, str, str, str]:
    """Return (status, title, price, note) for an amazon.in product page."""
    low = html_text[:80000].lower()
    if "validatecaptcha" in low or "enter the characters you see below" in low:
        raise BlockedError("Amazon captcha")
    doc = lhtml.fromstring(html_text)
    title_el = doc.xpath('//span[@id="productTitle"]')
    if not title_el:
        raise ParseError("not an Amazon product page (no title)")
    title = _text(title_el[0])
    price_el = doc.xpath('//*[@id="corePrice_feature_div" or @id="apex_desktop"]//span[@class="a-offscreen"]')
    price = _text(price_el[0]) if price_el else ""
    has_buy = bool(doc.xpath('//input[@id="add-to-cart-button" or @id="buy-now-button"]'))
    oos_box = bool(doc.xpath('//div[@id="outOfStock"]'))
    avail = " ".join(_text(x) for x in doc.xpath('//div[@id="availability"]/span'))[:200]
    avail_low = avail.lower()
    if oos_box or "currently unavailable" in avail_low or "out of stock" in avail_low:
        return OUT_OF_STOCK, title, price, ""  # a sold-out signal always wins
    if has_buy:
        return IN_STOCK, title, price, ""
    if doc.xpath('//*[@id="buybox-see-all-buying-choices"]'):
        return IN_STOCK, title, price, "only via 'See all buying options'"
    return UNKNOWN, title, price, "no buy button and no out-of-stock box"


ASIN_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d|d)/([A-Z0-9]{10})(?:[/?#]|$)")


class AmazonChecker:
    """amazon.in product pages. The desktop /dp/ page shows server IPs a
    captcha quickly; the mobile page /gp/aw/d/<ASIN> is read instead. Short
    links (amzn.in/d/...) are resolved once from their redirect, without
    loading the page. A captcha is reported as 'blocked', never as stock."""

    def __init__(self):
        self._asin: dict[str, str] = {}

    def _resolve(self, url: str, f: Fetcher) -> str:
        if url in self._asin:
            return self._asin[url]
        m = ASIN_RE.search(urlparse(url).path + "/") if "amazon." in url else None
        hop = url
        for _ in range(6):
            if m:
                break
            r = f.raw(hop, allow_redirects=False)
            loc = r.headers.get("location") or r.headers.get("Location")
            if not loc:
                m = re.search(r'"canonical" href="[^"]*/dp/([A-Z0-9]{10})', r.text or "")
                break
            hop = urljoin(hop, loc)
            m = ASIN_RE.search(urlparse(hop).path + "/")
        if not m:
            raise ParseError("could not find the Amazon product id (ASIN) for this link")
        self._asin[url] = m.group(1)
        return m.group(1)

    def __call__(self, target: dict, f: Fetcher) -> list[Offer]:
        url = target["url"]
        asin = target.get("asin") or self._resolve(url, f)
        try:
            resp = f.get(f"https://www.amazon.in/gp/aw/d/{asin}?psc=1")
            status, title, price, note = parse_amazon(resp.text)
        except BlockedError:
            f.reset()  # drop the cookies that earned the captcha
            raise
        denom = parse_denom(title) or target.get("denom")
        return [Offer(key=f"amazon:{asin}", site="Amazon", denom=denom, status=status,
                      url=f"https://www.amazon.in/dp/{asin}", title=title, price=price, note=note)]


# ------------------------------------------------- JSON-LD product pages ---

def parse_jsonld_product(html_text: str, page_url: str = "") -> tuple[str, str, str]:
    """Stock from the page's schema.org Product data, with WooCommerce's
    stock badge as a fallback. Returns (status, title, price)."""
    products = [n for n in iter_jsonld(html_text)
                if (n.get("@type") == "Product" or (isinstance(n.get("@type"), list) and "Product" in n["@type"]))]
    product = None
    if page_url:
        path = urlparse(page_url).path.rstrip("/")
        for p in products:
            if path and path in str(p.get("url", "") or p.get("@id", "")):
                product = p
                break
    if product is None and products:
        product = products[0]
    doc = None
    title = ""
    if product is not None:
        title = str(product.get("name") or "")
        offers = product.get("offers") or []
        offers = offers if isinstance(offers, list) else [offers]
        avail = []
        price = ""
        for o in offers:
            if not isinstance(o, dict):
                continue
            avail.append(o.get("availability"))
            price = price or str(o.get("price") or o.get("lowPrice") or "")
            for sub in o.get("offers") or []:
                if isinstance(sub, dict):
                    avail.append(sub.get("availability"))
        status = schema_availability(avail)
        if status != UNKNOWN:
            # fast path: no full HTML parse (Flipkart pages are ~1 MB)
            return status, title or _h1(html_text), price
    doc = lhtml.fromstring(html_text)
    title = title or _h1(html_text, doc)
    # WooCommerce fallback: <p class="stock in-stock"> / out-of-stock on the main product
    main = doc.xpath('//div[starts-with(@id,"product-") and contains(concat(" ",@class," ")," product ")]')
    if main:
        cls = main[0].get("class", "").split()
        if "instock" in cls:
            return IN_STOCK, title, ""
        if "outofstock" in cls:
            return OUT_OF_STOCK, title, ""
    if "page can’t be found" in html_text or "page can't be found" in html_text:
        raise ParseError("page not found")
    return UNKNOWN, title, ""


def _h1(html_text: str, doc=None) -> str:
    doc = doc if doc is not None else lhtml.fromstring(html_text)
    h1 = doc.xpath("//h1")
    return _text(h1[0]) if h1 else ""


_CANON: dict[str, str] = {}


def flipkart_canonical(url: str, f: Fetcher) -> str:
    """dl.flipkart.com app links are refused for servers; the same product on
    www.flipkart.com is not. Short links (/s/...) are resolved from their
    redirect first. Other URLs are returned unchanged."""
    if urlparse(url).netloc != "dl.flipkart.com":
        return url
    if url in _CANON:
        return _CANON[url]
    hop = url
    for _ in range(4):
        if "/s/" not in urlparse(hop).path:
            break
        # No Accept-Language here: through Cloudflare, dl.flipkart.com short links
        # hang until timeout when that header is sent (tested 14 Nov 2026).
        r = f.raw(hop, allow_redirects=False, headers={"Accept-Language": None})
        loc = r.headers.get("location") or r.headers.get("Location")
        if not loc:
            raise ParseError("Flipkart short link did not redirect")
        hop = urljoin(hop, loc)
    u = urlparse(hop)
    path = u.path[3:] if u.path.startswith("/dl/") else u.path
    pid = re.search(r"(?:^|&)pid=([A-Z0-9]+)", u.query)
    canon = f"https://www.flipkart.com{path}" + (f"?pid={pid.group(1)}" if pid else "")
    _CANON[url] = canon
    return canon


def jsonld_checker(target: dict, f: Fetcher) -> list[Offer]:
    url = flipkart_canonical(target["url"], f)
    resp = f.get(url)
    status, title, price = parse_jsonld_product(resp.text, resp.url)
    denom = target.get("denom") or parse_denom(title, url)
    site = target["site"]
    return [Offer(key=f"{site.lower().replace(' ', '')}:{urlparse(url).path}{urlparse(url).query}",
                  site=site, denom=denom, status=status, url=url, title=title, price=price)]


# ---------------------------------------- WooCommerce category discovery ---

PSN_WORDS = re.compile(r"psn|playstation", re.I)
CARD_WORDS = re.compile(r"gift|wallet|top.?up|voucher|(?:store|psn|network|playstation|plus)\s*card", re.I)


def find_category_products(html_text: str, base_url: str) -> list[tuple[str, str]]:
    """(url, label) of product links on a category page that look like PSN cards."""
    doc = lhtml.fromstring(html_text)
    found: dict[str, str] = {}
    for a in doc.xpath('//a[@href]'):
        href = urljoin(base_url, a.get("href"))
        if "/product/" not in href or "add-to-cart" in href:
            continue
        label = _text(a) or a.get("aria-label", "") or a.get("title", "")
        blob = f"{label} {href}"
        if PSN_WORDS.search(blob) and CARD_WORDS.search(blob):
            href = href.split("#")[0]
            if len(label) > len(found.get(href, "")):
                found[href] = label
    return list(found.items())


def woo_category_checker(target: dict, f: Fetcher) -> list[Offer]:
    """Some shops hide sold-out products from the category page entirely.
    We look for PSN card links on the page and check each product page."""
    url = target["url"]
    resp = f.get(url)
    if "no products were found matching your selection" in resp.text.lower():
        return []  # empty category: nothing to alert on, but the page was read fine
    skip = set(target.get("skip_urls") or [])
    offers = []
    links = [(u, l) for u, l in find_category_products(resp.text, resp.url) if u not in skip]
    for link, label in links[: int(target.get("max_products", 8))]:
        time.sleep(1.0)
        try:
            offers.extend(jsonld_checker({"url": link, "site": target["site"]}, f))
        except (BlockedError, ParseError) as e:
            offers.append(Offer(key=f"{target['site'].lower()}:{urlparse(link).path}", site=target["site"],
                                denom=parse_denom(label, link), status=UNKNOWN, url=link, title=label, note=str(e)))
    return offers


# ------------------------------------- WooCommerce Store API discovery ---

def parse_wc_store(products: list) -> list[tuple[Optional[int], str, str, str, str]]:
    """(denom, status, name, price, permalink) for PSN gift-card products."""
    if not isinstance(products, list):
        raise ParseError("WooCommerce Store API did not return a product list")
    out = []
    for p in products:
        if not isinstance(p, dict):
            continue
        name = lhtml.fromstring(f"<p>{p.get('name') or '-'}</p>").text_content().strip()
        link = str(p.get("permalink") or "")
        if not (PSN_WORDS.search(f"{name} {link}") and CARD_WORDS.search(f"{name} {link}")):
            continue
        stock = p.get("is_in_stock")
        status = IN_STOCK if stock is True and p.get("is_purchasable", True) else \
            OUT_OF_STOCK if stock is False else UNKNOWN
        prices = p.get("prices") or {}
        price = ""
        if prices.get("price"):
            try:
                price = f"{int(prices['price']) / 10 ** int(prices.get('currency_minor_unit', 2)):.0f}"
            except (TypeError, ValueError):
                price = ""
        out.append((parse_denom(name, link), status, name, price, link))
    return out


def wc_store_checker(target: dict, f: Fetcher) -> list[Offer]:
    """Searches a WooCommerce shop's public Store API for PSN cards, so a card
    listed anywhere in the shop is found, even outside the category page."""
    base = f"{urlparse(target['url']).scheme}://{urlparse(target['url']).netloc}"
    found: dict[str, Offer] = {}
    for api in wc_store_queries(base, target):
        resp = f.get(api, accept="application/json", check_challenge=True)
        try:
            payload = resp.json()
        except ValueError:
            if "html" in resp.headers.get("Content-Type", "").lower():
                raise BlockedError("Store API answered with an HTML page (likely a bot check)")
            raise ParseError("WooCommerce Store API did not return JSON")
        for d, s_, n, p, link in parse_wc_store(payload):
            key = f"{target['site'].lower()}:{urlparse(link).path}"
            found[key] = Offer(key=key, site=target["site"], denom=d, status=s_, url=link or target["url"],
                               title=n, price=p)
    return list(found.values())


WC_ALL_STOCK = "&stock_status%5B%5D=instock&stock_status%5B%5D=outofstock&stock_status%5B%5D=onbackorder"


def wc_store_queries(base: str, target: dict) -> list[str]:
    """Store API URLs for one wc_store target: one per category (id or slug,
    a single light JSON call instead of the category's HTML page) and one per
    search term. `exclude` drops product ids another target already watches,
    so a restock can't ping twice. Sold-out products are asked for too."""
    tail = "&per_page=100" + WC_ALL_STOCK
    if target.get("exclude"):
        tail += "&exclude=" + ",".join(str(int(x)) for x in target["exclude"])
    urls = [f"{base}/wp-json/wc/store/v1/products?category={quote(str(c))}{tail}"
            for c in target.get("categories") or []]
    terms = target.get("search_terms")
    if terms is None and not urls:
        terms = ["psn", "playstation gift"]
    urls += [f"{base}/wp-json/wc/store/v1/products?search={quote(t)}{tail}" for t in terms or []]
    return urls


# ------------------------------- WooCommerce Store API, known product ids ---

WC_STORE_IDS = ("{base}/wp-json/wc/store/v1/products?include={ids}&per_page={n}"
                "&stock_status%5B%5D=instock&stock_status%5B%5D=outofstock&stock_status%5B%5D=onbackorder")


def parse_wc_store_ids(payload, products: dict) -> list[tuple[int, int, str, str, str, str]]:
    """(denom, product id, status, name, price, permalink) for each product id
    we asked for. An id missing from the answer is UNKNOWN, never sold out."""
    if not isinstance(payload, list):
        raise ParseError("WooCommerce Store API did not return a product list")
    by_id = {p.get("id"): p for p in payload if isinstance(p, dict)}
    out = []
    for denom, pid in products.items():
        p = by_id.get(int(pid))
        if p is None:
            out.append((int(denom), int(pid), UNKNOWN, "", "", ""))
            continue
        stock = p.get("is_in_stock")
        if stock is True and p.get("is_purchasable", True) is not False:
            status = IN_STOCK
        elif stock is False:
            status = OUT_OF_STOCK
        else:
            status = UNKNOWN
        name = lhtml.fromstring(f"<p>{p.get('name') or '-'}</p>").text_content().strip()
        prices = p.get("prices") or {}
        price = ""
        if str(prices.get("price") or "").isdigit():
            minor = int(prices.get("currency_minor_unit", 2) or 0)
            price = f"{int(prices['price']) / (10 ** minor):.0f}"
        out.append((int(denom), int(pid), status, name, price, str(p.get("permalink") or "")))
    return out


def wc_store_ids_checker(target: dict, f: Fetcher) -> list[Offer]:
    """Every denomination of one WooCommerce shop in ONE request (E2Z: one
    call instead of five product pages). target["products"] maps value -> id."""
    products = {int(k): int(v) for k, v in (target.get("products") or {}).items()}
    if not products:
        raise ParseError("no product ids configured")
    u = urlparse(target["url"])
    api = WC_STORE_IDS.format(base=f"{u.scheme}://{u.netloc}", ids=",".join(str(v) for v in products.values()),
                              n=max(10, len(products)))
    resp = f.get(api, accept="application/json", check_challenge=False)
    try:
        payload = resp.json()
    except ValueError:
        if "html" in resp.headers.get("Content-Type", "").lower():
            raise BlockedError("Store API answered with an HTML page (likely a bot check)")
        raise ParseError("Store API did not return JSON")
    site = target["site"]
    links = {int(k): v for k, v in (target.get("links") or {}).items()}
    return [Offer(key=f"{site.lower().replace(' ', '')}:id{pid}", site=site, denom=d, status=s,
                  url=link or links.get(d) or target["url"], title=name, price=price)
            for d, pid, s, name, price, link in parse_wc_store_ids(payload, products)]


# --------------------------------------------------------------- Shopify ---

def parse_shopify(payload: dict) -> list[tuple[Optional[int], str, str, str, str]]:
    if "variants" not in payload:
        raise ParseError("no variants in Shopify product JSON")
    out = []
    for v in payload["variants"]:
        name = payload.get("title", "") if v.get("title") in (None, "", "Default Title") else f"{payload.get('title','')} {v['title']}"
        avail = v.get("available")
        status = IN_STOCK if avail is True else OUT_OF_STOCK if avail is False else UNKNOWN
        price = f"{int(v.get('price', 0)) / 100:.0f}" if v.get("price") is not None else ""
        denom = parse_denom(v.get("title"), payload.get("title"), payload.get("handle"))
        out.append((denom, status, name, price, str(v.get("id"))))
    return out


def shopify_checker(target: dict, f: Fetcher) -> list[Offer]:
    url = target["url"].split("?")[0].rstrip("/")
    resp = f.get(url + ".js", accept="application/json", check_challenge=False)
    try:
        payload = resp.json()
    except ValueError:
        raise ParseError("Shopify product JSON missing")
    return [Offer(key=f"{target['site'].lower()}:{vid}", site=target["site"], denom=target.get("denom") or d,
                  status=s, url=target["url"], title=n, price=p)
            for d, s, n, p, vid in parse_shopify(payload)]


# ---------------------------------------------------------- Games The Shop ---

GTS_API = "https://green-api.gamestheshop.com/storefront/products/{pid}/"


def parse_gts(payload: dict, variant_id: Optional[str]) -> list[tuple[Optional[int], str, str, str, str]]:
    data = (payload or {}).get("data")
    if not isinstance(data, dict):
        raise ParseError("Games The Shop response has no data")
    variants = data.get("variants") or [data]
    if variant_id:
        chosen = [v for v in variants if v.get("id") == variant_id]
        variants = chosen or variants
    out = []
    for v in variants:
        inv = (v.get("inventory") or {}).get("available_stock")
        if isinstance(inv, (int, float)):
            status = IN_STOCK if inv > 0 else OUT_OF_STOCK
        else:
            ss = str(v.get("stock_status") or "").lower()
            status = OUT_OF_STOCK if "out of stock" in ss else IN_STOCK if "in stock" in ss else UNKNOWN
        name = str(v.get("name") or data.get("name") or "")
        val = v.get("value") or data.get("value")
        try:
            denom = int(float(val)) if val not in (None, "") else None
        except (TypeError, ValueError):
            denom = None
        denom = denom or parse_denom(name)
        out.append((denom, status, name, str(v.get("sale_price") or ""), str(v.get("id"))))
    return out


def gts_checker(target: dict, f: Fetcher) -> list[Offer]:
    url = target["url"]
    m = re.search(r"/product/([0-9a-f-]{36})", url)
    if not m:
        raise ParseError("no product id in Games The Shop URL")
    vm = re.search(r"variant=([0-9a-f-]{36})", url)
    resp = f.get(GTS_API.format(pid=m.group(1)), accept="application/json",
                 headers={"Origin": "https://www.gamestheshop.com"}, check_challenge=False)
    try:
        payload = resp.json()
    except ValueError:
        raise ParseError("Games The Shop API did not return JSON")
    return [Offer(key=f"gamestheshop:{vid}", site="Games The Shop", denom=d, status=s, url=url, title=n, price=p)
            for d, s, n, p, vid in parse_gts(payload, vm.group(1) if vm else None)]


CHECKERS: dict[str, Callable] = {
    "woohoo": WoohooChecker(),
    "rooter": RooterChecker(),
    "amazon": AmazonChecker(),
    "jsonld": jsonld_checker,
    "woo_category": woo_category_checker,
    "shopify": shopify_checker,
    "gamestheshop": gts_checker,
    "wc_store": wc_store_checker,
    "wc_store_ids": wc_store_ids_checker,
}
