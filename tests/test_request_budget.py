"""Request budget, refused-status detection and the failure stop."""
import time

import pytest

from app import request_budget as rb
from app import nav_log
import app.selenium_downloader as sd
import app.download_manager as dm_module
from tests.test_cloudflare_block import _end_worker


@pytest.fixture
def caps(monkeypatch):
    vals = {"budget_per_10min": 6, "budget_per_hour": 30, "budget_per_6h": 70,
            "budget_per_day": 100}
    monkeypatch.setattr(rb, "get_setting", lambda k, d=None: vals.get(k, d))
    return vals


def test_record_persists_and_counts_windows(caps):
    now = time.time()
    rb.record(3, when=now - 30)
    rb.record(2, when=now - 2 * 3600)
    u = rb.usage(now)
    assert u["budget_per_10min"] == (3, 6)
    assert u["budget_per_hour"] == (3, 30)
    assert u["budget_per_6h"] == (5, 70)
    assert u["budget_per_day"] == (5, 100)


def test_room_left_means_now(caps):
    now = time.time()
    rb.record(4, when=now - 60)
    assert rb.next_allowed(now) == (now, None)


def test_full_10min_window_waits_for_oldest_to_expire(caps):
    now = time.time()
    for i in range(6):
        rb.record(1, when=now - 500 + i * 10)       # 6 in the last 10 min
    at, why = rb.next_allowed(now)
    assert why == "budget_per_10min"
    # need 2: the two oldest (now-500, now-490) must leave -> now-490+600
    assert abs(at - (now + 110)) < 1


def test_day_cap_pushes_start_far_out(caps):
    now = time.time()
    rb.record(99, when=now - 20 * 3600)
    at, why = rb.next_allowed(now)
    assert why == "budget_per_day" and at > now + 3 * 3600


def test_zero_cap_disables_window(caps):
    caps["budget_per_10min"] = 0
    now = time.time()
    rb.record(10, when=now - 10)
    at, why = rb.next_allowed(now)
    assert why != "budget_per_10min"


def test_nav_log_write_counts_requests(_isolated_challenge_log):
    class D:
        def get_log(self, kind):
            raise Exception("no perf log")
    nav_log.write(D(), "P", "open", [("get", "u1"), ("follow", "u2")])
    assert rb.usage()["budget_per_day"][0] == 2


@pytest.mark.parametrize("doc,expected", [
    ({"status": 200, "response": {}}, None),
    ({"status": 429, "response": {}}, 429),
    ({"status": 503, "response": {}}, 503),
    ({"status": 403, "response": {"cf-mitigated": "challenge"}}, None),
    ({"status": 403, "response": {}}, 403),
    ({"status": None, "response": {}}, None),
])
def test_refused_status(doc, expected):
    assert sd.refused_status([{"status": 200, "response": {}}, doc]) == expected
    assert sd.refused_status([]) is None


def test_refused_page_is_a_block_even_with_unknown_text(monkeypatch):
    """12 Dec: 503/429 pages without a known title were scraped as 'failed'
    and the run carried on, one request a minute, for hours."""
    monkeypatch.setattr(sd, "open_card", lambda d, u, q=None: None)
    monkeypatch.setattr(sd, "wait_for_auto_clear", lambda d, t: None)
    monkeypatch.setattr(sd, "unminimize", lambda d: False)
    monkeypatch.setattr(sd.time, "sleep", lambda s: None)
    monkeypatch.setattr(sd.nav_log, "discard", lambda d: None)
    monkeypatch.setattr(sd.nav_log, "write",
                        lambda *a, **k: [{"status": 503, "response": {}}])
    scraped = []
    monkeypatch.setattr(sd, "scrape_loaded_page", lambda *a: scraped.append(1) or "success")
    monkeypatch.setattr(sd.watcherbase, "get_address_from_name",
                        lambda n: "https://www.cardmarket.com/en/Pokemon/Products/Singles/S/C")
    assert sd.download_page_with_selenium(object(), "Pokemon_X.json", 1) == sd.BLOCK_DENIED
    assert scraped == []


# --- manager ---------------------------------------------------------------

@pytest.fixture
def mgr(monkeypatch):
    m = object.__new__(dm_module.DownloadManager)
    m._initialized = False
    m.__init__()
    monkeypatch.setattr(dm_module, "create_browser", lambda: object())
    monkeypatch.setattr(dm_module, "is_session_valid", lambda d: True)
    monkeypatch.setattr(dm_module.watcherbase, "import_all_pages", lambda: {})
    monkeypatch.setattr(dm_module, "set_setting", lambda k, v: None)
    yield m
    _end_worker(m)


def _wait(pred, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _pages(tmp_path, monkeypatch, n):
    import os
    pages = tmp_path / "pages"
    pages.mkdir()
    for i in range(n):
        f = pages / ("Pokemon_P_S_A_%02d.json" % i)
        f.write_text("{}")
        os.utime(f, (1000 + i, 1000 + i))
    monkeypatch.setattr(dm_module, "PAGES_DIR", str(pages))
    monkeypatch.setattr(dm_module, "get_already_downloaded", lambda: set())


def test_session_capped_at_max_cards(mgr, monkeypatch, tmp_path):
    _pages(tmp_path, monkeypatch, 12)
    got = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: got.append(name) or "success")
    vals = {"session_gap_min": 0, "session_gap_max": 0, "session_max_cards": 4,
            "budget_per_10min": 0, "budget_per_hour": 0, "budget_per_6h": 0, "budget_per_day": 0}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(rb, "get_setting", lambda k, d=None: vals.get(k, d))
    mgr.start_session(2)                        # half would be 6
    assert _wait(lambda: len(got) == 4)
    time.sleep(0.3)
    assert len(got) == 4


def test_consecutive_failures_stop_the_run(mgr, monkeypatch, tmp_path):
    _pages(tmp_path, monkeypatch, 8)
    got = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: got.append(name) or "failed")
    vals = {"session_gap_min": 0, "session_gap_max": 0, "max_consecutive_failures": 3,
            "budget_per_10min": 0, "budget_per_hour": 0, "budget_per_6h": 0, "budget_per_day": 0}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(rb, "get_setting", lambda k, d=None: vals.get(k, d))
    mgr.start_session(2)                        # 4 cards queued
    assert _wait(lambda: len(got) >= 3)
    time.sleep(0.4)
    assert len(got) == 3
    assert "in a row failed" in mgr.get_status()["last_error"]


def test_budget_used_up_ends_the_run(mgr, monkeypatch, tmp_path):
    _pages(tmp_path, monkeypatch, 6)
    got = []
    monkeypatch.setattr(dm_module, "download_page_with_selenium",
                        lambda d, name, c, **kw: got.append(name) or "success")
    vals = {"session_gap_min": 0, "session_gap_max": 0}
    monkeypatch.setattr(dm_module, "get_setting", lambda k, d=None: vals.get(k, d))
    monkeypatch.setattr(dm_module.request_budget, "next_allowed",
                        lambda now=None, need=2: (time.time() + 5 * 3600, "budget_per_day"))
    mgr.start_session(2)
    assert _wait(lambda: "Request limit" in (mgr.get_status()["last_error"] or ""))
    assert got == []
    assert "per day" in mgr.get_status()["last_error"]


def test_longest_wait_is_a_setting(mgr, monkeypatch):
    monkeypatch.setattr(dm_module, "get_setting",
                        lambda k, d=None: {"budget_max_wait_min": 90}.get(k, d))
    assert mgr._max_budget_wait() == 90 * 60


# --- back-off after a refusal ----------------------------------------------

def test_refusal_lowers_the_caps_then_restores_them(caps):
    now = time.time()
    rb.note_refusal(now)
    day = 24 * 3600
    cap = lambda t: {k: c for k, _, c in rb.caps(t)}
    assert cap(now + 60) == {"budget_per_10min": 3, "budget_per_hour": 15,
                             "budget_per_6h": 35, "budget_per_day": 50}
    assert cap(now + 1.5 * day)["budget_per_day"] == 75
    assert cap(now + 2.1 * day)["budget_per_day"] == 100


def test_backoff_can_be_switched_off(caps):
    caps["limit_backoff_days"] = 0
    rb.note_refusal()
    assert rb.backoff() == (1.0, None)


def test_backoff_never_locks_a_card_out_or_raises_a_cap(caps):
    now = time.time()
    rb.note_refusal(now)
    caps.update(budget_per_10min=2, budget_per_hour=1, budget_per_6h=0)
    got = {k: c for k, _, c in rb.caps(now)}
    assert got["budget_per_10min"] == rb.PER_CARD
    assert got["budget_per_hour"] == 1
    assert "budget_per_6h" not in got
    assert rb.next_allowed(now) == (now, None)


def test_refused_page_starts_the_backoff(monkeypatch):
    test_refused_page_is_a_block_even_with_unknown_text(monkeypatch)
    assert rb.backoff()[0] == 0.5


def test_status_for_the_settings_page(caps):
    caps.update(rb.PRESETS["standard"])
    s = rb.status(tracked=258)
    assert s["cards_per_day"] == 90 and s["days_per_round"] == 2.9
    assert s["next_allowed_at"] is None and s["refusals_7d"] == 0
    rb.record(99)
    assert rb.status()["held_by"] is not None


def test_presets_only_set_known_settings_and_standard_is_the_default():
    from app.config import DEFAULT_SETTINGS
    for preset in rb.PRESETS.values():
        assert set(preset) <= set(DEFAULT_SETTINGS)
        assert 0 < preset["budget_per_10min"] <= 6
    assert all(DEFAULT_SETTINGS[k] == v for k, v in rb.PRESETS["standard"].items())
