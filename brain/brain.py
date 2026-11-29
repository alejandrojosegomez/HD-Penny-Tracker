"""Self-feeding model: "will this penny item reach Florida in the next 14 days?"

The model is a small class-balanced random forest (see make_model); it is only trusted when
it beats both chance (MIN_AUC) and the best simple one-feature rule on the same grouped CV.

Every daily run:
  1. snapshot()  - saves one row per item with today's community signals
  2. read_telegram_outcomes() - stores optional scan results (/penny SKU, /no SKU)
  3. train()     - rebuilds the dataset from all snapshots and retrains the model
                   (only once there is enough labeled history; until then it says so)
  4. predict()   - ranks today's non-Florida items by probability of reaching FL

Labels come for free: a snapshot from day D is labeled 1 if the same item shows
up reported in FL within D+1..D+14, else 0. So the model needs ~3 weeks of daily
snapshots before its first training.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from . import community

DATA = Path(__file__).parent / "state"
MODEL_PATH = DATA / "model.joblib"
REPORT_PATH = DATA / "model_report.json"
HORIZON_DAYS = 14
MIN_LABELED = 60
MIN_PER_CLASS = 5       # distinct items per class before the first training (day 15 has ~7)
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
CREATE TABLE IF NOT EXISTS scan_outcomes (
  id INTEGER PRIMARY KEY, sku TEXT NOT NULL, store_id TEXT,
  result TEXT NOT NULL,            -- 'penny' | 'not_penny'
  noted_at TEXT NOT NULL, source TEXT DEFAULT 'telegram'
);
CREATE TABLE IF NOT EXISTS predictions (       -- every pick we publish, to score it later
  pred_date TEXT NOT NULL, method TEXT NOT NULL, rank INTEGER NOT NULL,
  sku TEXT NOT NULL, name TEXT, score REAL,
  PRIMARY KEY (pred_date, method, sku)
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
def snapshot(con, today: str | None = None) -> int:
    today = today or date.today().isoformat()
    rows = con.execute(
        """SELECT sku, MAX(name) name, COALESCE(MAX(report_count),0) rc,
                  GROUP_CONCAT(COALESCE(states,''), ',') st, COUNT(DISTINCT source) ns,
                  MAX(receipt_confirmed) rcpt, MAX(retail) retail, MIN(reported_at) first_seen
           FROM community_reports
           WHERE date(reported_at) >= date(?, '-14 day')
             AND date(reported_at) <= date(?)              -- never look into the future
           GROUP BY sku""", (today, today)).fetchall()
    for r in rows:
        states = {s for s in (r["st"] or "").split(",") if s}
        days = (date.fromisoformat(today) - date.fromisoformat(r["first_seen"][:10])).days
        # momentum: compare with this item's oldest snapshot in the last 7 days
        prev = con.execute(
            """SELECT n_states, report_count FROM item_snapshots
               WHERE sku = ? AND snap_date < ? AND snap_date >= date(?, ?)
               ORDER BY snap_date LIMIT 1""",
            (r["sku"], today, today, f"-{MOMENTUM_DAYS} day")).fetchone()
        s_gain = max(len(states) - (prev["n_states"] or 0), 0) if prev else 0
        r_gain = max((r["rc"] or 0) - (prev["report_count"] or 0), 0) if prev else 0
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


# ------------------------------------------------- 2. your scan results ---
def read_telegram_outcomes(con) -> list[str]:
    """Reads messages like '/penny 1015277793 0260' or '/no 1015277793' sent to the bot."""
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return []
    off_file = DATA / "tg_offset.txt"
    offset = int(off_file.read_text()) if off_file.exists() else 0
    try:
        upd = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                           params={"offset": offset, "timeout": 0}, timeout=20).json()
    except requests.RequestException:
        return []
    saved = []
    for u in upd.get("result", []):
        offset = max(offset, u["update_id"] + 1)
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(chat):
            continue
        m = re.match(r"/?(penny|si|yes|no|nope)\s+([\d-]{6,13})(?:\s+(\d{3,4}))?",
                     (msg.get("text") or "").strip(), re.I)
        if not m:
            continue
        result = "penny" if m[1].lower() in ("penny", "si", "yes") else "not_penny"
        sku = community.digits(m[2])
        con.execute("INSERT INTO scan_outcomes (sku, store_id, result, noted_at) VALUES (?,?,?,?)",
                    (sku, (m[3] or "").zfill(4) or None, result,
                     datetime.fromtimestamp(msg.get("date", 0)).isoformat()))
        saved.append(f"{sku}={result}")
    off_file.parent.mkdir(exist_ok=True)
    off_file.write_text(str(offset))
    con.commit()
    return saved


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
        """SELECT s.*, EXISTS (
               SELECT 1 FROM item_snapshots f WHERE f.sku = s.sku AND f.has_fl = 1
                 AND f.snap_date > s.snap_date
                 AND f.snap_date <= date(s.snap_date, ?)) AS label
           FROM item_snapshots s
           WHERE s.has_fl = 0 AND s.snap_date <= ?""",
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
        reliable = bool(beats_chance and beats_rule)
        why_not = ("" if reliable else
                   f"; below {MIN_AUC}, picks not shown yet" if not beats_chance else
                   f"; not better than the simple rule ({base_rule}, AUC {base_auc:.2f}), picks not shown yet")
        report.update(trained=True, model=MODEL_NAME, cv_auc=round(float(auc), 3),
                      baseline_auc=round(float(base_auc), 3), baseline_rule=base_rule,
                      beats_chance=bool(beats_chance), beats_rule=bool(beats_rule), reliable=reliable,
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
    rows = con.execute("SELECT * FROM item_snapshots WHERE snap_date = ? AND has_fl = 0",
                       (today,)).fetchall()
    if not rows:
        return []
    probs = model.predict_proba([_features(r) for r in rows])[:, 1]
    ranked = sorted(zip(probs, rows, strict=True), key=lambda t: -t[0])[:limit]
    return [(float(p), r["sku"], r["name"] or "") for p, r in ranked]


def run_daily(con=None) -> dict:
    con = con or connect()
    n = snapshot(con)
    outcomes = read_telegram_outcomes(con)
    report = train(con)
    report["snapshot_items"] = n
    report["new_outcomes"] = outcomes
    report["total_outcomes"] = con.execute("SELECT COUNT(*) FROM scan_outcomes").fetchone()[0]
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
