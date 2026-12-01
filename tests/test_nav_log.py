"""Navigation log: page requests and their wire headers from Chrome's
performance log."""
import json

from app import nav_log

GAME = "https://www.cardmarket.com/en/Pokemon"
CARD = "https://www.cardmarket.com/en/Pokemon/Products/Singles/S/Zekrom"


def _ev(method, **params):
    return {"method": method, "params": params}


def _sent(rid, url, typ="Document", initiator="script", redirect=None):
    p = {"requestId": rid, "type": typ, "initiator": {"type": initiator},
         "request": {"url": url, "method": "GET", "headers": {"User-Agent": "UA"}}}
    if redirect:
        p["redirectResponse"] = redirect
    return _ev("Network.requestWillBeSent", **p)


def test_wire_headers_status_and_cookie_names_only():
    events = [
        _sent("1", CARD),
        _ev("Network.requestWillBeSentExtraInfo", requestId="1", headers={
            "Referer": GAME, "Sec-Fetch-Site": "same-origin",
            "Cookie": "cf_clearance=SECRET; PHPSESSID=ALSO"}),
        _ev("Network.responseReceived", requestId="1",
            response={"status": 200, "headers": {"Server": "cloudflare", "CF-RAY": "abc",
                                                 "Set-Cookie": "x=y"}}),
        _sent("2", "https://challenges.cloudflare.com/x", ),        # other host
        _sent("3", CARD + "/img.png", typ="Image"),                   # not a page
    ]
    docs = nav_log.documents(events)
    assert len(docs) == 1
    d = docs[0]
    assert d["status"] == 200 and d["initiator"] == "script"
    assert d["request"]["referer"] == GAME
    assert d["request"]["sec-fetch-site"] == "same-origin"
    assert d["request"]["cookie"] == "names: cf_clearance, PHPSESSID"
    assert "SECRET" not in json.dumps(docs)
    assert d["response"] == {"server": "cloudflare", "cf-ray": "abc"}


def test_redirect_chain_keeps_each_hop():
    events = [
        _sent("1", GAME + "/"),
        _ev("Network.requestWillBeSentExtraInfo", requestId="1", headers={"Sec-Fetch-Site": "none"}),
        _sent("1", GAME, redirect={"status": 301, "headers": {"Location": GAME}}),
        _ev("Network.requestWillBeSentExtraInfo", requestId="1", headers={"Sec-Fetch-Site": "none",
                                                                          "Sec-Fetch-User": "?1"}),
        _ev("Network.responseReceivedExtraInfo", requestId="1", statusCode=429,
            headers={"Retry-After": "0"}),
    ]
    docs = nav_log.documents(events)
    assert [d["status"] for d in docs] == [301, 429]
    assert docs[0]["response"]["location"] == GAME
    assert docs[1]["redirected_from"] == GAME + "/"
    assert docs[1]["request"]["sec-fetch-user"] == "?1"
    assert docs[1]["response"]["retry-after"] == "0"


class PerfDriver:
    def __init__(self, events):
        self.events = events

    def get_log(self, kind):
        assert kind == "performance"
        out = [{"message": json.dumps({"message": e})} for e in self.events]
        self.events = []
        return out


def test_write_appends_record_and_drains(_isolated_challenge_log, capsys):
    d = PerfDriver([_sent("1", CARD),
                    _ev("Network.responseReceived", requestId="1", response={"status": 429})])
    nav_log.write(d, "Pokemon_X", "open", [("follow", CARD)], result="login")
    assert "GET 429 " + CARD in capsys.readouterr().out
    rows = [json.loads(l) for l in (_isolated_challenge_log / "nav.jsonl").read_text().splitlines()]
    assert rows[0]["steps"] == [{"how": "follow", "url": CARD}]
    assert rows[0]["result"] == "login" and rows[0]["requests"][0]["status"] == 429
    # drained: nothing new, no steps -> nothing written
    assert nav_log.write(d, "Pokemon_X", "after_clear") == []
    assert len((_isolated_challenge_log / "nav.jsonl").read_text().splitlines()) == 1


def test_driver_without_performance_log_is_harmless(_isolated_challenge_log):
    class Plain:
        def get_log(self, kind):
            raise Exception("log type 'performance' not found")
    assert nav_log.write(Plain(), "P", "after_clear") == []
