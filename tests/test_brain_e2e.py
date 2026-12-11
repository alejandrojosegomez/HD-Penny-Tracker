"""End-to-end: 30 simulated days -> training -> predictions -> pages (no in-store scans)."""
import random
from datetime import date, timedelta

from brain import brain, community, dashboard


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(brain, "DATA", tmp_path)
    monkeypatch.setattr(brain, "MODEL_PATH", tmp_path / "model.joblib")
    monkeypatch.setattr(brain, "REPORT_PATH", tmp_path / "model_report.json")
    monkeypatch.setattr(dashboard, "ROOT", tmp_path)
    monkeypatch.setattr(dashboard, "REPORTS", tmp_path / "reports")
    con = community.connect(tmp_path / "brain.db")
    con.executescript(brain.SCHEMA)
    monkeypatch.setattr(brain, "connect", lambda: con)
    return con


def _simulate(con, days=30, items=60):
    rnd = random.Random(1)
    today = date.today()
    start = today - timedelta(days=days - 1)
    plan = {}
    for i in range(items):
        sku = str(1000000000 + i)
        first = start + timedelta(days=rnd.randint(0, days - 18))
        reaches_fl = i % 2 == 0
        plan[sku] = (first, first + timedelta(days=rnd.randint(3, 10)) if reaches_fl else None)
    for k in range(days):
        d = start + timedelta(days=k)
        for sku, (first, fl_day) in plan.items():
            if first <= d <= first + timedelta(days=14):
                states = "TX,GA" + (",FL" if fl_day and d >= fl_day else "")
                community.add_reports(con, "pennyrecon", [{
                    "sku": sku, "name": f"RYOBI drill {sku}" if int(sku) % 3 else f"LED lamp {sku}",
                    "reported_at": d.isoformat(), "states": states, "retail": 20 + int(sku) % 50,
                    # items that reach FL are the popular ones: a real pattern to learn
                    "report_count": 5 + int(sku) % 40 + (80 if fl_day else 0)}])
        brain.snapshot(con, d.isoformat())
    con.execute("INSERT INTO collect_runs (source, ran_at, status, items) VALUES "
                "('pennyrecon', ?, 'ok', 60)", (today.isoformat(),))
    con.commit()


def test_full_daily_cycle(tmp_path, monkeypatch):
    con = _setup(tmp_path, monkeypatch)
    _simulate(con)
    # two earlier trainings that also beat chance and the rule (picks need STREAK_DAYS in a row)
    _last = date.fromisoformat(con.execute("SELECT MAX(snap_date) FROM item_snapshots").fetchone()[0])
    con.executemany("INSERT INTO model_runs VALUES (?, 0.9, 0.5, 1, 1)",
                    [((_last - timedelta(days=k)).isoformat(),) for k in (2, 1)])

    rep = brain.run_daily(con)
    assert rep["trained"], rep["status"]
    assert rep["predictions"] and all(0 <= p <= 1 for p, _, _ in rep["predictions"])
    assert rep["pruned"] == {"item_snapshots": 0, "predictions": 0}
    assert "new_outcomes" not in rep and "scan_outcomes" not in {
        r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not (tmp_path / "tg_offset.txt").exists()

    dashboard.render(con, {"pennyrecon": 60, "ppm": -1, "_new_rows": 0}, rep)
    dash = (tmp_path / "README.md").read_text(encoding="utf-8")
    day = date.today().isoformat()
    daily = (tmp_path / "reports" / day[:4] / day[5:7] / f"{day}.md").read_text(encoding="utf-8")
    index = (tmp_path / "reports" / "README.md").read_text(encoding="utf-8")
    assert "Modelo entrenado" in dash and "Predicciones" in dash and "Registro diario" in dash
    assert "Predicciones" in daily and "❌ falló" in daily and "Aciertos" in daily
    assert index.count("\n| ") >= 30

    # second run the same day must not duplicate anything
    rep2 = brain.run_daily(con)
    assert rep2["snapshot_items"] == rep["snapshot_items"]
