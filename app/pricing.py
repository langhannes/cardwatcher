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


def _condition_at_least(listing_condition, target_condition):
    """Same condition or any better one (MT is best)."""
    try:
        return CONDITION_GRADES.index(listing_condition) <= CONDITION_GRADES.index(target_condition)
    except ValueError:
        return listing_condition == target_condition


def _as_float(v):
    try:
        return float(v) if v else 0.0
    except (TypeError, ValueError):
        return 0.0


def _estimate(page, at_time, condition, language, first_ed, reverse_holo, grade_company, grade):
    """The floor-style price ladder behind estimate_price / estimate_price_at.

    ``at_time`` None means now. Every step takes the cheapest qualifying
    listing, never an average: one wildly priced ask must not move the value
    (an 850 EUR "price" for a ~80 EUR card came from averaging in a 2500 one).

    1. Cheapest exact match (condition, language, first-ed, reverse-holo).
    2. Latest sale of an exact match within the ended window.
    3. Cheapest same-language copy in the same or any *better* condition. A
       better copy is worth at least as much, so this never overstates by
       more than the condition gap -- and a worse-condition ask is never used
       to price a better copy.
    4. Raw only: the card's market floor (watcherbase: low percentile of
       outlier-filtered same-language asks), the number the card page shows.
    5. Cheapest comparable listing of any condition/language.
    Grading is matched exactly throughout; 0 when there is nothing at all.
    """
    from app.watcherbase import watcherbase

    now = at_time is None
    t = time.time() if now else at_time
    window = (GRADED_ENDED_WINDOW_DAYS if grade_company else RAW_ENDED_WINDOW_DAYS) * 24 * 3600

    available, ended = [], []
    for l in page.listings:
        if l.archived or not _grade_matches(l, grade_company, grade):
            continue
        if now:
            if not l.ended:
                available.append(l)
            elif l.date and t - _as_float(l.date) <= window:
                ended.append(l)
            continue
        first, last = _as_float(l.first_date), _as_float(l.date)
        if not first or first > t:
            continue
        if not l.ended or last >= t:
            available.append(l)
        elif t - last <= window:
            ended.append(l)

    price = (lambda l: l.price) if now else (lambda l: watcherbase.get_price_at_time(l, t))

    def flags_match(l):
        if first_ed == 2 and l.first_ed != 1:
            return False
        if first_ed == 0 and l.first_ed != 0:
            return False
        if reverse_holo == 2 and l.reverse_holo != 1:
            return False
        if reverse_holo == 0 and l.reverse_holo != 0:
            return False
        return True

    exact = [l for l in available if l.condition == condition and l.language == language and flags_match(l)]
    if exact:
        return min(price(l) for l in exact)

    exact_ended = [l for l in ended if l.condition == condition and l.language == language and flags_match(l)]
    if exact_ended:
        return max(exact_ended, key=lambda l: (_as_float(l.last_date) if now else 0) or _as_float(l.date)).price

    better = [l for l in available if l.language == language and _condition_at_least(l.condition, condition)
              and (l.reverse_holo == 0 if reverse_holo == 0 else l.reverse_holo == 1 if reverse_holo == 2 else True)]
    if better:
        return min(price(l) for l in better)

    if not grade_company:
        try:
            floor = watcherbase.calculate_market_prices(page, at_time=at_time, lang=language).get("floor") or 0
        except Exception:
            floor = 0
        if floor > 0:
            return floor

    if available:
        return min(price(l) for l in available)
    return 0


def estimate_price(page, condition, language, first_ed=0, reverse_holo=0,
                   grade_company="", grade=None):
    """Market price now for one copy with these attributes (see _estimate).

    first_ed / reverse_holo use the UI convention 0 = unchecked, 2 = checked;
    listings use 0 = no, 1 = yes, 2 = unknown. Returns 0 when there is no data.
    """
    return _estimate(page, None, condition, language, first_ed, reverse_holo, grade_company, grade)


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
    """estimate_price as of a past moment (unix time), from the tracked history:
    only listings on offer then, each at the price it had then, and sales
    that ended within the window before it. 0 when the card wasn't tracked yet
    or nothing comparable existed."""
    return _estimate(page, target_time, condition, language, first_ed, reverse_holo, grade_company, grade)
