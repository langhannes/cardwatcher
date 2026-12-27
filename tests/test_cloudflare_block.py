"""Cloudflare block handling: the whole queue pauses, nothing is re-requested
while blocked, and a solved challenge is scraped in place."""
import itertools
import json
import queue
import time

import pytest

import app.download_manager as dm_module
from app.download_manager import DownloadManager, DownloadStatus
from app.selenium_downloader import BLOCK_CHALLENGE, BLOCK_DENIED, BLOCK_LOGIN


@pytest.fixture
def mgr(monkeypatch):
    # A private instance (bypassing the singleton) so this test's worker
    # thread can't linger into, and stall, another test's manager.
    manager = object.__new__(DownloadManager)
    manager._initialized = False
    manager.__init__()
    monkeypatch.setattr(dm_module, "create_browser", lambda: object())
    monkeypatch.setattr(dm_module, "is_session_valid", lambda d: True)
    monkeypatch.setattr(dm_module, "bring_to_front", lambda d: None)
    monkeypatch.setattr(dm_module, "park_window", lambda d: None)
    monkeypatch.setattr(dm_module, "_alert_sound", lambda: None)
    monkeypatch.setattr(dm_module, "_push_notify", lambda block, page: None)
    monkeypatch.setattr(dm_module.time, "sleep", lambda s: time_sleep(0.01))
    monkeypatch.setattr(dm_module.watcherbase, "import_all_pages",
                        lambda: {"imported": 1, "skipped": 0, "failed": [], "rows_skipped": 0})
    yield manager
    _end_worker(manager)
    manager._go_idle()


def _end_worker(manager, timeout=5):
    """Wait for the worker thread to exit while the patches are still in place.
    Left running, it would alert through the next test's _push_notify, or
    through the real one."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        thread = manager._worker_thread
        if thread is None:
            return
        manager._stop_requested = True
        manager._drain_queue()
        # Not a valid job: unpacking it raises, which ends the worker's loop
        # without sitting out its 30 s idle wait.
        manager._queue.put((-1,))
        thread.join(0.2)
    raise AssertionError("download worker did not stop")


time_sleep = time.sleep


def _wait(pred, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time_sleep(0.02)
    return False


def test_challenge_pauses_queue_and_scrapes_in_place(mgr, monkeypatch):
    navigations = []
    # Only Card_A is challenged: were Card_B too, it could already be blocked
    # by the time the final block_kind check runs.
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: navigations.append(name) or (
                            BLOCK_CHALLENGE if name == "Card_A.json" else "success"))
    solved = {"v": False}
    monkeypatch.setattr(dm_module, "detect_block",
                        lambda d: None if solved["v"] else BLOCK_CHALLENGE)
    scraped = []
    monkeypatch.setattr(dm_module, "scrape_loaded_page",
                        lambda d, name, c: scraped.append(name) or "success")

    mgr.download_single_page("Card_A")
    mgr.download_single_page("Card_B")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    st = mgr.get_status()
    assert st["block_kind"] == BLOCK_CHALLENGE
    time_sleep(0.2)
    # Paused: Card_B was never requested while Card_A is blocked.
    assert navigations == ["Card_A.json"]

    solved["v"] = True
    assert _wait(lambda: "Card_A" in mgr.get_status()["finished"])
    assert scraped[0] == "Card_A.json"   # finished in place, not reloaded
    assert navigations[0] == "Card_A.json" and navigations.count("Card_A.json") == 1
    assert mgr.get_status()["block_kind"] is None


def test_denied_waits_for_resume_then_retries_once(mgr, monkeypatch):
    calls = []

    def fake_download(d, name, c, **kw):
        calls.append(name)
        return BLOCK_DENIED if len(calls) == 1 else "success"

    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: BLOCK_DENIED)

    mgr.download_single_page("Card_D")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    time_sleep(0.2)
    assert len(calls) == 1          # no retry on its own
    assert mgr.resume()["success"] is True
    assert _wait(lambda: "Card_D" in mgr.get_status()["finished"])
    assert len(calls) == 2


def test_login_wall_pauses_pushes_and_retries_once_on_resume(mgr, monkeypatch):
    calls, pushes = [], []

    def fake_download(d, name, c, **kw):
        calls.append(name)
        return BLOCK_LOGIN if len(calls) == 1 else "success"

    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: BLOCK_LOGIN)
    monkeypatch.setattr(dm_module, "_push_notify", lambda block, page: pushes.append((block, page)))

    mgr.download_single_page("Card_L")
    mgr.download_single_page("Card_L2")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert mgr.get_status()["block_kind"] == BLOCK_LOGIN
    time_sleep(0.2)
    assert calls == ["Card_L.json"]               # queue held, nothing retried
    assert pushes == [(BLOCK_LOGIN, "Card_L")]
    assert mgr.resume()["success"] is True
    assert _wait(lambda: "Card_L" in mgr.get_status()["finished"])


@pytest.mark.parametrize("text", [
    "Please login and retry",
    "<body><p>Please   log in\n and retry.</p></body>",
    "Bitte einloggen und erneut versuchen",
])
def test_detect_block_recognises_login_wall(text):
    import app.selenium_downloader as sd

    class Page:
        title = "Cardmarket"
        page_source = "<html>%s</html>" % text

        def find_elements(self, *a):
            return []
    assert sd.detect_block(Page()) == BLOCK_LOGIN


def test_detect_block_ignores_real_product_page():
    import app.selenium_downloader as sd

    class Page:
        title = "Charizard | Cardmarket"
        page_source = "<html>Please login and retry</html>"

        def find_elements(self, *a):
            return [object()]                   # listings table present
    assert sd.detect_block(Page()) is None


def test_login_wall_counts_as_hard_block_in_stats():
    import app.challenge_log as cl
    assert cl.classify({"kind": "login"}) == "denied"


def test_stop_while_blocked_drops_everything(mgr, monkeypatch):
    calls = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: calls.append(name) or BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: BLOCK_CHALLENGE)

    mgr.download_single_page("Card_S1")
    mgr.download_single_page("Card_S2")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    mgr.stop()
    assert _wait(lambda: mgr._current_job_kind is None and mgr._block_kind is None)
    time_sleep(0.2)
    assert calls == ["Card_S1.json"]


class FakeDriver:
    def __init__(self):
        self.cdp = []

    def execute_cdp_cmd(self, cmd, params):
        self.cdp.append((cmd, params))
        if cmd == 'Page.captureScreenshot':
            import base64
            return {'data': base64.b64encode(b'JPEGDATA').decode()}
        return {}

    def execute_script(self, js):
        return [1000, 800]


def test_remote_solve_only_while_challenged(mgr):
    drv = FakeDriver()
    mgr._driver = drv
    assert mgr.challenge_screenshot() is None
    assert mgr.challenge_click(0.5, 0.5)["success"] is False

    mgr._block_kind = BLOCK_CHALLENGE
    assert mgr.challenge_screenshot() == b'JPEGDATA'
    assert mgr.challenge_click(0.1, 0.25)["success"] is True
    events = [p for c, p in drv.cdp if c == 'Input.dispatchMouseEvent']
    assert [e['type'] for e in events] == ['mouseMoved', 'mousePressed', 'mouseReleased']
    assert (events[1]['x'], events[1]['y']) == (100.0, 200.0)


def test_remote_solve_rejects_bad_coordinates(mgr):
    mgr._driver = FakeDriver()
    mgr._block_kind = BLOCK_CHALLENGE
    assert mgr.challenge_click(1.5, 0.5)["success"] is False
    assert mgr.challenge_click("x", None)["success"] is False


def test_no_remote_solve_on_hard_deny(mgr):
    mgr._driver = FakeDriver()
    mgr._block_kind = BLOCK_DENIED
    assert mgr.challenge_screenshot() is None
    assert mgr.challenge_click(0.5, 0.5)["success"] is False


def _log_rows(log_dir):
    import json
    path = log_dir / "cf_challenge.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_tap_log_records_episode_taps_and_outcome(mgr, monkeypatch, _isolated_challenge_log):
    log_dir = _isolated_challenge_log
    drv = FakeDriver()
    monkeypatch.setattr(dm_module, "create_browser", lambda: drv)
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: BLOCK_CHALLENGE)
    solved = {"v": False}
    monkeypatch.setattr(dm_module, "detect_block",
                        lambda d: None if solved["v"] else BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "scrape_loaded_page", lambda d, name, c: "success")

    mgr.download_single_page("Card_T")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert mgr.challenge_click(0.1, 0.25)["success"] is True
    assert mgr.challenge_click(2, 0)["success"] is False      # rejected, still logged
    solved["v"] = True
    assert _wait(lambda: "Card_T" in mgr.get_status()["finished"])

    rows = _log_rows(log_dir)
    assert [r["event"] for r in rows] == ["blocked", "auto_tried", "tap", "tap", "ended"]
    assert rows[1]["tapped"] is False            # nothing logged yet to replay
    rows = [r for r in rows if r["event"] != "auto_tried"]
    ep = rows[0]["episode"]
    assert all(r["episode"] == ep for r in rows)
    assert rows[0]["page"] == "Card_T" and rows[0]["kind"] == BLOCK_CHALLENGE
    tap = rows[1]
    assert tap["ok"] is True and tap["tap"] == 1
    assert (tap["fx"], tap["fy"], tap["x"], tap["y"], tap["vw"], tap["vh"]) == \
        (0.1, 0.25, 100.0, 200.0, 1000, 800)
    assert (log_dir / tap["screenshot"]).read_bytes() == b"JPEGDATA"
    assert rows[2]["ok"] is False and rows[2]["err"] == "Bad coordinates"
    assert rows[3]["outcome"] == "cleared" and rows[3]["taps"] == 1
    # Machine-specific: the folder ignores itself so data-repo sync never commits it.
    assert (log_dir / ".gitignore").read_text(encoding="utf-8").strip().endswith("*")


def test_tap_log_records_stop_outcome(mgr, monkeypatch, _isolated_challenge_log):
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: BLOCK_CHALLENGE)
    mgr.download_single_page("Card_U")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    mgr.stop()
    assert _wait(lambda: any(r["event"] == "ended"
                             for r in _log_rows(_isolated_challenge_log)))
    ended = [r for r in _log_rows(_isolated_challenge_log) if r["event"] == "ended"]
    assert ended[0]["outcome"] == "stopped" and ended[0]["taps"] == 0


def test_history_groups_episodes_and_picks_winning_tap(_isolated_challenge_log):
    import app.challenge_log as cl
    cl.record("blocked", episode="e1", kind=BLOCK_CHALLENGE, page="Old")
    cl.record("tap", episode="e1", tap=1, ok=True, fx=0.1, fy=0.1, screenshot="cf_screens/e1-tap1.jpg")
    cl.record("tap", episode="e1", tap=2, ok=True, fx=0.2, fy=0.3, screenshot="cf_screens/e1-tap2.jpg")
    cl.record("tap", episode="e1", ok=False, err="Bad coordinates", fx=5, fy=0)
    cl.record("ended", episode="e1", outcome="cleared", taps=2, secs=12.5)
    cl.record("blocked", episode="e2", kind=BLOCK_CHALLENGE, page="Stopped")
    cl.record("tap", episode="e2", tap=1, ok=True, fx=0.5, fy=0.5)
    cl.record("ended", episode="e2", outcome="stopped", taps=1, secs=3)
    cl.record("blocked", episode="e3", kind=BLOCK_CHALLENGE, page="Open")
    with open(cl.log_path(), "a", encoding="utf-8") as f:
        f.write('{"torn": ')                       # crash mid-write

    h = cl.history()
    assert [e["episode"] for e in h] == ["e3", "e2", "e1"]   # newest first
    assert h[0]["outcome"] is None and h[0]["solution"] is None
    assert h[1]["solution"] is None                # not cleared -> no solution
    e1 = h[2]
    assert e1["page"] == "Old" and e1["secs"] == 12.5
    assert [t["tap"] for t in e1["taps"]] == [1, 2]          # rejected tap left out
    assert (e1["solution"]["fx"], e1["solution"]["fy"]) == (0.2, 0.3)
    assert len(cl.history(limit=1)) == 1


def test_history_empty_without_log(_isolated_challenge_log):
    import app.challenge_log as cl
    assert cl.history() == []


def test_screenshot_path_rejects_traversal(_isolated_challenge_log):
    import app.challenge_log as cl
    cl.save_screenshot("e1", 1, b"JPEG")
    assert cl.screenshot_path("e1-tap1.jpg") is not None
    assert cl.screenshot_path("../cf_challenge.jsonl") is None
    assert cl.screenshot_path("cf_screens/e1-tap1.jpg") is None
    assert cl.screenshot_path("missing.jpg") is None


WIDGET = {"x": 500.0, "y": 400.0, "w": 300.0, "h": 65.0, "via": "test"}


def _seed_solve(rx, ry, n=11, episode="old", ww=300.0, wh=65.0):
    """n earlier challenges, each solved by one tap at (rx, ry) inside the
    widget. 11 is the smallest pool auto-replay uses by default
    (cf_auto_tap_min_solves).
    The viewport position is deliberately unrelated: it mustn't matter."""
    import app.challenge_log as cl
    for i in range(n):
        ep = "%s%d" % (episode, i)
        cl.record("blocked", episode=ep, kind=BLOCK_CHALLENGE, page="Earlier")
        cl.record("tap", episode=ep, tap=1, ok=True, source="remote",
                  x=50 + rx, y=60 + ry, vw=1587, vh=788,
                  wx=50, wy=60, ww=ww, wh=wh, rx=rx, ry=ry)
        cl.record("ended", episode=ep, outcome="cleared", taps=1, secs=5)


class SolvableDriver(FakeDriver):
    """Challenge clears once a press lands at the given point."""
    def __init__(self, at):
        super().__init__()
        self.at = at

    def solved(self):
        return any(c == 'Input.dispatchMouseEvent' and p['type'] == 'mousePressed'
                   and (p['x'], p['y']) == self.at for c, p in self.cdp)


def _auto_setup(mgr, monkeypatch, drv, widget=WIDGET):
    alerts = []
    monkeypatch.setattr(dm_module, "create_browser", lambda: drv)
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "detect_block",
                        lambda d: None if drv.solved() else BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "locate_challenge_widget",
                        lambda d: dict(widget) if widget else None)
    monkeypatch.setattr(dm_module, "scrape_loaded_page", lambda d, name, c: "success")
    monkeypatch.setattr(dm_module, "_push_notify", lambda block, page: alerts.append(page))
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: d)       # cf_auto_tap -> default (on)
    return alerts


def _auto_rows(log_dir):
    return [r for r in _log_rows(log_dir) if r["event"] == "auto_tried"]


def test_auto_tap_replays_relative_to_widget_without_alerting(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))        # widget (500,400) + (21,33)
    alerts = _auto_setup(mgr, monkeypatch, drv)
    seen = []
    mgr.download_single_page("Card_Auto")
    assert _wait(lambda: seen.append(mgr.get_status()["status"]) or
                 "Card_Auto" in mgr.get_status()["finished"])
    assert "blocked" not in seen                   # no banner / desktop notification
    assert alerts == []                            # no push
    rows = _log_rows(_isolated_challenge_log)
    blocked = [r for r in rows if r["event"] == "blocked"][-1]
    assert blocked["page"] == "Card_Auto" and blocked["widget"]["via"] == "test"
    tap = [r for r in rows if r["event"] == "tap"][-1]
    assert tap["source"] == "auto" and (tap["rx"], tap["ry"]) == (21.0, 33.0)
    tried = _auto_rows(_isolated_challenge_log)[-1]
    assert tried["cleared"] is True and tried["from_episode"].startswith("old")
    assert 5 <= tried["waited"] <= 10 and tried["pool"] == 11
    assert rows[-1]["event"] == "ended" and rows[-1]["outcome"] == "cleared"


def test_auto_tap_offset_not_scaled_by_wrapper_width(mgr, monkeypatch, _isolated_challenge_log):
    # Page script can only see the widget's full-width wrapper; the widget
    # sits at its left edge, so the offset applies unscaled from x/y.
    _seed_solve(21.0, 33.0, ww=300.0, wh=65.0)
    wrapper = dict(WIDGET, w=896.0, via="response-input")
    drv = SolvableDriver(at=(521.0, 433.0))
    _auto_setup(mgr, monkeypatch, drv, widget=wrapper)
    mgr.download_single_page("Card_Wrap")
    assert _wait(lambda: "Card_Wrap" in mgr.get_status()["finished"])


def test_auto_tap_needs_more_than_ten_solves(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0, n=10)
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv)
    mgr.download_single_page("Card_Few")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert not drv.solved() and alerts == ["Card_Few"]
    tried = _auto_rows(_isolated_challenge_log)[-1]
    assert tried["tapped"] is False and tried["reason"].startswith("10 widget-relative")


def test_viewport_only_taps_do_not_count(mgr, monkeypatch, _isolated_challenge_log):
    import app.challenge_log as cl
    for i in range(12):                            # logged before widget tracking
        ep = "v%d" % i
        cl.record("blocked", episode=ep, kind=BLOCK_CHALLENGE, page="P")
        cl.record("tap", episode=ep, tap=1, ok=True, x=213, y=337, vw=1280, vh=913)
        cl.record("ended", episode=ep, outcome="cleared", taps=1, secs=5)
    drv = SolvableDriver(at=(213, 337))
    _auto_setup(mgr, monkeypatch, drv)
    mgr.download_single_page("Card_Old")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert not drv.solved()
    assert _auto_rows(_isolated_challenge_log)[-1]["reason"].startswith("0 widget-relative")


def test_auto_tap_picks_a_random_winning_tap(mgr, monkeypatch, _isolated_challenge_log):
    for i in range(11):
        _seed_solve(20.0 + i, 33.0, n=1, episode="p%d-" % i)
    drv = SolvableDriver(at=(527.0, 433.0))
    _auto_setup(mgr, monkeypatch, drv)
    offered = []

    def choice(pool):
        offered.append(list(pool))
        return next(t for t in pool if t["rx"] == 27.0)
    monkeypatch.setattr(dm_module.random, "choice", choice)
    mgr.download_single_page("Card_Rand")
    assert _wait(lambda: "Card_Rand" in mgr.get_status()["finished"])
    assert sorted(t["rx"] for t in offered[0]) == [20.0 + i for i in range(11)]
    assert drv.solved()


def test_auto_tap_miss_falls_back_to_human(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(555.0, 555.0))         # somewhere else entirely
    alerts = _auto_setup(mgr, monkeypatch, drv)
    mgr.download_single_page("Card_Miss")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert alerts == ["Card_Miss"]
    tried = _auto_rows(_isolated_challenge_log)[-1]
    assert tried["tapped"] is True and tried["cleared"] is False


def test_auto_tap_skipped_when_widget_not_found(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv, widget=None)
    monkeypatch.setattr(dm_module.DownloadManager, "WIDGET_WAIT", 1)
    mgr.download_single_page("Card_NoWidget")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert not drv.solved() and alerts == ["Card_NoWidget"]   # never clicked blind
    assert "widget not found" in _auto_rows(_isolated_challenge_log)[-1]["reason"]


def test_auto_tap_waits_for_a_slow_widget(mgr, monkeypatch, _isolated_challenge_log):
    # The interstitial draws its checkbox late: keep looking instead of
    # alerting on the first miss.
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv)
    looks = []

    def late_widget(d):
        looks.append(1)
        return dict(WIDGET) if len(looks) >= 3 else None
    monkeypatch.setattr(dm_module, "locate_challenge_widget", late_widget)
    mgr.download_single_page("Card_Slow")
    assert _wait(lambda: "Card_Slow" in mgr.get_status()["finished"])
    assert drv.solved() and alerts == [] and len(looks) >= 3


def test_auto_clear_wait_setting(monkeypatch):
    import app.selenium_downloader as sd
    vals = {}
    monkeypatch.setattr(sd, "get_setting", lambda k, d=None: vals.get(k, d))
    assert sd.auto_clear_wait() == 10.0                 # default
    vals["cf_auto_clear_wait"] = 25
    assert sd.auto_clear_wait() == 25.0
    vals["cf_auto_clear_wait"] = 999
    assert sd.auto_clear_wait() == 120.0
    vals["cf_auto_clear_wait"] = "x"
    assert sd.auto_clear_wait() == 10.0
    vals["page_load_timeout"] = 5                       # independent of this
    vals["cf_auto_clear_wait"] = 0
    assert sd.auto_clear_wait() == 0.0


def test_auto_tap_can_be_turned_off(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))
    _auto_setup(mgr, monkeypatch, drv)
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: False if k == "cf_auto_tap" else d)
    mgr.download_single_page("Card_Off")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert not drv.solved()


def _settings(monkeypatch, **over):
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: over.get(k, d))


def test_auto_tap_min_solves_is_a_setting(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0, n=3)
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv)
    _settings(monkeypatch, cf_auto_tap_min_solves=3, cf_auto_tap_wait_min=0,
              cf_auto_tap_wait_max=0)
    mgr.download_single_page("Card_Three")
    assert _wait(lambda: "Card_Three" in mgr.get_status()["finished"])
    assert drv.solved() and alerts == []


def test_auto_tap_tries_several_solves_before_alerting(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(90.0, 33.0, n=1, episode="miss")    # replayed first, misses
    _seed_solve(21.0, 33.0, n=1, episode="hit")
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv)
    _settings(monkeypatch, cf_auto_tap_min_solves=2, cf_auto_tap_attempts=2,
              cf_auto_tap_wait_min=0, cf_auto_tap_wait_max=0)
    monkeypatch.setattr(dm_module.DownloadManager, "AUTO_TAP_VERIFY_WAIT", 1)
    monkeypatch.setattr(dm_module.random, "choice",
                        lambda pool: sorted(pool, key=lambda t: -t["rx"])[0])
    mgr.download_single_page("Card_Twice")
    assert _wait(lambda: "Card_Twice" in mgr.get_status()["finished"])
    assert alerts == []
    tries = _auto_rows(_isolated_challenge_log)
    assert [(t["attempt"], t["cleared"]) for t in tries] == [(1, False), (2, True)]
    assert tries[0]["from_episode"] != tries[1]["from_episode"]


def test_auto_tap_two_attempts_by_default(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(90.0, 33.0, n=11)
    drv = SolvableDriver(at=(521.0, 433.0))
    alerts = _auto_setup(mgr, monkeypatch, drv)
    monkeypatch.setattr(dm_module.DownloadManager, "AUTO_TAP_VERIFY_WAIT", 1)
    mgr.download_single_page("Card_Twice")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    tries = _auto_rows(_isolated_challenge_log)
    assert len(tries) == 2 and alerts == ["Card_Twice"]
    assert all(t["tap_secs"] is not None for t in tries)


def test_minimized_browser_is_restored_before_auto_tap(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))
    _auto_setup(mgr, monkeypatch, drv)
    calls = []
    monkeypatch.setattr(dm_module, "unminimize", lambda d: calls.append(d) or True)
    mgr.download_single_page("Card_Min")
    assert _wait(lambda: "Card_Min" in mgr.get_status()["finished"])
    assert calls == [drv]
    assert _auto_rows(_isolated_challenge_log)[-1]["restored_window"] is True


def test_unminimize_restores_and_parks(monkeypatch):
    import app.selenium_downloader as sd

    class Win:
        def __init__(self, state):
            self.state, self.cmds = state, []

        def execute_cdp_cmd(self, cmd, params):
            self.cmds.append((cmd, params))
            if cmd == 'Browser.getWindowForTarget':
                return {'windowId': 7, 'bounds': {'windowState': self.state}}
            return {}
    parked = []
    monkeypatch.setattr(sd, "park_window", lambda d: parked.append(d))
    w = Win('minimized')
    assert sd.unminimize(w) is True
    assert ('Browser.setWindowBounds',
            {'windowId': 7, 'bounds': {'windowState': 'normal'}}) in w.cmds
    assert parked == [w]
    n = Win('normal')
    assert sd.unminimize(n) is False and len(n.cmds) == 1 and parked == [w]


def test_alert_sound_can_be_turned_off(mgr, monkeypatch, _isolated_challenge_log):
    beeps = []
    drv = SolvableDriver(at=(1, 1))
    _auto_setup(mgr, monkeypatch, drv)
    monkeypatch.setattr(dm_module, "_alert_sound", lambda: beeps.append(1))
    _settings(monkeypatch, cf_auto_tap=False, cf_alert_sound=False)
    mgr.download_single_page("Card_Quiet")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    assert beeps == []


def test_pause_after_block_delays_next_bulk(mgr, monkeypatch, _isolated_challenge_log):
    _seed_solve(21.0, 33.0)
    drv = SolvableDriver(at=(521.0, 433.0))
    _auto_setup(mgr, monkeypatch, drv)
    _settings(monkeypatch, cf_pause_after_block=30, download_wait_min=5,
              download_wait_max=5, cf_auto_tap_wait_min=0, cf_auto_tap_wait_max=0)
    import time as _t
    start = _t.time()
    mgr.download_single_page("Card_Pause")
    assert _wait(lambda: "Card_Pause" in mgr.get_status()["finished"])
    assert mgr._next_bulk_time - start >= 35 * 60 - 5


def test_page_requests_are_counted(mgr, monkeypatch, _isolated_challenge_log):
    import app.challenge_log as cl
    monkeypatch.setattr(dm_module, "create_browser", lambda: FakeDriver())
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: "failed")
    mgr.download_single_page("Card_Count")
    assert _wait(lambda: "Card_Count" in mgr.get_status()["finished"])
    assert sum(cl._read_requests().values()) == 1


def _episode(cl, ep, ts, outcome, kind=BLOCK_CHALLENGE, taps=(), auto=None, secs=5):
    cl.record("blocked", episode=ep, kind=kind, page="P")
    for i, src in enumerate(taps, 1):
        cl.record("tap", episode=ep, tap=i, ok=True, source=src)
    if auto is not None:
        cl.record("auto_tried", episode=ep, **auto)
    if outcome:
        cl.record("ended", episode=ep, outcome=outcome, secs=secs)
    # record() stamps "now"; rewrite this episode's timestamps.
    path = cl.log_path()
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(l) for l in f]
    for r in rows:
        if r.get("episode") == ep:
            r["ts"] = ts
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


def test_stats_classify_and_rate(_isolated_challenge_log):
    import app.challenge_log as cl
    from datetime import datetime
    now = datetime(2026, 11, 25, 12, 0)
    _episode(cl, "a", "2026-11-25T08:00:00", "cleared", taps=["auto"],
             auto={"tapped": True, "cleared": True, "pool": 12})
    _episode(cl, "b", "2026-11-24T08:00:00", "cleared", taps=["auto", "remote", "remote"],
             auto={"tapped": True, "cleared": False, "pool": 12}, secs=40)
    _episode(cl, "c", "2026-11-23T08:00:00", "cleared")                  # cleared by itself
    _episode(cl, "d", "2026-11-22T08:00:00", "stopped",
             auto={"tapped": False, "reason": "3 widget-relative solves, need at least 11"})
    _episode(cl, "e", "2026-11-21T08:00:00", "retried", kind="denied")
    _episode(cl, "f", "2026-10-01T08:00:00", "cleared", taps=["remote"])  # outside 30 days
    _episode(cl, "g", "2026-11-25T09:00:00", None)                        # still open
    for day, n in (("2026-11-25", 40), ("2026-11-24", 60)):
        for _ in range(n):
            cl.count_request(datetime.fromisoformat(day + "T10:00"))

    s = cl.stats(days=30, now=now)
    assert s["outcomes"] == {"auto": 1, "phone": 1, "other": 1, "unsolved": 1,
                             "open": 1, "denied": 1}
    today = s["windows"][0]
    assert (today["challenges"], today["requests"], today["per100"]) == (2, 40, 5.0)
    week = s["windows"][1]
    # 3 challenges on the two counted days, over 100 requests; the hard block
    # isn't a challenge.
    assert (week["challenges"], week["denied"], week["per100"]) == (5, 1, 3.0)
    assert s["windows"][3]["challenges"] == 6
    assert s["auto"]["tried"] == 2 and s["auto"]["cleared"] == 1
    assert s["auto"]["success_rate"] == 50 and s["auto"]["skipped_pool"] == 1
    assert s["manual"] == {"median_secs": 40, "median_taps": 2}
    assert len(s["daily"]) == 30 and s["daily"][-1]["date"] == "2026-11-25"
    assert s["daily"][-1]["challenges"] == 2 and s["daily"][-1]["requests"] == 40
    assert s["daily"][0]["requests"] is None
    assert s["last_challenge"] == "2026-11-25T09:00:00"
    assert s["requests_since"] == "2026-11-24"
    assert s["trend"]["comparable"] is True                 # log reaches back to October


def test_trend_not_comparable_on_a_young_log(_isolated_challenge_log):
    import app.challenge_log as cl
    from datetime import datetime
    _episode(cl, "a", "2026-11-20T08:00:00", "cleared")
    t = cl.stats(now=datetime(2026, 11, 25, 12, 0))["trend"]
    assert t["comparable"] is False and t["history_days"] == 6


def test_stats_empty_log(_isolated_challenge_log):
    import app.challenge_log as cl
    s = cl.stats()
    assert s["windows"][0]["challenges"] == 0 and s["last_challenge"] is None
    assert s["pool"] == 0 and s["auto"]["success_rate"] is None


def test_auto_tap_settings_are_clamped(monkeypatch):
    _settings(monkeypatch, cf_auto_tap_min_solves=0, cf_auto_tap_attempts=99,
              cf_auto_tap_wait_min=12, cf_auto_tap_wait_max=3,
              cf_auto_tap_lookback="junk")
    cfg = DownloadManager.auto_tap_settings()
    assert cfg["min_solves"] == 1 and cfg["attempts"] == 5
    assert cfg["wait"] == (3, 12) and cfg["lookback"] == 200


def test_remote_tap_logs_offset_inside_widget(mgr, monkeypatch, _isolated_challenge_log):
    monkeypatch.setattr(dm_module, "locate_challenge_widget", lambda d: dict(WIDGET))
    mgr._driver = FakeDriver()                     # viewport 1000x800
    mgr._block_kind = BLOCK_CHALLENGE
    assert mgr.challenge_click(0.521, 0.54125)["success"] is True
    tap = [r for r in _log_rows(_isolated_challenge_log) if r["event"] == "tap"][-1]
    assert (tap["wx"], tap["wy"], tap["ww"], tap["wh"]) == (500.0, 400.0, 300.0, 65.0)
    assert (tap["rx"], tap["ry"]) == (21.0, 33.0)


def test_tap_log_failure_never_breaks_click(mgr, monkeypatch):
    import app.challenge_log as cl
    monkeypatch.setattr(cl, "log_dir", lambda: "\0invalid")
    mgr._driver = FakeDriver()
    mgr._block_kind = BLOCK_CHALLENGE
    assert mgr.challenge_click(0.5, 0.5)["success"] is True


def test_push_is_off_without_topic(monkeypatch):
    sent = []
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: "" if k == "ntfy_topic" else d)
    monkeypatch.setattr(dm_module.threading, "Thread",
                        lambda **kw: sent.append(kw) or type("T", (), {"start": lambda self: None})())
    dm_module._push_notify(BLOCK_CHALLENGE, "Card")
    assert sent == []


# --- reaching cards from CardMarket pages ------------------------------------

class NavDriver:
    """Records how each page was reached: 'get' (typed/pasted) or 'follow'
    (from the page before, like a click)."""
    def __init__(self, start="data:,", redirect=None):
        self.current_url = start
        self.visits = []
        self.redirect = redirect or {}
        self.title = "Cardmarket"
        self.page_source = "<html></html>"

    def get(self, url):
        self.visits.append(("get", url))
        self.current_url = self.redirect.get(url, url)

    def execute_script(self, js, *args):
        if "location.href" in js:
            self.visits.append(("follow", args[0]))
            self.current_url = self.redirect.get(args[0], args[0])
            return None
        return True                                   # new page loaded

    def find_elements(self, *a):
        return []


@pytest.fixture
def nav(monkeypatch):
    import app.selenium_downloader as sd
    vals = {}
    monkeypatch.setattr(sd, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(sd.time, "sleep", lambda s: None)
    monkeypatch.setattr(sd, "wait_for_auto_clear", lambda d, t: None)
    monkeypatch.setattr(sd, "_count_request", lambda: None)
    monkeypatch.setattr(sd, "_block_on_hop", False)
    vals["navigate_via"] = "search"            # each test sets its own mode
    return sd, vals


CARD = "https://www.cardmarket.com/en/OnePiece/Products/Singles/The-Azure-Seas/Boa-Hancock-OP14-112-V3"


def test_search_query_and_url():
    import app.selenium_downloader as sd
    assert sd.search_query(CARD) == "Boa Hancock OP14-112"
    assert sd.search_url(CARD) == ("https://www.cardmarket.com/en/OnePiece/Products/Search"
                                   "?searchString=Boa+Hancock+OP14-112")
    assert sd.search_query(
        "https://www.cardmarket.com/en/Pokemon/Products/Singles/X/MLucario-EX-V2") == "MLucario EX"
    assert sd.parent_url(CARD) == "https://www.cardmarket.com/en/OnePiece/Products/Singles/The-Azure-Seas"


def test_open_card_fresh_browser_goes_home_then_search_then_card(nav):
    sd, _ = nav
    d = NavDriver()
    assert sd.open_card(d, CARD) is None
    assert d.visits == [("get", sd.HOME_URL), ("follow", sd.search_url(CARD)), ("follow", CARD)]


def test_open_card_on_site_skips_home(nav):
    sd, _ = nav
    d = NavDriver(start="https://www.cardmarket.com/en/OnePiece/Products/Singles/A/B")
    sd.open_card(d, CARD)
    assert [k for k, _ in d.visits] == ["follow", "follow"]


def test_open_card_search_that_lands_on_product(nav):
    sd, _ = nav
    d = NavDriver(start=sd.HOME_URL, redirect={sd.search_url(CARD): CARD})
    sd.open_card(d, CARD)
    assert d.visits == [("follow", sd.search_url(CARD))]


def test_open_card_via_set_page_once_per_set(nav):
    sd, vals = nav
    vals["navigate_via"] = "set"
    d = NavDriver(start=sd.HOME_URL)
    sd.open_card(d, CARD)
    other = sd.parent_url(CARD) + "/Nami-OP14-001"
    sd.open_card(d, other)
    assert d.visits == [("follow", sd.parent_url(CARD)), ("follow", CARD), ("follow", other)]


def test_open_card_direct_when_switched_off(nav):
    sd, vals = nav
    vals["navigate_in_site"] = False
    d = NavDriver(start=sd.HOME_URL)
    sd.open_card(d, CARD)
    assert d.visits == [("get", CARD)]


def test_block_on_search_page_is_flagged_as_hop(nav, monkeypatch):
    sd, _ = nav
    monkeypatch.setattr(sd, "wait_for_auto_clear", lambda d, t: BLOCK_LOGIN)
    d = NavDriver(start=sd.HOME_URL)
    assert sd.open_card(d, CARD) == BLOCK_LOGIN
    assert sd.block_was_on_hop() is True
    assert d.visits == [("follow", sd.search_url(CARD))]     # card not requested


def test_cleared_hop_block_continues_to_card_without_scraping(mgr, monkeypatch):
    calls, scraped = [], []

    def fake_download(d, name, c, **kw):
        calls.append(name)
        return BLOCK_CHALLENGE if len(calls) == 1 else "success"
    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    monkeypatch.setattr(dm_module, "block_was_on_hop", lambda: len(calls) == 1)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: None)   # clears at once
    monkeypatch.setattr(dm_module, "scrape_loaded_page",
                        lambda d, name, c: scraped.append(name) or "success")
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: False if k == "cf_auto_tap" else d)
    mgr.download_single_page("Card_Hop")
    assert _wait(lambda: "Card_Hop" in mgr.get_status()["finished"])
    assert calls == ["Card_Hop.json", "Card_Hop.json"]   # opened again from the cleared page
    assert scraped == []                                   # the hop page was never saved


# --- sessions ---------------------------------------------------------------

def test_session_takes_oldest_share_and_short_gaps(mgr, monkeypatch, tmp_path):
    import os
    pages = tmp_path / "pages"
    pages.mkdir()
    for i in range(5):
        f = pages / ("Card_%d.json" % i)
        f.write_text("{}")
        os.utime(f, (1000 + i, 1000 + i))
    monkeypatch.setattr(dm_module, "PAGES_DIR", str(pages))
    monkeypatch.setattr(dm_module, "get_already_downloaded", lambda: set())
    got, times = [], []

    def fake_download(d, name, c, **kw):
        got.append(name)
        times.append(time.time())
        return "success"
    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    vals = {"session_gap_min": 0, "session_gap_max": 0,
            "download_wait_min": 60, "download_wait_max": 60}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(dm_module, "set_setting", lambda k, v: None)
    assert mgr.start_session(2)["success"] is True
    assert _wait(lambda: len(got) == 3)
    time_sleep(0.2)
    assert got == ["Card_0.json", "Card_1.json", "Card_2.json"]   # ceil(5/2), oldest first
    assert times[-1] - times[0] < 3              # seconds apart, not the 60-min wait


def test_search_uses_display_name_when_known(nav, tmp_path, monkeypatch):
    sd, _ = nav
    import json
    (tmp_path / "X.json").write_text(json.dumps({"card": "Boa Hancock (OP14-112) (V.3)"}))
    monkeypatch.setattr(sd, "PAGES_DIR", str(tmp_path))
    q = sd.display_name("X.json")
    assert q == "Boa Hancock (OP14-112) (V.3)"
    assert sd.search_url(CARD, q) == ("https://www.cardmarket.com/en/OnePiece/Products/Search"
                                      "?searchString=Boa+Hancock+%28OP14-112%29+%28V.3%29")
    assert sd.display_name("missing.json") == ""
    d = NavDriver(start=sd.HOME_URL)
    sd.open_card(d, CARD, q)
    assert d.visits == [("follow", sd.search_url(CARD, q)), ("follow", CARD)]


def test_game_mode_off_site_starts_at_game_page_then_card(nav):
    sd, vals = nav
    vals["navigate_via"] = "game"
    d = NavDriver()
    assert sd.open_card(d, CARD) is None
    assert d.visits == [("get", "https://www.cardmarket.com/en/OnePiece"), ("follow", CARD)]


def test_game_mode_same_game_goes_straight_to_card(nav):
    sd, vals = nav
    vals["navigate_via"] = "game"
    d = NavDriver(start="https://www.cardmarket.com/en/OnePiece/Products/Singles/A/B")
    sd.open_card(d, CARD)
    assert d.visits == [("follow", CARD)]


def test_game_mode_other_game_hops_via_its_start_page(nav):
    sd, vals = nav
    vals["navigate_via"] = "game"
    d = NavDriver(start="https://www.cardmarket.com/en/Pokemon/Products/Singles/A/B")
    sd.open_card(d, CARD)
    assert d.visits == [("follow", "https://www.cardmarket.com/en/OnePiece"), ("follow", CARD)]


def test_game_is_the_default_mode(monkeypatch):
    import app.selenium_downloader as sd
    from app.config import DEFAULT_SETTINGS
    assert DEFAULT_SETTINGS["navigate_via"] == "game"
    assert sd.game_url(CARD) == "https://www.cardmarket.com/en/OnePiece"


def test_session_groups_cards_by_game(mgr, monkeypatch, tmp_path):
    import os
    pages = tmp_path / "pages"
    pages.mkdir()
    names = ["Pokemon_P_S_A_a", "OnePiece_P_S_B_b", "Pokemon_P_S_A_c",
             "OnePiece_P_S_B_d", "Pokemon_P_S_A_e", "OnePiece_P_S_B_f"]
    for i, n in enumerate(names):
        f = pages / (n + ".json")
        f.write_text("{}")
        os.utime(f, (1000 + i, 1000 + i))
    monkeypatch.setattr(dm_module, "PAGES_DIR", str(pages))
    monkeypatch.setattr(dm_module, "get_already_downloaded", lambda: set())
    got = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: got.append(name) or "success")
    vals = {"session_gap_min": 0, "session_gap_max": 0}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(dm_module, "set_setting", lambda k, v: None)
    assert mgr.start_session(2)["success"] is True
    assert _wait(lambda: len(got) == 3)
    time_sleep(0.2)
    # oldest half (a, b, c), then one game after the other
    assert got == ["Pokemon_P_S_A_a.json", "Pokemon_P_S_A_c.json", "OnePiece_P_S_B_b.json"]


def test_cleared_hop_continues_at_once_not_after_bulk_gap(mgr, monkeypatch):
    """Game page challenged, auto-tap clears it: the card is opened right
    away by the same job, not requeued behind the 5-10 min bulk gap."""
    calls = []

    def fake_download(d, name, c, **kw):
        calls.append(name)
        return BLOCK_CHALLENGE if len(calls) == 1 else "success"
    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    monkeypatch.setattr(dm_module, "block_was_on_hop", lambda: True)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: None)
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: {"cf_auto_tap": False, "download_wait_min": 5,
                                           "download_wait_max": 10}.get(k, d))
    mgr.download_single_page("Card_Hop2")
    assert _wait(lambda: "Card_Hop2" in mgr.get_status()["finished"])
    assert calls == ["Card_Hop2.json", "Card_Hop2.json"]
    assert mgr.get_status()["failed"] == 0


def test_hop_blocked_again_and_again_goes_back_in_line(mgr, monkeypatch):
    calls = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: calls.append(name) or BLOCK_CHALLENGE)
    monkeypatch.setattr(dm_module, "block_was_on_hop", lambda: True)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: None)
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: False if k == "cf_auto_tap" else d)
    mgr.download_single_page("Card_Hop3")
    # first try + MAX_HOP_RETRIES continues, then requeued (and tried again)
    assert _wait(lambda: len(calls) >= 1 + dm_module.DownloadManager.MAX_HOP_RETRIES + 1)
    mgr.stop()



# --- rate limit (429 with Retry-After) ----------------------------------------

def _rate_limited(monkeypatch, results, retry=1):
    calls, pushes = [], []

    def fake_download(d, name, c, **kw):
        calls.append(name)
        return results[min(len(calls), len(results)) - 1]
    monkeypatch.setattr(dm_module, "download_page_with_selenium", fake_download)
    monkeypatch.setattr(dm_module, "detect_block", lambda d: BLOCK_DENIED)
    monkeypatch.setattr(dm_module, "last_retry_after", lambda: retry)
    monkeypatch.setattr(dm_module, "_push_notify", lambda *a, **kw: pushes.append(kw))
    vals = {"rate_limit_margin_min": 0, "cf_alert_sound": False}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    return calls, pushes, vals


def test_rate_limit_is_waited_out_then_continues_at_half_speed(mgr, monkeypatch):
    calls, pushes, _ = _rate_limited(monkeypatch, [BLOCK_DENIED, "success"])
    mgr.download_single_page("Card_R")
    assert _wait(lambda: "Card_R" in mgr.get_status()["finished"], timeout=10)
    assert len(calls) == 2                       # retried by itself, no Resume
    assert any(p.get("auto_resume_at") for p in pushes)


def test_second_rate_limit_in_a_run_waits_for_resume(mgr, monkeypatch):
    calls, _, _ = _rate_limited(monkeypatch, [BLOCK_DENIED, BLOCK_DENIED, "success"])
    mgr.download_single_page("Card_R2")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked", timeout=10)
    time_sleep(0.2)
    assert len(calls) == 2
    assert mgr.resume()["success"] is True
    assert _wait(lambda: "Card_R2" in mgr.get_status()["finished"])


def test_rate_limit_without_retry_after_waits_for_user(mgr, monkeypatch):
    calls, _, _ = _rate_limited(monkeypatch, [BLOCK_DENIED, "success"], retry=None)
    mgr.download_single_page("Card_R3")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    time_sleep(0.3)
    assert len(calls) == 1


def test_rate_limit_auto_wait_can_be_switched_off(mgr, monkeypatch):
    calls, _, vals = _rate_limited(monkeypatch, [BLOCK_DENIED, "success"])
    vals["rate_limit_auto_wait"] = False
    mgr.download_single_page("Card_R4")
    assert _wait(lambda: mgr.get_status()["status"] == "blocked")
    time_sleep(0.3)
    assert len(calls) == 1


def test_retry_after_read_from_last_429():
    import app.selenium_downloader as sd
    sd._retry_after = None
    sd._note_retry_after([{"status": 200, "response": {}},
                          {"status": 429, "response": {"retry-after": "900"}}])
    assert sd.last_retry_after() == 900
    sd._note_retry_after([{"status": 429, "response": {}}])
    assert sd.last_retry_after() is None


def test_session_gap_doubles_after_a_rate_limit(mgr, monkeypatch):
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: {"session_gap_min": 10, "session_gap_max": 10}.get(k, d))
    mgr._session_active, mgr._not_before = True, 0.0
    mgr._gap_factor = 2.0
    import time as _t
    mgr._schedule_next_bulk()
    assert 19 <= mgr._next_bulk_time - _t.time() <= 21


def test_relaxed_session_defaults():
    from app.config import DEFAULT_SETTINGS as D
    assert len(D["session_times"].split(",")) == 3
    assert D["session_gap_min"] >= 20 and D["rate_limit_auto_wait"] is True
