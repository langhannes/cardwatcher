"""
Automated CardMarket page downloader using undetected-chromedriver.
This bypasses Cloudflare detection better than PyAutoGUI.

Usage:
    python selenium_downloader.py              # Download all pages

To test with limited pages, modify the main call:
    download_all_pages(max_pages=5)           # Download only 5 pages

Features:
    - Automatic session recovery if browser is closed/crashes
    - Skips already-downloaded pages (checks downloads/ folder)
    - Progress tracking with visual countdown between pages
"""

import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
import time
import random
import os
from tqdm import tqdm
from app.watcherbase import watcherbase
from app import nav_log, request_budget
from app.config import PAGES_DIR, DOWNLOADS_DIR, IMAGES_DIR, get_setting


# Where a "minimized" browser is parked. A truly minimized (or fully covered)
# Chrome window is treated as hidden: timers are throttled and nothing renders,
# so Cloudflare's challenge never completes on its own and only resolves once
# the window comes to the foreground. Parking it off-screen, with occlusion
# detection and backgrounding turned off, keeps it out of the way while Chrome
# still treats it as a visible, live page.
OFFSCREEN_POS = (-3000, 0)
ONSCREEN_POS = (50, 50)

# Chrome flags that stop a background/occluded window from being throttled.
_NO_THROTTLE_ARGS = [
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-renderer-backgrounding',
    '--disable-features=CalculateNativeWinOcclusion',
]


def _profile_dir():
    """Persistent Chrome profile dir. Keeping it across runs keeps Cloudflare's
    cf_clearance cookie, so a solved challenge isn't asked again on every
    browser restart (the worker closes the browser after 30s idle)."""
    path = get_setting('browser_profile_dir') or os.path.join(
        os.path.expanduser("~"), ".cardwatcher_chrome_profile")
    os.makedirs(path, exist_ok=True)
    return path


def _orphaned_profile_pids(procs, live_pids, profile):
    """PIDs of Chrome *browser* processes on our profile whose parent is gone.

    procs: [{ProcessId, ParentProcessId, CommandLine}] for chrome.exe.
    Renderer/GPU helpers (``--type=``) die with their browser, so only the
    top process matters. A live parent means another CardWatcher instance
    owns that browser - never touch it.
    """
    want = os.path.normcase(os.path.normpath(profile))
    out = []
    for p in procs or []:
        cmd = p.get("CommandLine") or ""
        if "--type=" in cmd:
            continue
        low = os.path.normcase(cmd.replace('"', ''))
        idx = low.find("--user-data-dir=")
        if idx < 0:
            continue
        arg = low[idx + len("--user-data-dir="):].split(" --")[0].strip()
        if os.path.normcase(os.path.normpath(arg)) != want:
            continue
        if p.get("ParentProcessId") in live_pids:
            continue
        out.append(p["ProcessId"])
    return out


def _kill_orphaned_profile_chrome(profile):
    """Chrome allows one process per profile: a later launch hands off to the
    existing one (opening a blank window there) and exits, so chromedriver
    gets "cannot connect to chrome". An orphan is left behind when the app is
    killed without quitting its browser (restart, exe swap, crash). Clear it
    before launching. Windows only; any failure just skips the cleanup."""
    if os.name != "nt":
        return
    import json
    import subprocess
    ps = ("$c = @(Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          "Select-Object ProcessId,ParentProcessId,CommandLine); "
          "$p = @(Get-Process | ForEach-Object Id); "
          "@{procs=$c; pids=$p} | ConvertTo-Json -Depth 3 -Compress")
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(res.stdout or "{}")
        procs = data.get("procs") or []
        if isinstance(procs, dict):
            procs = [procs]
        orphans = _orphaned_profile_pids(procs, set(data.get("pids") or []), profile)
        for pid in orphans:
            print(f"  Closing orphaned browser on the profile (PID {pid})")
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if orphans:
            time.sleep(2)  # let Chrome release the profile lock
    except Exception as e:
        print(f"  Orphaned-browser check skipped: {e}")


def create_browser():
    """
    Create a new undetected Chrome browser instance.
    Uses settings for headless mode and minimized state.

    Returns:
        WebDriver: Chrome driver instance, or None if creation failed
    """
    print("Initializing Chrome browser...")
    try:
        options = uc.ChromeOptions()
        headless = get_setting('browser_headless', False)

        # Check settings for headless mode
        if headless:
            options.add_argument('--headless')
            print("  Running in headless mode")

        for arg in _NO_THROTTLE_ARGS:
            options.add_argument(arg)

        # Network events for the navigation log (headers actually sent)
        try:
            nav_log.enable(options)
        except Exception as e:
            print(f"  Navigation log unavailable: {e}")

        # Park off-screen instead of minimizing (see OFFSCREEN_POS)
        browser_minimized = get_setting('browser_minimized', True)
        if browser_minimized and not headless:
            options.add_argument(f'--window-position={OFFSCREEN_POS[0]},{OFFSCREEN_POS[1]}')
        options.add_argument('--window-size=1280,1000')

        profile = _profile_dir()
        print(f"  Using browser profile: {profile}")
        _kill_orphaned_profile_chrome(profile)

        # Detect installed Chrome version to avoid chromedriver mismatch
        version_main = None
        try:
            import subprocess
            result = subprocess.run(
                ['reg', 'query', r'HKEY_CURRENT_USER\Software\Google\Chrome\BLBeacon', '/v', 'version'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split('\n'):
                    if 'version' in line.lower():
                        ver = line.strip().split()[-1]
                        version_main = int(ver.split('.')[0])
                        print(f"  Detected Chrome version: {ver} (major: {version_main})")
                        break
        except Exception as e:
            print(f"  Could not detect Chrome version: {e}")

        kwargs = {'options': options, 'user_data_dir': profile}
        if version_main:
            kwargs['version_main'] = version_main
        driver = uc.Chrome(**kwargs)

        # Let the page believe it has focus even while parked in the background.
        try:
            driver.execute_cdp_cmd('Emulation.setFocusEmulationEnabled', {'enabled': True})
        except Exception:
            pass

        if browser_minimized and not headless:
            park_window(driver)
            print("[OK] Browser initialized (parked off-screen)\n")
        else:
            print("[OK] Browser initialized\n")

        return driver

    except Exception as e:
        print(f"[ERROR] Failed to initialize browser: {e}")
        return None


def park_window(driver):
    """Move the window off-screen (never minimize — that stalls Cloudflare).
    No-op unless the 'minimized' setting is on."""
    if not get_setting('browser_minimized', True) or get_setting('browser_headless', False):
        return
    try:
        driver.set_window_position(*OFFSCREEN_POS)
    except Exception:
        pass


def unminimize(driver):
    """If the user minimized the browser, restore it (and park it off-screen
    again when that setting is on). Minimized, Chrome stops drawing the page
    and throttles its scripts: Cloudflare's check stalls, and every call that
    waits for a frame (screenshots) hangs until the window comes back.
    Returns True if the window had to be restored."""
    try:
        win = driver.execute_cdp_cmd('Browser.getWindowForTarget', {})
        if (win.get('bounds') or {}).get('windowState') != 'minimized':
            return False
        driver.execute_cdp_cmd('Browser.setWindowBounds', {
            'windowId': win['windowId'], 'bounds': {'windowState': 'normal'}})
        park_window(driver)
        print("[INFO] Browser was minimized - restored it (minimized, Cloudflare stalls)")
        return True
    except Exception:
        return False


def bring_to_front(driver):
    """Show the window on-screen and focused so the user can solve a check."""
    try:
        driver.switch_to.window(driver.current_window_handle)
        # Selenium has no "raise window"; minimize + set rect (which restores)
        # makes Windows bring it to the foreground.
        driver.minimize_window()
        driver.set_window_rect(x=ONSCREEN_POS[0], y=ONSCREEN_POS[1], width=1280, height=1000)
    except Exception:
        pass


# Interstitial a human can clear (checkbox / "verify you are human").
_CHALLENGE_TITLES = ("just a moment", "einen moment", "nur einen moment", "attention required")
# Hard block / rate limit: nothing to tick, only time helps.
_DENIED_TITLES = ("access denied", "error 1015", "error 1020", "you are being rate limited",
                  "zugriff verweigert")

BLOCK_CHALLENGE = "challenge"
BLOCK_DENIED = "denied"
# CardMarket's own refusal: a near-blank page saying "please login and retry"
# instead of the product, for a logged-out visitor it doesn't trust. Like a
# hard block there is nothing to solve, and every further request looks worse.
BLOCK_LOGIN = "login"
BLOCK_KINDS = (BLOCK_CHALLENGE, BLOCK_DENIED, BLOCK_LOGIN)
_LOGIN_WALL_TEXT = ("please login and retry", "please log in and retry",
                    "bitte einloggen und erneut versuchen",
                    "bitte melde dich an und versuche es erneut")


def detect_block(driver):
    """What Cloudflare is showing instead of the page, from the DOM only.

    Returns None (real page / nothing blocking), BLOCK_CHALLENGE,
    BLOCK_DENIED or BLOCK_LOGIN. Never navigates or reloads — while blocked, every extra
    request counts against us.
    """
    try:
        title = (driver.title or "").lower()
        if any(t in title for t in _DENIED_TITLES):
            return BLOCK_DENIED
        if any(t in title for t in _CHALLENGE_TITLES):
            return BLOCK_CHALLENGE
        if driver.find_elements(By.CLASS_NAME, "table-body"):
            return None
        src = driver.page_source.lower()
        if "challenges.cloudflare.com" in src or "cf-turnstile" in src or "challenge-form" in src:
            return BLOCK_CHALLENGE
        if "cf-error-details" in src and ("1015" in src or "1020" in src):
            return BLOCK_DENIED
        if any(t in " ".join(src.split()) for t in _LOGIN_WALL_TEXT):
            return BLOCK_LOGIN
        return None
    except Exception:
        return None


# Fallback locator, from page script. On CardMarket's interstitial the
# Turnstile iframe sits in a CLOSED shadow root on an empty <div> next to the
# hidden response input, so page script can't see it. What it can see is the
# host's block-level wrapper: as wide as the content column (~896px) and as
# tall as the widget, with the widget drawn at its left edge. So that box's
# left/top are the widget's - all a tap offset needs - and only the height is
# checked (widget-tall, not a whole section).
_LOCATE_WIDGET_JS = r"""
const box = (el, via) => {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return (r.height >= 40 && r.height <= 120 && r.width >= 150)
    ? {x: r.left, y: r.top, w: r.width, h: r.height, via: via} : null;
};
let hit = box(document.querySelector('iframe[src*="challenges.cloudflare.com"]'), 'iframe');
if (hit) return hit;
let el = document.querySelector('input[name="cf-turnstile-response"]');
while (el && el !== document.body) {
  hit = box(el, 'response-input');
  if (hit) return hit;
  el = el.parentElement;
}
return null;
"""


def _widget_box_via_cdp(driver):
    """The Turnstile iframe's border box, found through the DevTools DOM
    domain, which (unlike page script) pierces closed shadow roots. Pure
    inspection: nothing is run inside the page."""
    doc = driver.execute_cdp_cmd('DOM.getDocument', {'depth': -1, 'pierce': True})
    stack = [doc.get('root') or {}]
    while stack:
        n = stack.pop()
        if n.get('nodeName') == 'IFRAME':
            a = n.get('attributes') or []
            attrs = dict(zip(a[0::2], a[1::2]))
            if ('challenges.cloudflare.com' in attrs.get('src', '')
                    or attrs.get('id', '').startswith('cf-chl-widget')):
                quad = driver.execute_cdp_cmd(
                    'DOM.getBoxModel', {'backendNodeId': n['backendNodeId']})['model']['border']
                xs, ys = quad[0::2], quad[1::2]
                w, h = max(xs) - min(xs), max(ys) - min(ys)
                if w > 0 and h > 0:
                    return {"x": min(xs), "y": min(ys), "w": w, "h": h, "via": "cdp-iframe"}
        for key in ('children', 'shadowRoots', 'pseudoElements'):
            stack.extend(n.get(key) or [])
        if n.get('contentDocument'):
            stack.append(n['contentDocument'])
    return None


def locate_challenge_widget(driver):
    """The checkbox widget's box as {x, y, w, h, via} in CSS pixels of the
    viewport (what Input.dispatchMouseEvent takes), or None if not found.
    x/y is the widget's top-left; w may be the wider wrapper's (see
    _LOCATE_WIDGET_JS), so tap offsets are taken from x/y only."""
    try:
        r = _widget_box_via_cdp(driver)
        if r:
            return r
    except Exception:
        pass
    try:
        r = driver.execute_script(_LOCATE_WIDGET_JS)
    except Exception:
        return None
    if not isinstance(r, dict) or not all(k in r for k in ("x", "y", "w", "h")):
        return None
    return r


def auto_clear_wait():
    """Seconds a fresh challenge gets to pass on its own before it counts as
    a block (setting cf_auto_clear_wait, 0-120). Deliberately not
    page_load_timeout, which also bounds the wait for the listings table."""
    try:
        return max(0.0, min(120.0, float(get_setting('cf_auto_clear_wait', 10))))
    except (TypeError, ValueError):
        return 10.0


def wait_for_auto_clear(driver, timeout):
    """Give a challenge `timeout` seconds to clear on its own (Cloudflare's
    non-interactive check often does). Polls the DOM only. Returns the block
    kind still showing, or None."""
    deadline = time.time() + timeout
    kind = detect_block(driver)
    while kind == BLOCK_CHALLENGE and time.time() < deadline:
        time.sleep(1)
        kind = detect_block(driver)
    return kind


def is_session_valid(driver):
    """
    Check if the browser session is still valid.

    Returns:
        bool: True if session is valid, False otherwise
    """
    if driver is None:
        return False
    try:
        # Try to access a simple property - this will fail if session is invalid
        _ = driver.current_url
        return True
    except (InvalidSessionIdException, WebDriverException):
        return False
    except Exception:
        return False


def get_already_downloaded():
    """
    Get list of page names that have already been downloaded in this session.
    Checks the downloads folder for .htm files.

    Returns:
        set: Set of page names (without .json extension) already downloaded
    """
    downloaded = set()
    try:
        for filename in os.listdir(DOWNLOADS_DIR):
            if filename.endswith(".htm"):
                # Extract page name from filename (format: counter_pagename.htm)
                parts = filename[:-4].split("_", 1)  # Remove .htm and split on first _
                if len(parts) > 1:
                    downloaded.add(parts[1])
    except Exception as e:
        print(f"[WARNING] Could not check downloads folder: {e}")
    return downloaded

HOME_URL = "https://www.cardmarket.com/en/"
_SITE = "https://www.cardmarket.com/"

# Set when the last download stopped at a block on a page passed on the way
# (homepage / set page), not on the card itself: once that clears, there is
# nothing to scrape, and the card has to be opened from there.
_block_on_hop = False


def block_was_on_hop():
    return _block_on_hop


def parent_url(url):
    """The page a card is browsed from: its set page for singles
    (/Products/Singles/<Set>), the category for sealed products."""
    return url.rstrip('/').rsplit('/', 1)[0]


def search_query(url):
    """What a person would type into CardMarket's search for this card: the
    product segment of the URL as words, card number included (OP14-112
    rejoined, as the URL slug splits it), without the version suffix (-V2):
    CardMarket writes that as "(V.2)" and the results list every version
    anyway. The card itself is then opened by its exact URL from there."""
    import re
    name = url.rstrip('/').rsplit('/', 1)[-1]
    name = re.sub(r'-V\d+$', '', name)
    words = []
    for w in (w for w in name.split('-') if w):
        if (words and w.isdigit() and any(c.isdigit() for c in words[-1])
                and any(c.isalpha() for c in words[-1])):
            words[-1] += "-" + w          # OP14 + 112 -> OP14-112
        else:
            words.append(w)
    return " ".join(words)


def display_name(page_name):
    """CardMarket's own name for the card, as stored on its page
    ("Boa Hancock (OP14-112) (V.3)"): what finds it best in the search."""
    import json
    try:
        with open(os.path.join(PAGES_DIR, page_name), encoding="utf-8") as f:
            return (json.load(f).get("card") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def search_url(url, query=None):
    """The search of the card's own game (taken from its URL, since the
    search only finds products of the game it is run in), or None if there
    is nothing to search for. /en/<Game>/Products/Search?searchString=...
    `query` is the display name; without one, words from the URL."""
    from urllib.parse import quote_plus
    q = (query or "").strip() or search_query(url)
    if not q:
        return None
    rest = url[len(_SITE):].split('/')          # en, Game, Products, ...
    if len(rest) < 3:
        return None
    return f"{_SITE}{rest[0]}/{rest[1]}/Products/Search?searchString={quote_plus(q)}"


def _same_page(a, b):
    return (a or "").split('?')[0].split('#')[0].rstrip('/') == b.split('?')[0].rstrip('/')


def _count_request():
    try:
        from app import challenge_log
        challenge_log.count_request()
    except Exception:
        pass


# How the current card was reached: [("get"|"follow", url)] (navigation log)
_nav_steps = []
# Retry-After (s) of the last page request, when it was a 429; else None
_retry_after = None


def last_retry_after():
    """Seconds CardMarket asked to wait on the last 429, or None."""
    return _retry_after


def refused_status(docs):
    """The HTTP status of the page the browser ended on, when CardMarket
    refused it (429, 5xx, or a 403 that is not a challenge), else None.
    Cloudflare's rate-limit and error pages don't always carry a title or
    text detect_block knows; the status code always tells."""
    if not docs:
        return None
    last = docs[-1]
    st = last.get("status")
    if st is None:
        return None
    if st == 429 or st >= 500:
        return st
    if st == 403 and not (last.get("response") or {}).get("cf-mitigated"):
        return st
    return None


def _note_retry_after(docs):
    global _retry_after
    for d in reversed(docs or []):
        if d.get("status") == 429:
            try:
                _retry_after = int((d.get("response") or {}).get("retry-after"))
            except (TypeError, ValueError):
                _retry_after = None
            return


def _follow(driver, url, timeout=30):
    """Open `url` from the page the browser is on, the way clicking a link
    does: the request carries that page as Referer and `Sec-Fetch-Site:
    same-origin`. A pasted/typed URL (driver.get) carries neither, and
    CardMarket rate-limits those. Waits until the new page has replaced the
    old one."""
    _nav_steps.append(("follow", url))
    # The old document carries a mark; the new one won't.
    driver.execute_script("window.__cwOld = true; window.location.href = arguments[0];", url)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.5)
        try:
            if driver.execute_script(
                    "return !window.__cwOld && document.readyState !== 'loading';"):
                return
        except WebDriverException:
            continue


def _hop(driver, url):
    """Visit a page on the way to a card. Returns a block kind or None."""
    global _block_on_hop
    print(f"Via: {url}")
    if (driver.current_url or "").startswith(_SITE):
        _follow(driver, url)
    else:
        _nav_steps.append(("get", url))
        driver.get(url)
    _count_request()
    time.sleep(random.uniform(2, 4))
    block = wait_for_auto_clear(driver, auto_clear_wait())
    if block:
        _block_on_hop = True
    return block


def game_url(url):
    """The game's start page, cardmarket.com/en/<Game>, for a card URL."""
    rest = url[len(_SITE):].split('/') if url.startswith(_SITE) else []
    return f"{_SITE}{rest[0]}/{rest[1]}" if len(rest) >= 2 else HOME_URL.rstrip('/')


def _game_of(url):
    rest = (url or "")[len(_SITE):].split('/') if (url or "").startswith(_SITE) else []
    return rest[1] if len(rest) >= 2 else None


def open_card(driver, url, query=None):
    """Get the browser onto a card's page. With navigate_in_site on, as a
    person browsing would. Per navigate_via:

    * "game" (default): on the game's pages, each card is opened as if
      picked from the header search's suggestions - the game's start page
      when not on CardMarket yet (the one direct visit) or when coming from
      another game, then the card, from whatever page of that game is open.
    * "search": the homepage first, then a search for the card's display
      name in its game, then the card from the results.
    * "set": the homepage first, then the card's set page when coming from
      another set, then the card.

    Returns a block kind if a page on the way was blocked, else None (the
    card is loading)."""
    if not get_setting('navigate_in_site', True):
        _nav_steps.append(("get", url))
        driver.get(url)
        return None
    mode = get_setting('navigate_via', 'game')
    cur = driver.current_url or ""
    if mode == 'game':
        if _game_of(cur) != _game_of(url):
            block = _hop(driver, game_url(url))   # direct only if off-site
            if block:
                return block
        _follow(driver, url)
        return None
    if not cur.startswith(_SITE):
        block = _hop(driver, HOME_URL)
        if block:
            return block
        cur = driver.current_url or ""
    via = None
    if mode == 'search':
        via = search_url(url, query)
    if via is None:                              # set page (or no search words)
        parent = parent_url(url)
        if cur.rstrip('/') != parent and parent_url(cur) != parent:
            via = parent
    if via:
        block = _hop(driver, via)
        if block:
            return block
        if _same_page(driver.current_url, url):
            return None      # the search went straight to the product
    _follow(driver, url)
    return None


def download_page_with_selenium(driver, page_name, counter, on_status=None):
    """
    Download a single CardMarket page using Selenium.

    Args:
        driver: Selenium WebDriver instance
        page_name: Name of the .json file (e.g., "Pokemon_Base-Set_Charizard.json")
        counter: Unique counter for naming the downloaded file
        on_status: unused, kept for callers

    Returns:
        str: "success", "failed", "invalid_session" (needs browser restart),
        or BLOCK_CHALLENGE / BLOCK_DENIED when Cloudflare is in the way. On a
        block the browser is left on the blocked page; once it clears,
        scrape_loaded_page() finishes the job without loading it again.
    """
    try:
        page_link = watcherbase.get_address_from_name(page_name)
        print(f"\n{'='*60}")
        print(f"Downloading: {page_name}")
        print(f"URL: {page_link}")
        print(f"{'='*60}")

        global _block_on_hop, _retry_after
        _block_on_hop = False
        _retry_after = None
        unminimize(driver)
        nav_log.discard(driver)
        del _nav_steps[:]

        # Navigate to the page (from a CardMarket page, see open_card)
        block = open_card(driver, page_link, display_name(page_name))
        if block:
            _note_retry_after(nav_log.write(driver, page_name, "open", _nav_steps, result=block))
            where = _nav_steps[-1][1] if _nav_steps else "?"
            print(f"[BLOCKED] Cloudflare {block} on {where} (before the card) - pausing")
            return block

        # Wait for initial page load (random delay to appear more human)
        initial_wait = random.uniform(3, 6)
        print(f"Waiting {initial_wait:.1f}s for page to load...")
        time.sleep(initial_wait)

        # Check for Cloudflare. Only the DOM is read from here on: no reload,
        # no retry — a blocked client that keeps requesting digs itself deeper.
        print("Checking for Cloudflare challenge...")
        block = wait_for_auto_clear(driver, auto_clear_wait())
        docs = nav_log.write(driver, page_name, "open", _nav_steps,
                             result=block or "loaded")
        _note_retry_after(docs)
        status = refused_status(docs)
        if status is not None:
            request_budget.note_refusal()
        if block is None and status is not None:
            print(f"[BLOCKED] CardMarket refused the page (HTTP {status}) - pausing")
            block = BLOCK_DENIED
        if block:
            print(f"[BLOCKED] Cloudflare {block} - pausing")
            return block

        return scrape_loaded_page(driver, page_name, counter)

    except InvalidSessionIdException as e:
        print(f"[ERROR] Browser session invalid - need to restart browser")
        return "invalid_session"

    except WebDriverException as e:
        if "invalid session id" in str(e).lower():
            print(f"[ERROR] Browser session invalid - need to restart browser")
            return "invalid_session"
        print(f"[ERROR] Error downloading {page_name}: {e}")
        return "failed"

    except Exception as e:
        print(f"[ERROR] Error downloading {page_name}: {e}")
        return "failed"


def scrape_loaded_page(driver, page_name, counter):
    """Save the CardMarket page the browser is already showing (after any
    Cloudflare check has cleared): load all listings, write the HTML, fetch
    the product image. Returns "success", "failed" or "invalid_session"."""
    status = refused_status(nav_log.write(driver, page_name, "after_clear"))
    if status is not None:
        request_budget.note_refusal()
        print(f"[ERROR] CardMarket refused the page after the check (HTTP {status})")
        return "failed"
    try:
        page_timeout = get_setting('page_load_timeout', 30)

        # Wait for the listings table to load
        print("Waiting for listings table...")
        try:
            WebDriverWait(driver, page_timeout // 2).until(
                EC.presence_of_element_located((By.CLASS_NAME, "table-body"))
            )
            print("[OK] Listings table loaded")
        except:
            print("[ERROR] Could not find listings table - page may have failed to load")
            return "failed"

        # Click "Show More" buttons to load all listings
        show_more_count = 0
        print("Looking for 'Show More' buttons...")
        while True:
            try:
                # Look for the "Show more articles" button
                # CardMarket uses various button formats, so we'll try multiple selectors
                show_more_button = None

                # Try to find button by text content
                buttons = driver.find_elements(By.TAG_NAME, "button")
                for button in buttons:
                    if "show more" in button.text.lower() or "mehr artikel" in button.text.lower():
                        show_more_button = button
                        break

                if not show_more_button:
                    print(f"[OK] No more 'Show More' buttons found (clicked {show_more_count} times)")
                    break

                # Scroll the button into view
                driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", show_more_button)
                time.sleep(random.uniform(0.5, 1.5))

                # Click the button
                driver.execute_script("arguments[0].click();", show_more_button)
                show_more_count += 1
                print(f"  Clicked 'Show More' button ({show_more_count} times)")

                # Wait for new listings to load (random delay)
                time.sleep(random.uniform(2, 4))

                # Safety limit to prevent infinite loops
                show_more_limit = get_setting('show_more_limit', 20)
                if show_more_count >= show_more_limit:
                    print(f"[WARNING] Reached safety limit of {show_more_limit} 'Show More' clicks")
                    break

            except Exception as e:
                print(f"[OK] Finished clicking 'Show More' buttons (clicked {show_more_count} times)")
                break

        # Get the full page HTML
        print("Saving page HTML...")
        html_content = driver.page_source

        # Save to downloads folder with counter prefix
        filename = f"{counter}_{page_name[:-5]}.htm"
        if not os.path.isdir(DOWNLOADS_DIR):
            os.mkdir(DOWNLOADS_DIR)
        filepath = os.path.join(DOWNLOADS_DIR, filename)

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(html_content)

        print(f"[OK] Saved to: {filepath}")

        # Save product image if not already present
        # Open image URL in a new tab (Cloudflare session carries over) and pull via CDP
        try:
            from bs4 import BeautifulSoup
            parsed = BeautifulSoup(html_content, "lxml")
            links = parsed.find_all('link')
            if links:
                canonical_name = watcherbase.get_name_from_address(links[0]['href'])
                image_dest = os.path.join(IMAGES_DIR, canonical_name + ".jpg")
                if not os.path.exists(image_dest):
                    card_slideshow = parsed.body.find('div', attrs={'class': 'card-slideshow'})
                    if card_slideshow:
                        image_url = card_slideshow.find_all('div', attrs={'class': 'slide'})[1].find('img')['src']
                    else:
                        image_url = parsed.body.find('section', attrs={'id': 'image'}).find('img')['src']

                    # Normalise to absolute URL
                    if image_url.startswith('//'):
                        image_url = 'https:' + image_url
                    elif image_url.startswith('/'):
                        image_url = 'https://www.cardmarket.com' + image_url

                    import requests
                    session = requests.Session()
                    # Pass all browser cookies (includes CloudFront signed cookies)
                    for cookie in driver.execute_cdp_cmd('Network.getAllCookies', {})['cookies']:
                        session.cookies.set(cookie['name'], cookie['value'])
                    headers = {
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                        'Referer': 'https://www.cardmarket.com/'
                    }
                    response = session.get(image_url, headers=headers, timeout=30)
                    response.raise_for_status()
                    with open(image_dest, 'wb') as f:
                        f.write(response.content)
                    print(f"[OK] Saved image to: {image_dest}")
        except Exception as e:
            print(f"[WARNING] Could not save image: {e}")

        return "success"

    except InvalidSessionIdException as e:
        print(f"[ERROR] Browser session invalid - need to restart browser")
        return "invalid_session"

    except WebDriverException as e:
        if "invalid session id" in str(e).lower():
            print(f"[ERROR] Browser session invalid - need to restart browser")
            return "invalid_session"
        print(f"[ERROR] Error downloading {page_name}: {e}")
        return "failed"

    except Exception as e:
        print(f"[ERROR] Error downloading {page_name}: {e}")
        return "failed"


def download_all_pages(max_pages=None):
    """
    Download all pages from the pages/ directory using Selenium.
    Uses rate limiting to avoid Cloudflare detection.
    Automatically recovers from browser crashes/closures.
    Skips pages that have already been downloaded.

    Args:
        max_pages: Maximum number of pages to download (default: None = all pages)
    """
    print("\n" + "="*60)
    print("CardMarket Selenium Downloader")
    print("="*60)
    if max_pages:
        print(f"Max pages to download: {max_pages}")
    else:
        print(f"Downloading all pages")
    print(f"Delay between pages: 5-10 minutes (randomized)")
    print(f"Session recovery: Enabled (will restart browser if closed)")
    print("="*60 + "\n")

    # Get list of pages to download (only from pages/, not archive/)
    try:
        page_files = [f for f in os.listdir(PAGES_DIR) if f.endswith(".json")]
        if max_pages:
            page_files = page_files[:max_pages]  # Limit if specified

        if not page_files:
            print("[ERROR] No .json files found in pages/ directory")
            return

        # Check which pages have already been downloaded
        already_downloaded = get_already_downloaded()
        pages_to_download = []
        skipped = 0

        for page in page_files:
            page_name_no_ext = page[:-5]  # Remove .json
            if page_name_no_ext in already_downloaded:
                skipped += 1
            else:
                pages_to_download.append(page)

        if skipped > 0:
            print(f"[INFO] Skipping {skipped} already-downloaded page(s)")

        if not pages_to_download:
            print("[OK] All pages have already been downloaded!")
            return

        print(f"Found {len(pages_to_download)} page(s) to download:\n")
        for i, page in enumerate(pages_to_download, 1):
            print(f"  {i}. {page}")
        print()

    except Exception as e:
        print(f"[ERROR] Error reading pages directory: {e}")
        return

    # Initialize the browser
    driver = create_browser()
    if driver is None:
        return

    # Download each page
    successful = 0
    failed = 0
    counter = len(already_downloaded)  # Start counter from existing downloads

    try:
        i = 0
        while i < len(pages_to_download):
            page_name = pages_to_download[i]
            print(f"\n[Page {i+1}/{len(pages_to_download)}]")

            # Check if session is still valid before attempting download
            if not is_session_valid(driver):
                print("\n[WARNING] Browser session is invalid - attempting to restart...")
                try:
                    driver.quit()
                except:
                    pass
                driver = create_browser()
                if driver is None:
                    print("[ERROR] Could not restart browser - stopping download")
                    break
                print("[OK] Browser restarted successfully - continuing download\n")

            result = download_page_with_selenium(driver, page_name, counter)

            if result in (BLOCK_DENIED, BLOCK_LOGIN):
                print("\n[BLOCKED] Access refused (%s) - stopping. Try again later." % result)
                break
            if result == BLOCK_CHALLENGE:
                # Pause everything until a human clears it; no reloads meanwhile.
                print("\n[BLOCKED] Cloudflare check - solve it in the Chrome window."
                      " Waiting (Ctrl+C to abort)...")
                bring_to_front(driver)
                while is_session_valid(driver) and detect_block(driver) == BLOCK_CHALLENGE:
                    time.sleep(2)
                if not is_session_valid(driver) or detect_block(driver):
                    print("[BLOCKED] Not cleared - stopping.")
                    break
                park_window(driver)
                result = scrape_loaded_page(driver, page_name, counter)

            if result == "success":
                successful += 1
                counter += 1
                i += 1  # Move to next page
            elif result == "invalid_session":
                # Don't increment i - we'll retry this page after restarting browser
                print("\n[WARNING] Session invalidated - will restart browser and retry...")
                try:
                    driver.quit()
                except:
                    pass
                driver = create_browser()
                if driver is None:
                    print("[ERROR] Could not restart browser - stopping download")
                    break
                print("[OK] Browser restarted - retrying current page...\n")
                continue  # Retry same page
            else:  # "failed"
                failed += 1
                counter += 1
                i += 1  # Move to next page even on failure

            # Wait between downloads (except after the last one)
            if i < len(pages_to_download):
                wait_min = get_setting('download_wait_min', 5)
                wait_max = get_setting('download_wait_max', 10)
                wait_minutes = random.uniform(wait_min, wait_max)
                wait_seconds = int(wait_minutes * 60)
                print(f"\n[TIMER] Waiting {wait_minutes:.1f} minutes before next download...")
                print(f"   (This helps avoid Cloudflare detection)\n")

                # Visual countdown with tqdm progress bar
                with tqdm(total=wait_seconds, desc="   Countdown", unit="s",
                         bar_format='{desc}: {bar} {percentage:3.0f}% | {remaining}',
                         ncols=80) as pbar:
                    # Update every second, counting down
                    for elapsed in range(wait_seconds):
                        time.sleep(1)
                        pbar.update(1)

                        # Calculate remaining time for display
                        remaining = wait_seconds - elapsed - 1
                        mins = remaining // 60
                        secs = remaining % 60

                        # Update the postfix to show remaining time
                        if mins > 0:
                            pbar.set_postfix_str(f"{mins}m {secs}s remaining")
                        else:
                            pbar.set_postfix_str(f"{secs}s remaining")

                print()

    except KeyboardInterrupt:
        print("\n\n[WARNING] Download interrupted by user")

    finally:
        # Close the browser (safely - it might already be closed)
        print("\nClosing browser...")
        try:
            if driver is not None:
                driver.quit()
        except:
            pass

        # Print summary
        print("\n" + "="*60)
        print("DOWNLOAD SUMMARY")
        print("="*60)
        print(f"Skipped (already downloaded): {skipped}")
        print(f"Successful: {successful}")
        print(f"Failed: {failed}")
        print(f"Total attempted: {successful + failed}")
        print("="*60)

        # Import all downloaded pages to avoid slow first load in Flask app
        if successful > 0:
            print("\nProcessing downloaded pages...")
            try:
                watcherbase.import_all_pages()
                print("[OK] All pages imported successfully")
            except Exception as e:
                print(f"[ERROR] Failed to import pages: {e}")


if __name__ == "__main__":
    # Download all pages (or specify max_pages=5 for testing)
    download_all_pages()
