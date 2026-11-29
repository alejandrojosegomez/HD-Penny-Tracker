"""Community penny feed -> local SQLite database (brain/state/brain.db).

    python -m brain.community          # fetch all sources, save, print summary
    python -m brain.community --top 30 # show the 30 hottest items

Sources (plain HTML, robots.txt allows these pages; fetched once a day):
  pennyrecon  - cards with SKU, internet #, retail, last seen, #reports, #states
  ppm         - Penny Pinchin' Mom dated lists ("Name - SKU: 1003-951-328" or the SKU on the next line)
Only sources whose terms allow automated reading are used. Paydirt (paydirt.gg) and
PennyCentral prohibit scraping in their terms of service, so they are not read; Paydirt was
dropped on 2026-11-29 and its rows purged (see purge_source). PennyCentral can be added if
it grants permission.
"""
from __future__ import annotations

import argparse
import html as htmllib
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path

import requests

DB_PATH = Path(__file__).parent / "state" / "brain.db"
UA = {"User-Agent": "Mozilla/5.0 (personal penny tracker; 1 request/day per source)"}

SOURCES = {
    "pennyrecon": "https://www.pennyrecon.com/",
    "ppm": "https://pennypinchinmom.com/home-depot-penny-list/",
}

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


def parse_pennyrecon(page: str, today: str) -> list[dict]:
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
            "internet_number": inet[1] if inet else None,
            "name": htmllib.unescape(name[1]).strip() if name else None,
            "retail": float(retail[1].replace(",", "")) if retail else None,
            "reported_at": (_parse_mdy(seen[1]) if seen else None) or today,
            "report_count": int(reports[1]) if reports else None,
            "states": states[1] if states else None,
            "receipt_confirmed": int("Receipt confirmed" in card),
        })
    return out


PPM_HEADER = re.compile(r"Home Depot (?:Deals|Penny List) for (?:the week of )?(\d{1,2}/\d{1,2}/\d{4})")
_PPM_SKU = r"\d{12,13}|\d{4}-\d{3}-\d{3}|\d{3}-\d{3}|\d{10}|\d{6}"   # 12-13 digits = a UPC barcode
PPM_INLINE = re.compile(rf"^(?P<name>.{{5,200}}?)\s*[–-]?\s*SKU:?\s*(?P<sku>{_PPM_SKU})$")   # "Name – SKU: 1003-951-328"
PPM_BARE = re.compile(rf"^(?:SKU:?\s*)?(?P<sku>{_PPM_SKU})$")                            # "1009-074-829" under the name


def _ppm_id(raw: str) -> dict:
    """SKU digits, or a UPC (12-13 digits) stored as 'upc:<digits>' (the brain's UPC convention)."""
    d = digits(raw)
    return {"sku": f"upc:{d}", "upc": d} if len(d) >= 12 else {"sku": d}


class LayoutChanged(ValueError):
    """The page has a list we could not read: fail loudly instead of silently missing it."""


def parse_ppm(page: str, today: str) -> list[dict]:
    """Penny Pinchin' Mom: dated sections ("Home Depot Deals for 11/15/2026"), newest first.

    Each item takes the date of the section it is in (older lists stay on the page and
    must not look like new reports). Two item layouts are in use:
      * "Name – SKU: 1003-951-328" on one line (older lists)
      * the name on one line and the SKU alone on the next line, e.g. "215-583" (since 11/15/2026)
    If the newest section yields no items the layout changed again: LayoutChanged is raised.
    """
    text = htmllib.unescape(re.sub(r"<[^>]+>", "\n", page))
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    out: list[dict] = []
    when = None                       # date of the current section; None before the first one
    per_section: dict[str, int] = {}
    newest = None
    for i, ln in enumerate(lines):
        h = PPM_HEADER.search(ln)
        if h:
            when = _parse_mdy(h[1])
            if when:
                per_section.setdefault(when, 0)
                newest = max(newest or when, when)
            continue
        if when is None:
            continue
        m = PPM_INLINE.match(ln)
        if m:
            name, sku = m["name"], m["sku"]
        else:
            m = PPM_BARE.match(ln)
            prev = lines[i - 1] if i else ""
            if not m or PPM_HEADER.search(prev) or PPM_BARE.match(prev) or not 5 <= len(prev) <= 200:
                continue
            name, sku = prev, m["sku"]
        out.append({**_ppm_id(sku), "name": name.strip(" –-"), "reported_at": when})
        per_section[when] += 1
    if newest is None:                # no dated sections at all: old single-list behaviour
        for m in re.finditer(rf"([^\n]{{5,200}}?)\s*[–-]?\s*SKU:?\s*({_PPM_SKU})", text):
            out.append({**_ppm_id(m[2]), "name": m[1].strip(" –-"), "reported_at": today})
    elif per_section[newest] == 0:
        raise LayoutChanged(f"the newest list ({newest}) has no items we can read - page layout may have changed")
    return out


def repair_dates(con: sqlite3.Connection, source: str, items: list[dict]) -> int:
    """For every list date still on the page, removes this source's rows with that date whose
    SKU is not in that list. Before 2026-11-23 every Penny Pinchin' Mom item (lists back to
    July) was saved with the newest list's date of that day (9/28, later 11/15), which made old
    items look freshly reported; the same run re-adds them with their real dates. Rows with
    dates no longer on the page are left alone. Returns rows removed."""
    by_date: dict[str, set[str]] = {}
    for it in items:
        by_date.setdefault(it["reported_at"], set()).add(it["sku"])
    removed = 0
    for when, keep in by_date.items():
        marks = ",".join("?" for _ in keep)
        cur = con.execute(f"DELETE FROM community_reports WHERE source=? AND reported_at=? AND sku NOT IN ({marks})",
                          (source, when, *keep))
        removed += cur.rowcount
    con.commit()
    return removed


PARSERS = {"pennyrecon": parse_pennyrecon, "ppm": parse_ppm}
# sources whose whole page is re-read every day with one date per list: rows wrongly dated
# with the newest list date are repaired on every run (see repair_dates)
DATED_SOURCES = {"ppm"}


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
                 receipt_confirmed = MAX(receipt_confirmed, excluded.receipt_confirmed),
                 last_collected = excluded.last_collected
               WHERE COALESCE(excluded.report_count, report_count) IS NOT report_count
                  OR COALESCE(excluded.states, states) IS NOT states
                  OR COALESCE(excluded.internet_number, internet_number) IS NOT internet_number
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


def fetch_items(name: str, url: str, today: str, retries: int = RETRIES, wait: float = RETRY_WAIT) -> list[dict]:
    """Downloads and parses one source. A network error, an HTTP error, a page with 0 items
    or an unreadable layout is retried once after `wait` seconds before it counts as a failure."""
    last: Exception | None = None
    for attempt in range(retries + 1):
        if attempt:
            print(f"[community] {name}: {last} - trying again in {wait:.0f}s")
            time.sleep(wait)
        try:
            r = requests.get(url, headers=UA, timeout=30)
            r.raise_for_status()
            items = PARSERS[name](r.text, today)
            if not items:
                raise ValueError("0 items parsed - page layout may have changed")
            return items
        except Exception as e:
            last = e
    raise type(last)(f"{last} (after {retries + 1} tries)") if isinstance(last, ValueError) else last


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
            if name in DATED_SOURCES:
                fixed = repair_dates(con, name, items)
                if fixed:
                    print(f"[community] {name}: removed {fixed} rows saved with the wrong list date")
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
    counts["_new_rows"] = con.execute("SELECT COUNT(*) FROM community_reports").fetchone()[0] - before
    return counts


def is_reported(con: sqlite3.Connection, internet_number: str | None = None,
                sku: str | None = None, days: int = 14) -> bool:
    q = ["date(reported_at) >= date('now', ?)"]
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
    """Items seen recently, ranked by #sources, reports and receipt confirmation."""
    return con.execute(
        """SELECT sku, MAX(name) AS name, MAX(internet_number) AS internet_number,
                  MAX(retail) AS retail, COUNT(DISTINCT source) AS sources,
                  COALESCE(MAX(report_count), 0) AS reports, MAX(receipt_confirmed) AS receipt,
                  MAX(reported_at) AS last_seen, GROUP_CONCAT(DISTINCT source) AS seen_on,
                  MAX(states) AS states
           FROM community_reports
           WHERE date(reported_at) >= date('now', ?)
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
