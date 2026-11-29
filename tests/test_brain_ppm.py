"""Penny Pinchin' Mom parser: dated lists, both item layouts, UPCs, loud failure on a new
layout, and the one-time repair of rows saved with the wrong list date (2026-11-23)."""
import pytest

from brain import community
from brain.community import LayoutChanged, parse_ppm, repair_dates

# Made-up page in the site's current shape: newest list first, name and SKU on separate
# lines (since 11/15/2026); older lists with "Name – SKU: ..." on one line.
PAGE = """<html><head><title>11/15/2026 Home Depot Penny List - Penny Pinchin' Mom</title></head><body>
<p>A good rule of thumb is that if the SKU shows out of stock online, check the store.</p>
<h2>Home Depot Deals for 11/15/2026</h2>
<p>12 inch Rough In Two-Piece Toilet</p><p>215-583</p>
<p>ONE+ HP 18V Brushless Stick Vacuum</p><p>1009-074-829</p>
<p>Hazel Heights 24 in. 3-Light Vanity Light</p><p>1006423739</p>
<h2>Home Depot Deals for 9/28/2026</h2>
<p>Highline Arc 2-Piece Toilet SKU: 1003-951-328</p>
<p>BLACK+DECKER Stick Vacuum &#8211; SKU: 1006967311</p>
<h2>Home Depot Deals for the week of 7/13/2026</h2>
<p>DYNAFLEX ULTRA Sealant &#8211; SKU: 070798182202</p>
<p>Grill Thermometer &#8211; SKU: 527997</p>
<footer>Call 555-1234 · zip 32904</footer>
</body></html>"""


def test_items_take_the_date_of_their_own_list():
    items = parse_ppm(PAGE, "2026-11-23")
    got = {(i["sku"], i["reported_at"]) for i in items}
    assert got == {
        ("215583", "2026-11-15"), ("1009074829", "2026-11-15"), ("1006423739", "2026-11-15"),
        ("1003951328", "2026-09-28"), ("1006967311", "2026-09-28"),
        ("upc:070798182202", "2026-07-13"), ("527997", "2026-07-13"),
    }


def test_new_layout_names_come_from_the_line_above():
    names = {i["sku"]: i["name"] for i in parse_ppm(PAGE, "2026-11-23")}
    assert names["215583"] == "12 inch Rough In Two-Piece Toilet"
    assert names["1009074829"] == "ONE+ HP 18V Brushless Stick Vacuum"
    assert names["1006967311"] == "BLACK+DECKER Stick Vacuum"


def test_ten_digit_skus_are_not_cut_and_upcs_are_marked():
    items = {i["sku"]: i for i in parse_ppm(PAGE, "2026-11-23")}
    assert "100696" not in items and "1006967311" in items          # was cut to 6 digits before
    assert items["upc:070798182202"]["upc"] == "070798182202"


def test_text_outside_the_lists_is_ignored():
    skus = {i["sku"] for i in parse_ppm(PAGE, "2026-11-23")}
    assert not any(s.startswith("555") or s == "32904" for s in skus)


def test_unreadable_newest_list_fails_loudly():
    page = PAGE.replace("<p>12 inch Rough In Two-Piece Toilet</p><p>215-583</p>", "") \
               .replace("<p>ONE+ HP 18V Brushless Stick Vacuum</p><p>1009-074-829</p>", "") \
               .replace("<p>Hazel Heights 24 in. 3-Light Vanity Light</p><p>1006423739</p>",
                        "<p>Hazel Heights (item #1006423739, new format)</p>")
    with pytest.raises(LayoutChanged, match="11-15"):
        parse_ppm(page, "2026-11-23")


def test_page_without_dated_lists_keeps_old_behaviour():
    items = parse_ppm("<p>Some Tool &#8211; SKU: 1003-951-328</p>", "2026-11-23")
    assert items == [{"sku": "1003951328", "name": "Some Tool", "reported_at": "2026-11-23"}]


def test_collect_marks_a_layout_change_as_a_failed_source(tmp_path, monkeypatch):
    con = community.connect(tmp_path / "t.db")

    class R:
        text = "<h2>Home Depot Deals for 11/15/2026</h2><p>nothing readable here</p>"
        def raise_for_status(self): pass
    monkeypatch.setattr(community.requests, "get", lambda *a, **k: R())
    monkeypatch.setattr(community.time, "sleep", lambda s: None)
    counts = community.collect(con, {"ppm": "https://example.invalid/"})
    assert counts["ppm"] == -1                         # shows as "Fuentes con error: ppm" in Telegram
    row = con.execute("SELECT status, error FROM collect_runs").fetchone()
    assert row["status"] == "error" and "layout may have changed" in row["error"]


# ------------------------------------------------------------------ repair of old rows
def _rows(con):
    return {(r["sku"], r["reported_at"]) for r in con.execute(
        "SELECT sku, reported_at FROM community_reports WHERE source='ppm'")}


def test_repair_fixes_rows_saved_with_the_wrong_list_date(tmp_path):
    con = community.connect(tmp_path / "t.db")
    # what the old parser saved: every item with the newest date of that day, SKUs cut to 6 digits
    old = [{"sku": s, "name": "x", "reported_at": d} for d in ("2026-09-28", "2026-11-15")
           for s in ("1003951328", "100696", "527997", "070798")]
    community.add_reports(con, "ppm", old)
    community.add_reports(con, "pennyrecon", [{"sku": "527997", "reported_at": "2026-11-15"}])   # other source
    items = parse_ppm(PAGE, "2026-11-23")
    removed = repair_dates(con, "ppm", items)
    community.add_reports(con, "ppm", items)
    assert _rows(con) == {(i["sku"], i["reported_at"]) for i in items}
    assert removed == 7                                # only 1003951328 @ 9/28 was right
    # other sources are never touched
    assert con.execute("SELECT COUNT(*) FROM community_reports WHERE source='pennyrecon'").fetchone()[0] == 1
    # running it again changes nothing
    assert repair_dates(con, "ppm", items) == 0


def test_repair_leaves_lists_that_are_no_longer_on_the_page(tmp_path):
    con = community.connect(tmp_path / "t.db")
    community.add_reports(con, "ppm", [{"sku": "111111", "reported_at": "2026-06-01"}])
    repair_dates(con, "ppm", parse_ppm(PAGE, "2026-11-23"))
    assert ("111111", "2026-06-01") in _rows(con)
