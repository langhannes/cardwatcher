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

Page requests are counted per day in ``requests_daily.json`` next to it, the
denominator for how often Cloudflare steps in (stats()).

Rows of one challenge share an ``episode`` id. The folder carries its own
``.gitignore`` because the data dir may be a git repo that sync commits with
``add -A``, and tap positions depend on this machine's browser/screen setup -
they're per-installation diagnostics, not shared card data.

Logging never raises: a failed write must not break the click relay.
"""
import json
import os
import threading
from datetime import datetime, timedelta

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


def _episodes():
    """Every logged episode, oldest first (see history() for the fields)."""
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
                            "kind": None, "outcome": None, "secs": None, "taps": [],
                            "auto_tries": []}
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
        elif ev == "auto_tried":
            e["auto_tries"].append({k: row.get(k) for k in
                                    ("tapped", "cleared", "reason", "pool")})
        elif ev == "widget_backfill":
            # Widget box worked out later from the tap's screenshot
            # (app.backfill_widget_offsets) for taps logged without one.
            for t in e["taps"]:
                if t.get("tap") == row.get("tap") and t.get("rx") is None:
                    t.update({k: row.get(k) for k in
                              ("wx", "wy", "ww", "wh", "rx", "ry", "via")})
    result = []
    for ep in order:
        e = episodes[ep]
        e["solution"] = e["taps"][-1] if e["outcome"] == "cleared" and e["taps"] else None
        result.append(e)
    return result


def history(limit=20):
    """Past episodes, newest first, for review while solving a new one.

    Each: episode, ts, page, kind, outcome (None = still open / app died),
    secs, taps (all accepted taps, in order), auto_tries and ``solution`` -
    the last successful tap of a cleared episode, i.e. the one that got
    through. That's a best guess: a challenge can also clear by itself or by
    a click in the Chrome window, in which case the episode has no taps and
    no solution.
    """
    return list(reversed(_episodes()))[:limit]


# ------------------------------------------------------------------ statistics
#
# How often Cloudflare steps in only means something per page requested: a
# day with twice the challenges and twice the downloads is no tighter. So
# every page request is counted per day, next to the episode log.

REQUESTS_FILE = "requests_daily.json"


def count_request(when=None):
    """Count one page request towards today's total. Never raises."""
    day = (when or datetime.now()).strftime("%Y-%m-%d")
    try:
        with _lock:
            path = os.path.join(_ensure_dir(), REQUESTS_FILE)
            counts = _read_requests(path)
            counts[day] = counts.get(day, 0) + 1
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(counts, f, sort_keys=True)
            os.replace(tmp, path)
    except Exception as e:
        print(f"[WARNING] Request count write failed: {e}")


def _read_requests(path=None):
    try:
        with open(path or os.path.join(log_dir(), REQUESTS_FILE), encoding="utf-8") as f:
            data = json.load(f)
        return {k: int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def classify(e):
    """What became of an episode:

    * ``denied``   - hard block / rate limit, nothing to solve
    * ``auto``     - cleared by replaying an earlier solve
    * ``phone``    - cleared after a remote tap ("Solve here")
    * ``other``    - cleared without a remote tap: by itself, or by a click
                     in the Chrome window
    * ``unsolved`` - stopped, browser closed, retried or errored
    * ``open``     - no end logged: still running, or the app died
    """
    if e.get("kind") in ("denied", "login"):
        return "denied"
    if any(t.get("cleared") for t in e.get("auto_tries", [])):
        return "auto"
    if e.get("outcome") == "cleared":
        # Taps logged before the source field existed were all from the phone.
        if any(t.get("source", "remote") == "remote" for t in e["taps"]):
            return "phone"
        return "other"
    if e.get("outcome") is None:
        return "open"
    return "unsolved"


def _parse_ts(ts):
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None


def _median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def _per100(n, requests):
    return round(100.0 * n / requests, 2) if requests else None


def stats(days=30, lookback=200, now=None):
    """Summary of Cloudflare activity for the settings page.

    Rates are per 100 page requests, and only over days that have a request
    count (counting started later than the episode log). ``daily`` covers the
    last ``days`` days, oldest first.
    """
    now = now or datetime.now()
    today = now.date()
    eps = []
    for e in _episodes():
        t = _parse_ts(e.get("ts"))
        if t is not None:
            eps.append((t, e, classify(e)))
    requests = _read_requests()

    def window(start_day, end_day=today):
        """Counts for [start_day, end_day], whole days."""
        sel = [(t, e, c) for t, e, c in eps if start_day <= t.date() <= end_day]
        counted_days = {d for d in requests
                        if start_day.isoformat() <= d <= end_day.isoformat()}
        reqs = sum(requests[d] for d in counted_days)
        ch_counted = sum(1 for t, _, c in sel
                         if c != "denied" and t.date().isoformat() in counted_days)
        return {
            "challenges": sum(1 for _, _, c in sel if c != "denied"),
            "denied": sum(1 for _, _, c in sel if c == "denied"),
            "requests": reqs,
            "per100": _per100(ch_counted, reqs),
        }

    windows = []
    for label, n_days in (("Today", 1), ("7 days", 7), ("30 days", 30)):
        w = window(today - timedelta(days=n_days - 1))
        w["label"] = label
        windows.append(w)
    first = min((t.date() for t, _, _ in eps), default=today)
    w = window(first)
    w["label"] = "All time"
    windows.append(w)

    # Is it getting worse? Last 7 days against the 21 before them.
    recent = window(today - timedelta(days=6))
    prior = window(today - timedelta(days=27), today - timedelta(days=7))
    trend = {
        "recent_per100": recent["per100"], "prior_per100": prior["per100"],
        "recent_per_day": round(recent["challenges"] / 7.0, 2),
        "prior_per_day": round(prior["challenges"] / 21.0, 2),
        # The log must reach back over the whole earlier window, or "before"
        # is just "before logging started".
        "comparable": first <= today - timedelta(days=27),
        "history_days": (today - first).days + 1,
    }

    since = today - timedelta(days=days - 1)
    period = [(t, e, c) for t, e, c in eps if t.date() >= since]
    outcomes = {k: 0 for k in ("auto", "phone", "other", "unsolved", "open", "denied")}
    for _, _, c in period:
        outcomes[c] += 1

    auto = {"tried": 0, "taps": 0, "cleared": 0, "skipped_pool": 0,
            "skipped_widget": 0, "skipped_other": 0}
    for _, e, _ in period:
        tries = e.get("auto_tries", [])
        if not tries:
            continue
        if any(t.get("tapped") for t in tries):
            auto["tried"] += 1
        auto["taps"] += sum(1 for t in tries if t.get("tapped"))
        auto["cleared"] += 1 if any(t.get("cleared") for t in tries) else 0
        for t in tries:
            if t.get("tapped"):
                continue
            reason = t.get("reason") or ""
            # "N widget-relative solves, need at least M"; older logs say
            # "N previous solves at WxH, need more than 10".
            if "solves" in reason and "need" in reason:
                auto["skipped_pool"] += 1
            elif "widget not found" in reason:
                auto["skipped_widget"] += 1
            else:
                auto["skipped_other"] += 1
    auto["success_rate"] = (round(100.0 * auto["cleared"] / auto["tried"])
                            if auto["tried"] else None)

    phone = [e for _, e, c in period if c == "phone"]
    manual = {
        "median_secs": _median(e.get("secs") for e in phone),
        "median_taps": _median(sum(1 for t in e["taps"]
                                   if t.get("source", "remote") == "remote")
                               for e in phone),
    }

    daily = []
    for i in range(days):
        d = since + timedelta(days=i)
        row = {"date": d.isoformat(), "requests": requests.get(d.isoformat())}
        for k in outcomes:
            row[k] = 0
        daily.append(row)
    for t, _, c in period:
        daily[(t.date() - since).days][c] += 1
    for row in daily:
        row["challenges"] = row["auto"] + row["phone"] + row["other"] + row["unsolved"] + row["open"]

    last = max((t for t, _, c in eps if c != "denied"), default=None)
    return {
        "windows": windows,
        "trend": trend,
        "days": days,
        "outcomes": outcomes,
        "auto": auto,
        "manual": manual,
        "daily": daily,
        "pool": len(winning_taps(lookback)),
        "last_challenge": last.isoformat(timespec="seconds") if last else None,
        "requests_since": min(requests) if requests else None,
    }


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
