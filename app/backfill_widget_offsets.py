"""Work out the checkbox-widget offset for Cloudflare taps logged without one.

Auto-replay only uses taps stored relative to the Turnstile widget (rx/ry),
but until the widget locator could see through Turnstile's closed shadow
root, every tap was logged with viewport coordinates only. Those taps still
have their screenshot, and the widget is easy to find in it: a 300x65 CSS-px
box with a 1px light-grey border on a white page. This finds that frame,
converts it to CSS pixels (screenshots are in device pixels: display scaling
makes them larger than the viewport) and appends a ``widget_backfill`` row per
tap, which challenge_log.history() merges into the tap.

Runs as a dry run by default and prints what it found, including the
screenshots where no frame was found or the tap lies outside it. Needs Pillow,
which the app itself doesn't (this is a one-off, never part of the exe).

Usage:
    python -m app.backfill_widget_offsets            # report only
    python -m app.backfill_widget_offsets --apply    # append the rows
"""

import argparse
import json
import os

from app import challenge_log

WIDGET_W, WIDGET_H = 300, 65   # Turnstile's normal-size box, CSS px
BORDER_MAX = 240               # border greys measured at 216-235; page is 255
MAX_GAP = 2                    # JPEG noise can lighten a border pixel or two


def _runs(row, width):
    """(start, length) of horizontal runs of border-dark pixels, bridging
    gaps of up to MAX_GAP light pixels."""
    out, start, last = [], None, None
    for x in range(width):
        if row[x] <= BORDER_MAX:
            if start is None:
                start = x
            elif x - last - 1 > MAX_GAP:
                out.append((start, last - start + 1))
                start = x
            last = x
    if start is not None:
        out.append((start, last - start + 1))
    return out


def find_widget_frame(image, scale):
    """The widget's border box in device pixels as (x, y, w, h), or None.

    Looks for a top and a bottom edge: two runs about WIDGET_W*scale long,
    starting at the same x, WIDGET_H*scale apart. Text never makes a run that
    long without a gap, and the footer rule is three times longer.
    """
    gray = image.convert("L")
    width, height = gray.size
    data = gray.tobytes()
    want_w = WIDGET_W * scale
    edges = []
    for y in range(height):
        row = data[y * width:(y + 1) * width]
        for start, length in _runs(row, width):
            if abs(length - want_w) <= max(4, 0.03 * want_w):
                edges.append((y, start, length))
    want_h = (WIDGET_H - 1) * scale
    best = None
    for i, (y1, x1, l1) in enumerate(edges):
        for y2, x2, l2 in edges[i + 1:]:
            if abs(x1 - x2) > 3 or abs(l1 - l2) > 4:
                continue
            if abs((y2 - y1) - want_h) <= max(3, 0.05 * want_h):
                cand = (x1, y1, l1, y2 - y1 + 1)
                # Prefer the outermost pair (a 2px-thick edge gives near twins).
                if best is None or cand[3] > best[3]:
                    best = cand
    return best


def plan(log_dir):
    """[(row_to_append | None, note)] for every logged tap lacking an offset."""
    from PIL import Image  # dev-time only

    done = set()
    taps = []
    with open(os.path.join(log_dir, challenge_log.LOG_FILE), encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            key = (r.get("episode"), r.get("tap"))
            if r.get("event") == "widget_backfill":
                done.add(key)
            elif (r.get("event") == "tap" and r.get("ok") and r.get("rx") is None
                  and r.get("screenshot") and r.get("vw") and r.get("x") is not None):
                taps.append(r)
    out = []
    for t in taps:
        key = (t["episode"], t.get("tap"))
        if key in done:
            continue
        path = os.path.join(log_dir, t["screenshot"])
        if not os.path.isfile(path):
            out.append((None, f"{key}: screenshot missing"))
            continue
        with Image.open(path) as im:
            scale = im.size[0] / t["vw"]
            frame = find_widget_frame(im, scale)
        if frame is None:
            out.append((None, f"{key}: no widget frame found"))
            continue
        wx, wy, ww, wh = (v / scale for v in frame)
        rx, ry = t["x"] - wx, t["y"] - wy
        inside = 0 <= rx <= ww and 0 <= ry <= wh
        row = {"episode": t["episode"], "tap": t.get("tap"),
               "wx": round(wx, 1), "wy": round(wy, 1), "ww": round(ww, 1), "wh": round(wh, 1),
               "rx": round(rx, 1), "ry": round(ry, 1), "via": "screenshot"}
        out.append((row, f"{key}: widget at ({wx:.0f},{wy:.0f}) {ww:.0f}x{wh:.0f}, "
                         f"tap offset ({rx:.1f},{ry:.1f})" + ("" if inside else "  OUTSIDE WIDGET")))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="append the widget_backfill rows (default: report only)")
    args = parser.parse_args()

    log_dir = challenge_log.log_dir()
    results = plan(log_dir)
    for _row, note in results:
        print(note)
    rows = [r for r, _ in results if r]
    print(f"\n{len(rows)} of {len(results)} taps resolved.")
    if args.apply:
        for r in rows:
            challenge_log.record("widget_backfill", **r)
        print(f"Appended {len(rows)} rows to {challenge_log.log_path()}.")
        print(f"Auto-replay pool now: {len(challenge_log.winning_taps())} winning taps.")
    elif rows:
        print("Dry run: nothing written. Re-run with --apply to append them.")


if __name__ == "__main__":
    main()
