"""
Market price of one held copy of a tracked card.

Used by the ledger (app/ledger.py) to value what is in stock. This used to live
in app/collection.py; the collection was replaced by the ledger and only the
pricing survived.
"""
import os
import time

from app.page import Page


# How far back a sold listing still counts as a price signal. Raw supply turns
# over constantly; graded supply does not (see estimate_price).
RAW_ENDED_WINDOW_DAYS = 7
GRADED_ENDED_WINDOW_DAYS = 90

# Condition grades from best to worst
CONDITION_GRADES = ['MT', 'NM', 'EX', 'GD', 'LP', 'PL', 'PO']


def _grade_matches(listing, grade_company, grade):
    """Whether a listing is the same product as a held item, grading-wise.

    Exact both ways. A PSA 10 must never be priced off a raw copy (it is worth a
    multiple of it), and a raw copy must never be priced off a slab. This is
    enforced even in the relaxed passes below, which loosen condition and
    first_ed but never this.
    """
    if grade_company:
        return listing.grade_company == grade_company and listing.grade == grade
    return not listing.is_graded()


def _condition_same_or_one_better(listing_condition, target_condition):
    try:
        listing_idx = CONDITION_GRADES.index(listing_condition)
        target_idx = CONDITION_GRADES.index(target_condition)
        # Listing can be same grade or one better (lower index = better)
        return target_idx - 1 <= listing_idx <= target_idx
    except ValueError:
        return listing_condition == target_condition


def estimate_price(page, condition, language, first_ed=0, reverse_holo=0,
                   grade_company="", grade=None):
    """
    Realistic market price for one copy of a card with specific attributes.

    Priority order:
    1. Lowest available listing with exact match (condition, language, first_ed, reverse_holo)
    2. Latest ended listing with exact match
    3. Relaxed match: ignore first_ed, allow condition one grade better
    4. Overall average of available listings

    first_ed / reverse_holo use the UI convention 0 = unchecked, 2 = checked;
    listings use 0 = no, 1 = yes, 2 = unknown. Returns 0 when there is no data.
    """
    # Exclude archived listings, and anything that is not the same product as
    # what is held: pricing a slab off raw listings (or vice versa) is the single
    # biggest way this number can be wrong.
    available = [l for l in page.listings if not l.ended and not l.archived
                 and _grade_matches(l, grade_company, grade)]
    # Only consider recently ended listings, to avoid misleading old prices. The
    # window is far wider for slabs: a card has dozens of raw listings turning
    # over constantly, but often a single PSA 10 that sells once a quarter, and a
    # 7-day window would leave nearly every graded holding priced at 0.
    window_days = GRADED_ENDED_WINDOW_DAYS if grade_company else RAW_ENDED_WINDOW_DAYS
    cutoff = time.time() - window_days * 24 * 3600
    ended = [l for l in page.listings if l.ended and not l.archived
             and l.date and float(l.date) >= cutoff
             and _grade_matches(l, grade_company, grade)]

    def flags_match(listing, check_first_ed=True):
        if check_first_ed:
            if first_ed == 2 and listing.first_ed != 1:
                return False
            if first_ed == 0 and listing.first_ed != 0:
                return False
        if reverse_holo == 2 and listing.reverse_holo != 1:
            return False
        if reverse_holo == 0 and listing.reverse_holo != 0:
            return False
        return True

    def matches(listing):
        return (listing.condition == condition and listing.language == language
                and flags_match(listing))

    def matches_relaxed(listing):
        return (_condition_same_or_one_better(listing.condition, condition)
                and listing.language == language
                and flags_match(listing, check_first_ed=False))

    exact_available = [l for l in available if matches(l)]
    if exact_available:
        return min(l.price for l in exact_available)

    exact_ended = [l for l in ended if matches(l)]
    if exact_ended:
        latest = max(exact_ended, key=lambda l: l.last_date or l.date or 0)
        return latest.price

    relaxed_available = [l for l in available if matches_relaxed(l)]
    if relaxed_available:
        return min(l.price for l in relaxed_available)

    if available:
        return sum(l.price for l in available) / len(available)

    return 0


def load_page(canonical_name, pages_dir=None, archive_dir=None):
    """The tracked Page for a canonical name, from pages/ or archive/, or None."""
    from app import config
    pages_dir = pages_dir or config.PAGES_DIR
    archive_dir = archive_dir or config.ARCHIVE_DIR
    for folder in (pages_dir, archive_dir):
        path = os.path.join(folder, canonical_name + ".json")
        if os.path.exists(path):
            page = Page()
            page.import_page(path)
            return page
    return None


def estimate_price_at(page, target_time, condition, language, first_ed=0, reverse_holo=0,
                      grade_company="", grade=None):
    """estimate_price as of a past moment (unix time), from the tracked history.

    Only listings that were on offer at ``target_time`` count, each at the
    price it had then (``previous_prices``), and sold listings only if they
    ended within the same window before it that estimate_price uses. Same
    priority order and the same never-mix-graded-and-raw rule. Returns 0 when
    the card wasn't tracked yet or nothing comparable existed.
    """
    from app.watcherbase import watcherbase

    def _f(v):
        try:
            return float(v) if v else 0.0
        except (TypeError, ValueError):
            return 0.0

    window = (GRADED_ENDED_WINDOW_DAYS if grade_company else RAW_ENDED_WINDOW_DAYS) * 24 * 3600
    available, ended = [], []
    for l in page.listings:
        if l.archived or not _grade_matches(l, grade_company, grade):
            continue
        first, last = _f(l.first_date), _f(l.date)
        if not first or first > target_time:
            continue
        if not l.ended or last >= target_time:
            available.append(l)
        elif target_time - last <= window:
            ended.append(l)

    def flags_match(listing, check_first_ed=True):
        if check_first_ed:
            if first_ed == 2 and listing.first_ed != 1:
                return False
            if first_ed == 0 and listing.first_ed != 0:
                return False
        if reverse_holo == 2 and listing.reverse_holo != 1:
            return False
        if reverse_holo == 0 and listing.reverse_holo != 0:
            return False
        return True

    def matches(l):
        return l.condition == condition and l.language == language and flags_match(l)

    def matches_relaxed(l):
        return (_condition_same_or_one_better(l.condition, condition)
                and l.language == language and flags_match(l, check_first_ed=False))

    price_then = lambda l: watcherbase.get_price_at_time(l, target_time)

    exact = [l for l in available if matches(l)]
    if exact:
        return min(price_then(l) for l in exact)
    exact_ended = [l for l in ended if matches(l)]
    if exact_ended:
        return max(exact_ended, key=lambda l: _f(l.date)).price
    relaxed = [l for l in available if matches_relaxed(l)]
    if relaxed:
        return min(price_then(l) for l in relaxed)
    if available:
        prices = [price_then(l) for l in available]
        return sum(prices) / len(prices)
    return 0
