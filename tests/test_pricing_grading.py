"""Tests for grading in app/pricing.py.

A held slab must only ever be valued off listings of the same grade, and a raw
copy never off slabs.
"""
import time

from app.pricing import estimate_price
from tests.conftest import make_listing


class _FakePage:
    def __init__(self, listings):
        self.listings = listings


def _card_with_raw_and_slabs():
    now = time.time()
    return _FakePage([
        make_listing(seller="a", price=40.0, condition="NM", date=now, first_date=now - 86400),
        make_listing(seller="b", price=45.0, condition="NM", date=now, first_date=now - 86400),
        make_listing(seller="c", price=800.0, condition="NM", date=now, first_date=now - 86400,
                     grade_company="PSA", grade=10.0),
        make_listing(seller="d", price=900.0, condition="NM", date=now, first_date=now - 86400,
                     grade_company="PSA", grade=10.0),
        make_listing(seller="e", price=300.0, condition="NM", date=now, first_date=now - 86400,
                     grade_company="PSA", grade=9.0),
    ])


def test_slab_is_priced_off_matching_slabs_only():
    page = _card_with_raw_and_slabs()

    price = estimate_price(page, "NM", "English", 0, 0,
                                       grade_company="PSA", grade=10.0)

    assert price == 800.0     # lowest PSA 10, not the 40 EUR raw floor


def test_raw_card_is_priced_off_raw_listings_only():
    page = _card_with_raw_and_slabs()

    price = estimate_price(page, "NM", "English", 0, 0)

    assert price == 40.0      # the slabs must not drag this up


def test_a_different_grade_is_a_different_product():
    page = _card_with_raw_and_slabs()

    assert estimate_price(page, "NM", "English", 0, 0,
                                      grade_company="PSA", grade=9.0) == 300.0


def test_no_comparable_slab_reports_no_data_rather_than_a_raw_price():
    """0 is honest here. Falling back to the raw price would be off by ~20x."""
    page = _card_with_raw_and_slabs()

    assert estimate_price(page, "NM", "English", 0, 0,
                                      grade_company="BGS", grade=10.0) == 0


def test_relaxed_condition_match_never_relaxes_the_grade():
    """The relaxed pass loosens condition and first_ed, but not grading."""
    now = time.time()
    page = _FakePage([
        # Same card one condition better, but raw.
        make_listing(seller="a", price=40.0, condition="MT", date=now, first_date=now - 86400),
    ])

    assert estimate_price(page, "NM", "English", 0, 0,
                                      grade_company="PSA", grade=10.0) == 0
    # A raw holding does reach it via the relaxed pass.
    assert estimate_price(page, "NM", "English", 0, 0) == 40.0


def test_recent_slab_sale_prices_a_holding_with_no_live_ask():
    """Graded supply is thin, so the sold window is far wider than for raw."""
    now = time.time()
    thirty_days_ago = now - 30 * 24 * 3600
    page = _FakePage([
        make_listing(seller="a", price=820.0, quantity=0, ended=True,
                     date=thirty_days_ago, first_date=now - 90 * 24 * 3600,
                     grade_company="PSA", grade=10.0),
    ])

    # Well outside the 7-day window a raw card uses.
    assert estimate_price(page, "NM", "English", 0, 0,
                                      grade_company="PSA", grade=10.0) == 820.0


# --- item identity ------------------------------------------------------------


# --- estimate_price_at: the market as it was on a past date -----------------

DAY = 86400.0


def test_price_at_uses_the_price_a_listing_had_then():
    from app.pricing import estimate_price_at
    t0 = 1_700_000_000.0
    # Listed at 50 from day 0, repriced to 40 on day 10; still on offer
    page = _FakePage([make_listing(price=40.0, first_date=t0, date=t0 + 20 * DAY,
                                   previous_prices=[[50.0, str(t0 + 10 * DAY)]])])
    assert estimate_price_at(page, t0 + 5 * DAY, "NM", "English") == 50.0
    assert estimate_price_at(page, t0 + 15 * DAY, "NM", "English") == 40.0


def test_price_at_ignores_listings_not_yet_or_no_longer_on_offer():
    from app.pricing import estimate_price_at
    t0 = 1_700_000_000.0
    page = _FakePage([
        make_listing(seller="later", price=10.0, first_date=t0 + 30 * DAY, date=t0 + 40 * DAY),
        make_listing(seller="live", price=25.0, first_date=t0, date=t0 + 40 * DAY),
        make_listing(seller="gone", price=5.0, first_date=t0, date=t0 + 2 * DAY, ended=True),
    ])
    assert estimate_price_at(page, t0 + 20 * DAY, "NM", "English") == 25.0
    assert estimate_price_at(page, t0 - DAY, "NM", "English") == 0  # not tracked yet


def test_price_at_falls_back_to_a_recent_sale_and_keeps_grades_apart():
    from app.pricing import estimate_price_at
    t0 = 1_700_000_000.0
    page = _FakePage([
        make_listing(seller="sold", price=30.0, first_date=t0, date=t0 + 3 * DAY, ended=True),
        make_listing(seller="slab", price=900.0, first_date=t0, date=t0 + 40 * DAY,
                     grade_company="PSA", grade=10.0),
    ])
    assert estimate_price_at(page, t0 + 5 * DAY, "NM", "English") == 30.0
    assert estimate_price_at(page, t0 + 5 * DAY, "NM", "English", grade_company="PSA", grade=10.0) == 900.0
    # The raw sale is outside the 7-day raw window by day 20
    assert estimate_price_at(page, t0 + 20 * DAY, "NM", "English") == 0


# --- floor-style ladder -------------------------------------------------------

def test_one_expensive_ask_never_lifts_the_price():
    """Aegislash: a GD copy, only NM asks at 79 / 119.99 / 2500. The old last
    resort averaged them to ~900; a better-condition copy is a ceiling, so
    take the cheapest of those instead."""
    now = time.time()
    page = _FakePage([make_listing(seller=s, price=p, condition="NM", language="Japanese",
                                   date=now, first_date=now - DAY)
                      for s, p in (("a", 79.0), ("b", 119.99), ("c", 2500.0))])
    assert estimate_price(page, "GD", "Japanese") == 79.0


def test_worse_condition_asks_never_price_a_better_copy_directly():
    """NM wanted, only an LP and a PO ask in the language: those undervalue an
    NM copy, so the market floor (not the PO) is used."""
    now = time.time()
    page = _FakePage([
        make_listing(seller="lp", price=850.0, condition="LP", language="Japanese", date=now, first_date=now - DAY),
        make_listing(seller="po", price=40.0, condition="PO", language="Korean", date=now, first_date=now - DAY),
    ])
    price = estimate_price(page, "NM", "Japanese")
    assert price >= 850.0


def test_last_resort_is_the_cheapest_not_the_average():
    """Nothing in the wanted language: the cheapest comparable listing, so a
    lone 5000 ask can't drag the number up."""
    now = time.time()
    page = _FakePage([
        make_listing(seller="a", price=30.0, condition="NM", language="German", date=now, first_date=now - DAY),
        make_listing(seller="b", price=5000.0, condition="NM", language="German", date=now, first_date=now - DAY),
    ])
    assert estimate_price(page, "NM", "Klingon") == 30.0
