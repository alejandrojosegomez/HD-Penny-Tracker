"""Which sources the brain reads, the retry when one fails, and purging a dropped source."""
import csv

import pytest

from brain import brain as learn
from brain import community, purge


def test_only_sources_that_allow_automated_reading():
    assert set(community.SOURCES) == {"pennyrecon", "ppm"} == set(community.PARSERS)
    assert not any("paydirt" in u or "pennycentral" in u for u in community.SOURCES.values())


class _Resp:
    def __init__(self, text, status=200):
        self.text, self.status = text, status

    def raise_for_status(self):
        if self.status >= 400:
            raise community.requests.HTTPError(f"HTTP {self.status}")


GOOD = "<h2>Home Depot Deals for 11/15/2026</h2><p>Grill Thermometer</p><p>527-997</p>"


@pytest.fixture()
def net(monkeypatch):
    """Queue of responses for requests.get; sleeps are recorded instead of waited."""
    queue, waits = [], []
    monkeypatch.setattr(community.requests, "get", lambda *a, **k: queue.pop(0))
    monkeypatch.setattr(community.time, "sleep", waits.append)
    return queue, waits


def test_a_failed_source_is_retried_once(net):
    queue, waits = net
    queue += [_Resp("<html>temporary error page</html>"), _Resp(GOOD)]
    items = community.fetch_items("ppm", "https://example.invalid/", "2026-11-29")
    assert [i["sku"] for i in items] == ["527997"]
    assert waits == [community.RETRY_WAIT]


def test_http_errors_are_retried_too(net):
    queue, waits = net
    queue += [_Resp("", 503), _Resp(GOOD)]
    assert community.fetch_items("ppm", "https://example.invalid/", "2026-11-29")
    assert waits == [community.RETRY_WAIT]


def test_two_failures_mark_the_source_as_failed(net, tmp_path):
    queue, waits = net
    queue += [_Resp("<html>nothing</html>"), _Resp("<html>still nothing</html>")]
    con = community.connect(tmp_path / "t.db")
    counts = community.collect(con, {"ppm": "https://example.invalid/"})
    assert counts["ppm"] == -1
    err = con.execute("SELECT error FROM collect_runs").fetchone()[0]
    assert "after 2 tries" in err
    assert waits[0] == community.RETRY_WAIT            # then the usual 2 s between sources


def test_a_source_that_works_first_time_is_asked_once(net, tmp_path):
    queue, waits = net
    queue += [_Resp(GOOD)]
    con = community.connect(tmp_path / "t.db")
    assert community.collect(con, {"ppm": "https://example.invalid/"})["ppm"] == 1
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
