"""Tests for app/ledger.py: validation, sale-to-purchase links, cost basis,
stock and the monthly/yearly aggregates."""
import pytest

from app import ledger
from app.ledger import Ledger, enrich, holdings, normalize_entry, summarize


def _book(tmp_path):
    return Ledger(path=str(tmp_path / "book.json"))


def test_normalize_fills_defaults_and_month_from_date():
    e = normalize_entry({"kind": "sale", "date": "2026-03-05", "amount": "116,19"})
    assert e["month"] == "2026-03"
    assert e["amount"] == 116.19
    assert e["quantity"] == 1
    assert e["paid"] is True and e["received"] is True
    assert e["links"] == []


@pytest.mark.parametrize("bad", [
    {"kind": "gift"},
    {"date": "2026-15-15"},
    {"month": "2026-13"},
    {"amount": -5},
    {"quantity": 0},
    {"game": "Chess"},
    {"product": "vibes"},
    {"condition": "XX"},
])
def test_normalize_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        normalize_entry({"amount": 1, **bad})


def test_undated_entry_keeps_its_booked_month():
    e = normalize_entry({"month": "2025-12", "amount": 10})
    assert e["date"] is None and e["month"] == "2025-12"


def test_raw_card_drops_a_stray_grade():
    e = normalize_entry({"amount": 1, "grade_company": "", "grade": 10})
    assert e["grade"] is None


def test_edit_keeps_unsent_fields(tmp_path):
    book = _book(tmp_path)
    e = book.add({"description": "Box", "amount": 100, "contact": "Kristian"})
    book.update(e["id"], {"amount": 90})
    assert book.get(e["id"])["contact"] == "Kristian"
    assert book.get(e["id"])["amount"] == 90


def test_ids_are_never_reused(tmp_path):
    book = _book(tmp_path)
    a = book.add({"amount": 1})
    book.delete(a["id"])
    b = book.add({"amount": 1})
    assert b["id"] != a["id"]


def test_save_and_load_round_trip(tmp_path):
    book = _book(tmp_path)
    book.add({"description": "Ümlaut €", "amount": 1})
    book.save()
    again = Ledger(path=book.path).load()
    assert again.entries[0]["description"] == "Ümlaut €"
    assert again.next_id == 2


def test_sale_links_only_to_purchases_and_not_beyond_quantity(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "description": "2x Hiroshima Box",
                  "quantity": 2, "amount": 498})
    s = book.add({"kind": "sale", "amount": 300})
    with pytest.raises(ValueError):
        book.add({"kind": "sale", "amount": 1, "links": [{"purchase_id": s["id"]}]})
    book.add({"kind": "sale", "amount": 300,
              "links": [{"purchase_id": p["id"], "quantity": 2}]})
    with pytest.raises(ValueError, match="0 of 2 left"):
        book.add({"kind": "sale", "amount": 300,
                  "links": [{"purchase_id": p["id"], "quantity": 1}]})


def test_editing_a_sale_does_not_count_its_own_links_twice(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 1, "amount": 50})
    s = book.add({"kind": "sale", "amount": 80, "links": [{"purchase_id": p["id"]}]})
    book.update(s["id"], {"amount": 85})  # must not raise "0 of 1 left"
    assert book.get(s["id"])["amount"] == 85


def test_purchase_quantity_cannot_drop_below_linked_copies(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 3, "amount": 30})
    book.add({"kind": "sale", "amount": 50, "links": [{"purchase_id": p["id"], "quantity": 2}]})
    with pytest.raises(ValueError):
        book.update(p["id"], {"quantity": 1})
    with pytest.raises(ValueError):
        book.update(p["id"], {"kind": "sale"})


def test_deleting_a_purchase_unlinks_it_from_sales(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "amount": 50})
    s = book.add({"kind": "sale", "amount": 80, "links": [{"purchase_id": p["id"]}]})
    book.delete(p["id"])
    assert book.get(s["id"])["links"] == []


def test_cost_basis_profit_and_stock(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 4, "amount": 100,
                  "canonical_name": "Pokemon_Products_Singles_X_Y"})
    sale = book.add({"kind": "sale", "amount": 70,
                     "links": [{"purchase_id": p["id"], "quantity": 2}]})
    old = book.add({"kind": "sale", "amount": 20})  # unlinked: old stock, cost 0
    fee = book.add({"kind": "purchase", "product": "service", "amount": 30})

    rows = {e["id"]: e for e in enrich(book.entries, price_of=lambda e: 40.0)}
    assert rows[sale["id"]]["cost_basis"] == 50.0
    assert rows[sale["id"]]["profit"] == 20.0
    assert rows[old["id"]]["cost_assumed_zero"] is True
    assert rows[old["id"]]["profit"] == 20.0
    assert rows[p["id"]]["remaining"] == 2
    assert rows[p["id"]]["stock_cost"] == 50.0
    assert rows[p["id"]]["market_value"] == 80.0
    # A grading fee is money spent, not stock
    assert rows[fee["id"]]["stock_cost"] == 0.0

    assert holdings(list(rows.values())) == [
        {"canonical_name": "Pokemon_Products_Singles_X_Y", "quantity": 2, "total_value": 80.0}]


def test_unpriced_or_unlinked_purchase_has_no_market_value(tmp_path):
    book = _book(tmp_path)
    book.add({"kind": "purchase", "amount": 10})
    book.add({"kind": "purchase", "amount": 10, "canonical_name": "A_B_C"})
    rows = enrich(book.entries, price_of=lambda e: 0)
    assert all(r["market_value"] is None for r in rows)


def test_summary_months_years_and_gaps(tmp_path):
    book = _book(tmp_path)
    book.add({"kind": "purchase", "month": "2025-11", "amount": 100, "game": "OnePiece"})
    book.add({"kind": "sale", "month": "2026-01", "amount": 30, "game": "OnePiece"})
    book.add({"kind": "purchase", "month": "2026-01", "amount": 5, "paid": False})
    s = summarize(enrich(book.entries))

    assert [m["month"] for m in s["months"]] == ["2025-11", "2025-12", "2026-01"]
    assert s["months"][1]["spent"] == 0
    jan = s["months"][2]
    assert (jan["spent"], jan["received"], jan["net"]) == (5, 30, 25)
    assert [(y["year"], y["net"]) for y in s["years"]] == [("2025", -100), ("2026", 25)]
    assert s["totals"]["net"] == -75
    assert s["totals"]["profit"] == 30
    assert s["totals"]["unpaid"] == 1
    games = {g["game"]: g for g in s["by_game"]}
    assert games["OnePiece"]["spent"] == 100 and games[""]["spent"] == 5


def test_summary_of_empty_ledger():
    s = summarize([])
    assert s["months"] == [] and s["totals"]["spent"] == 0


def test_mutate_uses_configured_file(_isolated_ledger):
    ledger.mutate(lambda book: book.add({"amount": 3}))
    assert Ledger().load().entries[0]["amount"] == 3
    assert _isolated_ledger.exists()


def test_rename_page_moves_entries(tmp_path):
    book = _book(tmp_path)
    book.add({"amount": 1, "canonical_name": "old"})
    book.add({"amount": 1, "canonical_name": "other"})
    assert book.rename_page("old", "new") == 1
    assert len(book.for_page("new")) == 1


def test_bulk_remove_rest_takes_out_only_what_is_left(tmp_path):
    book = _book(tmp_path)
    a = book.add({"kind": "purchase", "quantity": 3, "amount": 30})
    b = book.add({"kind": "purchase", "quantity": 1, "amount": 10})
    s = book.add({"kind": "sale", "amount": 20, "links": [{"purchase_id": a["id"]}]})
    book.remove_stock(b["id"], 1, "opened")
    assert book.remove_rest([a["id"], b["id"], s["id"]], "other", "no longer held") == (1, 2)
    rows = {r["id"]: r for r in enrich(book.entries)}
    assert rows[a["id"]]["remaining"] == 0 and rows[a["id"]]["sold_quantity"] == 1
    assert book.get(a["id"])["removals"][-1]["note"] == "no longer held"
    assert summarize(list(rows.values()))["totals"]["stock_items"] == 0
    with pytest.raises(KeyError):
        book.remove_rest([999])


def test_old_gone_flag_is_dropped():
    assert "gone" not in normalize_entry({"kind": "purchase", "amount": 1, "gone": True})


def test_bulk_update_is_all_or_nothing(tmp_path):
    book = _book(tmp_path)
    a = book.add({"amount": 1})
    b = book.add({"amount": 2})
    assert book.update_many([a["id"], b["id"]], {"paid": False}) == 2
    assert book.get(b["id"])["paid"] is False
    with pytest.raises(KeyError):
        book.update_many([a["id"], 999], {"paid": True})
    assert book.get(a["id"])["paid"] is False
    with pytest.raises(ValueError):
        book.update_many([a["id"]], {"amount": 5})


def test_partial_removal_takes_copies_out_of_stock(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "description": "6x ETB", "quantity": 6, "amount": 300})
    book.remove_stock(p["id"], 2, "opened", "2026-12-01")
    book.add({"kind": "sale", "amount": 80, "links": [{"purchase_id": p["id"], "quantity": 1}]})
    row = next(r for r in enrich(book.entries) if r["id"] == p["id"])
    assert (row["removed_quantity"], row["sold_quantity"], row["remaining"]) == (2, 1, 3)
    assert row["stock_cost"] == 150.0
    assert book.get(p["id"])["removals"][0] == {"quantity": 2, "reason": "opened",
                                                "date": "2026-12-01", "note": ""}


def test_removed_copies_cannot_be_sold_and_vice_versa(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 3, "amount": 30})
    book.remove_stock(p["id"], 2, "traded")
    book.add({"kind": "sale", "amount": 10, "links": [{"purchase_id": p["id"]}]})
    with pytest.raises(ValueError, match="2 removed"):
        book.add({"kind": "sale", "amount": 10, "links": [{"purchase_id": p["id"]}]})
    with pytest.raises(ValueError):
        book.remove_stock(p["id"], 1, "opened")


def test_removal_validation(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 2, "amount": 30})
    s = book.add({"kind": "sale", "amount": 30})
    with pytest.raises(ValueError):
        book.remove_stock(p["id"], 3, "opened")
    with pytest.raises(ValueError):
        book.remove_stock(p["id"], 1, "eaten")
    with pytest.raises(ValueError):
        book.remove_stock(s["id"], 1, "opened")
    assert normalize_entry({"kind": "sale", "amount": 1,
                            "removals": [{"quantity": 1}]})["removals"] == []


def _lookup(unit_then):
    """A price_of stub whose .at records what it was asked."""
    asked = []

    def price_of(entry):
        return None

    def at(entry, when):
        asked.append((entry["canonical_name"], when))
        return unit_then
    price_of.at = at
    return price_of, asked


def test_sale_is_valued_at_its_date(tmp_path):
    from datetime import datetime
    book = _book(tmp_path)
    s = book.add({"kind": "sale", "date": "2025-03-04", "quantity": 2, "amount": 70,
                  "canonical_name": "A_B_C"})
    price_of, asked = _lookup(40.0)
    row = next(r for r in enrich(book.entries, price_of) if r["id"] == s["id"])
    assert (row["market_at_sale_unit"], row["market_at_sale"], row["market_at_sale_approx"]) == (40.0, 80.0, False)
    assert asked == [("A_B_C", datetime(2025, 3, 4, 23, 59, 59).timestamp())]


def test_undated_sale_uses_month_end_and_card_of_its_purchases(tmp_path):
    from datetime import datetime
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "amount": 10, "canonical_name": "X_Y_Z"})
    s = book.add({"kind": "sale", "month": "2024-02", "amount": 30, "links": [{"purchase_id": p["id"]}]})
    price_of, asked = _lookup(25.0)
    row = next(r for r in enrich(book.entries, price_of) if r["id"] == s["id"])
    assert row["market_at_sale"] == 25.0 and row["market_at_sale_approx"] is True
    assert asked == [("X_Y_Z", datetime(2024, 2, 29, 23, 59, 59).timestamp())]


def test_sale_without_a_card_or_data_has_no_market_value(tmp_path):
    book = _book(tmp_path)
    book.add({"kind": "sale", "amount": 30})
    book.add({"kind": "sale", "amount": 30, "canonical_name": "A_B_C"})
    price_of, asked = _lookup(0)
    rows = [r for r in enrich(book.entries, price_of) if r["kind"] == "sale"]
    assert all(r["market_at_sale"] is None for r in rows)
    assert len(asked) == 1  # the unlinked sale never asks


def test_purchase_lists_the_sales_it_went_to(tmp_path):
    book = _book(tmp_path)
    p = book.add({"kind": "purchase", "quantity": 3, "amount": 30})
    other = book.add({"kind": "purchase", "quantity": 1, "amount": 50})
    s1 = book.add({"kind": "sale", "date": "2026-03-01", "quantity": 1, "amount": 25,
                   "platform": "CM", "links": [{"purchase_id": p["id"]}]})
    # One sale drawing on two purchases: 2 copies of p + 1 of other, 90 € total
    s2 = book.add({"kind": "sale", "date": "2026-01-10", "quantity": 3, "amount": 90,
                   "links": [{"purchase_id": p["id"], "quantity": 2},
                             {"purchase_id": other["id"], "quantity": 1}]})
    rows = {r["id"]: r for r in enrich(book.entries)}
    sold_to = rows[p["id"]]["sold_to"]
    assert [r["sale_id"] for r in sold_to] == [s2["id"], s1["id"]]  # by date
    assert sold_to[0] == {"sale_id": s2["id"], "date": "2026-01-10", "month": "2026-01",
                          "quantity": 2, "revenue": 60.0, "profit": 40.0,
                          "platform": "", "contact": ""}
    assert sold_to[1]["revenue"] == 25.0 and sold_to[1]["profit"] == 15.0
    assert rows[other["id"]]["sold_to"][0]["revenue"] == 30.0
