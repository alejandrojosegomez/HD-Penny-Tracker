"""Community penny feed -> local SQLite database (brain/state/brain.db).

    python -m brain.community          # fetch all sources, save, print summary
    python -m brain.community --top 30 # show the 30 hottest items

Sources (robots.txt allows these pages; each is fetched once a day):
  pennyrecon  - its public data file /data/items.json (linked in the site footer): every item
                it tracks, live and older (~600), with SKU, UPC, internet #, retail, last seen,
                #reports and reports per state. The home page cards (~300 live items) are the
                fallback if the file is unavailable.
Only sources whose terms allow automated reading are used. Paydirt, Penny Pinchin' Mom,
PennyCentral, Scouter and Endless prohibit bots or scraping in their terms, so they are not
read. Paydirt was dropped on 2026-11-29 (its rows purged, see purge_source); Penny Pinchin' Mom
stopped being read on 2026-12-09 (rows already collected are kept). A site can be added if it
grants permission.
"""
from __future__ import annotations

import argparse
import html as htmllib
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

DB_PATH = Path(__file__).parent / "state" / "brain.db"
UA = {"User-Agent": "Mozilla/5.0 (personal penny tracker; 1 request/day per source)"}

SOURCES = {
    "pennyrecon": "https://www.pennyrecon.com/data/items.json",
}

# tried when the main URL fails or yields nothing (same parser, which reads both formats)
FALLBACK_URLS = {"pennyrecon": "https://www.pennyrecon.com/"}
SOURCE_TZ = ZoneInfo("America/New_York")    # the dates PennyRecon shows on its pages

SCHEMA = """
CREATE TABLE IF NOT EXISTS community_reports (
  id INTEGER PRIMARY KEY,
  sku TEXT NOT NULL,                 -- digits only, e.g. '1015277793' or '215583'
  internet_number TEXT,
  upc TEXT,
  name TEXT,
  retail REAL,
  source TEXT NOT NULL,
  source_url TEXT,
  reported_at TEXT NOT NULL,         -- date the source says it was seen (YYYY-MM-DD)
  report_count INTEGER,              -- how many people reported it (if the source says)
  states TEXT,                       -- comma list, e.g. 'FL,TX'
  receipt_confirmed INTEGER DEFAULT 0,
  first_collected TEXT NOT NULL,
  last_collected TEXT NOT NULL,
  UNIQUE (sku, source, reported_at)
);
CREATE INDEX IF NOT EXISTS cr_sku ON community_reports (sku);
CREATE INDEX IF NOT EXISTS cr_inet ON community_reports (internet_number);
CREATE TABLE IF NOT EXISTS collect_runs (
  id INTEGER PRIMARY KEY, source TEXT, ran_at TEXT, status TEXT, items INTEGER, error TEXT
);
"""


def digits(s: str | None) -> str:
    return re.sub(r"\D", "", s or "")


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


# ---------------------------------------------------------------- parsers ---
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _parse_mdy(text: str) -> str | None:
    m = re.search(r"\b(" + "|".join(MONTHS) + r")[a-z]* (\d{1,2}), (\d{4})", text)
    if m:
        return date(int(m[3]), MONTHS.index(m[1][:3]) + 1, int(m[2])).isoformat()
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text)
    if m:
        return date(int(m[3]), int(m[1]), int(m[2])).isoformat()
    return None


def _inet(v) -> str | None:
    """A Home Depot internet number is 9 digits; anything else ('$undefined', '') is None."""
    v = str(v or "").strip()
    return v if re.fullmatch(r"\d{9}", v) else None


def parse_pennyrecon(page: str, today: str) -> list[dict]:
    """PennyRecon's items.json (a JSON list) or, as a fallback, its home page HTML."""
    if page.lstrip().startswith("["):
        return parse_pennyrecon_json(page, today)
    return parse_pennyrecon_html(page, today)


def parse_pennyrecon_json(page: str, today: str) -> list[dict]:
    """One row per item. lastSeenAt is UTC; the site (and our older rows, read from its
    HTML) show it as a US Eastern date, so it is converted the same way. That keeps
    reported_at identical to what the HTML gave, so switching formats adds no duplicates."""
    import json
    out = []
    for it in json.loads(page):
        sku = digits(it.get("sku"))
        if not sku:
            continue
        seen = it.get("lastSeenAt") or ""
        try:
            when = (datetime.fromisoformat(seen.replace("Z", "+00:00"))
                    .astimezone(SOURCE_TZ).date().isoformat())
        except ValueError:
            when = today
        states = it.get("states") or {}
        upc = digits(it.get("upc"))
        out.append({
            "sku": sku,
            "internet_number": _inet(it.get("internetNumber")),
            "upc": upc if len(upc) >= 12 else None,
            "name": (it.get("name") or "").strip() or None,
            "retail": float(it["retail"]) if it.get("retail") else None,
            "reported_at": min(when, today),          # never in the future
            "report_count": int(it["reports"]) if it.get("reports") else None,
            "states": ",".join(states) if states else None,
            "receipt_confirmed": 0,
        })
    return out


def parse_pennyrecon_html(page: str, today: str) -> list[dict]:
    out = []
    for card in re.findall(r'<article class="card[^"]*".*?</article>', page, re.S):
        sku = digits(re.search(r'data-copy="([\d-]+)"', card)[1]) if 'data-copy="' in card else ""
        if not sku:
            continue
        name = re.search(r"<h3>.*?>([^<]+)</a></h3>", card, re.S)
        inet = re.search(r'homedepot\.com/p/(?:[^"]*/)?(\d{9})"', card)
        retail = re.search(r"\$([\d,.]+) retail", card)
        seen = re.search(r'<span title="([^"]+)">Last seen', card)
        reports = re.search(r"(\d+) reports?<", card)
        states = re.search(r'data-states="([^"]*)"', card)
        out.append({
            "sku": sku,
            "internet_number": _inet(inet[1]) if inet else None,
            "name": htmllib.unescape(name[1]).strip() if name else None,
            "retail": float(retail[1].replace(",", "")) if retail else None,
            "reported_at": (_parse_mdy(seen[1]) if seen else None) or today,
            "report_count": int(reports[1]) if reports else None,
            "states": states[1] if states else None,
            "receipt_confirmed": int("Receipt confirmed" in card),
        })
    return out


PARSERS = {"pennyrecon": parse_pennyrecon}


# ------------------------------------------------------------------ store ---
def add_reports(con: sqlite3.Connection, source: str, items: list[dict],
                source_url: str | None = None) -> int:
    """Upsert reports; returns rows inserted or actually changed.

    An existing row is only touched when the source changed its data, so last_collected
    means "last run that changed this row". Before, every run rewrote last_collected on
    all ~600 rows and the daily commit showed hundreds of fake changes.
    """
    now = datetime.now().isoformat(timespec="seconds")
    new = 0
    for it in items:
        cur = con.execute(
            """INSERT INTO community_reports
               (sku, internet_number, upc, name, retail, source, source_url, reported_at,
                report_count, states, receipt_confirmed, first_collected, last_collected)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT (sku, source, reported_at) DO UPDATE SET
                 report_count = COALESCE(excluded.report_count, report_count),
                 states = COALESCE(excluded.states, states),
                 internet_number = COALESCE(excluded.internet_number, internet_number),
                 upc = COALESCE(excluded.upc, upc),
                 receipt_confirmed = MAX(receipt_confirmed, excluded.receipt_confirmed),
                 last_collected = excluded.last_collected
               WHERE COALESCE(excluded.report_count, report_count) IS NOT report_count
                  OR COALESCE(excluded.states, states) IS NOT states
                  OR COALESCE(excluded.internet_number, internet_number) IS NOT internet_number
                  OR COALESCE(excluded.upc, upc) IS NOT upc
                  OR MAX(receipt_confirmed, excluded.receipt_confirmed) IS NOT receipt_confirmed""",
            (it["sku"], it.get("internet_number"), it.get("upc"), it.get("name"),
             it.get("retail"), source, source_url, it["reported_at"], it.get("report_count"),
             it.get("states"), it.get("receipt_confirmed", 0), now, now),
        )
        new += cur.rowcount
    con.commit()
    return new


RETRIES = 1          # one more try when a source fails (on 2026-11-29 Paydirt answered with no
RETRY_WAIT = 30      # data at 6:58 AM and normal data later); a second failure is reported


def _get_items(name: str, url: str, today: str) -> list[dict]:
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    items = PARSERS[name](r.text, today)
    if not items:
        raise ValueError("0 items parsed - page layout may have changed")
    return items


def fetch_items(name: str, url: str, today: str, retries: int = RETRIES, wait: float = RETRY_WAIT) -> list[dict]:
    """Downloads and parses one source. A network error, an HTTP error, a page with 0 items
    or an unreadable layout is retried once after `wait` seconds; then the source's fallback
    URL (if any) is tried once before it counts as a failure."""
    last: Exception | None = None
    for attempt in range(retries + 1):
        if attempt:
            print(f"[community] {name}: {last} - trying again in {wait:.0f}s")
            time.sleep(wait)
        try:
            return _get_items(name, url, today)
        except Exception as e:
            last = e
    fallback = FALLBACK_URLS.get(name)
    if fallback and fallback != url:
        print(f"[community] {name}: {last} - using the fallback {fallback}")
        try:
            return _get_items(name, fallback, today)
        except Exception as e:
            last = e
    raise type(last)(f"{last} (after {retries + 1} tries)") if isinstance(last, ValueError) else last


def merge_upc_rows(con: sqlite3.Connection) -> int:
    """Some older rows (from Penny Pinchin' Mom) are keyed by a UPC barcode ('upc:<digits>')
    instead of a SKU. Once PennyRecon tells us which SKU has that UPC, the row is re-keyed to the
    SKU so one product is not counted twice. A row
    that would collide with one already stored under the SKU is dropped. Returns rows merged."""
    rows = con.execute("""SELECT c.id, k.sku FROM community_reports c
                          JOIN (SELECT upc, MAX(sku) sku FROM community_reports
                                WHERE upc IS NOT NULL AND upc != '' AND sku NOT LIKE 'upc:%'
                                GROUP BY upc) k ON 'upc:' || k.upc = c.sku""").fetchall()
    for r in rows:
        con.execute("UPDATE OR IGNORE community_reports SET sku = ? WHERE id = ?", (r[1], r[0]))
        con.execute("DELETE FROM community_reports WHERE id = ? AND sku LIKE 'upc:%'", (r[0],))
    con.commit()
    return len(rows)


def purge_source(con: sqlite3.Connection, source: str) -> dict[str, int]:
    """Removes everything a dropped source contributed: its reports, plus the daily snapshots
    and logged predictions of items that no other source has reported. Items that other
    sources also reported keep their snapshots (they were what the brain knew on that day)."""
    before = {r[0] for r in con.execute("SELECT DISTINCT sku FROM community_reports")}
    reports = con.execute("DELETE FROM community_reports WHERE source=?", (source,)).rowcount
    after = {r[0] for r in con.execute("SELECT DISTINCT sku FROM community_reports")}
    gone = sorted(before - after)
    snaps = preds = 0
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for i in range(0, len(gone), 500):
        chunk = gone[i:i + 500]
        marks = ",".join("?" for _ in chunk)
        if "item_snapshots" in tables:
            snaps += con.execute(f"DELETE FROM item_snapshots WHERE sku IN ({marks})", chunk).rowcount
        if "predictions" in tables:
            preds += con.execute(f"DELETE FROM predictions WHERE sku IN ({marks})", chunk).rowcount
    con.commit()
    return {"reports": reports, "items": len(gone), "snapshots": snaps, "predictions": preds}


def collect(con: sqlite3.Connection | None = None, sources=SOURCES) -> dict[str, int]:
    con = con or connect()
    today = date.today().isoformat()
    before = con.execute("SELECT COUNT(*) FROM community_reports").fetchone()[0]
    counts = {}
    for name, url in sources.items():
        try:
            items = fetch_items(name, url, today)
            add_reports(con, name, items, url)
            counts[name] = len(items)
            con.execute("INSERT INTO collect_runs (source, ran_at, status, items) VALUES (?,?,?,?)",
                        (name, datetime.now().isoformat(timespec="seconds"), "ok", len(items)))
        except Exception as e:  # fail loudly but keep going with other sources
            counts[name] = -1
            print(f"[community] {name} FAILED: {e}")
            con.execute("INSERT INTO collect_runs (source, ran_at, status, items, error) VALUES (?,?,?,?,?)",
                        (name, datetime.now().isoformat(timespec="seconds"), "error", 0, str(e)[:500]))
        con.commit()
        time.sleep(2)
    merged = merge_upc_rows(con)
    if merged:
        print(f"[community] merged {merged} UPC-only rows into their SKU")
    counts["_new_rows"] = con.execute("SELECT COUNT(*) FROM community_reports").fetchone()[0] - before
    return counts


def is_reported(con: sqlite3.Connection, internet_number: str | None = None,
                sku: str | None = None, days: int = 14) -> bool:
    q = ["date(reported_at) >= date('now', 'localtime', ?)"]
    args: list = [f"-{days} day"]
    keys = []
    if internet_number:
        keys.append("internet_number = ?"); args.append(internet_number)
    if sku:
        keys.append("sku = ?"); args.append(digits(sku))
    if not keys:
        return False
    sql = f"SELECT 1 FROM community_reports WHERE {q[0]} AND ({' OR '.join(keys)}) LIMIT 1"
    return con.execute(sql, args).fetchone() is not None


def hottest(con: sqlite3.Connection, days: int = 14, limit: int = 25) -> list[sqlite3.Row]:
    """Items seen recently, ranked by #sources, reports and receipt confirmation.
    states is every state any of the item's recent rows mentions (comma list, may repeat):
    taking only one row's list missed Florida for items whose FL report was on another day."""
    return con.execute(
        """SELECT sku, MAX(name) AS name, MAX(internet_number) AS internet_number,
                  MAX(retail) AS retail, COUNT(DISTINCT source) AS sources,
                  COALESCE(MAX(report_count), 0) AS reports, MAX(receipt_confirmed) AS receipt,
                  MAX(reported_at) AS last_seen, GROUP_CONCAT(DISTINCT source) AS seen_on,
                  GROUP_CONCAT(states, ',') AS states
           FROM community_reports
           WHERE date(reported_at) >= date('now', 'localtime', ?)
           GROUP BY sku
           ORDER BY sources DESC, receipt DESC, reports DESC, last_seen DESC
           LIMIT ?""", (f"-{days} day", limit)).fetchall()


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--no-fetch", action="store_true")
    a = ap.parse_args()
    con = connect()
    if not a.no_fetch:
        print("collected:", collect(con))
    total = con.execute("SELECT COUNT(*), COUNT(DISTINCT sku) FROM community_reports").fetchone()
    print(f"database: {total[0]} reports, {total[1]} distinct items\n")
    for r in hottest(con, limit=a.top):
        fl = " FL!" if r["states"] and "FL" in r["states"].split(",") else ""
        print(f"{r['sources']} src | {r['reports']:>3} rep | {'receipt' if r['receipt'] else '       '} | "
              f"{r['last_seen']} | SKU {r['sku']:<10} | ${r['retail'] or 0:>7.2f} | {(r['name'] or '')[:60]}{fl}")
