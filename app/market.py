"""Market-wide statistics per card game, for the dashboard's Market section.

Written to ``<data>/changes/market.json`` so both the app's dashboard and the
GitHub Pages export can read it without recomputing anything in the browser.

Why an index and not an average price: an average over "all tracked One Piece
products" moves whenever a product is added to or dropped from tracking, and
is dominated by whatever mix of booster boxes and singles happens to be
tracked. The price index instead chains week-on-week changes of the products
priced in *both* weeks (a Jevons index: the geometric mean of the price
ratios), so a product entering tracking never moves it, and every product
counts the same whatever it costs.

Everything is on a weekly grid ending now, ``WEEKS`` steps back:

* ``index``      chain-linked floor-price index, 100 at its first point
* ``matched``    products the step between two points was measured on
* ``up/down/flat`` breadth: how many of those rose / fell / held (+-2 %)
* ``stock``      items on offer at each point (graded copies count; stock
                 is stock -- see watcherbase._excluded_from_supply)
* ``added``      items newly listed during each week
* ``removed``    items whose listing ended during each week. CardMarket
                 doesn't say whether a listing sold or was withdrawn; the
                 rest of the app calls these "sold" too.

and ``now`` holds the current snapshot: product count, stock, the value of
everything on offer at its asking price, median/mean floor, and how far
realized sale prices sit above or below the floor.

Prices are each product's raw-card market floor in its own market language
(pinned to the current one, as on the card page's price graph), so a slab or
a language switch can't fake a move.
"""
import json
import math
import os
import time
from datetime import datetime

import app.config as config
from app.listing import Listing
from app.page import Page
from app.watcherbase import watcherbase

MARKET_FILE = "market.json"
WEEKS = 26
WEEK = 7 * 24 * 3600
FLAT_BAND = 0.02         # +-2 % counts as unchanged for breadth
RATIO_CLAMP = (1 / 3.0, 3.0)  # a 3x move in a week is a data artefact, not a price

GAME_LABELS = {
    "Pokemon": "Pokémon",
    "OnePiece": "One Piece",
    "YuGiOh": "Yu-Gi-Oh!",
    "Magic": "Magic",
    "Lorcana": "Lorcana",
    "FleshAndBlood": "Flesh and Blood",
    "DigimonCardGame": "Digimon",
    "DragonBallSuper": "Dragon Ball Super",
}


def market_path(changes_dir=None):
    # Read at call time: config.update_paths() rebinds the data dirs.
    return os.path.join(changes_dir or config.CHANGES_DIR, MARKET_FILE)


def split_canonical(canonical):
    """(game, product type) from a canonical name such as
    ``Pokemon_Products_Singles_<set>_<card>``."""
    parts = canonical.split("_")
    game = parts[0] if parts else "Other"
    ptype = parts[2] if len(parts) > 2 and parts[1] == "Products" else "Other"
    return game, ptype


def _num(v):
    try:
        return float(v) if v else 0.0
    except (TypeError, ValueError):
        return 0.0


def _stock_at(page, ts):
    """Items on offer at ``ts`` (None = now), the same test as
    watcherbase.calculate_historical_available_count."""
    total = 0
    for l in page.listings:
        if watcherbase._excluded_from_supply(l):
            continue
        if ts is None:
            if not l.ended:
                total += l.quantity
            continue
        first = _num(l.first_date)
        if first <= 0 or first > ts:
            continue
        if l.ended and _num(l.date) < ts:
            continue
        total += watcherbase._supply_quantity(l)
    return total


SNAPSHOT_GRACE = 6 * 3600   # listings seen within this of tracking start


def tracking_start(page):
    """When the product was first downloaded (earliest first_date), or None."""
    firsts = [_num(l.first_date) for l in page.listings if _num(l.first_date) > 0]
    return min(firsts) if firsts else None


def _flows(page, edges, start=None):
    """Items added and removed in each window (edges[i-1], edges[i]].

    Listings from the product's first download aren't "added": they were on
    offer already, tracking just started. Counting them made the week a card
    was added look like a flood of new supply."""
    n = len(edges) - 1
    added, removed = [0] * n, [0] * n

    def slot(ts):
        if ts <= edges[0] or ts > edges[-1]:
            return None
        for i in range(n):
            if edges[i] < ts <= edges[i + 1]:
                return i
        return None

    for l in page.listings:
        if watcherbase._excluded_from_supply(l):
            continue
        qty = watcherbase._supply_quantity(l)
        if not qty:
            continue
        first = _num(l.first_date)
        i = slot(first)
        if i is not None and (start is None or first > start + SNAPSHOT_GRACE):
            added[i] += qty
        if l.ended:
            j = slot(_num(l.date))
            if j is not None:
                removed[j] += qty
    return added, removed


def page_series(page, points, now):
    """One product's weekly figures on the grid ``points`` (last = now)."""
    current = watcherbase.calculate_market_prices(page)
    lang = current["language"]
    floors = []
    for ts in points[:-1]:
        mp = watcherbase.calculate_market_prices(page, at_time=ts, lang=lang)
        floors.append(mp["floor"] if mp["floor"] > 0 else None)
    floors.append(current["floor"] if current["floor"] > 0 else None)

    stock = [_stock_at(page, ts) for ts in points[:-1]] + [_stock_at(page, None)]
    start = tracking_start(page)
    added, removed = _flows(page, points, start)

    floor, trans = current["floor"], current["transaction"]
    # Stock valued at the market floor, not at asking prices: a handful of
    # placeholder asks (99,999 EUR) would otherwise be most of the total.
    value = floor * stock[-1] if floor > 0 else 0.0
    sold_vs_floor = ((trans / floor - 1) * 100
                     if floor > 0 and trans > 0 and current.get("n_sold") else None)
    return {"floors": floors, "stock": stock, "added": added, "removed": removed,
            "start": start, "value": value, "floor_now": floor if floor > 0 else None,
            "sold_vs_floor": sold_vs_floor}


def _median(values):
    v = sorted(values)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def _chain(ratios):
    """Chain step ratios (None = nothing comparable) into an index that is
    100 at the first measured step's start and holds through gaps."""
    index = [None] * (len(ratios) + 1)
    for k, r in enumerate(ratios, 1):
        prev = index[k - 1]
        if r is not None:
            if prev is None:
                prev = index[k - 1] = 100.0
            index[k] = prev * r
        elif prev is not None:
            index[k] = prev
    return [round(v, 2) if v is not None else None for v in index]


def aggregate(series, label, points=None):
    """Combine product series into one group's figures (see module doc)."""
    n_points = len(series[0]["floors"]) if series else WEEKS + 1
    steps = n_points - 1
    ratios = [None] * steps
    stock_ratios = [None] * steps
    matched, up, down, flat = [0] * steps, [0] * steps, [0] * steps, [0] * steps
    for k in range(1, n_points):
        # Stock: only products already tracked at the earlier point, so a
        # newly tracked card's whole stock doesn't read as supply growth.
        if points is not None:
            was = [s for s in series if s["start"] is not None and s["start"] <= points[k - 1]]
            a = sum(s["stock"][k - 1] for s in was)
            b = sum(s["stock"][k] for s in was)
            if a > 0:
                stock_ratios[k - 1] = b / a
        logs = []
        for s in series:
            a, b = s["floors"][k - 1], s["floors"][k]
            if not a or not b:
                continue
            r = b / a
            if not (RATIO_CLAMP[0] <= r <= RATIO_CLAMP[1]):
                continue
            logs.append(math.log(r))
            if r > 1 + FLAT_BAND:
                up[k - 1] += 1
            elif r < 1 - FLAT_BAND:
                down[k - 1] += 1
            else:
                flat[k - 1] += 1
        matched[k - 1] = len(logs)
        if logs:
            ratios[k - 1] = math.exp(sum(logs) / len(logs))
    index = _chain(ratios)
    stock_index = _chain(stock_ratios)

    def total(key, width):
        return [sum(s[key][i] for s in series) for i in range(width)]

    floors_now = [s["floor_now"] for s in series if s["floor_now"]]
    svf = [s["sold_vs_floor"] for s in series if s["sold_vs_floor"] is not None]
    return {
        "label": label,
        "products": len(series),
        "index": index,
        "matched": matched, "up": up, "down": down, "flat": flat,
        "stock": total("stock", n_points),
        "stock_index": stock_index,
        "added": total("added", steps),
        "removed": total("removed", steps),
        "now": {
            "stock_value": round(sum(s["value"] for s in series), 2),
            "median_floor": round(_median(floors_now), 2) if floors_now else None,
            "mean_floor": round(sum(floors_now) / len(floors_now), 2) if floors_now else None,
            "priced": len(floors_now),
            "sold_vs_floor": round(_median(svf), 1) if svf else None,
            "sold_vs_floor_n": len(svf),
        },
    }


def build_market(pages, now=None, weeks=WEEKS):
    """``pages``: iterable of (canonical, Page). Returns the market.json dict."""
    now = now or time.time()
    points = [now - (weeks - k) * WEEK for k in range(weeks + 1)]
    by_game = {}
    everything = []
    for canonical, page in pages:
        try:
            s = page_series(page, points, now)
        except Exception as e:
            print(f"[WARNING] market: skipped {canonical}: {e}")
            continue
        game, ptype = split_canonical(canonical)
        by_game.setdefault(game, {}).setdefault(ptype, []).append(s)
        everything.append(s)

    games = {}
    # Biggest game first: that is also the order colours are assigned in.
    for game in sorted(by_game, key=lambda g: -sum(len(v) for v in by_game[g].values())):
        types = by_game[game]
        all_series = [s for v in types.values() for s in v]
        g = aggregate(all_series, GAME_LABELS.get(game, game), points)
        g["types"] = {t: aggregate(v, t.replace("-", " "), points)
                      for t, v in sorted(types.items(), key=lambda kv: -len(kv[1]))}
        games[game] = g

    return {
        "generated": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "weeks": [datetime.fromtimestamp(p).strftime("%Y-%m-%d") for p in points],
        "all": aggregate(everything, "All games", points),
        "games": games,
    }


def load_page(path, canonical):
    """A Page with what the market figures read: listings and the language
    settings. Page.load_json can't be used here, it only looks in its own
    module's PAGES_DIR."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    page = Page()
    page.canonical_name = data.get("canonical_name") or canonical
    page.languages = data.get("languages", [])
    page.market_language = data.get("market_language", "") or ""
    page.listings = []
    for ld in data.get("listings", []):
        listing = Listing()
        listing.from_json(ld)
        listing.canonical_name = page.canonical_name
        page.listings.append(listing)
    return page


def _load_active_pages(pages_dir=None):
    pages_dir = pages_dir or config.PAGES_DIR
    for name in sorted(os.listdir(pages_dir)):
        if not name.endswith(".json"):
            continue
        canonical = name[:-5]
        try:
            yield canonical, load_page(os.path.join(pages_dir, name), canonical)
        except Exception as e:
            print(f"[WARNING] market: could not load {name}: {e}")


def rebuild(pages_dir=None, changes_dir=None):
    """Recompute market.json from every active page. Returns the dict."""
    data = build_market(_load_active_pages(pages_dir))
    path = market_path(changes_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    return data


def age_seconds(changes_dir=None):
    try:
        return time.time() - os.path.getmtime(market_path(changes_dir))
    except OSError:
        return None


def rebuild_if_stale(max_age=3600, pages_dir=None, changes_dir=None):
    """Rebuild when missing or older than ``max_age`` seconds. Imports run
    after every download, and a full rebuild reads every page, so this keeps
    it to about once an hour. Never raises."""
    age = age_seconds(changes_dir)
    if age is not None and age < max_age:
        return False
    try:
        rebuild(pages_dir, changes_dir)
        return True
    except Exception as e:
        print(f"[WARNING] market statistics rebuild failed: {e}")
        return False


def refresh_after_import(pages_dir, changes_dir):
    """The import's hook (watcherbase.import_all_pages): hourly at most."""
    return rebuild_if_stale(max_age=3600, pages_dir=pages_dir, changes_dir=changes_dir)


if __name__ == "__main__":
    t = time.time()
    d = rebuild()
    print(f"market.json: {len(d['games'])} games, {d['all']['products']} products, "
          f"{time.time() - t:.1f}s")
