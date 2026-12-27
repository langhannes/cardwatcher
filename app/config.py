import os
import sys
import json

# Detect if running as a PyInstaller executable
if getattr(sys, 'frozen', False):
    # Running as compiled executable
    _APP_ROOT = os.path.dirname(sys.executable)
    IS_FROZEN = True
else:
    # Running as a script
    _APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    IS_FROZEN = False

# Settings file location (in user's home directory for persistence)
SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".cardwatcher_settings.json")

# Default settings schema
DEFAULT_SETTINGS = {
    # Data directory (set via prompt on first run)
    "data_dir": None,
    "ledger_file": None,  # Path to the purchase/sale ledger JSON (default: ~/.cardwatcher_ledger.json)

    # Server settings
    "port": 5000,
    "auto_open_browser": True,
    "show_console": True,  # Show console/terminal window

    # Automation
    "auto_import_enabled": False,  # Run a daily full refresh on a timer (WP5)
    "last_auto_run": 0,            # Internal: when the last auto refresh was triggered
    "last_auto_finished": 0,       # Internal: when the last full refresh actually finished (WP8)
    # "sessions": a few dense browsing sessions a day, each covering a share of
    # the cards (oldest first). "daily": one full refresh a day, paced by
    # download_wait_min/max, which in practice runs around the clock.
    "refresh_mode": "sessions",
    # CardMarket answers 429 "Access denied" (Retry-After 900) at 10-15 pages
    # in 10 minutes. Tested combinations: PRESETS in app/request_budget.py.
    "session_times": "08:00, 11:30, 15:00",  # local start times, comma separated
    "session_jitter_min": 30,       # random +/- minutes on each start
    "session_gap_min": 90,          # s between cards within a session
    "session_gap_max": 150,
    "session_max_cards": 30,        # at most this many cards per session
    # Page requests (cards, game pages, reloads after a challenge) allowed per
    # rolling window; downloads wait for room. Kept under where CardMarket's
    # 429 fired (see app/request_budget.py). 0 = no cap for that window.
    "budget_per_10min": 6,
    "budget_per_hour": 30,
    "budget_per_6h": 70,
    "budget_per_day": 100,
    "budget_max_wait_min": 60,      # a run that would wait longer for room ends (30 lost
                                    # whole sessions to the rolling 24 h window)
    # After a refusal all caps drop to half, then three quarters, and are back
    # in full after this many days. 0 = off.
    "limit_backoff_days": 2,
    "max_consecutive_failures": 3,  # then the run stops (something is wrong)
    # On a 429 with Retry-After: wait that long plus this margin, then go on
    # at half speed (once per run; a second 429 waits for Resume as before).
    "rate_limit_auto_wait": True,
    "rate_limit_margin_min": 5,
    "last_session_key": "",         # Internal: last session slot run ("YYYY-MM-DD#i")
    # Reach each card from a CardMarket page (homepage, then its set page) the
    # way a click would, instead of opening its URL directly: CardMarket
    # rate-limits direct visits ("please login and retry", HTTP 429).
    "navigate_in_site": True,
    # "game": from the game's pages, as if picked from the search suggestions;
    # "search": from its search results; "set": from its set page
    "navigate_via": "game",

    # Download settings
    "download_wait_min": 5,       # Minimum wait between downloads (minutes)
    "download_wait_max": 10,      # Maximum wait between downloads (minutes)
    "page_load_timeout": 30,      # Cloudflare/page load timeout (seconds)
    "show_more_limit": 20,        # Max "Show More" button clicks
    "browser_headless": False,    # Run browser in headless mode
    "browser_minimized": True,    # Keep the browser out of the way (parked off-screen, not minimized)
    # Persistent Chrome profile so Cloudflare's clearance cookie survives browser
    # restarts; None = ~/.cardwatcher_chrome_profile.
    "browser_profile_dir": None,

    # Cloudflare challenges: replay a previous winning tap before alerting anyone
    "cf_auto_tap": True,
    "cf_auto_tap_min_solves": 11,   # winning taps on record before replaying any
    "cf_auto_tap_lookback": 200,    # how many recent challenges to draw them from
    "cf_auto_tap_attempts": 2,      # different solves tried before alerting you
    "cf_auto_clear_wait": 10,       # s after load for a challenge to pass on its own
    "cf_auto_tap_wait_min": 5,     # s, random wait before each replayed tap
    "cf_auto_tap_wait_max": 10,
    "cf_alert_sound": True,         # beep on this machine when a human is needed
    "cf_pause_after_block": 0,      # extra minutes before the next bulk download

    # Phone push when scraping is paused by Cloudflare (ntfy; off when empty)
    "ntfy_topic": "",
    "ntfy_server": "https://ntfy.sh",
    "app_public_url": "",  # e.g. http://<tailscale-name>:5000 — opened from the push

    # Display defaults
    "default_sort_by": "name",           # name, price, priceChange, percentChange, lowestPrice
    "default_sort_order": "asc",         # asc, desc
    "default_price_period": "last",      # last, 1w, 1m, 2m, 6m
    "default_price_type": "floor",       # available, sold, from, floor

    # Ledger defaults
    "default_condition": "NM",           # MT, NM, EX, GD, LP, PL, PO
}


def load_settings():
    """Load settings from file, merged with defaults."""
    settings = DEFAULT_SETTINGS.copy()
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                # Merge saved settings over defaults
                settings.update(saved)
        except (json.JSONDecodeError, IOError):
            pass
    return settings


def save_settings(settings):
    """Save settings to file."""
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


def get_setting(key, default=None):
    """Get a single setting value."""
    settings = load_settings()
    if default is None and key in DEFAULT_SETTINGS:
        default = DEFAULT_SETTINGS[key]
    return settings.get(key, default)


def set_setting(key, value):
    """Set a single setting value."""
    settings = load_settings()
    settings[key] = value
    save_settings(settings)


def get_data_dir():
    """Get the data directory from settings or return default."""
    data_dir = get_setting("data_dir")
    if data_dir and os.path.isdir(data_dir):
        return data_dir
    return None


def set_data_dir(path):
    """Set the data directory in settings."""
    set_setting("data_dir", path)


def get_default_data_dir():
    """Get the default data directory path."""
    return os.path.normpath(os.path.join(_APP_ROOT, "..", "cardwatcher-data"))


def prompt_for_data_dir():
    """Show a dialog to select the data directory. Returns the selected path or None."""
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox

        root = tk.Tk()
        root.withdraw()  # Hide the main window

        # Show info message
        messagebox.showinfo(
            "CardWatcher Setup",
            "Welcome to CardWatcher!\n\n"
            "Please select the location for your data directory.\n"
            "This is where card data and images will be stored."
        )

        # Get default path
        default_path = get_default_data_dir()
        initial_dir = os.path.dirname(default_path) if os.path.exists(os.path.dirname(default_path)) else os.path.expanduser("~")

        # Show folder selection dialog
        selected_dir = filedialog.askdirectory(
            title="Select CardWatcher Data Directory",
            initialdir=initial_dir
        )

        root.destroy()

        if selected_dir:
            return selected_dir
        return None
    except Exception as e:
        print(f"Error showing dialog: {e}")
        return None


def initialize_data_dir():
    """
    Initialize the data directory.
    If not configured, prompt user to select one.
    Returns the data directory path or None if cancelled.
    """
    data_dir = get_data_dir()

    if data_dir is None:
        # First run - prompt user
        data_dir = prompt_for_data_dir()

        if data_dir:
            set_data_dir(data_dir)
        else:
            # User cancelled - use default
            data_dir = get_default_data_dir()
            set_data_dir(data_dir)

    return data_dir


# Initialize DATA_DIR - will be set properly when initialize_data_dir() is called
DATA_DIR = get_data_dir() or get_default_data_dir()

PAGES_DIR = os.path.join(DATA_DIR, "pages")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
IMAGES_DIR = os.path.join(DATA_DIR, "images")
CHANGES_DIR = os.path.join(DATA_DIR, "changes")
DOWNLOADS_DIR = os.path.join(DATA_DIR, "downloads")
# Quarantine for downloaded .htm files that raised during import (WP2). Kept,
# not deleted, so a bad page can be inspected instead of silently lost.
FAILED_DIR = os.path.join(DOWNLOADS_DIR, "failed")
# Machine-specific diagnostics (Cloudflare tap log, see app/challenge_log.py).
# Self-gitignored: it lives in the data repo but is never synced.
CF_LOG_DIR = os.path.join(DATA_DIR, "logs")

# Ledger file (purchases and sales). Lives in the user's home directory, NOT in
# the data repo: sync pushes the data repo to GitHub with `git add -A`, and the
# ledger holds money, contacts and tracking numbers. Configurable via settings.
_DEFAULT_LEDGER_FILE = os.path.join(os.path.expanduser("~"), ".cardwatcher_ledger.json")
_saved_ledger = get_setting("ledger_file")
LEDGER_FILE = _saved_ledger if _saved_ledger else _DEFAULT_LEDGER_FILE


def update_paths(data_dir):
    """Update all path constants with a new data directory.
    Note: LEDGER_FILE is NOT updated - it stays in user's home directory."""
    global DATA_DIR, PAGES_DIR, ARCHIVE_DIR, IMAGES_DIR, CHANGES_DIR, DOWNLOADS_DIR, FAILED_DIR, CF_LOG_DIR
    DATA_DIR = data_dir
    PAGES_DIR = os.path.join(DATA_DIR, "pages")
    ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")
    IMAGES_DIR = os.path.join(DATA_DIR, "images")
    CHANGES_DIR = os.path.join(DATA_DIR, "changes")
    DOWNLOADS_DIR = os.path.join(DATA_DIR, "downloads")
    FAILED_DIR = os.path.join(DOWNLOADS_DIR, "failed")
    CF_LOG_DIR = os.path.join(DATA_DIR, "logs")
