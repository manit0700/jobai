"""Workable answered 429 to all 169 boards in one daily run. Its requests are now spaced, a 429 is waited out, and a host that keeps saying stop is left alone."""
import threading

from jobai import provenance, sourcing
from jobai.sourcing import HostThrottle


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body if body is not None else {}, headers or {}

    def json(self):
        return self._body


class Client:
    def __init__(self, *statuses, headers=None):
        self.statuses, self.headers, self.calls = list(statuses), headers or {}, []

    def get(self, url, **kw):
        self.calls.append(url)
        s = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return Resp(s, {"jobs": []}, self.headers)


class Clock:
    """A fake clock whose sleep advances it, so the tests take no real time."""
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s); self.t += s


def throttle(clock, **kw):
    return HostThrottle(gap=kw.pop("gap", 1.5), clock=clock.now, sleep=clock.sleep, **kw)


def test_requests_are_spaced_by_the_gap():
    c = Clock(); t = throttle(c); cl = Client(200)
    for _ in range(4):
        t.get(cl, "u")
    assert len(cl.calls) == 4 and abs(c.t - 4.5) < 1e-9          # first is immediate, three gaps of 1.5 s


def test_a_429_is_retried_and_the_answer_returned():
    c = Clock(); t = throttle(c); cl = Client(429, 429, 200)
    r = t.get(cl, "u")
    assert r.status_code == 200 and len(cl.calls) == 3 and not t.open
    assert c.t >= 5 + 10                                           # waited the growing backoff, not a burst


def test_retry_after_is_honoured_and_capped():
    c = Clock(); t = throttle(c, max_wait=30); cl = Client(429, 200, headers={"Retry-After": "12"})
    t.get(cl, "u")
    assert c.t >= 12
    c2 = Clock(); t2 = throttle(c2, max_wait=30); cl2 = Client(429, 200, headers={"Retry-After": "9999"})
    t2.get(cl2, "u")
    assert 30 <= c2.t < 40                                         # capped at max_wait (plus at most one gap)


def test_a_bad_retry_after_falls_back_to_backoff():
    c = Clock(); t = throttle(c); t.get(Client(429, 200, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), "u")
    assert c.t >= 5


def test_retries_are_bounded_and_the_429_is_returned():
    c = Clock(); t = throttle(c, retries=3); cl = Client(429)
    r = t.get(cl, "u")
    assert r.status_code == 429 and len(cl.calls) == 4


def test_after_several_refusals_in_a_row_the_host_is_left_alone():
    c = Clock(); t = throttle(c, retries=0, trip_after=3); cl = Client(429)
    for _ in range(3):
        assert t.get(cl, "u").status_code == 429
    assert t.open
    n = len(cl.calls)
    assert t.get(cl, "u") is None and t.get(cl, "u") is None
    assert len(cl.calls) == n and t.skipped == 2                  # no further request was sent


def test_a_success_resets_the_streak():
    c = Clock(); t = throttle(c, retries=0, trip_after=3); cl = Client(429, 429, 200, 429, 429)
    for _ in range(5):
        t.get(cl, "u")
    assert not t.open


def test_reset_reopens_for_the_next_run():
    c = Clock(); t = throttle(c, retries=0, trip_after=1); t.get(Client(429), "u")
    assert t.open
    t.reset()
    assert not t.open and t.skipped == 0 and t.get(Client(200), "u").status_code == 200


def test_network_errors_are_not_swallowed_here():
    class Boom:
        def get(self, url, **kw):
            raise ValueError("down")
    try:
        throttle(Clock()).get(Boom(), "u")
    except ValueError:
        return
    raise AssertionError("expected the error to propagate to crawl_board, which records the board as failed")


def test_concurrent_callers_share_the_pace():
    c = Clock(); t = throttle(c); cl = Client(200)
    ths = [threading.Thread(target=lambda: t.get(cl, "u")) for _ in range(6)]
    [x.start() for x in ths]; [x.join() for x in ths]
    assert len(cl.calls) == 6 and abs(c.t - 7.5) < 1e-9           # six requests in 5 gaps, however the threads interleaved


def test_only_workable_is_throttled(monkeypatch):
    assert set(sourcing.THROTTLES) == {"workable"}
    cl = Client(200)
    assert sourcing.throttled_get(cl, "greenhouse", "u").status_code == 200


def test_crawl_board_uses_the_throttle_and_a_stopped_host_is_a_failed_board_not_an_empty_one(monkeypatch):
    c = Clock()
    monkeypatch.setitem(sourcing.THROTTLES, "workable", throttle(c, retries=0, trip_after=1))
    cl = Client(429)
    kept, ok, listed = sourcing.crawl_board(cl, "workable", "acme", "Acme")
    assert (kept, ok, listed) == ([], False, []) and len(cl.calls) == 1
    kept, ok, listed = sourcing.crawl_board(cl, "workable", "other", "Other")      # throttle now open
    assert (kept, ok, listed) == ([], False, []) and len(cl.calls) == 1


def test_skipped_boards_are_reported_with_their_reason():
    ok, note = provenance.board_verdict({"ok": 0, "failed": 169, "kept": 0, "why": {"429": 8, "skipped after repeated 429": 161}})
    assert not ok and "skipped after repeated 429 x161" in note and "429 x8" in note
