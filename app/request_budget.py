"""Rolling request budget for CardMarket page loads.

CardMarket's Cloudflare rate limit (HTTP 429 / error 1015, Retry-After 900)
fired after 10-15 page requests in 10 minutes in nearly every case
(navigation log, Dec 2026), at anything from 30 to 300 a day. Days that
peaked at 6 per 10 minutes had no refusal, up to 140 requests a day. So the
10-minute cap is the one to keep low; the longer ones are the volume to tune. Every page request counts - game pages on the way and
the reload after a challenge as well as the card itself - and the record
survives app restarts (logs/requests_recent.json), so a restart can't
reset the day's count.

After a refusal (429, 5xx, plain 403) every cap shrinks by itself for
`limit_backoff_days`: to half, then to three quarters for the second half of
that time. Nothing ever raises a cap above the settings.
"""
import json
import os
import time

from app import challenge_log
from app.config import get_setting

FILE = "requests_recent.json"
REFUSED_FILE = "requests_refused.json"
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

# Page requests per updated card, game pages and challenge reloads included
# (99 requests for 90 cards on 20 Dec 2026). For the estimate only.
REQUESTS_PER_CARD = 1.1

REFUSALS_KEPT = 30 * DAY

# Starting points for the settings page. "standard" ran a full day without a
# refusal (20 Dec 2026); "faster" stays within the busiest days that had none
# (1 and 2 Dec). All keep the 10-minute cap at or below 6.
PRESETS = {
    "careful": {"session_times": "08:00, 11:30, 15:00", "session_max_cards": 18,
                "session_gap_min": 150, "session_gap_max": 210,
                "budget_per_10min": 4, "budget_per_hour": 20,
                "budget_per_6h": 45, "budget_per_day": 60},
    "standard": {"session_times": "08:00, 11:30, 15:00", "session_max_cards": 30,
                 "session_gap_min": 90, "session_gap_max": 150,
                 "budget_per_10min": 6, "budget_per_hour": 30,
                 "budget_per_6h": 70, "budget_per_day": 100},
    "faster": {"session_times": "08:00, 12:00, 16:00, 20:00", "session_max_cards": 32,
               "session_gap_min": 90, "session_gap_max": 150,
               "budget_per_10min": 6, "budget_per_hour": 30,
               "budget_per_6h": 80, "budget_per_day": 140},
}


def _path(name=FILE):
    return os.path.join(challenge_log.log_dir(), name)


def _load(name=FILE):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return [float(t) for t in json.load(f)]
    except Exception:
        return []


def _save(stamps, name=FILE):
    challenge_log._ensure_dir()
    tmp = _path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(stamps, f)
    os.replace(tmp, _path(name))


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


def note_refusal(when=None):
    """CardMarket refused a page: remember when, for the back-off."""
    now = when if when is not None else time.time()
    try:
        with challenge_log._lock:
            stamps = [t for t in _load(REFUSED_FILE) if t > now - REFUSALS_KEPT]
            _save(stamps + [now], REFUSED_FILE)
    except Exception as e:
        print(f"[WARNING] Refusal log write failed: {e}")


def backoff(now=None):
    """(share of the caps in force, when the full caps return or None)."""
    now = now if now is not None else time.time()
    try:
        span = max(0.0, min(30.0, float(get_setting("limit_backoff_days", 2)))) * DAY
    except (TypeError, ValueError):
        span = 2.0 * DAY
    past = [t for t in _load(REFUSED_FILE) if t <= now]
    if not span or not past or now >= max(past) + span:
        return 1.0, None
    last = max(past)
    return (0.5 if now < last + span / 2 else 0.75), last + span


def caps(now=None):
    """[(setting key, window seconds, cap in force)], back-off included."""
    share, _ = backoff(now)
    out = []
    for key, secs, default in WINDOWS:
        try:
            cap = int(get_setting(key, default))
        except (TypeError, ValueError):
            cap = default
        if cap > 0:
            if share < 1:       # never below what a single card needs
                cap = min(cap, max(PER_CARD, int(cap * share)))
            out.append((key, secs, cap))
    return out


def usage(now=None):
    """{setting key: (used, cap)} for each window."""
    now = now if now is not None else time.time()
    stamps = _load()
    return {key: (sum(1 for t in stamps if t > now - secs), cap)
            for key, secs, cap in caps(now)}


def next_allowed(now=None, need=PER_CARD):
    """(earliest time a card may start, key of the window holding it back
    or None). Never earlier than `now`."""
    now = now if now is not None else time.time()
    stamps = sorted(t for t in _load() if t > now - DAY)
    at, why = now, None
    limits = caps(now)
    for _ in range(3):                      # a later start can't break an earlier window
        moved = False
        for key, secs, cap in limits:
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


def cards_per_day():
    """About how many cards the settings allow per day, or None when nothing
    limits it."""
    def num(key, default):
        try:
            return int(get_setting(key, default))
        except (TypeError, ValueError):
            return default
    limits = []
    day = {key: cap for key, _, cap in caps()}.get("budget_per_day")
    if day:
        limits.append(day / REQUESTS_PER_CARD)
    if get_setting("refresh_mode", "sessions") == "sessions":
        from app.scheduler import parse_session_times
        runs = len(parse_session_times(get_setting("session_times", "")))
        per_run = num("session_max_cards", 30)
        if runs and per_run > 0:
            limits.append(runs * per_run)
    return int(min(limits)) if limits else None


def status(tracked=0, now=None):
    """Everything the settings page shows about the limits."""
    now = now if now is not None else time.time()
    share, until = backoff(now)
    at, why = next_allowed(now)
    refused = _load(REFUSED_FILE)
    per_day = cards_per_day()
    return {
        "windows": [{"key": k, "used": u, "cap": c} for k, (u, c) in usage(now).items()],
        "share": share,
        "full_again_at": until,
        "next_allowed_at": at if why else None,
        "held_by": why,
        "refusals_7d": sum(1 for t in refused if t > now - 7 * DAY),
        "last_refusal": max(refused) if refused else None,
        "cards_per_day": per_day,
        "days_per_round": round(max(1.0, tracked / per_day), 1) if per_day and tracked else None,
    }
