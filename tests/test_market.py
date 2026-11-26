"""Market statistics per card game (app/market.py)."""
import json
import math
import os

from app import market
from app.listing import Listing

DAY = 86400.0
NOW = 1_800_000_000.0


def _series(floors, stock=None, start=0.0, added=None, removed=None,
            floor_now=None, sold_vs_floor=None):
    n = len(floors)
    stock = stock or [0] * n
    return {"floors": floors, "stock": stock, "start": start,
            "added": added or [0] * (n - 1), "removed": removed or [0] * (n - 1),
            "value": 0.0, "floor_now": floor_now if floor_now is not None else floors[-1],
            "sold_vs_floor": sold_vs_floor}


def test_index_is_geometric_mean_of_matched_ratios():
    # Product A doubles... no: +10 % then flat; B -10 % then +20 %.
    a = _series([100, 110, 110])
    b = _series([50, 45, 54])
    g = market.aggregate([a, b], "G")
    assert g["index"][0] == 100.0
    assert math.isclose(g["index"][1], 100 * math.sqrt(1.1 * 0.9), abs_tol=0.01)
    assert math.isclose(g["index"][2], g["index"][1] * math.sqrt(1.0 * 1.2), abs_tol=0.01)
    assert g["matched"] == [2, 2]
    assert (g["up"], g["down"], g["flat"]) == ([1, 1], [1, 0], [0, 1])


def test_new_product_does_not_move_the_index():
    # An expensive product entering tracking in week 2 must not lift the
    # index -- the whole point of chaining instead of averaging.
    cheap = _series([10, 10, 10])
    pricey = _series([None, None, 5000])
    g = market.aggregate([cheap, pricey], "G")
    assert g["index"] == [100.0, 100.0, 100.0]
    assert g["matched"] == [1, 1]


def test_index_starts_when_first_comparable_and_holds_through_gaps():
    s = _series([None, 20, 22, None, 22])
    g = market.aggregate([s], "G")
    assert g["index"] == [None, 100.0, 110.0, 110.0, 110.0]


def test_implausible_jumps_are_ignored():
    s = _series([10, 100, 100])                       # 10x in a week
    ok = _series([10, 11, 11])
    g = market.aggregate([s, ok], "G")
    assert g["matched"][0] == 1 and g["index"][1] == 110.0


def test_stock_index_ignores_newly_tracked_products():
    t = [NOW - 2 * 7 * DAY, NOW - 7 * DAY, NOW]
    old = _series([1, 1, 1], stock=[100, 90, 80], start=t[0] - DAY)
    new = _series([None, 1, 1], stock=[0, 500, 500], start=t[1] - DAY)
    g = market.aggregate([old, new], "G", t)
    assert g["stock"] == [100, 590, 580]               # raw total jumps
    # Week 1 only the old product counts (-10 %); week 2 both (-10 / 590).
    assert g["stock_index"][1] == 90.0
    assert math.isclose(g["stock_index"][2], 90.0 * 580 / 590, abs_tol=0.01)


def test_now_block_uses_median_and_counts():
    g = market.aggregate([
        _series([1, 10], floor_now=10, sold_vs_floor=20.0),
        _series([1, 20], floor_now=20, sold_vs_floor=-10.0),
        _series([1, 900], floor_now=900),
    ], "G")
    assert g["now"]["median_floor"] == 20 and g["now"]["mean_floor"] == 310
    assert g["now"]["sold_vs_floor"] == 5.0 and g["now"]["sold_vs_floor_n"] == 2


def _listing(first, qty=1, price=10.0, ended=False, last=None, prev_qty=None):
    l = Listing()
    l.from_json({"price": price, "quantity": 0 if ended else qty, "ended": ended,
                 "first_date": first, "date": last if last is not None else NOW,
                 "language": "English", "condition": "NM",
                 "previous_quantities": [[prev_qty or qty, last or NOW]] if ended else []})
    return l


class _Page:
    def __init__(self, listings):
        self.listings = listings
        self.market_language = ""
        self.languages = []


def test_stock_and_flows_count_items_and_skip_first_snapshot():
    start = NOW - 20 * DAY
    edges = [NOW - 14 * DAY, NOW - 7 * DAY, NOW]
    page = _Page([
        _listing(start, qty=5),                                    # first download
        _listing(NOW - 10 * DAY, qty=3),                           # listed week 1
        _listing(start, qty=4, ended=True, last=NOW - 2 * DAY),    # gone week 2
        _listing(NOW - 3 * DAY, qty=2, ended=True, last=NOW - DAY),  # in & out week 2
    ])
    assert market.tracking_start(page) == start
    added, removed = market._flows(page, edges, start)
    assert added == [3, 2] and removed == [0, 6]
    assert market._stock_at(page, NOW - 7 * DAY) == 5 + 3 + 4
    assert market._stock_at(page, None) == 5 + 3


def test_split_canonical():
    assert market.split_canonical("OnePiece_Products_Booster-Boxes_X") == ("OnePiece", "Booster-Boxes")
    assert market.split_canonical("Pokemon_Products_Singles_Set_Card") == ("Pokemon", "Singles")
    assert market.split_canonical("Weird") == ("Weird", "Other")


def _write_page(pages_dir, canonical, prices):
    listings = [{"seller": {"name": "s%d" % i, "country": "Germany"}, "language": "English",
                 "condition": "NM", "price": p, "quantity": 2, "ended": False,
                 "first_date": NOW - 40 * DAY, "date": NOW}
                for i, p in enumerate(prices)]
    with open(os.path.join(pages_dir, canonical + ".json"), "w", encoding="utf-8") as f:
        json.dump({"canonical_name": canonical, "listings": listings}, f)


def test_rebuild_writes_market_json_from_the_given_dirs(tmp_path):
    pages, changes = tmp_path / "pages", tmp_path / "changes"
    pages.mkdir(); changes.mkdir()
    _write_page(str(pages), "Pokemon_Products_Singles_S_A", [10, 11, 12, 13, 14])
    _write_page(str(pages), "Pokemon_Products_Booster-Boxes_B", [100, 101, 102])
    _write_page(str(pages), "OnePiece_Products_Singles_S_C", [5, 6, 7])
    assert market.rebuild_if_stale(pages_dir=str(pages), changes_dir=str(changes)) is True
    assert market.rebuild_if_stale(pages_dir=str(pages), changes_dir=str(changes)) is False
    with open(changes / "market.json", encoding="utf-8") as f:
        d = json.load(f)
    assert list(d["games"]) == ["Pokemon", "OnePiece"]        # biggest first
    assert d["games"]["Pokemon"]["label"] == "Pokémon"
    assert set(d["games"]["Pokemon"]["types"]) == {"Singles", "Booster-Boxes"}
    assert d["all"]["products"] == 3 and len(d["weeks"]) == market.WEEKS + 1
    assert d["all"]["stock"][-1] == 22                        # 11 listings x 2
    assert len(d["all"]["index"]) == len(d["weeks"])


def test_import_hook_uses_watcherbase_dirs(monkeypatch, tmp_path):
    # The import must never rebuild from (or into) the real data dir when
    # watcherbase has been pointed elsewhere.
    import app.watcherbase as wb_module
    calls = []
    monkeypatch.setattr(market, "refresh_after_import", lambda p, c: calls.append((p, c)))
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(wb_module, "PAGES_DIR", str(tmp_path / "pages"))
    monkeypatch.setattr(wb_module, "CHANGES_DIR", str(tmp_path))
    monkeypatch.setattr(wb_module, "DOWNLOADS_DIR", str(downloads))

    wb_module.watcherbase.import_all_pages()
    assert calls == []                                         # nothing imported

    (downloads / "x.htm").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(wb_module.watcherbase, "_import_one_file",
                        lambda name, ts, ph, report: "imported")
    wb_module.watcherbase.import_all_pages()
    assert calls == [(str(tmp_path / "pages"), str(tmp_path))]
