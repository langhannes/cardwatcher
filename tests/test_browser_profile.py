"""Orphaned scraper Chrome detection: a browser left on our profile by a dead
app instance blocks every new launch ("cannot connect to chrome")."""
from app.selenium_downloader import _orphaned_profile_pids

PROFILE = r"C:\Users\u\.cardwatcher_chrome_profile"


def proc(pid, ppid, cmd):
    return {"ProcessId": pid, "ParentProcessId": ppid, "CommandLine": cmd}


def browser(pid, ppid, profile=PROFILE, extra=""):
    return proc(pid, ppid, '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" '
                           '--disable-renderer-backgrounding --user-data-dir=%s '
                           '--window-size=1280,1000%s' % (profile, extra))


def test_browser_with_dead_parent_is_orphan():
    assert _orphaned_profile_pids([browser(19088, 13752)], {1, 2}, PROFILE) == [19088]


def test_browser_with_live_parent_is_left_alone():
    # Another CardWatcher instance owns it.
    assert _orphaned_profile_pids([browser(19088, 13752)], {13752}, PROFILE) == []


def test_helpers_and_other_profiles_ignored():
    procs = [
        browser(1, 999, extra=" --type=renderer"),
        browser(2, 999, profile=r"C:\Users\u\AppData\Local\Google\Chrome\User Data"),
        proc(3, 999, '"chrome.exe" --no-user-data-dir-here'),
        browser(4, 999, profile=PROFILE + "_other"),
    ]
    assert _orphaned_profile_pids(procs, set(), PROFILE) == []


def test_quoted_and_case_insensitive_profile_path():
    p = proc(5, 999, '"chrome.exe" --user-data-dir="%s" --no-first-run' % PROFILE.upper())
    assert _orphaned_profile_pids([p], set(), PROFILE) == [5]


def _private_manager():
    from app.download_manager import DownloadManager
    m = object.__new__(DownloadManager)
    m._initialized = False
    m.__init__()
    return m


def test_shutdown_browser_quits_driver():
    m = _private_manager()
    quits = []
    m._driver = type("D", (), {"quit": lambda self: quits.append(1)})()
    m.shutdown_browser()
    assert quits == [1]


def test_shutdown_browser_does_not_hang_on_wedged_driver():
    import threading
    import time
    m = _private_manager()
    never = threading.Event()
    m._driver = type("D", (), {"quit": lambda self: never.wait(30)})()
    t0 = time.time()
    m.shutdown_browser(timeout=0.2)
    assert time.time() - t0 < 2
    never.set()


def test_missing_command_line_is_skipped():
    # Win32_Process hides CommandLine of processes we can't read.
    assert _orphaned_profile_pids([proc(6, 999, None)], set(), PROFILE) == []
