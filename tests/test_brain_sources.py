"""Which sources the brain reads, the retry when one fails, and purging a dropped source."""
import csv

import pytest

from brain import brain as learn
from brain import community, purge


def test_only_sources_that_allow_automated_reading():
    assert set(community.SOURCES) == {"pennyrecon"} == set(community.PARSERS)
    banned = ("paydirt", "pennycentral", "pennypinchinmom", "scouter", "endless.page", "homedepot.com")
    assert not any(b in u for u in [*community.SOURCES.values(), *community.FALLBACK_URLS.values()]
                   for b in banned)


class _Resp:
    def __init__(self, text, status=200):
        self.text, self.status = text, status

    def raise_for_status(self):
        if self.status >= 400:
            raise community.requests.HTTPError(f"HTTP {self.status}")


GOOD = '[{"sku": "527997", "name": "Grill Thermometer", "lastSeenAt": "2026-11-28T15:00:00Z"}]'
URL = "https://example.invalid/items.json"


@pytest.fixture()
def net(monkeypatch):
    """Queue of responses for requests.get; sleeps are recorded instead of waited.
    No fallback URL, so the retry tests see only the main URL."""
    monkeypatch.setattr(community, "FALLBACK_URLS", {})
    queue, waits = [], []
    monkeypatch.setattr(community.requests, "get", lambda *a, **k: queue.pop(0))
    monkeypatch.setattr(community.time, "sleep", waits.append)
    return queue, waits


def test_a_failed_source_is_retried_once(net):
    queue, waits = net
    queue += [_Resp("<html>temporary error page</html>"), _Resp(GOOD)]
    items = community.fetch_items("pennyrecon", URL, "2026-11-29")
    assert [i["sku"] for i in items] == ["527997"]
    assert waits == [community.RETRY_WAIT]


def test_http_errors_are_retried_too(net):
    queue, waits = net
    queue += [_Resp("", 503), _Resp(GOOD)]
    assert community.fetch_items("pennyrecon", URL, "2026-11-29")
    assert waits == [community.RETRY_WAIT]


def test_two_failures_mark_the_source_as_failed(net, tmp_path):
    queue, waits = net
    queue += [_Resp("<html>nothing</html>"), _Resp("<html>still nothing</html>")]
    con = community.connect(tmp_path / "t.db")
    counts = community.collect(con, {"pennyrecon": URL})
    assert counts["pennyrecon"] == -1
    err = con.execute("SELECT error FROM collect_runs").fetchone()[0]
    assert "after 2 tries" in err
    assert waits[0] == community.RETRY_WAIT            # then the usual 2 s between sources


def test_a_source_that_works_first_time_is_asked_once(net, tmp_path):
    queue, waits = net
    queue += [_Resp(GOOD)]
    con = community.connect(tmp_path / "t.db")
    assert community.collect(con, {"pennyrecon": URL})["pennyrecon"] == 1
    assert community.RETRY_WAIT not in waits and queue == []


# ------------------------------------------------------------------ purge
def _brain_db(tmp_path):
    con = community.connect(tmp_path / "b.db")
    con.executescript(learn.SCHEMA)
    community.add_reports(con, "pennyrecon", [{"sku": "1", "reported_at": "2026-11-20", "states": "TX"}])
    community.add_reports(con, "paydirt", [{"sku": "1", "reported_at": "2026-11-16"},     # also on PennyRecon
                                           {"sku": "2", "reported_at": "2026-11-16"},     # only on Paydirt
                                           {"sku": "upc:0123", "reported_at": "2026-11-09"}])
    for sku in ("1", "2", "upc:0123"):
        con.execute("INSERT INTO item_snapshots (sku, snap_date, name, report_count, n_states, has_fl, "
                    "n_sources, receipt, retail, days_listed) VALUES (?, '2026-11-20', 'x', 1, 1, 0, 1, 0, 1, 1)",
                    (sku,))
    con.execute("INSERT INTO predictions VALUES ('2026-11-20', 'spreading', 1, '2', 'x', 0.5)")
    con.commit()
    return con


def test_purge_removes_the_source_and_items_only_it_reported(tmp_path):
    con = _brain_db(tmp_path)
    res = community.purge_source(con, "paydirt")
    assert res == {"reports": 3, "items": 2, "snapshots": 2, "predictions": 1}
    assert [r[0] for r in con.execute("SELECT DISTINCT source FROM community_reports")] == ["pennyrecon"]
    assert [r[0] for r in con.execute("SELECT sku FROM item_snapshots")] == ["1"]   # history of shared items kept
    assert community.purge_source(con, "paydirt") == {"reports": 0, "items": 0, "snapshots": 0, "predictions": 0}


def _csv_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_purge_command_rewrites_the_csv_state(tmp_path, capsys):
    from brain import store
    con = _brain_db(tmp_path)
    state = tmp_path / "state"
    store.save(con, state)
    purge.main(["paydirt", "--dry-run"], state=state)
    assert any(r["source"] == "paydirt" for r in _csv_rows(state / "community_reports.csv"))
    assert "would remove" in capsys.readouterr().out
    purge.main(["paydirt"], state=state)
    assert {r["source"] for r in _csv_rows(state / "community_reports.csv")} == {"pennyrecon"}
    assert [r["sku"] for r in _csv_rows(state / "item_snapshots.csv")] == ["1"]
    assert _csv_rows(state / "predictions.csv") == []


# ------------------------------------------- PennyRecon data file (items.json) ---
import json  # noqa: E402

PR_JSON = json.dumps([
    {"sku": "215583", "name": "Toilet", "internetNumber": "331755742", "upc": "732291231619",
     "retail": 99, "lastSeenAt": "2026-12-09T02:59:51.593Z", "reports": 271,
     "states": {"GA": 15, "FL": 22, "TX": 26}},
    {"sku": "1012-388-248", "name": "Lamp", "internetNumber": "$undefined", "upc": "",
     "retail": None, "lastSeenAt": "2026-12-08T15:00:00Z", "reports": None, "states": {}},
])


def test_pennyrecon_data_file_is_read_with_florida_dates():
    items = community.parse_pennyrecon(PR_JSON, "2026-12-09")
    a, b = items
    # 02:59 UTC on Dec 9 is the evening of Dec 8 in Florida, which is what the site shows
    assert (a["sku"], a["reported_at"], a["report_count"], a["states"]) == ("215583", "2026-12-08", 271, "GA,FL,TX")
    assert (a["internet_number"], a["upc"], a["retail"]) == ("331755742", "732291231619", 99.0)
    assert (b["sku"], b["internet_number"], b["upc"], b["retail"], b["states"]) == ("1012388248", None, None, None, None)


def test_pennyrecon_html_still_parses_as_the_fallback():
    page = ('<article class="card"><h3><a href="x">Hand Truck</a></h3><button data-copy="168674">'
            '<a href="https://www.homedepot.com/p/123456789">'
            '<span title="Dec 8, 2026">Last seen</span> 159 reports<b data-states="FL,TX"></b></article>')
    [it] = community.parse_pennyrecon(page, "2026-12-09")
    assert (it["sku"], it["reported_at"], it["report_count"], it["states"]) == ("168674", "2026-12-08", 159, "FL,TX")


def test_fallback_url_is_used_when_the_data_file_fails(net, monkeypatch):
    queue, _ = net
    monkeypatch.setattr(community, "FALLBACK_URLS", {"pennyrecon": "https://www.pennyrecon.com/"})
    html = ('<article class="card"><h3><a href="x">Hand Truck</a></h3><button data-copy="168674">'
            '<span title="Dec 8, 2026">Last seen</span></article>')
    queue += [_Resp("", 503), _Resp("", 503), _Resp(html)]          # json, json retry, home page
    items = community.fetch_items("pennyrecon", community.SOURCES["pennyrecon"], "2026-12-09")
    assert [i["sku"] for i in items] == ["168674"]


def test_upc_only_items_are_stored_under_their_known_sku(tmp_path):
    con = community.connect(tmp_path / "b.db")
    community.add_reports(con, "ppm", [{"sku": "upc:044882400190", "upc": "044882400190",
                                        "name": "Husky cord", "reported_at": "2026-11-15"}])
    community.add_reports(con, "pennyrecon", [{"sku": "277533", "upc": "044882400190",
                                               "name": "Husky cord", "reported_at": "2026-11-20"}])
    assert community.merge_upc_rows(con) == 1
    assert {r[0] for r in con.execute("SELECT sku FROM community_reports")} == {"277533"}
    assert community.merge_upc_rows(con) == 0


def test_existing_rows_learn_their_upc_without_duplicating(tmp_path):
    con = community.connect(tmp_path / "b.db")
    row = {"sku": "215583", "name": "Toilet", "reported_at": "2026-12-08", "report_count": 271}
    community.add_reports(con, "pennyrecon", [row])
    assert community.add_reports(con, "pennyrecon", [{**row, "upc": "732291231619"}]) == 1
    assert community.add_reports(con, "pennyrecon", [{**row, "upc": "732291231619"}]) == 0
    assert con.execute("SELECT COUNT(*), MAX(upc) FROM community_reports").fetchone()[:] == (1, "732291231619")


def test_florida_is_found_on_any_recent_row(tmp_path):
    """hottest() used MAX(states), one row's list: an FL report on another day was missed."""
    from datetime import date, timedelta
    con = community.connect(tmp_path / "b.db")
    d = lambda n: (date.today() - timedelta(days=n)).isoformat()  # noqa: E731
    community.add_reports(con, "pennyrecon", [
        {"sku": "1", "name": "x", "reported_at": d(3), "states": "FL"},
        {"sku": "1", "name": "x", "reported_at": d(1), "states": "TX,GA"}])
    [r] = community.hottest(con, days=7)
    assert "FL" in r["states"].split(",")


def test_snapshots_of_items_no_source_reports_are_pruned(tmp_path):
    con = community.connect(tmp_path / "b.db")
    con.executescript(learn.SCHEMA)
    community.add_reports(con, "pennyrecon", [{"sku": "1003910000", "name": "real", "reported_at": "2026-11-20"}])
    for sku in ("1003910000", "100391"):          # '100391' = an old misread of the same SKU
        con.execute("INSERT INTO item_snapshots (sku, snap_date, name, report_count, n_states, has_fl, "
                    "n_sources, receipt, retail, days_listed) VALUES (?, '2026-11-20', 'x', 1, 1, 0, 1, 0, 1, 1)", (sku,))
        con.execute("INSERT INTO predictions VALUES ('2026-11-20', 'spreading', 1, ?, 'x', 1)", (sku,))
    assert learn.prune_orphans(con) == {"item_snapshots": 1, "predictions": 1}
    assert [r[0] for r in con.execute("SELECT sku FROM item_snapshots")] == ["1003910000"]
    assert learn.prune_orphans(con) == {"item_snapshots": 0, "predictions": 0}
