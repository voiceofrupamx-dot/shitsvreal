# PSN gift card stock bot

This bot watches every PlayStation gift card link you gave it. When a ₹1,000, ₹2,000, ₹3,000, ₹4,000 or ₹5,000 card comes back in stock, it sends you one Telegram message. It ignores anything above ₹5,000. It runs on ModelScope as a Docker Studio (port 7860), or as a Gradio Studio if you don't want Docker. You can also run it on your laptop with Docker Desktop.

- **One ping per restock.** You get one message when a card comes back. Nothing more while it stays in stock. It pings again only after two sold-out readings in a row, followed by a restock.
- **Never a false "in stock".** A captcha, a Cloudflare block or a page it can't read counts as "can't read". It never alerts from those.
- **Missed pings are retried.** If Telegram doesn't take a message, the bot sends it again on the next check.
- **/status** in Telegram lists what is in stock right now, plus any store it can't read.
- **Status page** on port 7860 (the Studio's own page): every listing and its stock, refreshed every 30 seconds. `/health` returns `{"ok": true}`.

## 14 Nov update: Flipkart is back, through a second Cloudflare relay

Flipkart gives ModelScope's IP an HTTP 429, so it now goes through **relay 2**: a second Worker (`psn-relay2`, code in `worker/relay_flipkart.js`) on a **second Cloudflare account** (voiceofrupam@aol.com). Cloudflare's free 100,000 requests a day is counted per account, so a second Worker on the first account would have shared the first relay's limit.

- **4 Flipkart listings, each every 4 s, only through relay 2.** Flipkart #1 is ₹1,000 (long link), #2 ₹2,000 (`dl.flipkart.com/s/6F_ZPbNNNN`), #3 ₹3,000 (`/s/6FtBdbNNNN`) and #4 ₹5,000 (`/s/6dGf96NNNN`, new). The short links are resolved once through relay 2, then each check is one request.
- **Per-relay daily counts.** Relay 1 (Woohoo, E2Z, 2 Amazon): 4 × 21,600 = 86,400 a day. Relay 2 (4 Flipkart): 4 × 21,600 = 86,400 a day. Each has its own counter and its own 95,000 budget, shown separately on the status page. If one gets close, only its own listings slow down.
- **Locked down like relay 1:** secret `X-Relay-Key` header, GET only, https only, and only `flipkart.com` and its subdomains (every redirect hop is checked too). Relay 1 still refuses Flipkart, and relay 2 refuses every other store.
- **Two new secrets:** `RELAY2_URL` and `RELAY2_KEY`. Without them the Flipkart listings show "needs Cloudflare relay 2" and aren't checked at all (never directly from ModelScope).
- **Found while testing:** through Cloudflare, `dl.flipkart.com/s/...` short links hang until timeout when the request has an `Accept-Language` header. The bot leaves that header off only when resolving Flipkart short links.
- To change a listing's route, set `"relay": 2` (relay 2), `"relay": true` (relay 1) or remove it (direct) in `targets.json`. `python -m tools.relay_soak 7 4 2` soak-tests relay 2.

## 11 Nov update: Cloudflare relay, several Telegram users, Flipkart off

(Flipkart was turned back on on 14 Nov, see above.)

**Why the relay:** from ModelScope's network, Woohoo and E2Z answer HTTP 403 (E2Z with a Cloudflare bot check) and Amazon keeps showing captchas. So those four listings are fetched by a small Cloudflare Worker on your free Cloudflare account (`worker/relay.js`). The store sees Cloudflare's network, not ModelScope's. Every other store is still read straight from ModelScope, which works for them.

**The Worker is already deployed:** `https://psn-relay.roy445627.workers.dev` (Worker name `psn-relay`, free Workers plan, nothing paid). It's locked down:
- it only answers GET requests carrying the secret header `X-Relay-Key` (a Worker secret; anything else gets 401),
- it only fetches `https://` pages on woohoo.in, e2zstore.com, amazon.in and amzn.in (any other host, plain http, or a redirect to another host gets 400),
- it passes no cookies, adds no CORS headers and caches nothing, so it's not an open proxy.

**Relay listings and the daily count** (Cloudflare's free plan allows 100,000 Worker requests a day, reset at midnight UTC = 5:30 AM IST):

| Listing | Checked every | Route | Requests a day |
|---|---|---|---|
| Woohoo (all five values, one request) | 4 s | relay only | 21,600 (+ about 50 for its page refresh) |
| E2Z Store ₹1,000–5,000 (one Store API request) | 4 s | relay only | 21,600 |
| Amazon #1 (₹2,000, ASIN B093QF35KZ) | 4 s | relay only | 21,600 |
| Amazon #2 (₹4,000, ASIN B07K6RYVJ5) | 4 s | relay only | 21,600 |
| **Total** | | | **about 86,450**, under 100,000 |

- **No direct ModelScope try** for these four, as you asked: they go only through the relay.
- **Budget guard:** the bot counts every relay call per UTC day (the count survives restarts, it's in the state file) and stays under `RELAY_DAILY_BUDGET` (default 95,000). At 4 s the four listings need 86,400, so the guard never slows them on a normal day. If the day's count runs ahead (for example many restarts or tests), it spreads the remaining calls over the rest of the day, and once the budget is spent it waits for midnight UTC.
- **Blocks:** a 403, 429, captcha or Cloudflare page through the relay counts as "can't read", never in stock. It pauses that listing 5 s, then 10, 20, 40, up to 60 s, and goes back to 4 s after one good read. Blocked calls still count toward the quota.
- **E2Z new-card scan is off** (`"enabled": false`): ModelScope's IP is blocked there, and sending it through the relay too would push the day to about 105,000. **Flipkart's three links are off** (`"enabled": false`, kept in `targets.json`). Delete that line on an entry to switch it back on. KRGKart is unchanged (direct, long back-off); the relay doesn't fetch it.
- The status page has a **Route** column and a **Cloudflare relay today** box: requests used out of the budget, per listing, and time until the reset.

**Several Telegram users:** put every chat ID in `TELEGRAM_CHAT_ID`, separated by commas, for example `8892317804,123456789,987654321`. Spaces, blanks and repeats are ignored. Every alert and the startup message go to all of them. If one person can't be reached (for example they never pressed Start in the bot), the others still get it, and that one person is retried on their own after 3, 10, 30, 60, 120 and 300 s while the card is still in stock. Nobody gets the same alert twice. `/status` answers whichever listed chat asks, and only that chat; chats not in the list are ignored. Each person must open the bot and press **Start** once. The status page shows how many chats get alerts.

**Secrets to add on ModelScope** (Studio settings, exact names):

| Name | Value |
|---|---|
| TELEGRAM_BOT_TOKEN | your BotFather token |
| TELEGRAM_CHAT_ID | `8892317804` or a comma list, e.g. `8892317804,123456789` |
| RELAY_URL | `https://psn-relay.roy445627.workers.dev` |
| RELAY_KEY | the relay key you were sent separately (it's the Worker's secret; it's in no file here) |

Without `RELAY_URL` and `RELAY_KEY`, the four relay listings show "needs the Cloudflare relay" on the status page and aren't checked; everything else still runs.

**If you ever redeploy the Worker yourself** (new account, new key): Cloudflare dashboard, Workers & Pages, Create, "Start with Hello World", name it `psn-relay`, Deploy, then Edit code, replace everything with `worker/relay.js`, Deploy. Then Settings, Variables and Secrets, add a **Secret** named `RELAY_KEY` with a long random value, and put the same value in ModelScope's `RELAY_KEY`. Or with Wrangler from the `worker` folder: `npx wrangler deploy` then `npx wrangler secret put RELAY_KEY`.

## What it watches (live check, 11 Nov 2026, 11:19 AM IST)

| Store | Your links | Values | Stock right now |
|---|---|---|---|
| Woohoo | 1 page | 1,000 to 5,000 | All sold out |
| E2Z Store | category page, plus the five card ids read in one request | 1,000 to 5,000 | All sold out |
| Rooter Shop | 1 page | 1,000 to 5,000 | All sold out |
| Amazon | 2 short links | 2,000, 4,000 | **4,000 in stock.** 2,000 was in stock at 11:17, captcha at 11:19 |
| Simply Gaming | 1 | 2,000 | Sold out |
| Hitech Gamez | gift-card category, plus a whole-shop search | none listed | No PSN cards in the shop |
| Digistore | 4 (read in one request) | 1,000, 2,000, 3,000, 5,000 | All sold out |
| Games The Shop | 5 | 1,000 to 5,000 | All sold out |
| Blinkit | 2 | 3,000, 2,000 | Both sold out |
| Flipkart | 3 (your dl.flipkart.com links) | 3,000, 1,000, 2,000 | **1,000 and 2,000 in stock**, 3,000 sold out |
| KRGKart | 3 | 5,000, 2,000, 3,000 | Bot can't read it (Cloudflare 403). A real browser showed all three Out of Stock this morning |

Notes per store:

- **Amazon** is read through its mobile page, which shows fewer captchas. Server addresses still get captchas some of the time. Those reads come back as "can't read", and the bot pauses that link for a few seconds. From ModelScope it may do better or worse.
- **Flipkart:** your dl.flipkart.com links are kept as you gave them. Flipkart refuses those links from servers, so the bot follows the short link and reads the same product on www.flipkart.com.
- **KRGKart** is still on. In testing (again on 11 Nov at a 5 s pace), every request from a server got Cloudflare's 403 challenge: plain requests, Chrome, Firefox, Safari and Android browser fingerprints, and its WooCommerce API. A real browser can open the pages. The bot keeps trying with a long back-off (up to one try every 30 minutes), reports "can't read" and never alerts from a block. If ModelScope's network gets through, it reads every 5 s until the next block. It may only work from ModelScope or your home network.
- **Hitech Gamez** has no PlayStation cards in the shop right now. The bot reads your gift-card category and also searches the whole shop, so a new PSN card gets caught wherever it's listed.

## How often it checks (fast mode)

Cards sell out within seconds, so every store runs in its own loop: Rooter every 2 seconds, Woohoo, E2Z and Amazon every 4 seconds through the Cloudflare relay, and every other store every 4–5 seconds. Each listing (or each merged request) has its own keep-alive connection and loop, so nothing waits behind another link on the same site. When a card shows up, the alert goes out from a separate thread, so the next check never waits on Telegram.

| Store | Checked every | What it reads | One read takes (median, from the test server) |
|---|---|---|---|
| Woohoo | 4 s, via the Cloudflare relay | Its small inventory feed, all five values in one request. A unique query value skips Woohoo's CDN copy, which was up to 5 minutes old in testing | 0.67 s through the relay |
| E2Z Store ₹1,000–5,000 | 4 s, via the Cloudflare relay | One WooCommerce Store API request for all five cards | 1.12 s through the relay |
| Rooter Shop | 2 s | Its product feed, all five values in one request | 0.3 s |
| Flipkart (3 links) | **off** since 11 Nov (you asked; ModelScope got HTTP 429) | The product page's structured data | — |
| Amazon (2 links) | 4 s each, own loops, via the Cloudflare relay | The mobile product page (ASINs stored, so no short-link lookups) | 1.7 s through the relay |
| Digistore (4 links) | 4–5 s | **One** Store API request for all four cards (ids 26, 3477, 3479, 3481); it used to be four pages, 8 s apart, every 2 min | 0.8 s (sometimes 2–4 s: the shop's server is slow) |
| Games The Shop (5 links) | 4–5 s each, own loops | The shop's product API, one small request per card. It has no endpoint that covers several cards, and allows 100 requests a minute per address; the five loops use about 67 | 0.4 s |
| Blinkit (2 links) | 4–5 s each, own loops | The product page's structured data | 0.5 s |
| Simply Gaming (1 link) | 4–5 s | Shopify's product JSON | 0.1 s |
| E2Z new cards | **off** since 11 Nov (relay quota) | One Store API call for the whole PSN India category, skipping the five cards above, so a new value E2Z adds is caught without a double ping | 1.1 s |
| Hitech Gamez gift-card category | 4–5 s | One Store API call for the category (id 109) instead of its 260 KB page | under 0.1 s |
| Hitech Gamez shop search | 4–5 s | Two tiny Store API searches ("psn", "playstation") | under 0.1 s |
| KRGKart (3 links) | 5 s when readable; while blocked 1 min, then 2, 4, 8, 16 min, then every 30 min | The product page | Blocked from servers |

In `targets.json` the 4–5 s stores have `"fast_interval": 4.5` and `"jitter": 0.1`, so each gap lands between 4.05 and 4.95 s.

**Blocks:** in fast mode a 403, 429, captcha or bot check pauses that one link for 5 s, then 10, 20, 40, up to 60 s, and it goes straight back to full speed after one good read. A dropped connection or a timeout is retried at full speed twice before backing off. A blocked read is never treated as in stock. KRGKart has its own longer back-off (`block_backoff` 60, `max_backoff` 1800), so a store that blocks every request gets one try every 30 minutes, not one every 5 seconds.

**4–5 s stores in testing (11 Nov 2026, 12:28–12:34 PM IST, from a cloud server):** Digistore, all five Games The Shop links, both Blinkit links, Simply Gaming, the E2Z category scan and both Hitech Gamez checks ran together at 4 s for 6 minutes: 90 reads each, 1,080 in all, **zero** 403s, 429s, captchas, Cloudflare challenges or errors. That's faster than the 4.5 s they're set to. KRGKart at 5 s for 1 minute: all 36 reads got Cloudflare's 403 challenge, as did its Store API with Chrome, Safari, Firefox and Android fingerprints, which is why it backs off.

**2–3 s stores in testing (11 Nov 2026, from a cloud server):** Woohoo, E2Z, Rooter and all three Flipkart links ran 4 minutes at 1.5 s and 5 minutes at 2.5 s with zero blocks (1,500+ reads). Both Amazon links ran 4 minutes at 5 s and 4 minutes at 2.5 s with zero captchas (288 reads). In the full-bot run at 3 s, one Amazon link got two captchas in its first few seconds, paused 5 s then 10 s, and then read cleanly for the rest of the 4 minutes. Earlier the same day, Amazon gave this server a captcha every few reads at a 60 s pace, so Amazon is the least predictable. It's set to 3 s. If you see "blocked: captcha" for Amazon on the status page often, set `"fast_interval": 6` on the two Amazon entries.

**Measured alert speed:** the real test alert (Flipkart ₹1,000) went from the start of the page read to Telegram accepting it in 1.55 s: 1.41 s to read the page, 0.13 s for Telegram. With checks every 2 s, a card that appears gets noticed on average about 1 s later (up to 2 s), so expect the phone ping roughly 2–4 s after a card goes live, plus however long your phone takes to show the notification.

**Be realistic:** if a card sells out in 6–7 seconds, a 2–4 s ping leaves you 2–5 s to open the link, sign in and pay. Be signed in to each store in your phone's browser or app, with a saved payment method, and the BUY NOW link takes you straight to the product. The bot does not buy anything for you.

To change the speed, set `FAST_POLL_SECONDS` (default 2) for all fast links, or put `"fast_interval": 3` on one entry in `targets.json`. Set `FAST_MODE=0` to go back to the old slow schedule. Going below 1.5 s wasn't tested, and stores are more likely to block it.

## Deploy on ModelScope (Docker Studio, recommended)

This follows ModelScope's own Studio deploy guide and its deploy schema (`ms_deploy.json` is checked against https://modelscope.cn/api/v1/studios/deploy_schema.json). Docker Studios serve whatever listens on port 7860. ModelScope says a Docker Studio may need your account linked to Alibaba Cloud and identity-verified first. If the build won't start, check that.

1. Unzip this folder on your laptop.
2. No token goes in any file. `ms_deploy.json` only sets the port and `ALLOWED_DENOMS`.
3. On ModelScope, open your Studio (for example checkshitsup) or create a new one. Choose **Docker** as the type and keep it **Private**. In the Studio's settings, add six environment variables / secrets with exactly these names: `TELEGRAM_BOT_TOKEN` (your BotFather token), `TELEGRAM_CHAT_ID` (8892317804, or several IDs separated by commas), `RELAY_URL` (`https://psn-relay.roy445627.workers.dev`), `RELAY_KEY` (the relay key), `RELAY2_URL` (`https://psn-relay2.voiceofrupam.workers.dev`) and `RELAY2_KEY` (relay 2's key).
4. Go to **Files and versions** (文件). Drag in everything inside this folder: `Dockerfile`, `ms_deploy.json`, `requirements.txt`, `targets.json`, `app.py`, `ms_deploy.gradio.json` and the `psnbot` folder. The `tests` and `tools` folders are optional.
5. Click **Deploy** (上线 / 部署) and wait for the build to finish. The free CPU tier is enough: the bot uses about 120 MB of RAM.
6. When the Studio shows **Running**, open it. You should see the status table. In Telegram you get "PSN stock monitor started: watching 23 listings…". Send `/status` to the bot to check it answers.

If the bot starts but logs "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set", the secrets weren't picked up: check the names match exactly, then restart the Studio.

Saved stock state goes to `/mnt/workspace/psn-stock-bot/state.json` when ModelScope provides that folder. Otherwise it goes inside the container. If the state gets lost on a restart, the worst case is one repeat ping for a card that's already in stock.

### Option without Docker: Gradio Studio

Use this if the Docker type is locked on your account.

1. Create the Studio as **Gradio** (keep it Private).
2. Rename `ms_deploy.gradio.json` to `ms_deploy.json`, replacing the Docker one, and add the same two secrets in the Studio settings.
3. Upload the same files. You can leave out the `Dockerfile`.
4. Deploy. ModelScope runs `app.py`, which starts the same bot and shows the same status table through Gradio.

### Keeping it awake

A ModelScope Studio may go to sleep when nobody opens it, and a sleeping bot checks nothing. Use whatever kept your earlier bots awake: open the Studio's URL now and then, or point a free uptime pinger at the Studio URL, or at `/health` for the Docker version.

## Run it on your laptop (Docker Desktop)

In the Ubuntu terminal, inside this folder:

```bash
docker build -t psn-stock-bot .
docker run -d --name psn-stock-bot --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN='your-token' -e TELEGRAM_CHAT_ID=8892317804 \
  -e RELAY_URL=https://psn-relay.roy445627.workers.dev -e RELAY_KEY='your-relay-key' \
  -v /mnt/d/psn-bot-data:/mnt/workspace -p 127.0.0.1:7860:7860 psn-stock-bot
```

Then open http://localhost:7860. To see the logs: `docker logs -f psn-stock-bot`.

Without Docker, use Python 3.10 or newer: `pip install -r requirements.txt`, set the two variables, then run `python -m psnbot.main`.

## Handy commands

- `python -m psnbot.checkall`: checks every link once and prints a table. Sends nothing.
- `python -m psnbot.main --test-alert`: checks every link once and sends one Telegram test message with what's in stock. It doesn't change saved state.
- `python -m pytest -q`: runs the 124 offline tests.
- `python tools/relay_soak.py 10 4`: checks the four relay listings through the Worker every 4 s for 10 minutes and prints reads, blocks and read times (needs RELAY_URL and RELAY_KEY). Sends nothing. About 600 relay requests.
- `python -m tools.soak --seconds 300 --interval 2 Woohoo Flipkart`: hammers the named stores at fast speed for a while and prints reads, blocks and read times. Sends nothing. Use it from ModelScope to see what that network tolerates.

## Settings (environment variables)

| Name | Default | What it does |
|---|---|---|
| TELEGRAM_BOT_TOKEN | none | Bot token (required for alerts) |
| TELEGRAM_CHAT_ID | none | Where alerts go: one ID or a comma list (8892317804,123,456) |
| RELAY_URL | none | The Cloudflare Worker (https://psn-relay.roy445627.workers.dev) for the `"relay": true` listings |
| RELAY_KEY | none | The Worker's secret key (sent as the X-Relay-Key header) |
| RELAY_DAILY_BUDGET | 95000 | Most relay requests per UTC day; the free plan allows 100,000 |
| RELAY2_URL | none | The second Worker (https://psn-relay2.voiceofrupam.workers.dev) for the `"relay": 2` listings (Flipkart) |
| RELAY2_KEY | none | Relay 2's secret key |
| RELAY2_DAILY_BUDGET | 95000 | Most relay 2 requests per UTC day (its own account, its own 100,000) |
| ALERT_RETRY_GAPS | 3,10,30,60,120,300 | Seconds before re-sending to one chat that didn't get an alert |
| ALLOWED_DENOMS | 1000,2000,3000,4000,5000 | Card values that trigger a ping |
| FAST_MODE | 1 | 1 = fast loops for the entries marked `"fast": true` in targets.json. 0 = old slow schedule |
| FAST_POLL_SECONDS | 2 | How often each fast link is checked. `"fast_interval"` on an entry overrides it (Amazon has 3) |
| FAST_TIMEOUT_SECONDS | 5 | Give up on one fast read after this long |
| FAST_BLOCK_BACKOFF_SECONDS | 5 | First pause after a block, doubled each time |
| FAST_MAX_BACKOFF_SECONDS | 60 | Longest pause for a fast link |
| POLL_PRIORITY_SECONDS | 45 | Priority links not in fast mode (E2Z category) |
| POLL_NORMAL_SECONDS | 120 | All other stores |
| DOMAIN_GAP_SECONDS | 8 | Minimum gap between two requests to one store (slow loops only) |
| MAX_BACKOFF_SECONDS | 1800 | Longest wait after repeated errors (slow loops only) |
| REARM_AFTER_OOS_READS | 2 | Sold-out readings needed before the next ping |
| STATE_FILE | auto | Where stock state is saved |
| STARTUP_MESSAGE | 1 | Send "monitor started" when it boots |
| TELEGRAM_COMMANDS | 1 | Answer /status |
| HTTP_IMPERSONATE | chrome | Browser fingerprint (curl_cffi). Set `none` for plain requests |

To add or remove a link, edit `targets.json`. Each entry has the store's `checker`. Copy an entry from the same store and change the `url` and `denom`.

## What was tested (11 Nov 2026)

All 98 offline tests pass (66 original, 15 fast mode, 17 for 4–5 s mode).


- **4–5 s mode (11 Nov 2026, 12:30 PM IST).** 17 new offline tests (`tests/test_steady.py`) cover: Digistore's four links in one request (real saved answer, a restock, a missing card read as "unknown", a 403 counted as blocked, alert links going to each product page), the Store API category scans (E2Z with the five 2 s cards excluded, real saved answer, a new in-stock card found; Hitech's empty category; an HTML bot page counted as blocked), the per-listing jitter keeping every gap in its band, per-listing back-off and its cap, and the shipped `targets.json` (2–3 s stores untouched, every other store between 4 and 5 s, Games The Shop under its rate limit, KRGKart's long back-off). Live: the 6-minute 4 s run described under "How often it checks", then the whole bot end to end against the live sites for 6.5 minutes (12:36–12:43 PM IST): all 23 loops ran, zero blocks or errors on every store except KRGKart (Cloudflare 403, backing off 1, 2, then 4 minutes as designed), Flipkart ₹1,000 and ₹2,000 were in stock when it started, and it caught Flipkart ₹3,000 coming back in stock at 12:37:28 PM; it was sold out again by the end of the run. Telegram wasn't connected for this run; the alert path didn't change. **Load:** about 120–130 MB of memory and about 6% of one CPU core for all 23 loops together, 25 threads.
- **Fast mode (11 Nov 2026, 12 PM IST).** 15 new offline tests cover: E2Z's one-request check (real saved answer, a restock, a missing card read as "unknown", not-purchasable never alerting, a bot-check page counted as blocked), Woohoo skipping its CDN copy, the short alert with its BUY NOW link, checks running at the set speed, a block pausing for seconds then returning to full speed, a dropped connection retried at once, one ping per restock with blocks in between, polling carrying on while Telegram is slow, a failed send re-armed, fast and slow links split into the right threads, and the shipped `targets.json`. Live: the sustained-load runs and the alert timing described under "How often it checks", plus the whole bot run end to end against the live sites with one real Telegram alert.
- **The original 66 offline tests still pass.** They run every store checker against real pages saved from the live sites, including real in-stock pages (Amazon ₹2,000 and ₹4,000, Flipkart ₹1,000), plus in-stock versions of the sold-out pages. They also cover: ping once per restock, retry after a failed delivery, nothing above ₹5,000, captcha and Cloudflare counted as "can't read", cards a shop hides when sold out, long alerts split under Telegram's limit, state saved across restarts, a corrupt state file, /status (ignoring other chats), the status page and `/health`, the token never reaching logs, every one of your links present in `targets.json`, and both deploy files checked against ModelScope's schema.
- **Docker image built and run.** The image was built and run against the live sites for about 13 minutes, over two runs. It ran with no Docker socket and its state in a mounted `/mnt/workspace`. The status page and `/health` answered on 7860, and it used about 120 MB of RAM. After a restart it loaded its saved state and didn't ping again for the cards it had already reported. The Gradio version was also started and served its page.
- **Real Telegram test alert** sent from the Docker image to chat 8892317804. Telegram accepted it.
- **Not tested:** an actual ModelScope deploy. That needs your upload. Amazon and KRGKart from ModelScope's network, and a restock happening live while the bot was watching, are also untested.
