"""
Purchase / sale ledger: every euro that went into or came out of the hobby.

Replaces the old collection. Stored as one JSON file outside the data repo
(``config.LEDGER_FILE``, default ``~/.cardwatcher_ledger.json``) because it
holds contacts, tracking numbers and money: the data repo is pushed to GitHub
by sync, so nothing private may live there.

Entry shape (all keys always present after ``normalize_entry``)::

    id              int, unique, never reused
    kind            "purchase" (money out) | "sale" (money in)
    date            "YYYY-MM-DD" or None (the old spreadsheet only dated some rows)
    month           "YYYY-MM"; the month the entry is booked in. Aggregation
                    uses this, not ``date``: a sale noted in December for an
                    October deal stays in December, as it was booked.
    description     free text ("2x OP13 Booster Box")
    platform        where it was bought / sold (CM, eBay, WA, IRL, ...)
    quantity        int >= 1, copies in this entry
    amount          float >= 0, EUR for the whole entry (net of fees for sales)
    amount_formula  how the amount was arrived at, e.g. "=1699*0.95" (optional)
    paid            purchase: money sent; sale: money received
    received        purchase: item arrived; sale: item shipped
    removals        purchases only: copies taken out of stock without a sale,
                    [{"quantity": int, "reason": one of REMOVAL_REASONS,
                      "date": "YYYY-MM-DD" or None, "note": str}]
                    e.g. 2 of 6 ETBs opened, a card traded away. Removed copies
                    can't be linked to a sale any more.
    contact         free text (who)
    note            free text
    game            "" or one of GAMES (keys match CardWatcher's canonical
                    first segment where there is one)
    product         "" or one of PRODUCTS
    condition       "" or MT/NM/EX/GD/LP/PL/PO
    language        "" or a CardMarket language name
    grade_company   "" (raw) or a company code from grading_libraries
    grade           float or None
    canonical_name  "" or the tracked CardWatcher page this entry is about
    links           sales only: [{"purchase_id": int, "quantity": int}], the
                    purchases the sold copies came out of. A sale without links
                    is treated as stock old enough to have cost 0.
    created_at, updated_at   unix timestamps
"""
import json
import os
import re
import threading
import time
from datetime import date

from app import config

GAMES = {
    "Pokemon": "Pokémon",
    "OnePiece": "One Piece",
    "Magic": "Magic",
    "YuGiOh": "Yu-Gi-Oh!",
    "UnionArena": "Union Arena",
    "WeissSchwarz": "Weiß Schwarz",
    "Lorcana": "Lorcana",
    "Other": "Other",
}

PRODUCTS = {
    "raw": "Raw card",
    "graded": "Graded",
    "sealed": "Sealed",
    "accessory": "Accessory",
    "service": "Service / fees",
    "other": "Other",
}

REMOVAL_REASONS = {
    "opened": "Opened",
    "traded": "Traded away",
    "gift": "Given away",
    "lost": "Lost / damaged",
    "other": "Other",
}

KINDS = ("purchase", "sale")
CONDITIONS = ("MT", "NM", "EX", "GD", "LP", "PL", "PO")

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_lock = threading.Lock()


def ledger_file():
    return config.LEDGER_FILE


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

def _str(v):
    return "" if v is None else str(v).strip()


def _float(v, default=0.0):
    if v is None or v == "":
        return default
    if isinstance(v, str):
        v = v.strip().replace("€", "").replace(" ", "")
        # German decimal comma ("116,19"), but leave "1,234.5" alone
        if "," in v and "." not in v:
            v = v.replace(",", ".")
        v = v.replace(",", "")
    return float(v)


def _bool(v, default=True):
    if v is None or v == "":
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "x")
    return bool(v)


def normalize_entry(data, existing=None):
    """A complete, validated entry dict from (partial) user input.

    ``existing`` is the stored entry being edited: keys missing from ``data``
    keep its values. Raises ValueError on input that cannot be stored.
    """
    base = dict(existing) if existing else {}
    base.update({k: v for k, v in (data or {}).items() if k != "id"})

    kind = _str(base.get("kind")) or "purchase"
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")

    d = _str(base.get("date")) or None
    if d and not _DATE_RE.match(d):
        raise ValueError("date must be YYYY-MM-DD")
    if d:
        date.fromisoformat(d)  # raises on 2026-15-15

    month = _str(base.get("month"))
    if not month and d:
        month = d[:7]
    if not month:
        month = date.today().strftime("%Y-%m")
    if not _MONTH_RE.match(month):
        raise ValueError("month must be YYYY-MM")

    try:
        q = base.get("quantity")
        quantity = 1 if q in (None, "") else int(q)
    except (TypeError, ValueError):
        raise ValueError("quantity must be a whole number")
    if quantity < 1:
        raise ValueError("quantity must be at least 1")

    try:
        amount = round(_float(base.get("amount")), 2)
    except ValueError:
        raise ValueError("amount must be a number")
    if amount < 0:
        raise ValueError("amount can't be negative (use the kind to say which way money went)")

    game = _str(base.get("game"))
    if game and game not in GAMES:
        raise ValueError(f"unknown game {game!r}")
    product = _str(base.get("product"))
    if product and product not in PRODUCTS:
        raise ValueError(f"unknown product type {product!r}")
    condition = _str(base.get("condition")).upper()
    if condition and condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r}")

    grade_company = _str(base.get("grade_company")).upper()
    grade = base.get("grade")
    grade = None if grade in (None, "") else _float(grade)
    if not grade_company:
        grade = None

    links = []
    if kind == "sale":
        seen = set()
        for link in base.get("links") or []:
            pid = int(link.get("purchase_id"))
            if pid in seen:
                continue
            seen.add(pid)
            q = link.get("quantity")
            q = 1 if q in (None, "") else int(q)
            if q < 1:
                raise ValueError("linked quantity must be at least 1")
            links.append({"purchase_id": pid, "quantity": q})

    removals = []
    if kind == "purchase":
        for r in base.get("removals") or []:
            q = r.get("quantity")
            q = 1 if q in (None, "") else int(q)
            if q < 1:
                raise ValueError("removed quantity must be at least 1")
            reason = _str(r.get("reason")) or "other"
            if reason not in REMOVAL_REASONS:
                raise ValueError(f"unknown removal reason {reason!r}")
            rd = _str(r.get("date")) or None
            if rd:
                if not _DATE_RE.match(rd):
                    raise ValueError("removal date must be YYYY-MM-DD")
                date.fromisoformat(rd)
            removals.append({"quantity": q, "reason": reason, "date": rd,
                             "note": _str(r.get("note"))})
        if sum(r["quantity"] for r in removals) > quantity:
            raise ValueError("can't remove more copies than were bought")

    now = time.time()
    return {
        "id": existing["id"] if existing else base.get("id"),
        "kind": kind,
        "date": d,
        "month": month,
        "description": _str(base.get("description")),
        "platform": _str(base.get("platform")),
        "quantity": quantity,
        "amount": amount,
        "amount_formula": _str(base.get("amount_formula")),
        "paid": _bool(base.get("paid")),
        "received": _bool(base.get("received")),
        "removals": removals,
        "contact": _str(base.get("contact")),
        "note": _str(base.get("note")),
        "game": game,
        "product": product,
        "condition": condition,
        "language": _str(base.get("language")),
        "grade_company": grade_company,
        "grade": grade,
        "canonical_name": _str(base.get("canonical_name")),
        "links": links,
        "created_at": base.get("created_at") or now,
        "updated_at": now,
    }


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

class Ledger:
    def __init__(self, path=None):
        self.path = path or ledger_file()
        self.entries = []
        self.next_id = 1
        self.updated_at = None

    def load(self):
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.entries = data.get("entries", [])
            self.next_id = data.get("next_id") or (
                max((e["id"] for e in self.entries), default=0) + 1)
            self.updated_at = data.get("updated_at")
        return self

    def save(self):
        self.updated_at = time.time()
        data = {"version": 1, "next_id": self.next_id,
                "updated_at": self.updated_at, "entries": self.entries}
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.path)

    # -- lookups -----------------------------------------------------------
    def get(self, entry_id):
        entry_id = int(entry_id)
        for e in self.entries:
            if e["id"] == entry_id:
                return e
        return None

    def for_page(self, canonical_name):
        return [e for e in self.entries if e.get("canonical_name") == canonical_name]

    # -- mutations (callers hold no lock; these take it) -------------------
    def _check_links(self, entry):
        """Links must point at purchases, and never sell more than was bought."""
        if entry["kind"] != "sale":
            return
        for link in entry["links"]:
            p = self.get(link["purchase_id"])
            if p is None or p["kind"] != "purchase":
                raise ValueError(f"linked entry #{link['purchase_id']} is not a purchase")
            used = sum(l["quantity"] for s in self.entries
                       if s["kind"] == "sale" and s["id"] != entry["id"]
                       for l in s["links"] if l["purchase_id"] == p["id"])
            removed = removed_quantity(p)
            if used + removed + link["quantity"] > p["quantity"]:
                left = p["quantity"] - used - removed
                extra = f", {removed} removed from stock" if removed else ""
                raise ValueError(
                    f"purchase #{p['id']} ({p['description']}) only has {left} "
                    f"of {p['quantity']} left to link{extra}")

    def add(self, data):
        entry = normalize_entry(data)
        entry["id"] = self.next_id
        self._check_links(entry)
        self.next_id += 1
        self.entries.append(entry)
        return entry

    def update(self, entry_id, data):
        existing = self.get(entry_id)
        if existing is None:
            raise KeyError(entry_id)
        entry = normalize_entry(data, existing)
        if existing["kind"] == "purchase" and entry["kind"] != "purchase":
            if any(l["purchase_id"] == existing["id"]
                   for s in self.entries if s["kind"] == "sale" for l in s["links"]):
                raise ValueError("this purchase is linked to sales; unlink it first")
        self._check_links(entry)
        if entry["kind"] == "purchase":
            used = sum(l["quantity"] for s in self.entries if s["kind"] == "sale"
                       for l in s["links"] if l["purchase_id"] == entry["id"])
            if used > entry["quantity"]:
                raise ValueError(f"{used} copies of this purchase are already linked to sales")
            if used + removed_quantity(entry) > entry["quantity"]:
                raise ValueError(
                    f"only {entry['quantity'] - used} copies are not linked to sales; "
                    f"can't remove {removed_quantity(entry)}")
        existing.clear()
        existing.update(entry)
        return existing

    def remove_stock(self, entry_id, quantity, reason="other", date_=None, note=""):
        """Take copies of a purchase out of stock (opened, traded, ...)."""
        entry = self.get(entry_id)
        if entry is None:
            raise KeyError(entry_id)
        if entry["kind"] != "purchase":
            raise ValueError("only purchases hold stock")
        removals = list(entry.get("removals") or []) + [
            {"quantity": quantity, "reason": reason, "date": date_, "note": note}]
        return self.update(entry_id, {"removals": removals})

    def remove_rest(self, entry_ids, reason="other", note="", date_=None):
        """Take every copy still in stock out of each purchase (the bulk "no
        longer held" for old history). Returns (purchases touched, copies).
        Sales are skipped; so are purchases with nothing left."""
        touched = copies = 0
        sold = {}
        for s in self.entries:
            if s["kind"] == "sale":
                for l in s["links"]:
                    sold[l["purchase_id"]] = sold.get(l["purchase_id"], 0) + l["quantity"]
        for i in entry_ids:
            e = self.get(i)
            if e is None:
                raise KeyError(i)
            if e["kind"] != "purchase":
                continue
            left = e["quantity"] - sold.get(e["id"], 0) - removed_quantity(e)
            if left > 0:
                self.remove_stock(e["id"], left, reason, date_, note)
                touched += 1
                copies += left
        return touched, copies

    def update_many(self, entry_ids, data):
        """Apply the same fields to several entries; all or nothing."""
        allowed = {"paid", "received", "game", "product", "platform"}
        bad = set(data) - allowed
        if bad:
            raise ValueError(f"bulk edit can't change {sorted(bad)}")
        targets = [self.get(i) for i in entry_ids]
        if any(t is None for t in targets):
            raise KeyError("unknown entry id")
        updated = [normalize_entry(data, t) for t in targets]
        for t, u in zip(targets, updated):
            t.clear()
            t.update(u)
        return len(targets)

    def delete(self, entry_id):
        entry = self.get(entry_id)
        if entry is None:
            return False
        self.entries.remove(entry)
        # A deleted purchase can't stay a sale's cost basis
        for s in self.entries:
            if s["kind"] == "sale":
                s["links"] = [l for l in s["links"] if l["purchase_id"] != entry["id"]]
        return True

    def rename_page(self, old, new):
        """Repoint entries at a card's new canonical name. Returns how many moved."""
        moved = 0
        for e in self.entries:
            if e.get("canonical_name") == old:
                e["canonical_name"] = new
                moved += 1
        return moved


def mutate(fn):
    """Load, apply ``fn(ledger)``, save, all under one lock. Returns fn's result."""
    with _lock:
        ledger = Ledger().load()
        result = fn(ledger)
        ledger.save()
        return result


# --------------------------------------------------------------------------
# Derived figures
# --------------------------------------------------------------------------

def enrich(entries, price_of=None):
    """Entries with cost basis, stock and market value worked out.

    Adds to copies of the entries:
      purchases: unit_cost, sold_quantity, sold_to (the linked sales:
                 sale_id, date, month, quantity, revenue and profit for these
                 copies, platform, contact), removed_quantity, linkable
                 (copies neither sold nor removed), remaining (= linkable:
                 copies still held), stock_cost, market_unit_price, market_value (None
                 when unpriced)
      sales:     cost_basis, profit, cost_assumed_zero (no links),
                 market_at_sale_unit / market_at_sale (estimated market price
                 of the card on the sale date, per copy / for the quantity;
                 None when no card or no tracked data then),
                 market_at_sale_approx (undated sale: valued at month end),
                 sale_card (the card it was valued as: its own link or the
                 one card of its linked purchases; "" if none)
    ``price_of(entry)`` returns a unit market price or None; it is only asked
    for purchases that still have copies in stock and are linked to a page.
    """
    by_id = {e["id"]: e for e in entries}
    sold, sold_to = {}, {}
    for e in entries:
        if e["kind"] == "sale":
            for l in e["links"]:
                sold[l["purchase_id"]] = sold.get(l["purchase_id"], 0) + l["quantity"]
                # The sale's revenue for these copies, split by copies when
                # one sale draws on several purchases.
                share = e["amount"] * l["quantity"] / e["quantity"] if e["quantity"] else 0.0
                sold_to.setdefault(l["purchase_id"], []).append({
                    "sale_id": e["id"], "date": e.get("date"), "month": e["month"],
                    "quantity": l["quantity"], "revenue": round(share, 2),
                    "platform": e.get("platform") or "", "contact": e.get("contact") or ""})

    out = []
    for e in entries:
        x = dict(e)
        if e["kind"] == "purchase":
            unit = e["amount"] / e["quantity"] if e["quantity"] else 0.0
            s = sold.get(e["id"], 0)
            removed = removed_quantity(e)
            linkable = max(e["quantity"] - s - removed, 0)
            remaining = linkable
            x["unit_cost"] = round(unit, 4)
            x["sold_quantity"] = s
            x["removed_quantity"] = removed
            x["sold_to"] = sorted(sold_to.get(e["id"], []),
                                  key=lambda r: (r["date"] or r["month"], r["sale_id"]))
            for r in x["sold_to"]:
                r["profit"] = round(r["revenue"] - unit * r["quantity"], 2)
            x["linkable"] = linkable
            x["remaining"] = remaining
            x["stock_cost"] = round(unit * remaining, 2) if counts_as_stock(e) else 0.0
            x["market_unit_price"] = None
            x["market_value"] = None
            if price_of and remaining and e.get("canonical_name") and counts_as_stock(e):
                p = price_of(e)
                if p:
                    x["market_unit_price"] = round(p, 2)
                    x["market_value"] = round(p * remaining, 2)
        else:
            cost = 0.0
            for l in e["links"]:
                p = by_id.get(l["purchase_id"])
                if p and p["quantity"]:
                    cost += p["amount"] / p["quantity"] * l["quantity"]
            x["cost_basis"] = round(cost, 2)
            x["profit"] = round(e["amount"] - cost, 2)
            x["cost_assumed_zero"] = not e["links"]
            x["market_at_sale_unit"] = x["market_at_sale"] = None
            x["market_at_sale_approx"] = False
            at = getattr(price_of, "at", None) if price_of else None
            card = sale_card(e, by_id)
            x["sale_card"] = card
            if at and card:
                when, approx = sale_time(e)
                p = at(dict(e, canonical_name=card), when)
                if p:
                    x["market_at_sale_unit"] = round(p, 2)
                    x["market_at_sale"] = round(p * e["quantity"], 2)
                    x["market_at_sale_approx"] = approx
        out.append(x)
    return out


def removed_quantity(entry):
    return sum(r["quantity"] for r in entry.get("removals") or [])


def sale_card(sale, by_id):
    """The card a sale is about: its own link, else the one card all of its
    linked purchases point at."""
    if sale.get("canonical_name"):
        return sale["canonical_name"]
    cards = {by_id[l["purchase_id"]].get("canonical_name") for l in sale.get("links") or []
             if l["purchase_id"] in by_id}
    cards.discard("")
    cards.discard(None)
    return cards.pop() if len(cards) == 1 else ""


def sale_time(entry, now=None):
    """(unix time to value a sale at, approximate?): the end of its date, or
    for an undated one the end of its booked month; never in the future."""
    import calendar
    from datetime import datetime
    now = now or time.time()
    if entry.get("date"):
        y, m, d = map(int, entry["date"].split("-"))
        approx = False
    else:
        y, m = map(int, entry["month"].split("-"))
        d = calendar.monthrange(y, m)[1]
        approx = True
    t = datetime(y, m, d, 23, 59, 59).timestamp()
    return min(t, now), approx


def counts_as_stock(entry):
    """Grading fees and shipping are money spent, not things you hold."""
    return entry["kind"] == "purchase" and entry.get("product") != "service"


def _bucket():
    return {"spent": 0.0, "received": 0.0, "net": 0.0, "purchases": 0, "sales": 0,
            "cost_of_sales": 0.0, "profit": 0.0}


def _add(b, e):
    if e["kind"] == "purchase":
        b["spent"] += e["amount"]
        b["purchases"] += 1
    else:
        b["received"] += e["amount"]
        b["sales"] += 1
        b["cost_of_sales"] += e.get("cost_basis", 0.0)
        b["profit"] += e.get("profit", e["amount"])
    b["net"] = b["received"] - b["spent"]


def _rounded(b):
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in b.items()}


def summarize(enriched):
    """Monthly, yearly and per-category aggregates of enriched entries.

    Every month between the first and last booked one is present (empty months
    included), so a chart's x axis has no gaps.
    """
    months, years = {}, {}
    by_game, by_product, by_platform = {}, {}, {}
    total = _bucket()
    for e in enriched:
        _add(months.setdefault(e["month"], _bucket()), e)
        _add(years.setdefault(e["month"][:4], _bucket()), e)
        _add(by_game.setdefault(e.get("game") or "", _bucket()), e)
        _add(by_product.setdefault(e.get("product") or "", _bucket()), e)
        _add(by_platform.setdefault(e.get("platform") or "", _bucket()), e)
        _add(total, e)

    month_rows = []
    if months:
        y, m = map(int, min(months).split("-"))
        last = max(months)
        while True:
            key = f"{y:04d}-{m:02d}"
            month_rows.append({"month": key, **_rounded(months.get(key, _bucket()))})
            if key >= last:
                break
            m += 1
            if m == 13:
                y, m = y + 1, 1

    stock = [e for e in enriched if e["kind"] == "purchase" and e.get("remaining")
             and counts_as_stock(e)]
    total.update({
        "stock_items": sum(e["remaining"] for e in stock),
        "stock_cost": sum(e["stock_cost"] for e in stock),
        "stock_market_value": sum(e["market_value"] or 0 for e in stock),
        "stock_priced_cost": sum(e["stock_cost"] for e in stock if e["market_value"]),
        "unpaid": sum(1 for e in enriched if not e["paid"]),
        "not_received": sum(1 for e in enriched if not e["received"]),
    })

    def rows(d, key):
        return [{key: k, **_rounded(v)} for k, v in
                sorted(d.items(), key=lambda kv: -(kv[1]["spent"] + kv[1]["received"]))]

    return {
        "months": month_rows,
        "years": [{"year": k, **_rounded(v)} for k, v in sorted(years.items())],
        "by_game": rows(by_game, "game"),
        "by_product": rows(by_product, "product"),
        "by_platform": rows(by_platform, "platform"),
        "totals": _rounded(total),
    }


def make_price_lookup():
    """``price_of(entry)`` backed by tracked pages, each loaded at most once."""
    from app.pricing import estimate_price, estimate_price_at, load_page
    from app.watcherbase import watcherbase

    cache = {}

    def load(name):
        if name not in cache:
            try:
                cache[name] = load_page(name)
            except Exception as ex:  # a broken page file must not break the ledger
                print(f"[WARNING] ledger: could not load {name}: {ex}")
                cache[name] = None
        return cache[name]

    def price_of(entry):
        page = load(entry["canonical_name"])
        if page is None:
            return None
        language = entry.get("language") or watcherbase.page_language(page) or "English"
        return estimate_price(page, entry.get("condition") or "NM", language, 0, 0,
                              entry.get("grade_company") or "", entry.get("grade"))

    def price_at(entry, when):
        """Unit market price of the entry's card at unix time ``when``."""
        page = load(entry["canonical_name"])
        if page is None:
            return None
        language = (entry.get("language") or watcherbase.page_language(page, at_time=when)
                    or watcherbase.page_language(page) or "English")
        return estimate_price_at(page, when, entry.get("condition") or "NM", language, 0, 0,
                                 entry.get("grade_company") or "", entry.get("grade"))

    price_of.at = price_at
    return price_of


def holdings(enriched):
    """Linked copies still in stock, per card, in the shape search.js reads.

    ``[{canonical_name, quantity, total_value}]``: the search grid's "In stock"
    view and its badges are driven by this.
    """
    agg = {}
    for e in enriched:
        if e["kind"] != "purchase" or not e.get("remaining") or not e.get("canonical_name"):
            continue
        if not counts_as_stock(e):
            continue
        a = agg.setdefault(e["canonical_name"], {"canonical_name": e["canonical_name"],
                                                 "quantity": 0, "total_value": 0.0})
        a["quantity"] += e["remaining"]
        a["total_value"] = round(a["total_value"] + (e["market_value"] or 0), 2)
    return list(agg.values())
