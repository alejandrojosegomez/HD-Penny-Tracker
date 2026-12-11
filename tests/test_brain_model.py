"""The small-data model: a class-balanced random forest, compared on the same grouped CV with
the best one-feature rule, and only trusted when it beats both chance and that rule."""
import random
from datetime import date, timedelta

import numpy as np

from brain import brain as learn
from brain import community


def _con(tmp_path, monkeypatch):
    monkeypatch.setattr(learn, "MODEL_PATH", tmp_path / "m.joblib")
    monkeypatch.setattr(learn, "REPORT_PATH", tmp_path / "r.json")
    con = community.connect(tmp_path / "t.db")
    con.executescript(learn.SCHEMA)
    return con


def _history(con, label_of, n_items=120, days=30, seed=0):
    """Snapshots every 3 days; label_of(i, rng) -> (reaches_fl, report_count, n_states, days_listed_offset)."""
    rng = random.Random(seed)
    start = date(2026, 9, 1)
    for i in range(n_items):
        fl_item, reports, states, offset = label_of(i, rng)
        for day in range(0, days, 3):
            d = (start + timedelta(days=day)).isoformat()
            con.execute("INSERT OR IGNORE INTO snapshot_runs VALUES (?, ?)", (d, n_items))
            con.execute("INSERT INTO item_snapshots (sku, snap_date, name, report_count, n_states, "
                        "has_fl, n_sources, receipt, retail, days_listed) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (str(i), d, "bag", reports, states, int(fl_item and day >= 9), 1, 0, 20.0,
                         offset + day))
    con.commit()


def test_uses_a_small_balanced_random_forest():
    m = learn.make_model()
    assert type(m).__name__ == "RandomForestClassifier"
    assert m.class_weight == "balanced" and m.max_depth == 3 and m.min_samples_leaf == 5


def test_model_that_beats_the_rule_is_trusted(tmp_path, monkeypatch):
    """Florida depends on two features together (many reports AND many states); no single
    feature separates the classes as well, so the model must beat the one-feature rule."""
    con = _con(tmp_path, monkeypatch)

    def item(i, rng):
        reports, states = rng.randint(1, 60), rng.randint(1, 12)
        return reports > 30 and states > 6, reports, states, rng.randint(0, 5)
    _history(con, item)
    rep = learn.train(con)                      # first winning training: not enough on its own
    assert rep["trained"] and rep["model"] == "random forest"
    assert rep["cv_auc"] > rep["baseline_auc"] and rep["beats_rule"]
    assert rep["streak"] == 1 and not rep["reliable"] and "1 de 3 días seguidos" in learn.not_yet(rep)
    # two earlier trainings that also beat chance and the rule (picks need STREAK_DAYS in a row)
    _last = date.fromisoformat(con.execute("SELECT MAX(snap_date) FROM item_snapshots").fetchone()[0])
    con.executemany("INSERT INTO model_runs VALUES (?, 0.9, 0.5, 1, 1)",
                    [((_last - timedelta(days=k)).isoformat(),) for k in (2, 1)])
    rep = learn.train(con)                      # same day retrained: still one streak day per date
    assert rep["streak"] == 3 and rep["reliable"]


def test_model_that_does_not_beat_the_rule_is_hidden(tmp_path, monkeypatch):
    """Florida depends on one feature only (newly listed items): the rule is as good as it gets,
    so the model's picks stay hidden and the reason names the rule."""
    con = _con(tmp_path, monkeypatch)

    def item(i, rng):
        offset = rng.randint(0, 40)
        return offset < 8, rng.randint(1, 60), rng.randint(1, 12), offset
    _history(con, item)
    rep = learn.train(con)
    assert rep["trained"] and rep["baseline_rule"] == "less days_listed"
    assert rep["baseline_auc"] > rep["cv_auc"] and not rep["beats_rule"] and not rep["reliable"]
    assert learn.not_yet(rep).startswith("aún no supera a la regla simple")


def test_rule_direction_is_picked_on_training_folds_only():
    """Pure noise: neither the model nor the rule may look better than a coin flip by much,
    because the rule's direction is chosen without looking at the test fold."""
    rng = np.random.default_rng(0)
    X = rng.normal(size=(300, len(learn.FEATURES)))
    y = np.array([1] * 20 + [0] * 280)
    groups = [str(i) for i in range(300)]
    auc, base_auc, _ = learn.evaluate(X, y, groups, folds=5)
    assert abs(auc - 0.5) < 0.15 and abs(base_auc - 0.5) < 0.15


def test_not_yet_explains_chance_first():
    assert learn.not_yet({"beats_chance": False, "baseline_auc": 0.8}) == "aún no supera al azar"
    assert "regla simple (AUC 0.8)" in learn.not_yet({"beats_chance": True, "baseline_auc": 0.8})
    assert learn.not_yet({"cv_auc": 0.4}) == "aún no supera al azar"        # older reports


def test_a_losing_day_resets_the_streak(tmp_path, monkeypatch):
    con = _con(tmp_path, monkeypatch)
    _last = date(2026, 9, 1) + timedelta(days=27)   # last snapshot day of _history()
    con.executemany("INSERT INTO model_runs VALUES (?, ?, 0.5, 1, ?)",
                    [((_last - timedelta(days=k)).isoformat(), a, w) for k, a, w in ((3, 0.9, 1), (2, 0.4, 0), (1, 0.9, 1))])

    def item(i, rng):
        reports, states = rng.randint(1, 60), rng.randint(1, 12)
        return reports > 30 and states > 6, reports, states, rng.randint(0, 5)
    _history(con, item)
    rep = learn.train(con)
    assert rep["beats_rule"] and rep["streak"] == 2 and not rep["reliable"]


def test_a_day_without_training_ends_the_streak(tmp_path, monkeypatch):
    con = _con(tmp_path, monkeypatch)

    def item(i, rng):
        reports, states = rng.randint(1, 60), rng.randint(1, 12)
        return reports > 30 and states > 6, reports, states, rng.randint(0, 5)
    _history(con, item)
    last = date.fromisoformat(con.execute("SELECT MAX(snap_date) FROM item_snapshots").fetchone()[0])
    # wins 5 and 4 days ago, nothing logged 3..1 days ago (not trained), wins today
    con.executemany("INSERT INTO model_runs VALUES (?, 0.9, 0.5, 1, 1)",
                    [((last - timedelta(days=k)).isoformat(),) for k in (5, 4)])
    rep = learn.train(con)
    assert rep["beats_rule"] and rep["streak"] == 1 and not rep["reliable"]
