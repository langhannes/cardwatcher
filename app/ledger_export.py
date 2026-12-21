"""Excel (.xlsx) export of the purchase/sale ledger.

``build_workbook(enriched, summary)`` takes the output of ``ledger.enrich()``
and ``ledger.summarize()`` and returns the workbook as bytes.
"""
from datetime import date, datetime
from io import BytesIO

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.ledger import GAMES, PRODUCTS

EUR = '#,##0.00 €'
RED, GREEN, BLUE = "C0392B", "1D7A3A", "2A78D6"
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", start_color="3B4252", end_color="3B4252")
TOTAL_FONT = Font(bold=True)

ENTRY_COLUMNS = [
    ("ID", 7), ("Month", 10), ("Date", 12), ("Type", 10), ("Description", 40),
    ("Game", 14), ("Product", 16), ("Platform", 12), ("Qty", 6),
    ("Spent €", 13), ("Received €", 13), ("Cost basis €", 13), ("Profit €", 13), ("Market at sale €", 15),
    ("In stock", 9), ("Removed from stock", 24), ("Market value €", 15), ("Paid", 7), ("Received/Shipped", 17),
    ("Contact", 18), ("Condition", 10), ("Language", 12), ("Grade", 10),
    ("CardWatcher page", 34), ("Linked purchases", 20), ("Amount formula", 18),
    ("Note", 40),
]
_EUR_COLS = {"Spent €", "Received €", "Cost basis €", "Profit €", "Market at sale €", "Market value €"}

SUMMARY_COLUMNS = ["Spent", "Received", "Net", "Purchases", "Sales",
                   "Cost of sales", "Realized profit", "Cumulative net"]


def _header(ws, row, labels, widths=None):
    for i, label in enumerate(labels, 1):
        c = ws.cell(row=row, column=i, value=label)
        c.font, c.fill = HEADER_FONT, HEADER_FILL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        if widths:
            ws.column_dimensions[get_column_letter(i)].width = widths[i - 1]


def _yn(v):
    return "Yes" if v else "No"


def _grade(e):
    if not e.get("grade_company"):
        return None
    g = e.get("grade")
    return f"{e['grade_company']} {g:g}" if g is not None else e["grade_company"]


def _date(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _sort_key(e):
    d = e.get("date") or ""
    return (e["month"], 1 if d else 0, d, e["id"])


def _entries_sheet(ws, enriched, games, products):
    ws.title = "Entries"
    labels = [c[0] for c in ENTRY_COLUMNS]
    _header(ws, 1, labels, [c[1] for c in ENTRY_COLUMNS])
    ws.row_dimensions[1].height = 30
    for r, e in enumerate(sorted(enriched, key=_sort_key, reverse=True), 2):
        purchase = e["kind"] == "purchase"
        links = ", ".join(f"#{l['purchase_id']}×{l['quantity']}" for l in e.get("links") or [])
        vals = [
            e["id"], e["month"], _date(e.get("date")),
            "Purchase" if purchase else "Sale", e.get("description") or None,
            (games.get(e.get("game")) or e.get("game")) or None,
            (products.get(e.get("product")) or e.get("product")) or None,
            e.get("platform") or None, e.get("quantity"),
            e["amount"] if purchase else None,
            None if purchase else e["amount"],
            None if purchase else e.get("cost_basis"),
            None if purchase else e.get("profit"),
            None if purchase else e.get("market_at_sale"),
            e.get("remaining") if purchase else None,
            _removals(e) if purchase else None,
            e.get("market_value") if purchase else None,
            _yn(e.get("paid")), _yn(e.get("received")),
            e.get("contact") or None, e.get("condition") or None,
            e.get("language") or None, _grade(e),
            e.get("canonical_name") or None, links or None,
            e.get("amount_formula") or None, e.get("note") or None,
        ]
        for col, v in enumerate(vals, 1):
            if v is None:
                continue
            c = ws.cell(row=r, column=col, value=v)
            name = labels[col - 1]
            if name in _EUR_COLS:
                c.number_format = EUR
            elif name == "Date":
                c.number_format = "dd.mm.yyyy"
                c.alignment = Alignment(horizontal="right")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(labels))}{max(len(enriched) + 1, 2)}"


def _removals(e):
    """"2× Opened (01.12.2026), 1× Traded away" plus "rest gone" for the bulk flag."""
    from app.ledger import REMOVAL_REASONS
    parts = []
    for r in e.get("removals") or []:
        when = f" ({r['date'][8:10]}.{r['date'][5:7]}.{r['date'][:4]})" if r.get("date") else ""
        note = f": {r['note']}" if r.get("note") else ""
        parts.append(f"{r['quantity']}× {REMOVAL_REASONS.get(r['reason'], r['reason'])}{when}{note}")
    if e.get("gone"):
        parts.append("rest no longer held")
    return "; ".join(parts) or None


def _period_table(ws, rows, key, label, month_dates):
    """Header + one row per period + totals row. Returns (first, last, total) rows."""
    _header(ws, 1, [label] + SUMMARY_COLUMNS, [12] + [14] * 8)
    ws.row_dimensions[1].height = 30
    for i, row in enumerate(rows):
        r = i + 2
        if month_dates:
            y, m = map(int, row[key].split("-"))
            c = ws.cell(row=r, column=1, value=date(y, m, 1))
            c.number_format = "mmm yyyy"
            c.alignment = Alignment(horizontal="left")
        else:
            ws.cell(row=r, column=1, value=row[key]).alignment = Alignment(horizontal="left")
        ws.cell(row=r, column=2, value=row["spent"])
        ws.cell(row=r, column=3, value=row["received"])
        ws.cell(row=r, column=4, value=f"=C{r}-B{r}")
        ws.cell(row=r, column=5, value=row["purchases"])
        ws.cell(row=r, column=6, value=row["sales"])
        ws.cell(row=r, column=7, value=row["cost_of_sales"])
        ws.cell(row=r, column=8, value=row["profit"])
        ws.cell(row=r, column=9, value=f"=SUM(D$2:D{r})")
        for col in (2, 3, 4, 7, 8, 9):
            ws.cell(row=r, column=col).number_format = EUR
    first, last = 2, len(rows) + 1
    total = last + 1
    ws.cell(row=total, column=1, value="Total")
    for col in range(2, 9):
        L = get_column_letter(col)
        ws.cell(row=total, column=col,
                value=f"=SUM({L}{first}:{L}{last})" if rows else 0)
        if col not in (5, 6):
            ws.cell(row=total, column=col).number_format = EUR
    for col in range(1, 10):
        ws.cell(row=total, column=col).font = TOTAL_FONT
    ws.freeze_panes = "B2"
    return first, last, total


def _style_series(chart, colors):
    for s, color in zip(chart.series, colors):
        s.graphicalProperties.solidFill = color
        s.graphicalProperties.line.solidFill = color


def _column_chart(ws, title, first, last, cols, colors, anchor, width=24, height=9):
    ch = BarChart()
    ch.type, ch.grouping = "col", "clustered"
    ch.title = title
    ch.height, ch.width = height, width
    for col in cols:
        ch.add_data(Reference(ws, min_col=col, min_row=1, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=1, min_row=first, max_row=last))
    ch.y_axis.number_format = '#,##0 €'
    ch.y_axis.delete = ch.x_axis.delete = False
    _style_series(ch, colors)
    ws.add_chart(ch, anchor)
    return ch


def _monthly_sheet(ws, summary):
    ws.title = "Monthly"
    rows = summary["months"]
    first, last, _ = _period_table(ws, rows, "month", "Month", True)
    if not rows:
        return
    ch = _column_chart(ws, "Spent vs received per month", first, last, (2, 3),
                       (RED, GREEN), "K2", width=28)
    ch.x_axis.number_format = "mmm yy"
    ln = LineChart()
    ln.title = "Cumulative net"
    ln.height, ln.width = 9, 28
    ln.add_data(Reference(ws, min_col=9, min_row=1, max_row=last), titles_from_data=True)
    ln.set_categories(Reference(ws, min_col=1, min_row=first, max_row=last))
    ln.y_axis.number_format = '#,##0 €'
    ln.x_axis.number_format = "mmm yy"
    ln.y_axis.delete = ln.x_axis.delete = False
    _style_series(ln, (BLUE,))
    ln.series[0].smooth = False
    ws.add_chart(ln, "K21")


def _yearly_sheet(ws, summary):
    ws.title = "Yearly"
    rows = summary["years"]
    first, last, _ = _period_table(ws, rows, "year", "Year", False)
    if rows:
        _column_chart(ws, "Spent, received and net per year", first, last, (2, 3, 4),
                      (RED, GREEN, BLUE), "K2", width=20)


def _breakdown_sheet(ws, summary, games, products):
    ws.title = "Breakdown"
    ws.column_dimensions["A"].width = 22
    for col in "BCDEF":
        ws.column_dimensions[col].width = 14
    specs = [("By game", "by_game", "game", "Game", games),
             ("By product type", "by_product", "product", "Product", products),
             ("By platform", "by_platform", "platform", "Platform", {})]
    row = 1
    spans = {}
    for title, skey, ikey, label, names in specs:
        ws.cell(row=row, column=1, value=title).font = Font(bold=True, size=13)
        row += 1
        _header(ws, row, [label, "Spent", "Received", "Net", "Purchases", "Sales"])
        head = row
        for item in summary[skey]:
            row += 1
            key = item[ikey]
            ws.cell(row=row, column=1, value=(names.get(key) or key) if key else "(unset)")
            for col, v in enumerate((item["spent"], item["received"], item["net"],
                                     item["purchases"], item["sales"]), 2):
                c = ws.cell(row=row, column=col, value=v)
                if col <= 4:
                    c.number_format = EUR
        spans[skey] = (head, row)
        row += 3
    for n, (skey, title, anchor) in enumerate([
            ("by_game", "Spend by game", "H2"), ("by_product", "Spend by product type", "H21")]):
        head, last = spans[skey]
        if last == head:
            continue
        ch = BarChart()
        ch.type, ch.grouping = "bar", "clustered"
        ch.title = title
        ch.height, ch.width = 9, 18
        ch.add_data(Reference(ws, min_col=2, min_row=head, max_row=last), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=head + 1, max_row=last))
        ch.y_axis.number_format = '#,##0 €'
        ch.y_axis.delete = ch.x_axis.delete = False
        ch.legend = None
        _style_series(ch, (RED,))
        ws.add_chart(ch, anchor)


def _overview_sheet(ws, summary):
    ws.title = "Overview"
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 18
    ws["A1"] = "Ledger overview"
    ws["A1"].font = Font(bold=True, size=14)
    t = summary["totals"]
    items = [
        ("Total spent", t["spent"], EUR), ("Total received", t["received"], EUR),
        ("Net", t["net"], EUR), ("Realized profit", t["profit"], EUR),
        ("Purchases", t["purchases"], "0"), ("Sales", t["sales"], "0"),
        ("Items in stock", t.get("stock_items", 0), "0"),
        ("Stock at cost", t.get("stock_cost", 0), EUR),
        ("Stock market value", t.get("stock_market_value", 0), EUR),
        ("Unpaid entries", t.get("unpaid", 0), "0"),
        ("Not received / shipped", t.get("not_received", 0), "0"),
    ]
    for r, (label, v, fmt) in enumerate(items, 3):
        ws.cell(row=r, column=1, value=label).font = Font(bold=True)
        c = ws.cell(row=r, column=2, value=v)
        c.number_format = fmt
    r = len(items) + 4
    ws.cell(row=r, column=1, value="Exported").font = Font(bold=True)
    c = ws.cell(row=r, column=2, value=datetime.now().replace(microsecond=0))
    c.number_format = "dd.mm.yyyy hh:mm"
    c.alignment = Alignment(horizontal="right")


def build_workbook(enriched, summary, games=GAMES, products=PRODUCTS):
    """The ledger as .xlsx bytes."""
    wb = Workbook()
    overview = wb.active
    _overview_sheet(overview, summary)
    _entries_sheet(wb.create_sheet(), enriched, games, products)
    _monthly_sheet(wb.create_sheet(), summary)
    _yearly_sheet(wb.create_sheet(), summary)
    _breakdown_sheet(wb.create_sheet(), summary, games, products)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
