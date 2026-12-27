"""
Download manager: one persistent worker thread draining a priority queue.

Two job kinds share a single worker:
- FULL_REFRESH (low priority) expands into one BULK job per stale page.
- SINGLE_PAGE (high priority) is a user-requested card that jumps ahead of the
  bulk backlog and runs as soon as the in-flight download finishes.

Rate-limiting waits between downloads apply only to BULK jobs; a high-priority
single is never made to wait behind the full-refresh backoff. Enqueue calls are
non-blocking and return {queued, position} immediately.
"""

import threading
import time
import os
import queue
import itertools
import random
from enum import Enum

# Import selenium downloader functions
from app import request_budget
from app.selenium_downloader import (
    create_browser,
    is_session_valid,
    get_already_downloaded,
    download_page_with_selenium,
    scrape_loaded_page,
    detect_block,
    locate_challenge_widget,
    bring_to_front,
    park_window,
    unminimize,
    block_was_on_hop,
    last_retry_after,
    BLOCK_CHALLENGE,
    BLOCK_DENIED,
    BLOCK_LOGIN,
    BLOCK_KINDS,
)
from app.watcherbase import watcherbase
from app.config import PAGES_DIR, get_setting, set_setting
from app import challenge_log


class DownloadStatus(Enum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPING = "stopping"
    WAITING = "waiting"
    IMPORTING = "importing"
    BLOCKED = "blocked"  # Cloudflare in the way: whole queue paused


class DownloadManager:
    """Singleton manager for background downloads with a priority queue."""

    _instance = None
    _lock = threading.Lock()

    # Job priorities (lower number = served first).
    PRIORITY_SINGLE = 10
    PRIORITY_FULL = 20
    PRIORITY_BULK = 30

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._initialized = True
        self._status = DownloadStatus.IDLE

        # Queue + persistent worker
        self._queue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._worker_thread = None
        self._worker_lock = threading.Lock()
        self._stop_requested = False

        # Rate limiting (bulk only)
        self._next_bulk_time = 0.0
        self._dl_counter = 0

        # True while a full refresh's bulk jobs are still draining (WP8). Used to
        # stamp last_auto_finished when the batch completes.
        self._full_refresh_active = False
        self._session_active = False  # pacing: seconds apart, not minutes
        # After an automatic wait out of a 429: slower pace, and no second
        # automatic wait in the same run.
        self._gap_factor = 1.0
        self._rate_waited = False

        # Progress tracking for the current active session
        self._completed_pages = 0
        self._skipped_pages = 0
        self._failed_pages = 0
        self._current_page = ""
        self._current_job_kind = None
        self._wait_remaining = 0
        self._last_error = ""
        self._last_import_report = None
        self._finished_names = []  # page names completed since last idle
        # Page names whose *download* failed (e.g. wrong URL -> no listings
        # table). Kept across idle so the user can see which cards didn't update;
        # cleared when a new full refresh starts.
        self._failed_names = []

        # Cloudflare block (see _handle_block). While set, the worker sends no
        # requests at all — singles queue up behind it like everything else.
        self._block_kind = None       # None | BLOCK_CHALLENGE | BLOCK_DENIED
        self._blocked_since = 0.0
        self._resume_requested = False
        self._driver = None           # live browser, for "show window"
        # Serialises WebDriver calls between the worker (polling the block)
        # and Flask threads (remote solve: screenshot / tap).
        self._driver_lock = threading.Lock()
        # Current block episode, for the persistent tap log (challenge_log).
        self._episode = None
        self._episode_taps = 0

    # ------------------------------------------------------------------ status

    def get_status(self):
        """Get current download status, progress, and queue depth."""
        report = self._last_import_report or {}
        pending = self._snapshot()
        pending_page_jobs = sum(1 for p in pending if p[2] in ("single", "bulk"))
        current_is_page = self._current_job_kind in ("single", "bulk")
        total = self._completed_pages + self._failed_pages + pending_page_jobs + (
            1 if current_is_page else 0)
        return {
            "status": self._status.value,
            "total": total,
            "completed": self._completed_pages,
            "skipped": self._skipped_pages,
            "failed": self._failed_pages,
            "current_page": self._current_page,
            "current_job_kind": self._current_job_kind,
            "queue_length": pending_page_jobs,
            "wait_remaining": self._wait_remaining,
            "last_error": self._last_error,
            "progress_percent": self._calculate_progress(total),
            "import_failed": len(report.get("failed", [])),
            "import_rows_skipped": report.get("rows_skipped", 0),
            "import_report": self._last_import_report,
            "finished": list(self._finished_names),
            "failed_names": list(self._failed_names),
            "block_kind": self._block_kind,
            "blocked_since": self._blocked_since,
        }

    def _calculate_progress(self, total):
        if total == 0:
            return 0
        return int((self._completed_pages + self._failed_pages) / total * 100)

    def _snapshot(self):
        """Thread-safe shallow copy of the pending queue entries."""
        with self._queue.mutex:
            return list(self._queue.queue)

    # ----------------------------------------------------------- enqueue / API

    def _enqueue(self, priority, kind, page_name=None):
        self._stop_requested = False
        self._queue.put((priority, next(self._seq), kind, page_name))
        self._ensure_worker()

    def _ensure_worker(self):
        """Start the worker thread if it isn't already running."""
        with self._worker_lock:
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker_loop, daemon=True)
                self._worker_thread.start()

    def _bulk_in_progress(self):
        """True if a full refresh / bulk job is queued or currently running."""
        if self._current_job_kind in ("full_refresh", "session", "bulk"):
            return True
        return any(p[2] in ("full_refresh", "session", "bulk") for p in self._snapshot())

    def _count_pages_ahead(self):
        """Single jobs already queued plus the in-flight page download."""
        singles = sum(1 for p in self._snapshot() if p[2] == "single")
        return singles + (1 if self._current_job_kind in ("single", "bulk") else 0)

    def start(self):
        """Queue a full refresh of all stale pages."""
        with self._lock:
            if self._bulk_in_progress():
                return {"success": False, "message": "Download already in progress"}
            self._failed_names = []  # fresh slate for this refresh
            self._enqueue(self.PRIORITY_FULL, "full_refresh")
            return {"success": True, "message": "Full refresh queued"}

    def start_session(self, share):
        """Queue a browsing session: the oldest 1/`share` of the pages, a few
        seconds apart (session_gap_min/max) instead of minutes."""
        with self._lock:
            if self._bulk_in_progress():
                return {"success": False, "message": "Download already in progress"}
            self._failed_names = []
            self._enqueue(self.PRIORITY_FULL, "session", str(max(1, int(share))))
            return {"success": True, "message": "Session queued"}

    def stop(self):
        """Cancel queued work; the in-flight download finishes on its own."""
        with self._lock:
            if self._status == DownloadStatus.IDLE and self._queue.empty():
                return {"success": False, "message": "No download in progress"}
            self._stop_requested = True
            self._drain_queue()
            self._status = DownloadStatus.STOPPING
            return {"success": True, "message": "Stop requested"}

    def show_browser(self):
        """Bring the scraping browser to the foreground (if one is open)."""
        driver = self._driver
        if driver is None or not is_session_valid(driver):
            return {"success": False, "message": "No browser open"}
        bring_to_front(driver)
        return {"success": True}

    def shutdown_browser(self, timeout=8):
        """Quit the scraping browser before the process exits.

        Exit/Restart end the app with os._exit, which runs no cleanup: the
        Chrome it launched kept running, holding the persistent profile, and
        every later launch on that profile then failed ("cannot connect to
        chrome") while opening blank windows in the orphan. quit() can hang
        on a wedged browser, so it gets a bounded wait."""
        driver = self._driver
        if driver is None:
            return
        self._stop_requested = True
        t = threading.Thread(target=lambda: _quiet_quit(driver), daemon=True)
        t.start()
        t.join(timeout)

    def challenge_screenshot(self):
        """JPEG of what the blocked browser is showing, captured by Chrome
        itself (works with the laptop shut and the session locked — no screen
        or OS input involved). None unless a challenge is up."""
        driver = self._driver
        if self._block_kind != BLOCK_CHALLENGE or driver is None:
            return None
        import base64
        with self._driver_lock:
            try:
                shot = driver.execute_cdp_cmd(
                    'Page.captureScreenshot', {'format': 'jpeg', 'quality': 70})
                return base64.b64decode(shot['data'])
            except Exception:
                return None

    def challenge_click(self, fx, fy):
        """Relay the user's tap into the blocked page.

        fx/fy are the tap position as fractions (0..1) of the screenshot, so
        the client needn't know the browser's size or pixel ratio. The click
        goes straight into the page through Chrome (DevTools Input domain);
        it is one press/release at the tapped point, nothing more.
        """
        driver = self._driver
        episode = self._episode
        raw_fx, raw_fy = fx, fy

        def reject(message):
            # Logged too: rejected taps expose phone-side mapping bugs.
            challenge_log.record("tap", episode=episode, ok=False, err=message,
                                 fx=raw_fx, fy=raw_fy)
            return {"success": False, "message": message}

        if self._block_kind != BLOCK_CHALLENGE or driver is None:
            return reject("No challenge showing")
        try:
            fx, fy = float(fx), float(fy)
        except (TypeError, ValueError):
            return reject("Bad coordinates")
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            return reject("Bad coordinates")
        return self._tap(driver, "remote", fx=fx, fy=fy)

    def _tap(self, driver, source, fx=None, fy=None, x=None, y=None):
        """One press/release in the page, logged with a screenshot.

        Give fractions (remote taps: from the phone's screenshot) or CSS
        pixels (auto taps: replayed from a previous solve)."""
        episode = self._episode
        self._episode_taps += 1
        tap_no = self._episode_taps
        entry = {"episode": episode, "tap": tap_no, "source": source}
        shot = None
        steps = {}          # s per browser call: shows which one stalls, if any
        t0 = time.time()
        with self._driver_lock:
            try:
                w, h = driver.execute_script(
                    'return [window.innerWidth, window.innerHeight];')
                if x is None:
                    x, y = fx * w, fy * h
                else:
                    fx, fy = x / w, y / h
                entry.update(fx=round(fx, 4), fy=round(fy, 4),
                             x=round(x, 1), y=round(y, 1), vw=w, vh=h)
                # Where the checkbox widget is, so the tap can be stored
                # relative to it: viewport coordinates change with window
                # size and display scaling, the offset inside the widget
                # doesn't.
                steps["size"] = round(time.time() - t0, 1)
                t = time.time()
                wb = locate_challenge_widget(driver)
                steps["widget"] = round(time.time() - t, 1)
                if wb:
                    entry.update(wx=round(wb["x"], 1), wy=round(wb["y"], 1),
                                 ww=round(wb["w"], 1), wh=round(wb["h"], 1),
                                 via=wb.get("via"),
                                 rx=round(x - wb["x"], 1), ry=round(y - wb["y"], 1))
                # What the page showed when the tap landed (the phone's
                # screenshot may be a few seconds older).
                t = time.time()
                try:
                    import base64
                    shot = base64.b64decode(driver.execute_cdp_cmd(
                        'Page.captureScreenshot', {'format': 'jpeg', 'quality': 70})['data'])
                except Exception:
                    shot = None
                steps["screenshot"] = round(time.time() - t, 1)
                t = time.time()
                base = {'x': x, 'y': y}
                driver.execute_cdp_cmd('Input.dispatchMouseEvent',
                                       dict(base, type='mouseMoved'))
                driver.execute_cdp_cmd('Input.dispatchMouseEvent',
                                       dict(base, type='mousePressed', button='left', clickCount=1))
                driver.execute_cdp_cmd('Input.dispatchMouseEvent',
                                       dict(base, type='mouseReleased', button='left', clickCount=1))
                steps["press"] = round(time.time() - t, 1)
            except Exception as e:
                secs = round(time.time() - t0, 1)
                challenge_log.record("tap", ok=False, err=str(e), secs=secs, steps=steps,
                                     screenshot=challenge_log.save_screenshot(episode, tap_no, shot),
                                     **entry)
                return {"success": False, "message": str(e), "secs": secs}
        secs = round(time.time() - t0, 1)
        challenge_log.record("tap", ok=True, secs=secs, steps=steps,
                             screenshot=challenge_log.save_screenshot(episode, tap_no, shot),
                             **entry)
        return {"success": True, "secs": secs}

    # Auto-replay of a previous solve, tried before any human is alerted.
    AUTO_TAP_VERIFY_WAIT = 15          # s for the page to clear after the tap
    WIDGET_WAIT = 15                   # s to keep looking for a slow-drawing checkbox

    @staticmethod
    def auto_tap_settings():
        """The user's auto-solve settings, clamped to sane values."""
        def num(key, default, lo, hi):
            try:
                return max(lo, min(hi, float(get_setting(key, default))))
            except (TypeError, ValueError):
                return default
        wait_min = num('cf_auto_tap_wait_min', 5, 0, 120)
        wait_max = num('cf_auto_tap_wait_max', 10, 0, 120)
        return {
            "enabled": bool(get_setting('cf_auto_tap', True)),
            "min_solves": int(num('cf_auto_tap_min_solves', 11, 1, 1000)),
            "lookback": int(num('cf_auto_tap_lookback', 200, 10, 5000)),
            "attempts": int(num('cf_auto_tap_attempts', 2, 1, 5)),
            "wait": (min(wait_min, wait_max), max(wait_min, wait_max)),
        }

    def _await_widget(self, driver):
        """(block kind, widget box). The interstitial is often slow to draw
        its checkbox, so while it's still a challenge with no widget yet, keep
        looking for up to WIDGET_WAIT seconds rather than giving up at once."""
        deadline = time.time() + self.WIDGET_WAIT
        while True:
            with self._driver_lock:
                current = detect_block(driver)
                wb = locate_challenge_widget(driver) if current == BLOCK_CHALLENGE else None
            if (current != BLOCK_CHALLENGE or wb is not None
                    or time.time() >= deadline or self._stop_requested):
                return current, wb
            time.sleep(1)

    def _try_auto_tap(self, driver):
        """Replay winning taps, chosen at random from the log, each after a
        random wait - up to ``attempts`` different ones. Only once there are
        at least ``min_solves`` of them: fewer is too thin a sample to trust
        the position.

        Taps are replayed relative to the checkbox widget, located afresh in
        this page, not at their old viewport position: the parked window,
        the on-screen window and display scaling all give the same box
        different viewport coordinates. No widget found -> no tap.

        Returns True once the challenge has cleared (the caller then never
        alerts anyone), False to fall back to a human.
        """
        cfg = self.auto_tap_settings()
        if not cfg["enabled"]:
            return False
        pool = challenge_log.winning_taps(cfg["lookback"])
        if len(pool) < cfg["min_solves"]:
            challenge_log.record("auto_tried", episode=self._episode, tapped=False,
                                 reason="%d widget-relative solves, need at least %d"
                                        % (len(pool), cfg["min_solves"]))
            return False
        remaining = list(pool)
        for attempt in range(1, cfg["attempts"] + 1):
            if not remaining:
                break
            sol = random.choice(remaining)
            remaining.remove(sol)
            # Before the wait, so the page gets that time to draw again.
            with self._driver_lock:
                restored = unminimize(driver)
            wait = random.uniform(*cfg["wait"])
            if not self._sleep_unless_stopped(wait):
                return False
            current, wb = self._await_widget(driver)
            if current is None:
                return True  # cleared on its own while we waited
            if current != BLOCK_CHALLENGE:
                return False
            if wb is None:
                challenge_log.record("auto_tried", episode=self._episode, tapped=False,
                                     attempt=attempt,
                                     reason="checkbox widget not found in page")
                return False
            # Same offset from the widget's top-left. Not scaled: Turnstile draws
            # a fixed-size box, and the located width may be its wrapper's.
            x = wb["x"] + sol["rx"]
            y = wb["y"] + sol["ry"]
            res = self._tap(driver, "auto", x=x, y=y)
            cleared = False
            if res["success"]:
                for _ in range(self.AUTO_TAP_VERIFY_WAIT):
                    if self._stop_requested:
                        break
                    time.sleep(1)
                    with self._driver_lock:
                        if detect_block(driver) is None:
                            cleared = True
                            break
            challenge_log.record("auto_tried", episode=self._episode, tapped=res["success"],
                                 cleared=cleared, from_episode=sol["episode"],
                                 pool=len(pool), waited=round(wait, 1), attempt=attempt,
                                 restored_window=restored,
                                 tap_secs=res.get("secs"))
            if cleared:
                return True
            if self._stop_requested:
                return False
        return False

    def _sleep_unless_stopped(self, secs):
        for _ in range(int(secs * 2)):
            if self._stop_requested:
                return False
            time.sleep(0.5)
        return True

    def resume(self):
        """User says the block is dealt with. For a challenge this just forces
        a re-check of the page; for a hard deny it allows one new attempt."""
        if self._block_kind is None:
            return {"success": False, "message": "Not blocked"}
        self._resume_requested = True
        return {"success": True, "message": "Resuming"}

    def _drain_queue(self):
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass

    def download_from_url(self, url):
        """Parse a CardMarket URL and queue that page (non-blocking)."""
        from app.rename import canonical_from_url

        try:
            canonical_name = canonical_from_url(url)
        except ValueError as e:
            return {"success": False, "message": str(e)}

        return self.download_single_page(canonical_name)

    def download_single_page(self, page_name):
        """Queue a single high-priority page. Returns immediately."""
        if page_name.endswith('.json'):
            page_name = page_name[:-5]
        position = self._count_pages_ahead()
        self._enqueue(self.PRIORITY_SINGLE, "single", page_name)
        return {
            "success": True,
            "queued": True,
            "position": position,
            "page_name": page_name,
            "message": f"Queued ({position} ahead)" if position else "Queued",
        }

    # --------------------------------------------------------------- the worker

    def _expand_full_refresh(self, share=1):
        """Enqueue one BULK job per stale page (skips already-downloaded ones),
        oldest first. With share > 1 (a session) only the oldest 1/share of
        all pages, rounded up, paced by the short session gap."""
        page_files = []
        for f in os.listdir(PAGES_DIR):
            if f.endswith(".json"):
                filepath = os.path.join(PAGES_DIR, f)
                page_files.append((f, os.path.getmtime(filepath)))
        page_files.sort(key=lambda x: x[1])  # oldest first

        already_downloaded = get_already_downloaded()
        limit = -(-len(page_files) // share) if share > 1 else None
        if limit is not None:
            try:
                cap = int(get_setting('session_max_cards', 30))
            except (TypeError, ValueError):
                cap = 30
            if cap > 0:
                limit = min(limit, cap)
        self._fail_streak = 0
        self._session_active = share > 1
        self._gap_factor = 1.0
        self._rate_waited = False
        if self._session_active:  # a session starts right away, not after a long wait
            self._next_bulk_time = max(time.time(), getattr(self, "_not_before", 0.0))
        picked = []
        for page, _mtime in page_files:
            if limit is not None and len(picked) >= limit:
                break
            if page[:-5] in already_downloaded:
                self._skipped_pages += 1
            else:
                picked.append(page)
        if self._session_active:
            # One game after another (oldest first within each), so the
            # browser switches game - an extra page view - as rarely as it can.
            first = {}
            for i, page in enumerate(picked):
                first.setdefault(page.split('_', 1)[0], i)
            picked.sort(key=lambda pg: first[pg.split('_', 1)[0]])
        for page in picked:
            self._queue.put((self.PRIORITY_BULK, next(self._seq), "bulk", page))
        queued = len(picked)
        if queued > 0:
            self._full_refresh_active = True
        else:
            # Nothing to download — the refresh is already complete.
            set_setting('last_auto_finished', time.time())
            if self._skipped_pages == 0:
                self._last_error = "No pages found in pages/ directory"
        return queued

    def _maybe_stamp_finished(self):
        """Stamp last_auto_finished once a full refresh's bulk jobs have drained."""
        if not self._full_refresh_active:
            return
        if self._current_job_kind in ("bulk", "full_refresh"):
            return
        if any(p[2] in ("bulk", "full_refresh") for p in self._snapshot()):
            return
        set_setting('last_auto_finished', time.time())
        self._full_refresh_active = False
        self._session_active = False

    def _has_single_waiting(self):
        return any(p[2] == "single" for p in self._snapshot())

    WINDOW_NAMES = {"budget_per_10min": "10 minutes", "budget_per_hour": "hour",
                    "budget_per_6h": "6 hours", "budget_per_day": "day"}

    @staticmethod
    def _max_budget_wait():
        """Waiting longer than this (seconds) for room in the request budget
        ends the run; the cards left over are the oldest next time."""
        try:
            return max(0.0, min(1440.0, float(get_setting('budget_max_wait_min', 60)))) * 60
        except (TypeError, ValueError):
            return 60 * 60.0

    def _budget_time(self):
        """(earliest start the request budget allows, window name or None)."""
        try:
            return request_budget.next_allowed()
        except Exception as e:
            print(f"[WARNING] Request budget check failed: {e}")
            return time.time(), None

    def _wait_before_bulk(self):
        """Honour the inter-bulk pause and the request budget. Returns False
        if a single arrived (caller should requeue the bulk job and let the
        single run first), or "end" when the budget is used up for longer
        than budget_max_wait_min (the caller drops the rest of the run)."""
        at, why = self._budget_time()
        if why and at - time.time() > self._max_budget_wait():
            self._budget_end = (at, why)
            return "end"
        if time.time() >= max(self._next_bulk_time, at):
            return True
        self._status = DownloadStatus.WAITING
        while True:
            if self._stop_requested:
                return True
            if self._has_single_waiting():
                self._wait_remaining = 0
                return False
            at, why = self._budget_time()
            target = max(self._next_bulk_time, at)
            remaining = target - time.time()
            if remaining <= 0:
                self._wait_remaining = 0
                self._status = DownloadStatus.RUNNING
                return True
            self._current_page = ("Waiting before next download..." if not why or
                                  at <= self._next_bulk_time else
                                  "Waiting for the request limit ("
                                  + "per " + self.WINDOW_NAMES.get(why, why) + ")...")
            self._wait_remaining = int(remaining)
            time.sleep(1)

    def _end_run(self, reason):
        """Drop the bulk jobs still queued (singles stay)."""
        keep = []
        try:
            while True:
                item = self._queue.get_nowait()
                if item[2] == "single":
                    keep.append(item)
        except queue.Empty:
            pass
        for item in keep:
            self._queue.put(item)
        self._last_error = reason
        print(f"[STOP] {reason}")

    def _schedule_next_bulk(self):
        if getattr(self, "_session_active", False):
            # Within a session: like opening one search result after another.
            lo, hi = self._session_gap()
            gap = random.uniform(lo, hi) * getattr(self, "_gap_factor", 1.0)
        else:
            wait_min = get_setting('download_wait_min', 5)
            wait_max = get_setting('download_wait_max', 10)
            gap = random.uniform(wait_min, wait_max) * 60
        self._next_bulk_time = max(time.time() + gap, getattr(self, "_not_before", 0.0))

    @staticmethod
    def _session_gap():
        def num(key, default):
            try:
                return max(0.0, min(600.0, float(get_setting(key, default))))
            except (TypeError, ValueError):
                return float(default)
        a, b = num('session_gap_min', 90), num('session_gap_max', 150)
        return min(a, b), max(a, b)

    def _worker_loop(self):
        driver = None
        try:
            while True:
                # Settle the UI to idle once everything pending is done, while
                # keeping the worker (and browser) alive for a short window.
                if (self._queue.empty() and self._current_job_kind is None
                        and (self._completed_pages or self._failed_pages
                             or self._skipped_pages)):
                    self._status = DownloadStatus.IDLE
                    self._current_page = ""

                try:
                    priority, seq, kind, page_name = self._queue.get(timeout=30)
                except queue.Empty:
                    break  # idle long enough: let the thread exit (see finally)

                if self._stop_requested:
                    continue  # queue was drained by stop(); wind down to idle

                if kind in ("full_refresh", "session"):
                    self._status = DownloadStatus.RUNNING
                    self._current_job_kind = kind
                    self._current_page = "Scanning for stale pages..."
                    self._expand_full_refresh(int(page_name) if kind == "session" else 1)
                    self._current_job_kind = None
                    continue

                # A page job (single or bulk)
                if kind == "bulk":
                    go = self._wait_before_bulk()
                    if go == "end":
                        at, why = self._budget_end
                        self._end_run(
                            f"Request limit per {self.WINDOW_NAMES.get(why, why)} reached, "
                            f"room again {time.strftime('%d.%m. %H:%M', time.localtime(at))} - "
                            "the remaining cards come first in the next run")
                        self._maybe_stamp_finished()
                        continue
                    if not go:
                        # A single jumped the queue: requeue this bulk job.
                        self._queue.put((self.PRIORITY_BULK, next(self._seq),
                                         "bulk", page_name))
                        continue

                driver = self._run_page_job(kind, page_name, driver)
                self._current_job_kind = None
                self._maybe_stamp_finished()
        except Exception as e:
            self._last_error = str(e)
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            with self._worker_lock:
                self._worker_thread = None
                # A job may have arrived during teardown; respawn rather than
                # strand it (closes the enqueue/exit race with _ensure_worker).
                if not self._queue.empty() and not self._stop_requested:
                    self._worker_thread = threading.Thread(
                        target=self._worker_loop, daemon=True)
                    self._worker_thread.start()
                else:
                    self._go_idle()

    def _run_page_job(self, kind, page_name, driver):
        """Download + import a single page. Returns the (possibly new) driver."""
        self._status = DownloadStatus.RUNNING
        self._current_job_kind = kind
        base = page_name[:-5] if page_name.endswith('.json') else page_name
        self._current_page = base

        if driver is None:
            self._current_page = "Initializing browser..."
            driver = create_browser()
            if driver is None:
                self._last_error = "Failed to initialize browser"
                self._failed_pages += 1
                return None
            self._current_page = base

        if not is_session_valid(driver):
            self._current_page = "Restarting browser..."
            try:
                driver.quit()
            except Exception:
                pass
            driver = create_browser()
            if driver is None:
                self._last_error = "Failed to restart browser"
                self._failed_pages += 1
                return None
            self._current_page = base

        self._driver = driver
        file_name = page_name if page_name.endswith('.json') else page_name + ".json"
        counter = self._dl_counter
        result = download_page_with_selenium(driver, file_name, counter)
        self._dl_counter += 1
        if result != "invalid_session":
            # Denominator of the challenge rate (see challenge_log.stats).
            challenge_log.count_request()

        hops = 0
        while result in BLOCK_KINDS:
            result, driver = self._handle_block(result, driver, kind, page_name,
                                                file_name, counter)
            if result is None:
                return driver  # requeued or stopped; nothing to record
            if result != self.CONTINUE:
                break
            hops += 1
            if hops > self.MAX_HOP_RETRIES or self._stop_requested:
                # Blocked on the way again and again: back in line instead.
                prio = self.PRIORITY_SINGLE if kind == "single" else self.PRIORITY_BULK
                self._queue.put((prio, next(self._seq), kind, page_name))
                return driver
            self._status = DownloadStatus.RUNNING
            self._current_page = base
            print("[OK] Cleared on the way - continuing to the card")
            result = download_page_with_selenium(driver, file_name, counter)
            if result != "invalid_session":
                challenge_log.count_request()

        if result == "invalid_session":
            # Restart and retry once by requeuing at the same priority.
            try:
                driver.quit()
            except Exception:
                pass
            driver = create_browser()
            prio = self.PRIORITY_SINGLE if kind == "single" else self.PRIORITY_BULK
            self._queue.put((prio, next(self._seq), kind, page_name))
            return driver

        if result == "success":
            self._fail_streak = 0
            self._completed_pages += 1
            self._status = DownloadStatus.IMPORTING
            self._current_page = "Importing..."
            try:
                self._last_import_report = watcherbase.import_all_pages()
            except Exception as e:
                print(f"[WARNING] Import failed: {e}")
            self._finished_names.append(base)
            self._status = DownloadStatus.RUNNING
        else:  # "failed"
            self._failed_pages += 1
            self._finished_names.append(base)
            self._last_error = f"Download failed: {base} (page may have moved or the URL is wrong)"
            if base not in self._failed_names:
                self._failed_names.append(base)
            self._fail_streak = getattr(self, "_fail_streak", 0) + 1
            try:
                limit = int(get_setting('max_consecutive_failures', 3))
            except (TypeError, ValueError):
                limit = 3
            if kind == "bulk" and limit > 0 and self._fail_streak >= limit:
                self._fail_streak = 0
                self._end_run(f"{limit} cards in a row failed - run stopped so "
                              "nothing keeps hammering CardMarket")
                self._maybe_stamp_finished()

        # Rate-limit the *next* bulk download; singles never wait.
        self._schedule_next_bulk()
        return driver

    # _after_clear's result when the block stood on a page on the way (the
    # game page): the card itself still has to be opened, from that page.
    CONTINUE = "continue"
    MAX_HOP_RETRIES = 2

    def _after_clear(self, driver, kind, page_name, file_name, counter, prio, hop):
        """The block is gone. Scrape the card it was in front of - or, if it
        stood on a page on the way (game/search page), tell the caller to
        open the card from there right away (CONTINUE): that is the second
        half of the same visit, not a new download to space out."""
        if hop:
            return self.CONTINUE, driver
        return scrape_loaded_page(driver, file_name, counter), driver

    def _handle_block(self, block, driver, kind, page_name, file_name, counter):
        """Pause everything until a Cloudflare block is out of the way.

        Nothing is requested while blocked: the browser stays on the block
        page and only its DOM is polled. A challenge clears when the user
        solves it in the (now foregrounded) window, and the page that was
        behind it is scraped in place. A hard deny / rate limit has nothing to
        solve, so it waits for the user to press Resume, then retries once.

        Returns (result, driver); result None means the job was requeued or
        dropped (stop) and must not be counted.
        """
        prio = self.PRIORITY_SINGLE if kind == "single" else self.PRIORITY_BULK
        hop = block_was_on_hop()   # blocked on the way, not on the card
        base = page_name[:-5] if page_name.endswith('.json') else page_name
        self._block_kind = block
        self._blocked_since = time.time()
        self._resume_requested = False
        self._current_page = base
        self._wait_remaining = 0
        self._episode = challenge_log.new_episode_id()
        self._episode_taps = 0
        url = html = None
        widget = None
        with self._driver_lock:
            try:
                url = driver.current_url
                html = driver.page_source
            except Exception:
                pass
            if block == BLOCK_CHALLENGE:
                widget = locate_challenge_widget(driver)
        challenge_log.record("blocked", episode=self._episode, kind=block,
                             page=base, url=url, widget=widget,
                             html=challenge_log.save_page(self._episode, html))
        outcome = "error"
        cleared_at = None
        try:
            # First replay a previous solve, quietly: status stays RUNNING so
            # neither the banner nor the desktop notification fire, and no
            # sound or push goes out unless this fails.
            if block == BLOCK_CHALLENGE and self._try_auto_tap(driver):
                outcome = "cleared"
                cleared_at = time.time()
                self._block_kind = None
                with self._driver_lock:
                    pass  # let an in-flight screenshot/tap finish
                return self._after_clear(driver, kind, page_name, file_name,
                                         counter, prio, hop)
            if self._stop_requested:
                outcome = "stopped"
                return None, driver
            wait = self._rate_limit_wait(block)
            if wait:
                outcome = self._wait_out_rate_limit(wait, block, base)
                if outcome in ("waited", "resumed"):
                    self._queue.put((prio, next(self._seq), kind, page_name))
                return None, driver
            self._status = DownloadStatus.BLOCKED
            if block == BLOCK_CHALLENGE:
                bring_to_front(driver)
            if get_setting('cf_alert_sound', True):
                _alert_sound()
            _push_notify(block, base)
            while True:
                if self._stop_requested:
                    outcome = "stopped"
                    return None, driver
                if not is_session_valid(driver):
                    # User closed the browser: retry the page with a fresh one
                    # once they say so (Resume), not straight away.
                    if self._resume_requested:
                        outcome = "browser_closed"
                        self._queue.put((prio, next(self._seq), kind, page_name))
                        return None, None
                    time.sleep(2)
                    continue
                with self._driver_lock:
                    current = detect_block(driver)
                if current is None:
                    outcome = "cleared"
                    cleared_at = time.time()  # duration excludes the scrape
                    park_window(driver)
                    self._block_kind = None  # stop remote-solve calls first
                    self._status = DownloadStatus.RUNNING
                    with self._driver_lock:
                        pass  # let an in-flight screenshot/tap finish
                    return self._after_clear(driver, kind, page_name, file_name,
                                             counter, prio, hop)
                if self._resume_requested:
                    self._resume_requested = False
                    if current in (BLOCK_DENIED, BLOCK_LOGIN):
                        # One more attempt, at the head of the line.
                        outcome = "retried"
                        self._queue.put((prio, next(self._seq), kind, page_name))
                        return None, driver
                    # Challenge still showing: keep waiting, re-show the window.
                    bring_to_front(driver)
                if current != self._block_kind:
                    challenge_log.record("kind_changed", episode=self._episode,
                                         kind=current)
                self._block_kind = current
                time.sleep(2)
        finally:
            challenge_log.record("ended", episode=self._episode, outcome=outcome,
                                 taps=self._episode_taps,
                                 secs=round((cleared_at or time.time()) - self._blocked_since, 1))
            self._episode = None
            self._block_kind = None
            self._blocked_since = 0.0
            self._resume_requested = False
            if self._status == DownloadStatus.BLOCKED:
                self._status = DownloadStatus.RUNNING
            # Don't hammer the site right after a block: the next bulk download
            # waits the normal rate-limit interval from now, plus any extra
            # pause the user set for after a challenge.
            self._schedule_next_bulk()
            try:
                extra = max(0.0, min(240.0, float(get_setting('cf_pause_after_block', 0))))
            except (TypeError, ValueError):
                extra = 0.0
            # Kept apart: the scrape-in-place path reschedules again after
            # this, and that must not shorten the pause.
            self._next_bulk_time += extra * 60
            self._not_before = self._next_bulk_time

    def _rate_limit_wait(self, block):
        """Seconds to wait out a 429 on our own, or 0 to wait for the user:
        only for a rate limit that said how long (Retry-After), once per run."""
        if block not in (BLOCK_DENIED, BLOCK_LOGIN) or self._rate_waited:
            return 0
        if not get_setting('rate_limit_auto_wait', True):
            return 0
        retry = last_retry_after()
        if not retry or retry <= 0:
            return 0
        try:
            margin = max(0.0, min(120.0, float(get_setting('rate_limit_margin_min', 5))))
        except (TypeError, ValueError):
            margin = 5.0
        return min(retry, 6 * 3600) + margin * 60

    def _wait_out_rate_limit(self, wait, block, base):
        """Sit out a 429 without requesting anything, then carry on at half
        speed. Resume cuts the wait short, Stop ends it."""
        self._rate_waited = True
        self._gap_factor = 2.0
        until = time.time() + wait
        challenge_log.record("rate_wait", episode=self._episode, kind=block,
                             retry_after=last_retry_after(), secs=round(wait))
        _push_notify(block, base, auto_resume_at=until)
        print(f"[RATE LIMIT] CardMarket asked to wait - pausing {wait / 60:.0f} min, "
              "then continuing at half speed")
        self._status = DownloadStatus.WAITING
        while True:
            if self._stop_requested:
                return "stopped"
            if self._resume_requested:
                self._resume_requested = False
                return "resumed"
            remaining = until - time.time()
            if remaining <= 0:
                self._wait_remaining = 0
                self._status = DownloadStatus.RUNNING
                return "waited"
            self._current_page = f"Rate limited by CardMarket - continuing in {remaining / 60:.0f} min"
            self._wait_remaining = int(remaining)
            time.sleep(1)

    def _go_idle(self):
        """Reset the active-session counters and return to idle."""
        self._status = DownloadStatus.IDLE
        self._current_page = ""
        self._current_job_kind = None
        self._wait_remaining = 0
        self._stop_requested = False
        self._block_kind = None
        self._blocked_since = 0.0
        self._resume_requested = False
        self._driver = None
        self._completed_pages = 0
        self._skipped_pages = 0
        self._failed_pages = 0
        self._finished_names = []
        self._full_refresh_active = False
        self._session_active = False
        self._gap_factor = 1.0
        self._rate_waited = False


def _quiet_quit(driver):
    try:
        driver.quit()
    except Exception:
        pass


def _alert_sound():
    """Audible nudge that the scraper needs a human (Windows only)."""
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass


def _push_notify(block, page, auto_resume_at=None):
    """Optional phone push via ntfy (https://ntfy.sh or self-hosted).

    Off unless the user has set `ntfy_topic`. Browser notifications can't
    reach a phone here: they need HTTPS, and the app is plain HTTP over
    Tailscale. The message carries no card data beyond the page name.
    """
    topic = get_setting('ntfy_topic')
    if not topic:
        return
    server = (get_setting('ntfy_server') or 'https://ntfy.sh').rstrip('/')
    app_url = get_setting('app_public_url')
    if block == BLOCK_CHALLENGE:
        title = "CardWatcher: Cloudflare check"
        body = f"Scraping paused at {page}. Open the app and tap 'Solve here'."
    elif block == BLOCK_LOGIN:
        title = "CardWatcher: CardMarket wants a login"
        body = (f"CardMarket answered 'please login and retry' (at {page}). "
                "Scraping paused until you press Retry in the app.")
    else:
        title = "CardWatcher: access denied"
        body = f"Cloudflare is refusing access (at {page}). Scraping paused."
    priority = 'high'
    if auto_resume_at:
        title = "CardWatcher: rate limited"
        body = (f"CardMarket asked to slow down (at {page}). Continuing by itself at "
                f"{time.strftime('%H:%M', time.localtime(auto_resume_at))}, at half speed.")
        priority = 'default'
    headers = {'Title': title, 'Priority': priority, 'Tags': 'warning'}
    if app_url:
        headers['Click'] = app_url

    def send():
        try:
            import requests
            requests.post(f"{server}/{topic}", data=body.encode('utf-8'),
                          headers=headers, timeout=10)
        except Exception as e:
            print(f"[WARNING] Push notification failed: {e}")
    threading.Thread(target=send, daemon=True).start()


# Global instance
download_manager = DownloadManager()
