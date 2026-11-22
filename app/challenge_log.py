"""Persistent record of Cloudflare block episodes and the remote taps made to
solve them.

Everything goes to ``<DATA_DIR>/logs/cf_challenge.jsonl``, one JSON event per
line, append-only, so a crash costs at most the line being written. Events:

* ``blocked``  - an episode starts (``kind``, ``page``, ``url``, the checkbox
                 ``widget`` box if found yet, ``html`` = saved page source)
* ``tap``      - a remote tap: the fractions the phone sent (``fx``/``fy``),
                 the pixels Chrome received (``x``/``y``) for the viewport it
                 had (``vw``/``vh``), the checkbox widget's box (``wx``/``wy``/
                 ``ww``/``wh``, found ``via``) and the tap's offset inside it
                 (``rx``/``ry`` - what auto-replay uses), whether the relay
                 worked, and the
                 screenshot of what the page showed at that moment
                 (``source``: ``remote`` from the phone, ``auto`` replayed)
* ``auto_tried`` - the pre-alert replay of a previous solve: whether a tap
                 was sent, whether the page cleared, or why it was skipped
* ``widget_backfill`` - widget box and offset for an older ``tap``, found
                 afterwards in its screenshot (app.backfill_widget_offsets)
* ``ended``    - the episode's outcome (``cleared``, ``stopped``, ``retried``,
                 ``browser_closed``, ``error``), tap count and duration

Rows of one challenge share an ``episode`` id. The folder carries its own
``.gitignore`` because the data dir may be a git repo that sync commits with
``add -A``, and tap positions depend on this machine's browser/screen setup -
they're per-installation diagnostics, not shared card data.

Logging never raises: a failed write must not break the click relay.
"""
import json
import os
import threading
from datetime import datetime

import app.config as config

LOG_FILE = "cf_challenge.jsonl"
SHOTS_SUBDIR = "cf_screens"

_lock = threading.Lock()


def log_dir():
    # Read at call time: config.update_paths() rebinds it when the data dir changes.
    return config.CF_LOG_DIR


def log_path():
    return os.path.join(log_dir(), LOG_FILE)


def _ensure_dir():
    d = log_dir()
    os.makedirs(d, exist_ok=True)
    ignore = os.path.join(d, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w", encoding="utf-8") as f:
            f.write("# Machine-specific diagnostics; never commit.\n*\n")
    return d


def new_episode_id():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


def record(event, **fields):
    entry = {"ts": datetime.now().isoformat(timespec="milliseconds"), "event": event}
    entry.update(fields)
    try:
        with _lock:
            _ensure_dir()
            with open(log_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"[WARNING] Challenge log write failed: {e}")


def history(limit=20):
    """Past episodes, newest first, for review while solving a new one.

    Each: episode, ts, page, kind, outcome (None = still open / app died),
    secs, taps (all accepted taps, in order) and ``solution`` - the last
    successful tap of a cleared episode, i.e. the one that got through. That's
    a best guess: a challenge can also clear by itself or by a click in the
    Chrome window, in which case the episode has no taps and no solution.
    """
    try:
        with open(log_path(), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    episodes = {}
    order = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # torn last line after a crash
        ep = row.get("episode")
        if not ep:
            continue
        if ep not in episodes:
            episodes[ep] = {"episode": ep, "ts": row.get("ts"), "page": None,
                            "kind": None, "outcome": None, "secs": None, "taps": []}
            order.append(ep)
        e = episodes[ep]
        ev = row.get("event")
        if ev == "blocked":
            e.update(ts=row.get("ts"), page=row.get("page"), kind=row.get("kind"))
        elif ev == "tap" and row.get("ok"):
            e["taps"].append({k: row.get(k) for k in
                              ("ts", "tap", "source", "fx", "fy", "x", "y", "vw", "vh",
                               "wx", "wy", "ww", "wh", "rx", "ry", "via", "screenshot")})
        elif ev == "ended":
            e.update(outcome=row.get("outcome"), secs=row.get("secs"))
        elif ev == "widget_backfill":
            # Widget box worked out later from the tap's screenshot
            # (app.backfill_widget_offsets) for taps logged without one.
            for t in e["taps"]:
                if t.get("tap") == row.get("tap") and t.get("rx") is None:
                    t.update({k: row.get(k) for k in
                              ("wx", "wy", "ww", "wh", "rx", "ry", "via")})
    result = []
    for ep in reversed(order):
        e = episodes[ep]
        e["solution"] = e["taps"][-1] if e["outcome"] == "cleared" and e["taps"] else None
        result.append(e)
        if len(result) >= limit:
            break
    return result


def winning_taps(lookback=200):
    """Winning taps as offsets inside the checkbox widget, newest first, as
    [{episode, rx, ry, ww, wh}], from the last ``lookback`` episodes.

    Only taps logged with the widget's box count. Viewport coordinates
    aren't comparable between challenges - the window is parked at one size
    and solved at another, and display scaling changes it again - but the
    checkbox's offset inside the widget is.
    """
    out = []
    for e in history(limit=lookback):
        s = e.get("solution")
        if not s or s.get("rx") is None or s.get("ry") is None:
            continue
        out.append({"episode": e["episode"], "rx": s["rx"], "ry": s["ry"],
                    "ww": s.get("ww"), "wh": s.get("wh")})
    return out


def screenshot_path(name):
    """Absolute path of a stored screenshot, or None if the name isn't one of
    ours (it comes from a URL, so no path tricks)."""
    if not name or os.path.basename(name) != name or not name.endswith(".jpg"):
        return None
    path = os.path.join(log_dir(), SHOTS_SUBDIR, name)
    return path if os.path.isfile(path) else None


PAGES_SUBDIR = "cf_pages"


def save_page(episode, html):
    """Keep the challenge page's HTML (light DOM) to tune the widget locator
    against when Cloudflare changes the markup. Returns the relative path."""
    if not html or not episode:
        return None
    try:
        with _lock:
            d = os.path.join(_ensure_dir(), PAGES_SUBDIR)
            os.makedirs(d, exist_ok=True)
            name = f"{episode}.html"
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(html)
        return f"{PAGES_SUBDIR}/{name}"
    except Exception as e:
        print(f"[WARNING] Challenge page save failed: {e}")
        return None


def save_screenshot(episode, tap_no, jpeg):
    """Store the JPEG shown at a tap; returns its path relative to the log
    folder (for the ``tap`` row), or None."""
    if not jpeg or not episode:
        return None
    try:
        with _lock:
            shots = os.path.join(_ensure_dir(), SHOTS_SUBDIR)
            os.makedirs(shots, exist_ok=True)
            name = f"{episode}-tap{tap_no}.jpg"
            with open(os.path.join(shots, name), "wb") as f:
                f.write(jpeg)
        return f"{SHOTS_SUBDIR}/{name}"
    except Exception as e:
        print(f"[WARNING] Challenge screenshot save failed: {e}")
        return None
