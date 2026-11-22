"""Finding the Turnstile widget's frame in old tap screenshots, and merging
the result back into the tap log."""
import json

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image, ImageDraw  # noqa: E402

from app import challenge_log as cl  # noqa: E402
from app.backfill_widget_offsets import find_widget_frame, plan  # noqa: E402


def _page(scale=1.0, at=(192, 304), size=(1280, 913)):
    """White page with the widget frame (light-grey 1px border, near-white
    fill), a dark heading and the long footer rule, like the real shots."""
    s = scale
    im = Image.new("RGB", (int(size[0] * s), int(size[1] * s)), "white")
    d = ImageDraw.Draw(im)
    x, y = at[0] * s, at[1] * s
    d.rectangle([x, y, x + 300 * s - 1, y + 65 * s - 1], fill=(250, 250, 250),
                outline=(224, 224, 224), width=max(1, round(s)))
    d.rectangle([x + 9 * s, y + 21 * s, x + 33 * s, y + 45 * s], outline=(60, 60, 60))
    for i in range(40):                          # heading-like letters with gaps
        d.rectangle([x + i * 12 * s, 140 * s, x + (i * 12 + 8) * s, 170 * s], fill=(40, 40, 40))
    d.line([x, 843 * s, x + 896 * s, 843 * s], fill=(220, 220, 220))   # footer rule
    return im


def test_finds_frame_at_100_percent():
    assert find_widget_frame(_page(), 1.0) == (192, 304, 300, 65)


def test_finds_frame_at_125_percent_scaling():
    x, y, w, h = find_widget_frame(_page(scale=1.25, at=(346, 304)), 1.25)
    assert (round(x / 1.25), round(y / 1.25), round(w / 1.25), round(h / 1.25)) == (346, 304, 300, 65)


def test_no_frame_on_a_page_without_widget():
    im = Image.new("RGB", (1280, 913), "white")
    ImageDraw.Draw(im).line([192, 843, 1088, 843], fill=(220, 220, 220))
    assert find_widget_frame(im, 1.0) is None


def test_plan_and_history_merge(_isolated_challenge_log, tmp_path):
    log_dir = _isolated_challenge_log
    cl.record("blocked", episode="e1", kind="challenge", page="P")
    shot = cl.save_screenshot("e1", 1, b"x")       # creates folders
    _page().save(log_dir / shot, "JPEG", quality=70)
    cl.record("tap", episode="e1", tap=1, ok=True, source="remote",
              x=215.0, y=338.0, vw=1280, vh=913, screenshot=shot)
    cl.record("ended", episode="e1", outcome="cleared", taps=1, secs=4)
    assert cl.winning_taps() == []                 # no offset logged yet

    results = plan(str(log_dir))
    row, note = results[0]
    assert (row["rx"], row["ry"]) == (23.0, 34.0) and "OUTSIDE" not in note
    cl.record("widget_backfill", **row)

    pool = cl.winning_taps()
    assert len(pool) == 1 and (pool[0]["rx"], pool[0]["ry"]) == (23.0, 34.0)
    assert plan(str(log_dir)) == []                # not proposed twice


def test_backfill_never_overrides_a_logged_offset(_isolated_challenge_log):
    cl.record("blocked", episode="e2", kind="challenge", page="P")
    cl.record("tap", episode="e2", tap=1, ok=True, x=1, y=1, rx=21.0, ry=33.0)
    cl.record("widget_backfill", episode="e2", tap=1, rx=99.0, ry=99.0)
    cl.record("ended", episode="e2", outcome="cleared", taps=1, secs=1)
    assert (cl.winning_taps()[0]["rx"], cl.winning_taps()[0]["ry"]) == (21.0, 33.0)
