import random
from datetime import date, datetime, timedelta
from io import BytesIO

from openpyxl import load_workbook

from app import ledger
from app.ledger_export import build_workbook


def _build(entries_data, tmp_path):
    lg = ledger.Ledger(path=str(tmp_path / "l.json"))
    for d in entries_data:
        lg.add(d)
    enriched = ledger.enrich(lg.entries)
    return enriched, ledger.summarize(enriched)


def _load(enriched, summary):
    return load_workbook(BytesIO(build_workbook(enriched, summary)))


def test_workbook_contents(tmp_path):
    enriched, summary = _build([
        {"kind": "purchase", "date": "2026-01-10", "month": "2026-01", "description": "2x Box",
         "quantity": 2, "amount": 100, "game": "OnePiece", "product": "sealed", "platform": "CM"},
        {"kind": "purchase", "date": None, "month": "2026-01", "description": "Slab",
         "amount": 50, "grade_company": "PSA", "grade": 10, "paid": False},
        {"kind": "sale", "date": "2026-04-02", "month": "2026-04", "description": "Sold box",
         "amount": 80, "game": "OnePiece", "links": [{"purchase_id": 1, "quantity": 1}]},
    ], tmp_path)
    wb = _load(enriched, summary)
    assert wb.sheetnames == ["Overview", "Entries", "Monthly", "Yearly", "Breakdown"]

    ws = wb["Entries"]
    assert ws.max_row == 4
    assert ws.freeze_panes == "A2"
    header = [c.value for c in ws[1]]
    assert header[:4] == ["ID", "Month", "Date", "Type"]
    # newest month first
    assert [ws.cell(row=r, column=1).value for r in (2, 3, 4)] == [3, 1, 2]  # undated last within a month
    sale = {h: c.value for h, c in zip(header, ws[2])}
    assert sale["Type"] == "Sale"
    assert sale["Received €"] == 80 and sale["Spent €"] is None
    assert sale["Cost basis €"] == 50 and sale["Profit €"] == 30
    assert sale["Linked purchases"] == "#1×1"
    assert isinstance(sale["Date"], datetime) and sale["Date"].date() == date(2026, 4, 2)
    assert sale["Game"] == "One Piece"
    box = {h: c.value for h, c in zip(header, ws[3])}
    undated = {h: c.value for h, c in zip(header, ws[4])}
    assert undated["Date"] is None and undated["Grade"] == "PSA 10"
    assert undated["Paid"] == "No"
    assert box["In stock"] == 1 and box["Product"] == "Sealed"

    m = wb["Monthly"]
    assert len(m._charts) == 2
    months = [m.cell(row=r, column=1).value for r in range(2, 6)]
    assert [d.month for d in months] == [1, 2, 3, 4]  # empty Feb/Mar present
    assert m.cell(row=3, column=2).value == 0
    assert m["B6"].value == "=SUM(B2:B5)"
    assert m["I3"].value == "=SUM(D$2:D3)"

    y = wb["Yearly"]
    assert y["A2"].value == "2026" and len(y._charts) == 1
    assert len(wb["Breakdown"]._charts) == 2
    ov = wb["Overview"]
    labels = {ov.cell(row=r, column=1).value: ov.cell(row=r, column=2).value
              for r in range(3, 20)}
    assert labels["Total spent"] == 150 and labels["Total received"] == 80


def test_empty_ledger(tmp_path):
    enriched, summary = _build([], tmp_path)
    wb = _load(enriched, summary)
    assert wb["Entries"].max_row == 1


def test_large_dataset(tmp_path):
    rnd = random.Random(1)
    start = date(2023, 1, 1)
    data = []
    for i in range(800):
        d = start + timedelta(days=rnd.randrange(0, 4 * 365))
        data.append({"kind": rnd.choice(["purchase", "sale"]),
                     "date": d.isoformat() if i % 5 else None,
                     "month": d.strftime("%Y-%m"), "amount": rnd.random() * 200,
                     "game": rnd.choice(["", "Pokemon", "Magic"]),
                     "platform": rnd.choice(["CM", "eBay", ""])})
    enriched, summary = _build(data, tmp_path)
    wb = _load(enriched, summary)
    assert wb["Entries"].max_row == 801
    assert len(wb["Yearly"]["A"]) >= 5
