"""A job-board source that mostly does not answer is reported as failing, with the reason, instead of looking healthy because a few boards answered.
Found on the first live run: 161 of 168 Workable boards failed and the source still read 'empty'."""
import httpx
import pytest

from jobai import alerts, controlcenter, provenance, sourcing
from jobai.config import load_config
from jobai.provenance import board_verdict
from jobai.store import SqliteStore


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "h.sqlite"))


# --- the verdict ------------------------------------------------------------------------------------------------------------------------
def test_a_source_where_almost_every_board_is_refused_is_failing_and_says_why():
    ok, note = board_verdict({"ok": 7, "failed": 161, "kept": 0, "why": {"200": 7, "403": 150, "404": 11}})
    assert ok is False and "150 of 157 boards did not answer" in note and "403 x150" in note and "11 no longer exist" in note


def test_a_few_bad_boards_do_not_make_a_healthy_source_failing():
    assert board_verdict({"ok": 97, "failed": 3, "kept": 40, "why": {"200": 97, "500": 3}})[0] is True


def test_boards_that_no_longer_exist_are_not_the_source_failing():
    ok, note = board_verdict({"ok": 0, "failed": 30, "kept": 0, "why": {"404": 30}})
    assert ok is True and "30 no longer exist" in note


def test_gone_boards_do_not_hide_a_real_block():
    assert board_verdict({"ok": 5, "failed": 100, "kept": 0, "why": {"200": 5, "404": 40, "429": 60}})[0] is False        # 60 of 65 that should answer did not


def test_timeouts_and_connection_errors_are_counted_as_no_answer():
    ok, note = board_verdict({"ok": 2, "failed": 18, "kept": 0, "why": {"200": 2}})
    assert ok is False and "no answer x18" in note


def test_a_handful_of_boards_is_not_a_verdict_unless_none_answered():
    assert board_verdict({"ok": 1, "failed": 3, "kept": 0, "why": {"200": 1, "403": 3}})[0] is True                       # 4 boards: too few to judge
    assert board_verdict({"ok": 0, "failed": 3, "kept": 0, "why": {"403": 3}})[0] is False                              # but none answering is a failure


def test_callers_that_pass_no_reason_still_work():
    ok, note = board_verdict({"ok": 0, "failed": 4, "kept": 0})
    assert ok is False and "4 of 4 boards did not answer" in note


# --- recorded and alerted ---------------------------------------------------------------------------------------------------------------
def test_a_failing_source_is_recorded_with_its_reason_and_raises_an_alert_once(st):
    per = {"workable": {"ok": 7, "failed": 161, "kept": 0, "why": {"200": 7, "403": 161}}, "greenhouse": {"ok": 700, "failed": 20, "kept": 500, "why": {"200": 700, "500": 20}}}
    provenance.record_boards(st, per)
    h = st.get_setting("source_health")
    assert h["workable boards"]["consecutive_failures"] == 1 and "403 x161" in h["workable boards"]["last_error"]
    assert h["greenhouse boards"]["consecutive_failures"] == 0
    rows = [a for a in alerts.recent(st, 20) if a["code"] == "SOURCE_FAILED"]
    assert len(rows) == 1 and "workable boards" in rows[0]["text"] and "403" in rows[0]["text"]
    status = {s["name"]: s["status"] for s in controlcenter.sources_block(st, controlcenter.datetime.now(controlcenter.timezone.utc))["items"]}
    assert status == {"workable boards": "failing", "greenhouse boards": "ok"}


def test_the_alert_is_not_repeated_on_every_run(st):
    per = {"workable": {"ok": 7, "failed": 161, "kept": 0, "why": {"200": 7, "403": 161}}}
    for _ in range(2):
        provenance.record_boards(st, per)
    assert len([a for a in alerts.recent(st, 20) if a["code"] == "SOURCE_FAILED"]) == 1           # 1st and 3rd consecutive failures only


# --- the tally of what each API answered ---------------------------------------------------------------------------------------------------
def client_with(handler, tally):
    return httpx.Client(transport=httpx.MockTransport(handler), event_hooks={"response": [tally]}, follow_redirects=True)


def test_the_tally_counts_each_boards_status_by_ats_and_ignores_everything_else():
    def handler(req):
        if req.url.host == "apply.workable.com":
            return httpx.Response(403 if "bad" in req.url.path else 200, json={"jobs": []})
        if req.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(200, text="not a board api")
    t = sourcing.StatusTally()
    c = client_with(handler, t)
    for tok in ("a", "b", "bad1", "bad2", "bad3"):
        c.get(f"https://apply.workable.com/api/v1/widget/accounts/{tok}?details=true")
    c.get("https://boards-api.greenhouse.io/v1/boards/x/jobs")
    c.get("https://example.com/careers")                                                           # a company page, not a board API
    assert t.why("workable") == {"200": 2, "403": 3} and t.why("greenhouse") == {"200": 1} and t.why("lever") == {}


def test_a_redirect_is_not_counted_only_where_it_ends():
    def handler(req):
        if req.url.path.endswith("old"):
            return httpx.Response(301, headers={"location": "https://apply.workable.com/api/v1/widget/accounts/new?details=true"})
        return httpx.Response(200, json={"jobs": []})
    t = sourcing.StatusTally()
    client_with(handler, t).get("https://apply.workable.com/api/v1/widget/accounts/old")
    assert t.why("workable") == {"200": 1}


def test_the_tally_is_safe_across_threads():
    from concurrent.futures import ThreadPoolExecutor
    t = sourcing.StatusTally()
    c = client_with(lambda req: httpx.Response(200, json={"jobs": []}), t)
    with ThreadPoolExecutor(max_workers=12) as ex:
        list(ex.map(lambda i: c.get("https://apply.workable.com/api/v1/widget/accounts/x"), range(300)))
    assert t.why("workable") == {"200": 300}


# --- the whole run ------------------------------------------------------------------------------------------------------------------------
def test_run_sourcing_reports_a_blocked_ats_with_the_status_it_got_and_removes_its_hook(st, monkeypatch):
    def handler(req):
        if req.url.host == "apply.workable.com":
            return httpx.Response(403, text="blocked")
        if req.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(404)
    made = []
    real = httpx.Client

    def factory(*a, **k):
        c = real(*a, transport=httpx.MockTransport(handler), **{x: y for x, y in k.items() if x != "transport"})
        made.append(c)
        return c
    monkeypatch.setattr(sourcing.httpx, "Client", factory)
    monkeypatch.setattr(sourcing, "simplify_rows", lambda c: [])
    monkeypatch.setattr(sourcing, "fetch_speedy", lambda c: [])
    monkeypatch.setattr(sourcing, "load_targets", lambda p="": [{"name": f"W{i}", "ats": "workable", "token": f"w{i}"} for i in range(8)]
                        + [{"name": "G", "ats": "greenhouse", "token": "g"}])
    monkeypatch.setattr(sourcing.sponsors, "load", lambda: {})
    monkeypatch.setattr(sourcing.discover, "discover", lambda *a, **k: {})
    monkeypatch.setattr(sourcing, "backfill", lambda *a, **k: 0)
    sourcing.run_sourcing(st, load_config())
    h = st.get_setting("source_health")
    assert h["workable boards"]["consecutive_failures"] == 1 and "403 x8" in h["workable boards"]["last_error"]
    assert h["greenhouse boards"]["consecutive_failures"] == 0
    assert any(a["code"] == "SOURCE_FAILED" and "403" in a["text"] for a in alerts.recent(st, 20))
    assert all(c.event_hooks["response"] == [] for c in made)                                      # the tally is detached again
