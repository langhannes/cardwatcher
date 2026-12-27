"""Navigation log: every CardMarket page the scraper loads, with the headers
the browser actually sent and what came back.

CardMarket answers some requests with a 429 "please login and retry" page,
and which ones depends on how the browser got there (Referer and
Sec-Fetch-Site in particular). The console only says which pages were
visited; this log shows the request itself, read from Chrome's own network
events (the performance log), so it records the headers sent on the wire,
including the Sec-Fetch-* ones a page script can't see.

One JSON line per card in ``logs/nav.jsonl`` (next to the Cloudflare log,
never synced). Cookie values are never written, only the cookie names.
"""
import json
import os
from datetime import datetime

from app import challenge_log, request_budget

LOG_FILE = "nav.jsonl"
MAX_BYTES = 5 * 1024 * 1024        # then rotated to nav.1.jsonl (one old file kept)

_SITE_HOST = "www.cardmarket.com"
# Response headers worth keeping; the rest is noise for this purpose.
_RESPONSE_KEEP = ("server", "cf-ray", "cf-mitigated", "cf-cache-status", "retry-after",
                  "location", "content-type")


def enable(options):
    """Turn on Chrome's network events in the performance log. Call on the
    ChromeOptions before the browser starts."""
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    options.add_experimental_option("perfLoggingPrefs",
                                    {"enableNetwork": True, "enablePage": False})


def _drain(driver):
    """All performance-log events since the last call (reading clears them)."""
    try:
        entries = driver.get_log("performance")
    except Exception:
        return []
    out = []
    for e in entries:
        try:
            out.append(json.loads(e["message"])["message"])
        except Exception:
            continue
    return out


def discard(driver):
    """Forget everything logged so far (call before starting a new card)."""
    _drain(driver)


def _headers(h):
    """Lower-cased headers, cookie values replaced by the cookie names."""
    out = {}
    for k, v in (h or {}).items():
        k = k.lower()
        if k == "cookie":
            names = [c.split("=", 1)[0].strip() for c in str(v).split(";") if c.strip()]
            out["cookie"] = "names: " + ", ".join(names)
        else:
            out[k] = v
    return out


def _keep_response(h):
    h = {k.lower(): v for k, v in (h or {}).items()}
    return {k: h[k] for k in _RESPONSE_KEEP if k in h}


def documents(events):
    """The top-level CardMarket page requests among `events`, in order:
    [{url, method, initiator, status, request, response, redirected_from}]."""
    docs, extra_req, extra_resp = [], {}, {}
    last = {}                                 # requestId -> its latest hop
    for m in events:
        method, p = m.get("method"), m.get("params") or {}
        rid = p.get("requestId")
        if method == "Network.requestWillBeSent":
            req = p.get("request") or {}
            url = req.get("url", "")
            if p.get("type") != "Document" or url.split("/")[2:3] != [_SITE_HOST]:
                continue
            prev = last.get(rid)
            if prev is not None and p.get("redirectResponse"):
                r = p["redirectResponse"]
                prev["status"] = r.get("status")
                prev["response"] = _keep_response(r.get("headers"))
            d = {"url": url, "method": req.get("method"),
                 "initiator": (p.get("initiator") or {}).get("type"),
                 "status": None, "request": _headers(req.get("headers")),
                 "response": {}, "_rid": rid}
            if prev is not None:
                d["redirected_from"] = prev["url"]
            docs.append(d)
            last[rid] = d
        elif method == "Network.requestWillBeSentExtraInfo":
            extra_req.setdefault(rid, []).append(p.get("headers"))
        elif method == "Network.responseReceived":
            d = last.get(rid)
            if d is not None:
                r = p.get("response") or {}
                d["status"] = r.get("status")
                d["response"] = _keep_response(r.get("headers"))
        elif method == "Network.responseReceivedExtraInfo":
            extra_resp[rid] = p
    # The wire headers (Referer, Sec-Fetch-*, Cookie) only arrive in the
    # ExtraInfo events: one per hop of a redirect chain, in order.
    for rid, hdrs in extra_req.items():
        hops = [d for d in docs if d["_rid"] == rid]
        for d, h in zip(hops, hdrs):
            d["request"].update(_headers(h))
    for rid, p in extra_resp.items():
        d = last.get(rid)
        if d is not None:
            if d["status"] is None:
                d["status"] = p.get("statusCode")
            for k, v in _keep_response(p.get("headers")).items():
                d["response"].setdefault(k, v)
    for d in docs:
        del d["_rid"]
    return docs


def summary(doc):
    """One console line for a page request."""
    h = doc["request"]
    return ("  %s %s %s | via %s, referer %s, sec-fetch-site %s, sec-fetch-user %s"
            % (doc["method"], doc["status"], doc["url"], doc["initiator"],
               h.get("referer", "-"), h.get("sec-fetch-site", "-"),
               h.get("sec-fetch-user", "-")))


def log_path():
    return os.path.join(challenge_log.log_dir(), LOG_FILE)


def write(driver, page, stage, steps=None, result=None):
    """Read the page requests made since the last call, print one line each
    and append a record. `steps`: how the scraper moved, [(how, url)]."""
    docs = documents(_drain(driver))
    for d in docs:
        print(summary(d))
    # Without the performance log (docs empty), count the moves we made.
    request_budget.record(len(docs) if docs else len(steps or []))
    if not docs and not steps:
        return docs
    entry = {"ts": datetime.now().isoformat(timespec="milliseconds"), "page": page,
             "stage": stage, "steps": [{"how": h, "url": u} for h, u in (steps or [])],
             "requests": docs}
    if result is not None:
        entry["result"] = result
    try:
        with challenge_log._lock:
            challenge_log._ensure_dir()
            path = log_path()
            if os.path.exists(path) and os.path.getsize(path) > MAX_BYTES:
                os.replace(path, path[:-len(".jsonl")] + ".1.jsonl")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"[WARNING] Navigation log write failed: {e}")
    return docs
