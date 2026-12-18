"""Rolling request budget for CardMarket page loads.

CardMarket's Cloudflare rate limit (HTTP 429 / error 1015, Retry-After 900)
fired at roughly these counts of page requests (navigation log, Dec 2026):
30-90 an hour, 100-160 in six hours, 120-310 a day. The caps below stay
under all of them. Every page request counts - game pages on the way and
the reload after a challenge as well as the card itself - and the record
survives app restarts (logs/requests_recent.json), so a restart can't
reset the day's count.
"""
import json
import os
import time

from app import challenge_log
from app.config import get_setting

FILE = "requests_recent.json"
DAY = 24 * 3600

# (setting key, window seconds, default cap)
WINDOWS = (
    ("budget_per_10min", 600, 6),
    ("budget_per_hour", 3600, 30),
    ("budget_per_6h", 6 * 3600, 70),
    ("budget_per_day", DAY, 100),
)

# One card is usually one request; switching game or a challenge reload
# adds one. Reserve two so a card never pushes a window over its cap.
PER_CARD = 2


def _path():
    return os.path.join(challenge_log.log_dir(), FILE)


def _load():
    try:
        with open(_path(), encoding="utf-8") as f:
            return [float(t) for t in json.load(f)]
    except Exception:
        return []


def _save(stamps):
    challenge_log._ensure_dir()
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(stamps, f)
    os.replace(tmp, _path())


def record(n=1, when=None):
    """Count n page requests made now."""
    if n <= 0:
        return
    now = when if when is not None else time.time()
    try:
        with challenge_log._lock:
            stamps = [t for t in _load() if t > now - DAY] + [now] * n
            _save(stamps)
    except Exception as e:
        print(f"[WARNING] Request budget write failed: {e}")


def caps():
    out = []
    for key, secs, default in WINDOWS:
        try:
            cap = int(get_setting(key, default))
        except (TypeError, ValueError):
            cap = default
        if cap > 0:
            out.append((key, secs, cap))
    return out


def usage(now=None):
    """{setting key: (used, cap)} for each window."""
    now = now if now is not None else time.time()
    stamps = _load()
    return {key: (sum(1 for t in stamps if t > now - secs), cap)
            for key, secs, cap in caps()}


def next_allowed(now=None, need=PER_CARD):
    """(earliest time a card may start, key of the window holding it back
    or None). Never earlier than `now`."""
    now = now if now is not None else time.time()
    stamps = sorted(t for t in _load() if t > now - DAY)
    at, why = now, None
    for _ in range(3):                      # a later start can't break an earlier window
        moved = False
        for key, secs, cap in caps():
            inside = [t for t in stamps if t > at - secs]
            over = len(inside) + need - cap
            if over <= 0:
                continue
            # wait until the `over` oldest requests have left the window
            free_at = inside[min(over, len(inside)) - 1] + secs if inside else at
            if free_at > at:
                at, why, moved = free_at, key, True
        if not moved:
            break
    return at, why
