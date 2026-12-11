"""Self-feeding model: "will this penny item reach Florida in the next 14 days?"

The model is a small class-balanced random forest (see make_model); it is only trusted when
it beats both chance (MIN_AUC) and the best simple one-feature rule on the same grouped CV.

Every daily run:
  1. prune_orphans() - drops snapshots/predictions of items no source reports any more
  2. snapshot()  - saves one row per item with today's community signals
  3. train()     - rebuilds the dataset from all snapshots and retrains the model
                   (only once there is enough labeled history; until then it says so)
  4. predict()   - ranks today's non-Florida items by probability of reaching FL

Everything comes from the community lists: no in-store scans are needed or read.

Labels come for free: a snapshot from day D is labeled 1 if the same item shows
up reported in FL within D+1..D+14, else 0. So the model needs ~3 weeks of daily
snapshots before its first training.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from . import community

DATA = Path(__file__).parent / "state"
MODEL_PATH = DATA / "model.joblib"
REPORT_PATH = DATA / "model_report.json"
HORIZON_DAYS = 14
MIN_LABELED = 60
MIN_PER_CLASS = 5       # distinct items per class before the first training (day 15 has ~7)
STREAK_DAYS = 3         # picks are shown only after the model beat chance and the rule this
                        # many trainings in a row (on 11-30/12-01 they showed for 2 days and vanished)
MIN_AUC = 0.60          # below this the model is no better than chance: train, score it,
                        # but don't show its picks; the "spreading" list stays the signal

KEYWORDS = {
    "kw_light": r"light|lamp|led|sconce|bulb|chandelier",
    "kw_floor": r"flooring|plank|tile|vinyl",
    "kw_bath": r"toilet|vanity|faucet|shower|sink|bath",
    "kw_tool": r"drill|saw|wrench|ryobi|milwaukee|dewalt|ridgid|tool|blade|bit",
    "kw_outdoor": r"patio|outdoor|grill|garden|lawn|torch|citronella|gazebo|fan",
    "kw_storage": r"storage|bag|tote|rack|shelf|bin|trash",
    "kw_electric": r"outlet|usb|surge|switch|wire|doorbell",
}
FEATURES = ["report_count", "n_states", "n_sources", "receipt", "retail_log",
            "days_listed", "states_gain_7d", "reports_gain_7d", *KEYWORDS]
MOMENTUM_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS item_snapshots (
  sku TEXT NOT NULL, snap_date TEXT NOT NULL, name TEXT,
  report_count INTEGER, n_states INTEGER, has_fl INTEGER, n_sources INTEGER,
  receipt INTEGER, retail REAL, days_listed INTEGER,
  states_gain_7d INTEGER DEFAULT 0, reports_gain_7d INTEGER DEFAULT 0,
  PRIMARY KEY (sku, snap_date)
);
CREATE TABLE IF NOT EXISTS snapshot_runs (snap_date TEXT PRIMARY KEY, items INTEGER);
CREATE TABLE IF NOT EXISTS predictions (       -- every pick we publish, to score it later
  pred_date TEXT NOT NULL, method TEXT NOT NULL, rank INTEGER NOT NULL,
  sku TEXT NOT NULL, name TEXT, score REAL,
  PRIMARY KEY (pred_date, method, sku)
);
CREATE TABLE IF NOT EXISTS model_runs (           -- one row per training, to require a streak
  train_date TEXT PRIMARY KEY, cv_auc REAL, baseline_auc REAL,
  beats_chance INTEGER, beats_rule INTEGER
);
"""


def connect(path=None):
    """Opens the working database and fills it from the CSV state on a fresh checkout."""
    from . import store
    con = community.connect(path) if path else community.connect()
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(item_snapshots)")}
    for c in ("states_gain_7d", "reports_gain_7d"):            # older databases
        if c not in cols:
            con.execute(f"ALTER TABLE item_snapshots ADD COLUMN {c} INTEGER DEFAULT 0")
    store.load(con)
    return con


# ------------------------------------------------------------ 1. snapshot ---
def never_fl(alias: str) -> str:
    """SQL: the item has not been reported in Florida on or before this snapshot. has_fl only
    looks at the last 14 days, so an item that reached Florida flips back to 0 once that report
    ages out; it must not count as "not in Florida yet" again."""
    return (f"{alias}.has_fl = 0 AND NOT EXISTS (SELECT 1 FROM item_snapshots e WHERE e.sku = {alias}.sku "
            f"AND e.has_fl = 1 AND e.snap_date < {alias}.snap_date)")


def momentum(con, sku: str, today: str, n_states: int, report_count: int) -> tuple[int, int]:
    """States and reports gained in the last MOMENTUM_DAYS. The base is this item's oldest
    snapshot in that week, but never lower than the most it had before the week: an item whose
    reports aged out of the 14-day window drops to 0 states, and when it comes back that is not
    a gain (2026-11-19..25: Milwaukee PACKOUT shown as "+2 estados" for 7 days)."""
    prev = con.execute(
        """SELECT n_states, report_count FROM item_snapshots
           WHERE sku = ? AND snap_date < ? AND snap_date >= date(?, ?)
           ORDER BY snap_date LIMIT 1""",
        (sku, today, today, f"-{MOMENTUM_DAYS} day")).fetchone()
    if not prev:
        return 0, 0
    before = con.execute(
        """SELECT COALESCE(MAX(n_states), 0), COALESCE(MAX(report_count), 0) FROM item_snapshots
           WHERE sku = ? AND snap_date < date(?, ?)""", (sku, today, f"-{MOMENTUM_DAYS} day")).fetchone()
    base_s = max(prev["n_states"] or 0, before[0])
    base_r = max(prev["report_count"] or 0, before[1])
    return max(n_states - base_s, 0), max(report_count - base_r, 0)


def recompute_momentum(con) -> int:
    """Recalculates states_gain_7d / reports_gain_7d for every stored snapshot with momentum()
    (they only depend on earlier snapshots). Returns rows changed."""
    rows = con.execute("SELECT sku, snap_date, n_states, report_count, states_gain_7d, reports_gain_7d "
                       "FROM item_snapshots ORDER BY snap_date").fetchall()
    changed = 0
    for r in rows:
        s, g = momentum(con, r["sku"], r["snap_date"], r["n_states"] or 0, r["report_count"] or 0)
        if (s, g) != (r["states_gain_7d"], r["reports_gain_7d"]):
            con.execute("UPDATE item_snapshots SET states_gain_7d = ?, reports_gain_7d = ? "
                        "WHERE sku = ? AND snap_date = ?", (s, g, r["sku"], r["snap_date"]))
            changed += 1
    con.commit()
    return changed


def snapshot(con, today: str | None = None) -> int:
    today = today or date.today().isoformat()
    rows = con.execute(
        f"""SELECT sku, {community.best_name('c')} name, COALESCE(MAX(report_count),0) rc,
                  GROUP_CONCAT(COALESCE(states,''), ',') st, COUNT(DISTINCT source) ns,
                  MAX(receipt_confirmed) rcpt, MAX(retail) retail, MIN(reported_at) first_seen
           FROM community_reports c
           WHERE date(reported_at) >= date(?, '-14 day')
             AND date(reported_at) <= date(?)              -- never look into the future
           GROUP BY sku""", (today, today)).fetchall()
    for r in rows:
        states = {s for s in (r["st"] or "").split(",") if s}
        days = (date.fromisoformat(today) - date.fromisoformat(r["first_seen"][:10])).days
        s_gain, r_gain = momentum(con, r["sku"], today, len(states), r["rc"] or 0)
        con.execute(
            """INSERT OR REPLACE INTO item_snapshots
               (sku, snap_date, name, report_count, n_states, has_fl, n_sources, receipt,
                retail, days_listed, states_gain_7d, reports_gain_7d)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (r["sku"], today, r["name"], r["rc"], len(states), int("FL" in states),
             r["ns"], r["rcpt"] or 0, r["retail"], max(days, 0), s_gain, r_gain))
    con.execute("INSERT OR REPLACE INTO snapshot_runs VALUES (?,?)", (today, len(rows)))
    con.commit()
    return len(rows)


# --------------------------------------------------- 1. orphan cleanup ---
def prune_orphans(con) -> dict[str, int]:
    """Removes daily snapshots and logged picks of SKUs that no stored community report has.

    Rows are only ever removed from community_reports when they were wrong (a dropped source,
    or a list date/SKU that was misread), so a snapshot without any report describes a product
    that never existed. Before 2026-11-29 the old Penny Pinchin' Mom reader cut 10-digit SKUs
    to 6 digits ('1003-91...' -> '100391'); those reports were fixed but 364 snapshots of 26
    fake items stayed behind and trained the model as items that never reached Florida."""
    gone = {}
    for table in ("item_snapshots", "predictions"):
        gone[table] = con.execute(
            f"DELETE FROM {table} WHERE sku NOT IN (SELECT DISTINCT sku FROM community_reports)").rowcount
    con.commit()
    return gone


# ---------------------------------------------------------- 3. training ---
def _features(row) -> list[float]:
    import math
    name = (row["name"] or "").lower()
    base = [row["report_count"] or 0, row["n_states"] or 0, row["n_sources"] or 0,
            row["receipt"] or 0, math.log1p(row["retail"] or 0), row["days_listed"] or 0,
            row["states_gain_7d"] or 0, row["reports_gain_7d"] or 0]
    return base + [int(bool(re.search(p, name))) for p in KEYWORDS.values()]


def build_dataset(con, with_groups: bool = False):
    """Labeled examples: every snapshot of an item not yet in Florida, labeled 1 if it was
    reported in Florida within HORIZON_DAYS. with_groups=True also returns each row's SKU,
    because the same item shows up once per day and must stay on one side of a CV split."""
    # last day we observed (even if no items were active that day)
    last = con.execute("SELECT MAX(d) FROM (SELECT MAX(snap_date) d FROM snapshot_runs "
                       "UNION ALL SELECT MAX(snap_date) FROM item_snapshots)").fetchone()[0]
    if not last:
        return ([], [], None, []) if with_groups else ([], [], None)
    cutoff = (date.fromisoformat(last) - timedelta(days=HORIZON_DAYS)).isoformat()
    rows = con.execute(
        f"""SELECT s.*, EXISTS (
               SELECT 1 FROM item_snapshots f WHERE f.sku = s.sku AND f.has_fl = 1
                 AND f.snap_date > s.snap_date
                 AND f.snap_date <= date(s.snap_date, ?)) AS label
           FROM item_snapshots s
           WHERE {never_fl('s')} AND s.snap_date <= ?""",
        (f"+{HORIZON_DAYS} day", cutoff)).fetchall()
    X, y = [_features(r) for r in rows], [r["label"] for r in rows]
    if with_groups:
        return X, y, last, [r["sku"] for r in rows]
    return X, y, last


def readiness(days: int, y: list, groups: list) -> dict:
    """What training still waits for. Counts distinct items, not rows: one item seen on 10
    days is still one example of an item that reached Florida."""
    pos_items = {g for g, l in zip(groups, y, strict=True) if l}
    neg_items = {g for g, l in zip(groups, y, strict=True) if not l}
    need_days = HORIZON_DAYS + 1
    # labels need HORIZON_DAYS of history, so before that there is nothing to count yet
    waiting = ("days" if not y and days < need_days else
               "examples" if (len(y) < MIN_LABELED or len(pos_items) < MIN_PER_CLASS
                              or len(neg_items) < MIN_PER_CLASS) else None)
    return {"waiting_for": waiting, "positive_items": len(pos_items), "negative_items": len(neg_items),
            "items_needed": MIN_PER_CLASS, "days_needed": need_days}


MODEL_NAME = "random forest"
CV_SEEDS = (0, 1, 2)    # repeat the grouped CV with 3 shuffles: with few positives one split is noisy


def make_model():
    """Small, class-balanced random forest. With tens of positive items a neural network has
    far more parameters than examples (on 2026-11-29: 7 positives, MLP AUC 0.47-0.55); shallow
    trees with balanced class weights hold up much better on small, imbalanced data."""
    from sklearn.ensemble import RandomForestClassifier
    return RandomForestClassifier(n_estimators=300, max_depth=3, min_samples_leaf=5,
                                  class_weight="balanced", random_state=0, n_jobs=1)


def _auc(y, scores) -> float:
    from sklearn.metrics import roc_auc_score
    return float(roc_auc_score(y, scores))


def evaluate(X, y, groups, folds: int) -> tuple[float, float, str]:
    """Out-of-fold AUC of the model and of the best single-feature rule, on the same grouped
    splits (an item never sits in both train and test). The rule's feature and direction are
    picked on each training fold only, so the comparison is fair. Returns
    (model_auc, rule_auc, rule_description)."""
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold
    X, y, groups = np.asarray(X, float), np.asarray(y), np.asarray(groups)
    model_aucs, rule_aucs, picked = [], [], []
    for seed in CV_SEEDS:
        cv = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed)
        m_oof, r_oof = np.zeros(len(y)), np.zeros(len(y))
        for tr, te in cv.split(X, y, groups):
            m_oof[te] = make_model().fit(X[tr], y[tr]).predict_proba(X[te])[:, 1]
            best = (-1.0, 0, 1)
            for j in range(X.shape[1]):
                if len(set(X[tr, j])) < 2 or len(set(y[tr])) < 2:
                    continue
                a = _auc(y[tr], X[tr, j])
                for sign, score in ((1, a), (-1, 1 - a)):
                    if score > best[0]:
                        best = (score, j, sign)
            _, j, sign = best
            r_oof[te] = sign * X[te, j]
            picked.append((j, sign))
        model_aucs.append(_auc(y, m_oof))
        rule_aucs.append(_auc(y, r_oof))
    j, sign = max(set(picked), key=picked.count)
    rule = f"{'less' if sign < 0 else 'more'} {FEATURES[j]}"
    return float(np.mean(model_aucs)), float(np.mean(rule_aucs)), rule


def not_yet(rep: dict) -> str:
    """Why a trained model's picks are hidden, in Spanish for Telegram and the dashboard."""
    if not rep.get("beats_chance", rep.get("cv_auc", 0) >= MIN_AUC):
        return "aún no supera al azar"
    if rep.get("beats_rule") and rep.get("streak", STREAK_DAYS) < STREAK_DAYS:
        return (f"le gana a la regla simple hace {rep['streak']} de {STREAK_DAYS} días seguidos "
                f"que hacen falta para mostrar predicciones")
    if rep.get("baseline_auc") is not None:
        return f"aún no supera a la regla simple (AUC {rep['baseline_auc']})"
    return "aún no supera al azar"


def train(con) -> dict:
    X, y, last, groups = build_dataset(con, with_groups=True)
    days = con.execute("SELECT COUNT(*) FROM snapshot_runs").fetchone()[0] or         con.execute("SELECT COUNT(DISTINCT snap_date) FROM item_snapshots").fetchone()[0]
    pos = sum(y)
    ready = readiness(days, y, groups)
    report = {"trained": False, "snapshot_days": days, "labeled": len(y), "positives": pos, **ready,
              "updated": datetime.now().isoformat(timespec="seconds")}
    if ready["waiting_for"] == "days":
        report["status"] = (f"collecting data: {days} of {ready['days_needed']} days of snapshots, "
                            f"{len(y)} labeled examples.")
    elif ready["waiting_for"] == "examples":
        report["status"] = (f"waiting for examples: {ready['positive_items']} of {MIN_PER_CLASS} items "
                            f"have reached Florida after being seen elsewhere ({ready['negative_items']} "
                            f"did not; needs {MIN_PER_CLASS} of each and {MIN_LABELED} labeled rows, "
                            f"has {len(y)}).")
    else:
        import joblib

        folds = min(5, ready["positive_items"], ready["negative_items"])
        auc, base_auc, base_rule = evaluate(X, y, groups, folds)
        model = make_model().fit(X, y)
        joblib.dump(model, MODEL_PATH)
        beats_chance = auc >= MIN_AUC
        beats_rule = auc >= base_auc - 1e-9      # a tie with the rule is as good as the rule
        # keyed on the snapshot day: there is one every run, even when every source fails
        con.execute("INSERT OR REPLACE INTO model_runs VALUES (?,?,?,?,?)",
                    (last, round(float(auc), 3), round(float(base_auc), 3), int(beats_chance), int(beats_rule)))
        con.commit()
        streak, prev_day = 0, None
        for r in con.execute("SELECT train_date, beats_chance, beats_rule FROM model_runs ORDER BY train_date DESC"):
            day = date.fromisoformat(r[0])
            if not (r[1] and r[2]) or (prev_day and (prev_day - day).days != 1):
                break                             # a losing day or a day without training ends it
            streak, prev_day = streak + 1, day
        reliable = bool(beats_chance and beats_rule and streak >= STREAK_DAYS)
        why_not = ("" if reliable else
                   f"; below {MIN_AUC}, picks not shown yet" if not beats_chance else
                   f"; not better than the simple rule ({base_rule}, AUC {base_auc:.2f}), picks not shown yet"
                   if not beats_rule else
                   f"; beats the rule {streak} of {STREAK_DAYS} trainings in a row, picks not shown yet")
        report.update(trained=True, model=MODEL_NAME, cv_auc=round(float(auc), 3),
                      baseline_auc=round(float(base_auc), 3), baseline_rule=base_rule,
                      beats_chance=bool(beats_chance), beats_rule=bool(beats_rule),
                      streak=streak, streak_needed=STREAK_DAYS, reliable=reliable,
                      status=f"trained {MODEL_NAME} on {len(y)} examples "
                             f"({ready['positive_items']} items reached FL), AUC {auc:.2f} "
                             f"(0.5 = coin flip, 1.0 = perfect); best simple rule {base_rule} "
                             f"AUC {base_auc:.2f}" + why_not)
    REPORT_PATH.parent.mkdir(exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2))
    return report


# -------------------------------------------------------- 4. prediction ---
def predict(con, limit: int = 8) -> list[tuple[float, str, str]]:
    if not MODEL_PATH.exists():
        return []
    import joblib
    model = joblib.load(MODEL_PATH)
    today = con.execute("SELECT MAX(snap_date) FROM item_snapshots").fetchone()[0]
    rows = con.execute(f"SELECT * FROM item_snapshots s WHERE snap_date = ? AND {never_fl('s')}",
                       (today,)).fetchall()
    if not rows:
        return []
    probs = model.predict_proba([_features(r) for r in rows])[:, 1]
    ranked = sorted(zip(probs, rows, strict=True), key=lambda t: -t[0])[:limit]
    return [(float(p), r["sku"], r["name"] or "") for p, r in ranked]


def run_daily(con=None) -> dict:
    con = con or connect()
    pruned = prune_orphans(con)
    n = snapshot(con)
    report = train(con)
    report["snapshot_items"] = n
    report["pruned"] = pruned
    # only use a model trained in this run: an older file may expect other features
    report["predictions"] = predict(con) if report.get("trained") else []
    from . import insights
    report["spreading"] = insights.spreading(con)
    insights.log_predictions(con, report)
    report["accuracy"] = insights.evaluate(con)
    return report


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    print(json.dumps(run_daily(), indent=2, default=str))
