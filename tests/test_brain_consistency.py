"""Numbers that must stay consistent day to day: first-seen dates survive the date repair,
accuracy counts each product once, product names are the most complete one, and the
dashboard labels after the first training."""
from datetime import date, timedelta

from brain import brain, community, insights

D0 = date(2026, 10, 1)


def _con(tmp_path):
    con = community.connect(tmp_path / "t.db")
    con.executescript(brain.SCHEMA)
    return con


# ------------------------------------------------------------------ first seen
class _Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


PAGE = """<h2>Home Depot Deals for 11/15/2026</h2><p>Grill Thermometer</p><p>527-997</p>
<h2>Home Depot Deals for 9/28/2026</h2><p>Toilet &#8211; SKU: 1003-951-328</p>"""


def test_repair_does_not_make_known_products_look_new(tmp_path, monkeypatch):
    con = _con(tmp_path)
    # what the old reader saved two weeks ago: both items with the newest list's date
    community.add_reports(con, "ppm", [{"sku": "527997", "reported_at": "2026-11-15"},
                                       {"sku": "1003951328", "reported_at": "2026-11-15"}])
    con.execute("UPDATE community_reports SET first_collected = '2026-11-14T23:00:00'")
    con.commit()
    monkeypatch.setattr(community.requests, "get", lambda *a, **k: _Resp(PAGE))
    monkeypatch.setattr(community.time, "sleep", lambda s: None)
    community.collect(con, {"ppm": "https://example.invalid/"})
    rows = con.execute("SELECT sku, reported_at, first_collected FROM community_reports ORDER BY sku").fetchall()
    # the toilet was re-added with its real date (9/28) but keeps the day it was first seen
    assert [(r["sku"], r["reported_at"]) for r in rows] == [("1003951328", "2026-09-28"), ("527997", "2026-11-15")]
    assert all(r["first_collected"] == "2026-11-14T23:00:00" for r in rows)


def test_genuinely_new_products_keep_todays_first_seen(tmp_path):
    con = _con(tmp_path)
    community.add_reports(con, "ppm", [{"sku": "111111", "reported_at": "2026-11-15"}])
    seen = community.first_seen(con)
    community.add_reports(con, "ppm", [{"sku": "222222", "reported_at": "2026-11-15"}])
    assert community.restore_first_seen(con, "ppm", seen) == 0


# ------------------------------------------------------------------ accuracy per product
def _day(con, k, items):
    d = (D0 + timedelta(days=k)).isoformat()
    community.add_reports(con, "pennyrecon", [{"sku": s, "name": f"item {s}", "reported_at": d,
                                               "states": st, "report_count": rc} for s, st, rc in items])
    brain.snapshot(con, d)
    return d


def test_a_product_picked_many_days_counts_once(tmp_path):
    con = _con(tmp_path)
    _day(con, 0, [("A", "TX", 1), ("B", "TX", 1)])
    for k in range(1, 6):                       # A is picked 5 days in a row, B once
        _day(con, k, [("A", f"TX,{'GA,NC,SC,AL'[:3 * k]}", k + 1), ("B", "TX", 1)])
        picks = [{"sku": "A", "name": "a", "states_gain_7d": 1}] + ([{"sku": "B", "name": "b", "states_gain_7d": 1}] if k == 1 else [])
        insights.log_predictions(con, {"spreading": picks}, today=(D0 + timedelta(days=k)).isoformat())
    _day(con, 8, [("A", "TX,GA,FL", 9), ("B", "TX", 1)])       # A reaches Florida
    _day(con, 30, [("C", "TX", 1)])
    acc = insights.evaluate(con)
    assert acc["spreading"] == {"judged": 2, "hits": 1, "rate": 0.5}   # not 6 judged / 5 hits
    assert acc["random"]["judged"] == 2                                  # A and B, once each


# ------------------------------------------------------------------ names
def test_the_most_complete_name_wins(tmp_path):
    con = _con(tmp_path)
    community.add_reports(con, "pennyrecon", [{"sku": "1", "name": "ONE+ HP 18V Pet Stick Vac", "reported_at": "2026-11-20"}])
    community.add_reports(con, "ppm", [{"sku": "1", "name": "RYOBI ONE+ HP 18V Pet Stick Vac", "reported_at": "2026-11-15"}])
    brain.snapshot(con, "2026-11-20")
    assert con.execute("SELECT name FROM item_snapshots").fetchone()[0] == "RYOBI ONE+ HP 18V Pet Stick Vac"
    assert community.hottest(con, days=10000)[0]["name"] == "RYOBI ONE+ HP 18V Pet Stick Vac"


# ------------------------------------------------------------------ dashboard wording
def test_dashboard_after_training(tmp_path, monkeypatch):
    from brain import dashboard
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "REPORTS", tmp_path / "reports")   # never write the real reports
    con = _con(tmp_path)
    for k in range(17):
        _day(con, k, [("A", "TX", 1)])
        con.execute("INSERT OR REPLACE INTO snapshot_runs VALUES (?, 1)", ((D0 + timedelta(days=k)).isoformat(),))
    con.commit()
    rep = {"trained": True, "reliable": False, "cv_auc": 0.79, "beats_chance": True,
           "baseline_auc": 0.87, "labeled": 100, "predictions": [], "spreading": [], "accuracy": {}}
    dashboard.render(con, {"pennyrecon": 1, "ppm": 1, "_new_rows": 0}, rep)
    md = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "Todavía aún" not in md and "aún no supera a la regla simple (AUC 0.87)" in md
    assert "🧠 aprendiendo" not in md and md.count("🧠 entrenado") == 3      # days 15, 16, 17
    assert "⏳ próxima corrida" in md and "🔄 en progreso" not in md
    assert "Paydirt ya no es fuente" in md and "cada producto cuenta una vez" in md


# ------------------------------------------------------------------ momentum floor
def _snap(con, sku, day, n_states, reports=1, fl=0):
    con.execute("INSERT OR REPLACE INTO item_snapshots (sku, snap_date, name, report_count, n_states, has_fl, "
                "n_sources, receipt, retail, days_listed) VALUES (?,?,?,?,?,?,1,0,1,1)",
                (sku, (D0 + timedelta(days=day)).isoformat(), "x", reports, n_states, fl))


def test_coming_back_into_the_window_is_not_a_gain(tmp_path):
    con = _con(tmp_path)
    for k in range(0, 6):
        _snap(con, "A", k, 3, 4)                 # 3 states for days 0..5
    for k in range(6, 12):
        _snap(con, "A", k, 0, 0)                 # reports aged out of the 14-day window
    d = (D0 + timedelta(days=12)).isoformat()
    assert brain.momentum(con, "A", d, 3, 4) == (0, 0)       # back with the same 3 states: no gain
    assert brain.momentum(con, "A", d, 5, 6) == (2, 2)       # 2 states beyond anything before: real gain


def test_real_growth_inside_the_week_still_counts(tmp_path):
    con = _con(tmp_path)
    _snap(con, "B", 0, 1, 1)
    for k in range(1, 7):
        _snap(con, "B", k, 1 + k, 2 * k)
    d = (D0 + timedelta(days=7)).isoformat()
    assert brain.momentum(con, "B", d, 8, 14) == (7, 13)     # base = oldest snapshot in the week (day 0: 1)


def test_recompute_momentum_fixes_stored_rows(tmp_path):
    con = _con(tmp_path)
    for k in range(0, 4):
        _snap(con, "A", k, 3)
    for k in range(4, 8):
        _snap(con, "A", k, 0)
    _snap(con, "A", 9, 3)
    con.execute("UPDATE item_snapshots SET states_gain_7d = 3 WHERE snap_date = ?", ((D0 + timedelta(days=9)).isoformat(),))
    assert brain.recompute_momentum(con) >= 1
    assert con.execute("SELECT states_gain_7d FROM item_snapshots WHERE snap_date = ?",
                       ((D0 + timedelta(days=9)).isoformat(),)).fetchone()[0] == 0


# ------------------------------------------------------------------ once in Florida
def test_an_item_that_reached_florida_never_counts_as_not_in_florida_again(tmp_path):
    con = _con(tmp_path)
    _snap(con, "A", 0, 2, 2, fl=0)
    _snap(con, "A", 5, 4, 5, fl=1)               # reached Florida
    _snap(con, "A", 20, 5, 9, fl=0)              # FL report aged out of the window
    con.execute("UPDATE item_snapshots SET states_gain_7d = 1 WHERE snap_date = ?", ((D0 + timedelta(days=20)).isoformat(),))
    _snap(con, "B", 20, 3, 3, fl=0)
    con.execute("UPDATE item_snapshots SET states_gain_7d = 1 WHERE sku = 'B'")
    con.commit()
    picks = insights.spreading(con, today=(D0 + timedelta(days=20)).isoformat())
    assert [p["sku"] for p in picks] == ["B"]
    rows = con.execute(f"SELECT sku, snap_date FROM item_snapshots s WHERE {brain.never_fl('s')}").fetchall()
    assert ("A", (D0 + timedelta(days=20)).isoformat()) not in [tuple(r) for r in rows]
    assert ("A", D0.isoformat()) in [tuple(r) for r in rows]   # before reaching FL it was a normal example


# ------------------------------------------------------------------ new vs backfilled
def test_old_products_that_arrive_late_are_not_new(tmp_path):
    con = _con(tmp_path)
    community.add_reports(con, "pennyrecon", [
        {"sku": "1", "reported_at": "2026-12-09"},     # reported yesterday: new
        {"sku": "2", "reported_at": "2026-10-20"},     # reported 7 weeks ago, reaches us today: backfill
        {"sku": "3", "reported_at": "2026-12-03"},     # exactly 7 days before: still new
    ])
    con.execute("UPDATE community_reports SET first_collected = '2026-12-10T07:00:00'")
    con.commit()
    assert community.new_and_backfilled(con, "2026-12-10") == (2, 1)
    assert community.new_and_backfilled(con, "2026-12-09") == (0, 0)
    assert community.new_and_backfilled(con, "2026-12-04", "2026-12-10") == (2, 1)


def test_hidden_model_picks_are_not_logged_or_scored(tmp_path):
    con = _con(tmp_path)
    _day(con, 0, [("A", "TX", 1)])
    rep = {"spreading": [], "predictions": [(0.9, "A", "a")], "reliable": False}
    insights.log_predictions(con, rep, today=D0.isoformat())
    assert con.execute("SELECT COUNT(*) FROM predictions WHERE method='network'").fetchone()[0] == 0
    insights.log_predictions(con, {**rep, "reliable": True}, today=D0.isoformat())
    assert con.execute("SELECT COUNT(*) FROM predictions WHERE method='network'").fetchone()[0] == 1
