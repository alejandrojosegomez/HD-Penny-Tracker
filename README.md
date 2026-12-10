<h1 align="center">HD Penny Tracker</h1>

<p align="center">
  Follows Home Depot penny items as the community reports them, learns which ones are spreading toward Florida, and tells me on Telegram every morning. Everything runs from public community lists: no store visits or scans are needed.
</p>

<p align="center">
  <img src="assets/dashboard.png" alt="Dashboard: items spreading toward Florida" width="900">
</p>

> Penny items never show as $0.01 online; that price lives only in the store register. This project follows what shoppers across the country report and learns which items are heading to Florida.

## What runs today

| Part | Status | What it does |
|---|---|---|
| **Penny Brain** (`brain/`) | ✅ Runs every day | Reads the public penny lists, tracks which items are spreading state to state, and sends the morning summary to Telegram. |
| **Store tracker** (`tracker/`) | ⏸️ Paused | Needs prices typed in from store visits, which I'm not doing now. The code stays for later; the brain does not depend on it. |
| **Automatic store prices** | ⛔ Removed | Home Depot's bot protection refuses automated price reads; the old scraper was deleted rather than worked around. |
| **Collector + API** (`tracker/collector/`, `/v1`) | 🧪 Built, no live source | Ready for a permitted data provider; today it only runs on mock data. |

## Penny Brain: the daily Telegram summary

Once every morning (Florida) a GitHub Actions workflow (`.github/workflows/brain-daily.yml`) runs `python -m brain.run`. GitHub starts scheduled runs hours late, so the workflow has several schedules; the first one that starts after 5:00 AM Florida time runs (after a quick self-test) and the others stop, so there is one summary a day with no button to press. The "Run workflow" button only runs if today has not run yet (or with *force*).

1. **Collect**: pulls the public Home Depot penny lists from PennyRecon: its public data file with every item it tracks (~600, live and older, with the states that reported each one); its home page is the fallback. Only sites whose terms allow automated reading are used: Paydirt, Penny Pinchin' Mom, PennyCentral, Scouter and Endless prohibit it, so they are not read (items already collected from Penny Pinchin' Mom are kept). A failed read is retried once before it is reported as an error.
2. **Track**: records every item, which states reported it and when, and finds the items that are gaining states but haven't reached Florida yet.
3. **Learn**: saves a daily snapshot. After 15 days of history a small model (a class-balanced random forest) starts predicting which items will reach Florida within 14 days, and it retrains every day. Its picks are only shown once it beats both chance and the best simple one-feature rule. Its hit rate is measured from 2026-12-01.
4. **Report**: commits the results back to the repo ([brain/README.md](brain/README.md), [daily reports](brain/reports/README.md), [products.csv](brain/products.csv)) and sends the summary to Telegram.

<p align="center">
  <img src="assets/telegram-penny-brain.png" alt="Penny Brain daily Telegram message" width="360">
</p>

The message shows the day count, how many products are known, the items reported **in Florida** in the last 7 days, the items **spreading** (gaining states, not in Florida yet), and the learning progress. While it runs, the message shows a spinning-penny animation that turns into the check mark when done. If a run fails, an alert goes to Slack.

The dashboard reads the brain's data straight from GitHub: **🔥 Se están extendiendo**, **📍 En Florida** and **📦 Todos los productos**.

## Store tracker: my four stores (paused)

> Paused: it only works with prices typed in from store visits. Nothing below is needed for the daily brain. While it is paused, the dashboard hides its *Vigilados* and *Alertas* views (remove the `hidden` attributes under "Mis tiendas" in `web/index.html` to show them again).

Stores live in `config/stores.yaml`: `0260` West Melbourne, `6381` N Melbourne, `6336` Palm Bay, `0430` Viera.

**How it works when used.** Prices are typed in from the shelf or the Home Depot app, with the **✍️ Anotar un precio** form in the dashboard's *Vigilados* view or:

```bash
python -m tracker price 335104182 0260 0.01 --was 59.97 --qty 3   # internet #, store, price now
```

Every observation is appended to `price_history`; nothing is overwritten, so the markdown count and time on the shelf are real numbers. Each entry is scored right away by `tracker/detect.py`:

<p align="center"><img src="assets/lifecycle.svg" alt="Clearance lifecycle" width="960"></p>

<p align="center"><img src="assets/scoring.svg" alt="Scoring" width="960"></p>

At **45+** an item shows up under *Alertas* as "watch"; at **70+** the bot also sends an alert with the store, price, discount, stock and the reasons. The original price is what the discount is computed from (reused from the last entry when left out), and `--qty` tells the score whether the shelf has stock. A single sighting at 99% off scores 50: the score climbs with repeated markdowns, time at the price with stock, and community reports.

The "ZMA flip" is the one remote signal that an item was probably pennied: it jumps back to full price and goes *unavailable* in that store right after sitting at deep clearance with stock.

### Why there is no automatic scraping

The tracker was first built to read prices from homedepot.com itself. Home Depot's Akamai Bot Manager refuses that, and this project does **not** try to get around it: no CAPTCHA solving, stealth browsing, fingerprint spoofing or proxy rotation. That client was removed. Automatic prices can only come from a permitted data provider (`PRICE_PROVIDER=licensed_api`), and any refusal ends the run.

## Collector and API

A collection engine and an authenticated JSON API sit on top of the tracker, so other apps can read the data and a permitted data provider can be plugged in later:

* **Collector**: `python -m tracker collect` for the whole watchlist, single products, SKUs or stores. It has a request budget, an optional cache, validates every observation, records each job, and stops on any refusal.
* **API** (`/v1`, FastAPI, `X-API-Key` header): products, stores, price history, observation submission, collection jobs, monitoring. Interactive docs at `http://localhost:8000/docs`.
* **📈 Monitoreo** view in the dashboard: job status, last successful run, provider errors, API usage, price changes.

**No live data source is connected.** The `mock` and `sample` providers return made-up data, marked `mocked` in the database, and `licensed_api` is an empty integration point. Configuration, endpoints and what a live source would need are in [docs/PLATFORM.md](docs/PLATFORM.md).

## Run it

**Penny Brain**: nothing to run. It's scheduled on GitHub; it needs the `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` repository secrets (plus `SLACK_WEBHOOK_URL` for failure alerts). To run it by hand: Actions → *Brain daily* → *Run workflow*, or locally:

```bash
pip install -r brain/requirements.txt
python -m brain.run --no-send        # prints the Telegram message instead of sending it
```

**Store tracker and dashboard** (Python 3.12):

```bash
git clone https://github.com/alejandrojosegomez/HD-Penny-Tracker.git && cd HD-Penny-Tracker
cp .env.example .env                 # Telegram token + chat id
pip install -r requirements-dev.txt

python -m tracker add 1006423739 --category lighting   # internet number = number at the end of the product URL
python -m tracker price 1006423739 0260 0.06 --was 129 --qty 2
python -m tracker serve              # dashboard + API → http://localhost:8000
python -m tracker run                # worker: community lists every morning, re-scoring through the day
python -m tracker status             # last runs + counts
```

**Docker (optional).** The repo also includes a `Dockerfile` and `docker-compose.yml` that run the worker and the dashboard in containers (`docker compose up -d --build`). It's not required; see [docs/PLATFORM.md](docs/PLATFORM.md) for the details and Windows commands.

**Storage** is SQLite (`data/tracker.db`) by default; set `DATABASE_MODE=supabase` to also write to Postgres (`supabase/schema.sql`).

## Stack

Python 3.12 · FastAPI + Server-Sent Events · SQLite / Supabase · APScheduler · scikit-learn (Penny Brain) · GitHub Actions · Telegram Bot API

```
brain/          daily community collection, spreading analysis, prediction model, Telegram summary
tracker/
  manual.py     manual prices                    detect.py     scoring → alerts
  storage.py    SQLite / Supabase                notify.py     Telegram
  community.py  public penny lists → watchlist   scheduler.py  worker jobs
  web.py        dashboard + /api                 api_v1.py     authenticated /v1 API
  collector/    collection engine, budget, cache, validation, jobs, monitoring
  providers/    data-source adapters: mock, sample, licensed_api (stub)
  cli.py        python -m tracker …
web/index.html  the dashboard
```

## Notes

- Personal use, low volume, nothing behind a login, nothing resold.
- Buying a penny is legal; the store can still say no. Don't swap tags, don't hide stock, don't argue.

## Roadmap

- [ ] Connect a permitted store-level price source (see [docs/PLATFORM.md](docs/PLATFORM.md#connecting-a-permitted-live-source))
- [x] Penny Brain's first training (day 15, 2026-11-29) and accuracy tracking from 2026-12-01
- [ ] Lowe's module

## License

MIT – see [LICENSE](LICENSE.md).

---

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/signature-light.png">
    <img src="assets/signature-dark.png" alt="Alejandro Gomez" width="360">
  </picture>
</p>
