"""Scoring tests. Run: python -m pytest -q"""
from datetime import datetime, timedelta, timezone

from tracker.detect import score_history


def _h(days_ago, price, orig, avail="in_stock", stock=3):
    t = datetime.now(timezone.utc) - timedelta(days=days_ago)
    disc = round(100 * (1 - price / orig), 2) if orig else None
    return {"scraped_at": t.isoformat(), "price": price, "original_price": orig,
            "discount_pct": disc, "availability": avail, "stock": stock, "raw": ""}


def test_full_price_scores_zero():
    s, r = score_history([_h(1, 100, 100)], None, [])
    assert s == 0 and r == []


def test_three_markdowns_deep_and_dwell():
    hist = [_h(60, 100, 100), _h(45, 50, 100), _h(30, 25, 100)] + [_h(d, 9.03, 100) for d in range(20, -1, -1)]
    s, r = score_history(hist, "patio", [])
    # 30 (≥90%) + 25 (3 markdowns) + 15 (>14d dwell) + 10 seasonal + 5 ending = 85
    assert s == 85, (s, r)
    assert any("markdowns" in x for x in r)


def test_zma_flip():
    hist = [_h(5, 4.02, 100), _h(3, 4.02, 100), _h(0, 100, 100, avail="unavailable", stock=0)]
    s, r = score_history(hist, None, [])
    assert s >= 40 and any("ZMA" in x for x in r)


def test_community_with_stock():
    hist = [_h(0, 12.00, 60)]
    s, r = score_history(hist, None, [{"source": "pennycentral"}])
    assert s == 35 + 15 and "penny list" in " ".join(r)
