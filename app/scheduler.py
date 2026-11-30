"""
Automated daily refresh (WP5).

A daemon thread that, when `auto_import_enabled` is set, queues a full refresh
on launch if the last run was more than a day ago (catch-up) and then re-checks
on an interval so a long-running instance refreshes itself once a day. The
`last_auto_run` timestamp prevents re-queuing within the same day.

The actual downloading/importing is owned by the download queue worker (WP4);
this module only decides *when* to enqueue a full refresh.
"""

import random
import threading
import time
from datetime import datetime, timedelta

from app.config import get_setting, set_setting

DAY_SECONDS = 24 * 60 * 60
CHECK_INTERVAL = 60 * 60  # re-evaluate the schedule hourly while running
SESSION_CHECK_INTERVAL = 60  # sessions start at a set minute: look every minute
SESSION_GRACE = 3 * 60 * 60  # a missed session still runs up to 3 h late


def parse_session_times(text):
    """'08:00, 13:00' -> [(8, 0), (13, 0)], sorted, bad entries dropped."""
    out = []
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h, m = part.split(":") if ":" in part else (part, "0")
            h, m = int(h), int(m)
        except ValueError:
            continue
        if 0 <= h < 24 and 0 <= m < 60:
            out.append((h, m))
    return sorted(set(out))


def session_slots(day, times, jitter_min):
    """[(key, start_ts)] for one calendar day. Each start gets a random
    offset of up to +/-jitter_min minutes, fixed per day and slot (seeded),
    so it is the same on every check but different every day."""
    slots = []
    for i, (h, m) in enumerate(times):
        key = f"{day.isoformat()}#{i}"
        off = random.Random(key).uniform(-jitter_min, jitter_min) if jitter_min else 0.0
        start = datetime(day.year, day.month, day.day, h, m) + timedelta(minutes=off)
        slots.append((key, start.timestamp()))
    return slots


def due_session(now, times, jitter_min, last_key, grace=SESSION_GRACE):
    """The key of the session that should start now, or None. A slot is due
    from its start until `grace` later, unless it (or a later one) already
    ran: keys sort in time order, so 'already ran' is key <= last_key."""
    today = datetime.fromtimestamp(now).date()
    for day in (today - timedelta(days=1), today):
        for key, start in session_slots(day, times, jitter_min):
            if last_key and key <= last_key:
                continue
            if start <= now < start + grace:
                return key
    return None


def next_session(now, times, jitter_min, last_key):
    """Start time of the next session that hasn't run yet (for the UI)."""
    today = datetime.fromtimestamp(now).date()
    for day in (today, today + timedelta(days=1), today + timedelta(days=2)):
        for key, start in session_slots(day, times, jitter_min):
            if last_key and key <= last_key:
                continue
            if start + SESSION_GRACE > now:
                return start
    return 0


def humanize_duration(seconds):
    """Compact magnitude of a duration, e.g. '5m', '3h', '2d'."""
    seconds = int(abs(seconds))
    if seconds < 60:
        return "less than a minute"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def time_ago(ts, now):
    """'2h ago' for a past timestamp, 'never' for a falsy one."""
    if not ts:
        return "never"
    return f"{humanize_duration(now - ts)} ago"


def time_until(ts, now):
    """'in 3h' for a future timestamp, 'due now' once it has passed."""
    delta = ts - now
    if delta <= 0:
        return "due now"
    return f"in {humanize_duration(delta)}"


def schedule_status(now=None):
    """Snapshot of the auto-refresh schedule for the UI.

    Returns enabled flag, last finished time (real completion, WP8), and the
    next scheduled run — each with a friendly relative-time string.
    """
    now = now if now is not None else time.time()
    enabled = bool(get_setting('auto_import_enabled', False))
    last_run = get_setting('last_auto_run', 0) or 0
    last_finished = get_setting('last_auto_finished', 0) or 0
    sessions = get_setting('refresh_mode', 'sessions') == 'sessions'

    if not enabled:
        next_run, next_run_in = 0, "off"
    elif sessions:
        times = parse_session_times(get_setting('session_times', '08:00, 13:00'))
        next_run = next_session(now, times, _jitter(),
                                get_setting('last_session_key', '') or '') if times else 0
        next_run_in = time_until(next_run, now) if next_run else "no session times set"
    elif not last_run:
        next_run, next_run_in = now, "due now"
    else:
        next_run = last_run + DAY_SECONDS
        next_run_in = time_until(next_run, now)

    return {
        "enabled": enabled,
        "mode": "sessions" if sessions else "daily",
        "last_finished": last_finished,
        "last_finished_ago": time_ago(last_finished, now),
        "last_run": last_run,
        "next_run": next_run,
        "next_run_in": next_run_in,
    }


def _jitter():
    try:
        return max(0.0, min(180.0, float(get_setting('session_jitter_min', 30))))
    except (TypeError, ValueError):
        return 30.0


def should_auto_run(now, last_auto_run, enabled, interval=DAY_SECONDS):
    """Pure decision: is an automated full refresh due?

    True when automation is enabled and either it has never run or at least
    `interval` seconds have elapsed since the last run.
    """
    if not enabled:
        return False
    if not last_auto_run:
        return True
    return (now - last_auto_run) >= interval


class AutoRefreshScheduler:
    """Owns the daily-refresh timer. `enqueue_refresh` is injected for testing."""

    def __init__(self, enqueue_refresh, check_interval=CHECK_INTERVAL,
                 interval=DAY_SECONDS, clock=time.time, enqueue_session=None):
        self._enqueue_refresh = enqueue_refresh
        self._enqueue_session = enqueue_session
        self._check_interval = check_interval
        self._interval = interval
        self._clock = clock
        self._thread = None
        self._stop = threading.Event()

    def maybe_run(self):
        """Evaluate the schedule once. Enqueue + stamp the run if due.

        Returns True if a refresh was triggered, False otherwise.
        """
        enabled = get_setting('auto_import_enabled', False)
        if (enabled and self._enqueue_session is not None
                and get_setting('refresh_mode', 'sessions') == 'sessions'):
            return self._maybe_run_session()
        last = get_setting('last_auto_run', 0) or 0
        if should_auto_run(self._clock(), last, enabled, self._interval):
            self._enqueue_refresh()
            # Stamp immediately so we don't re-queue on the next check this day.
            set_setting('last_auto_run', self._clock())
            return True
        return False

    def _maybe_run_session(self):
        """Start the session that is due, if any: each covers 1/n of the
        cards for n session times a day, so all of them are refreshed daily."""
        times = parse_session_times(get_setting('session_times', '08:00, 13:00'))
        if not times:
            return False
        now = self._clock()
        key = due_session(now, times, _jitter(), get_setting('last_session_key', '') or '')
        if key is None:
            return False
        # Stamped even if a download is still running: that slot is skipped,
        # not run late on top of it.
        set_setting('last_session_key', key)
        set_setting('last_auto_run', now)
        res = self._enqueue_session(len(times))
        return bool(res is None or (isinstance(res, dict) and res.get("success", True)))

    def _interval_now(self):
        if (get_setting('auto_import_enabled', False) and self._enqueue_session is not None
                and get_setting('refresh_mode', 'sessions') == 'sessions'):
            return min(self._check_interval, SESSION_CHECK_INTERVAL)
        return self._check_interval

    def _loop(self):
        # Catch-up on launch, then re-check on the interval.
        while not self._stop.is_set():
            try:
                self.maybe_run()
            except Exception as e:
                print(f"[scheduler] error: {e}")
            self._stop.wait(self._interval_now())

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
