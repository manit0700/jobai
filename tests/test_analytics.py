"""Analytics summary (/api/analytics/summary): every funnel count on a fictional dataset, uncertain/unresolved precedence, nothing invented on an
empty or failing store, the API through register(), consistency with /api/summary's funnel and state_model, and one pass for 10k jobs."""
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from jobai import analytics, pilot, pipeline_pick, state_model, strategist, unresolved
from jobai.dashboard import analytics_api
from jobai.store import SqliteStore

NOW = datetime.now(timezone.utc).isoformat(timespec="seconds")
OLD = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
CFG = SimpleNamespace(daily_cap=5, auto_submit=False, deadline=date.today() + timedelta(days=30), start_date=date.today() - timedelta(days=30),
                      target_interviews=10, sprint_set=True)
UNRESOLVED_ID = "un1"


def j(jid, status, ats="greenhouse", **kw):
    return {"id": jid, "company": f"Example Co {jid}", "title": "Software Engineer", "status": status, "ats": ats,
            "url": f"https://jobs.example.com/{jid}", **kw}


def dataset():
    return [
        j("d1", "Not applied"),                                                                   # discovered only
        j("f1", "Skipped", skip_reasons=["title not relevant"]),                                  # filtered out
        j("q1", "Not applied", has_jd=True),                                                      # qualified
        j("r1", "Ready to Submit", has_jd=True, approved=True),                                   # ready (approved)
        j("r2", "Ready to Submit", ats="lever", has_jd=True),                                     # ready (form prepared, approval pending)
        j("a1", "Applied", confirmed_at=OLD, applied_at=OLD),                                     # confirmed by a receipt
        j("a2", "Applied", ats="lever", confirmation={"kind": "page", "form_gone": True}, applied_at=OLD),   # confirmed by the page
        j("a3", "Applied", ats="lever", confirmation={"kind": "page", "form_gone": False}, applied_at=OLD),  # page with the form still there: not a receipt
        j("a4", "Applied", ats="workday", human_attested=True, applied_at=NOW),                   # the owner's word only: unconfirmed; applied today
        j("a5", "Applied", applied_at=OLD),                                                       # no reply for 40 days: still Applied, NOT rejected
        j("u1", "Held", last_reason="submit clicked but no confirmation seen", attempt_at=NOW,    # Submit pressed: uncertain, not held
          hold={"code": "SUBMIT_UNCONFIRMED", "title": "Check manually"}),
        j("u2", "Applied", ats="workday", last_code="SUBMIT_UNCONFIRMED", applied_at=OLD),        # Applied with no confirmation seen: uncertain
        j(UNRESOLVED_ID, "Applied", confirmed_at=OLD, applied_at=OLD),                            # on the owner's unresolved list: outranks the receipt
        j("s1", "Ready to Submit", submit_claim={"at": NOW, "by": "run", "token": "t"}),           # an attempt in flight
        j("h1", "Held", hold={"code": "MISSING_REQUIRED_ANSWER", "title": "Needs an answer"}),    # held for the owner
        j("h2", "Held", ats=None, hold={"code": "CAPTCHA_PRESENT", "title": "CAPTCHA"}),           # verification required (pre-submit): held
        j("i1", "OA / Assessment", applied_at=OLD),                                               # interview (OA)
        j("i2", "Phone Screen", ats="lever", confirmed_at=OLD, applied_at=OLD),                   # interview, confirmed
        j("o1", "Offer", applied_at=OLD),                                                         # offer
        j("x1", "Rejected", applied_at=OLD),                                                      # rejected
        j("g1", "Ghosted", applied_at=OLD),                                                       # silence: ghosted, not rejected
        j("w1", "Withdrawn"),                                                                     # withdrawn: not submitted
    ]


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset({UNRESOLVED_ID}), frozenset()))
    s = SqliteStore(str(tmp_path / "a.sqlite"))
    for job in dataset():
        s.put_job(job)
    return s


@pytest.fixture
def empty(tmp_path, monkeypatch):
    monkeypatch.setattr(unresolved, "_load", lambda: (frozenset(), frozenset()))
    return SqliteStore(str(tmp_path / "e.sqlite"))


def test_every_funnel_count_on_the_fictional_dataset(st):
    out = analytics.summary(st, CFG)
    assert out["errors"] == []
    assert out["funnel"] == {
        "discovered": 22, "qualified": 20, "ready": 2, "submitted": 10, "confirmed": 3, "unconfirmed": 7, "uncertain": 3, "held": 2,
        "interview": 3, "offer": 1, "rejected": 1, "unresolved": 1, "submitting": 1, "oa": 1, "ghosted": 1, "withdrawn": 1, "filtered_out": 1,
        "position_closed": 0}
    f = out["funnel"]
    assert f["confirmed"] + f["unconfirmed"] == f["submitted"]


def test_missing_responses_are_not_rejections_and_ghosted_stays_apart(st):
    f = analytics.summary(st, CFG)["funnel"]
    assert f["rejected"] == 1 and f["ghosted"] == 1                    # a5 (40 days, no reply) is in neither
    assert analytics.buckets(st.get_job("a5"), state_model.derive(st.get_job("a5"))["state"]) == ["discovered", "qualified", "submitted", "unconfirmed"]


def test_unresolved_outranks_a_receipt_and_uncertain_outranks_held_and_applied(st):
    for jid, state, keys_in, keys_out in [
        (UNRESOLVED_ID, state_model.UNRESOLVED, {"uncertain", "unresolved"}, {"submitted", "confirmed"}),
        ("u1", state_model.UNCERTAIN, {"uncertain"}, {"held", "submitted", "unresolved"}),
        ("u2", state_model.UNCERTAIN, {"uncertain"}, {"submitted", "unconfirmed"}),
        ("h2", state_model.VERIFICATION_REQUIRED, {"held"}, {"uncertain"}),
    ]:
        job = st.get_job(jid)
        s = state_model.derive(job)["state"]
        keys = set(analytics.buckets(job, s))
        assert s == state and keys_in <= keys and not keys & keys_out, jid


def test_the_owner_resolving_an_unresolved_record_lets_its_receipt_count(st):
    st.put_job({**st.get_job(UNRESOLVED_ID), "owner_checked": {"outcome": "submitted"}})
    f = analytics.summary(st, CFG)["funnel"]
    assert f["unresolved"] == 0 and f["uncertain"] == 2 and f["confirmed"] == 4 and f["submitted"] == 11


def test_by_ats_counts(st):
    b = analytics.summary(st, CFG)["by_ats"]
    assert b == {"greenhouse": {"submitted": 6, "confirmed": 1, "held": 1, "uncertain": 2},
                 "lever": {"submitted": 3, "confirmed": 2, "held": 0, "uncertain": 0},
                 "unknown": {"submitted": 0, "confirmed": 0, "held": 1, "uncertain": 0},
                 "workday": {"submitted": 1, "confirmed": 0, "held": 0, "uncertain": 1}}
    assert sum(v["submitted"] for v in b.values()) == analytics.summary(st, CFG)["funnel"]["submitted"]


def test_states_are_state_model_state_counts_and_limits_match_the_enforced_numbers(st):
    out = analytics.summary(st, CFG)
    assert out["states"] == state_model.state_counts(st, CFG.auto_submit)
    lim = out["limits"]
    assert lim["daily_cap"] == 5 and lim["pilot"] is None and lim["total_limit"] is None
    assert lim["used_today"] == pipeline_pick.cap_used_today(st) == 2                 # a4 applied today + u1's attempt today
    assert lim["used_total"] == out["funnel"]["submitted"] + out["funnel"]["uncertain"] == 13
    assert out["generated_at"] and datetime.fromisoformat(out["generated_at"])


def test_an_active_pilot_sets_the_cap_total_and_its_block(st):
    pilot.start(st, "owner", allowed_ats=["greenhouse"], daily_cap=3, total_limit=10)
    lim = analytics.summary(st, CFG)["limits"]
    p = lim["pilot"]
    assert lim["daily_cap"] == 3 and lim["total_limit"] == 10 and lim["used_total"] == pilot.used(st) == p["used"]
    assert p["remaining"] == pilot.remaining(st) and p["daily_room"] == pilot.daily_room(st, 5, lim["used_today"])
    assert p["allowed_ats"] == ["greenhouse"] and p["active"] is True


def test_an_empty_store_invents_nothing(empty):
    out = analytics.summary(empty, CFG)
    assert out["errors"] == [] and out["by_ats"] == {}
    assert set(out["funnel"]) == set(analytics.FUNNEL_KEYS) and not any(out["funnel"].values())
    assert out["states"] == {"counts": dict.fromkeys(state_model.STATES, 0), "blocking": 0, "total": 0}
    assert out["limits"] == {"daily_cap": 5, "used_today": 0, "total_limit": None, "used_total": 0, "pilot": None}


class BrokenStore:
    def list_jobs(self, *a, **k):
        raise OSError("database is locked")

    def get_setting(self, key, default=None):
        return default


def test_a_failing_store_leaves_its_sections_null_and_names_them():
    out = analytics.summary(BrokenStore(), CFG)
    assert out["funnel"] is None and out["by_ats"] is None and out["states"] is None
    named = {(e["section"], e["source"]) for e in out["errors"]}
    assert {("funnel", "store.list_jobs"), ("by_ats", "store.list_jobs"), ("states", "store.list_jobs"),
            ("limits.used_today", "store.list_jobs")} <= named
    lim = out["limits"]
    assert lim["daily_cap"] == 5 and lim["used_today"] is None and lim["used_total"] is None   # the cap is config, not a guess


def test_an_unreadable_record_nulls_the_derived_sections_rather_than_undercounting(st):
    st.put_job(j("bad", "Held", hold="not-a-dict"))
    out = analytics.summary(st, CFG)
    assert out["funnel"] is None and out["by_ats"] is None and out["states"] is None
    assert any(e["source"] == "state_model.derive" and "bad" in e["error"] for e in out["errors"])
    with pytest.raises(ValueError):
        analytics.funnel_counts(st.list_jobs())


def test_failing_pilot_settings_are_named(empty, monkeypatch):
    monkeypatch.setattr(pilot, "get", lambda store: (_ for _ in ()).throw(RuntimeError("settings unreadable")))
    out = analytics.summary(empty, CFG)
    assert out["limits"]["daily_cap"] is None and out["limits"]["pilot"] is None and out["funnel"] is not None
    assert {"limits.daily_cap", "limits.pilot"} <= {e["section"] for e in out["errors"]}


def test_summary_funnel_matches_analytics(st):
    a = analytics.summary(st, CFG)["funnel"]
    f = strategist.funnel(st, CFG)
    assert f["applied"] == a["submitted"] and f["offers"] == a["offer"] and f["rejected"] == a["rejected"] and f["oa"] == a["oa"]
    assert f["interviews"] == a["interview"] - a["oa"] == 2 and f["responded"] == a["interview"] + a["rejected"] == 4
    assert f["response_rate"] == round(100 * 4 / 10, 1)
    assert f["held"] == 3 and f["ready"] == 3                       # raw status queues: u1 is Held by status, s1 is Ready to Submit by status


# --- the API ----------------------------------------------------------------------------------------------------------------------------------
def _app(get_store):
    app = FastAPI()

    def authed(request: Request):
        if request.headers.get("x-test-login") != "yes":
            raise HTTPException(401)

    analytics_api.register(app, get_store, authed, CFG)
    return TestClient(app)


def test_api_needs_the_login_and_serves_the_contract(st):
    c = _app(lambda: st)
    assert c.get("/api/analytics/summary").status_code == 401
    r = c.get("/api/analytics/summary", headers={"x-test-login": "yes"})
    assert r.status_code == 200
    body = r.json()
    assert {"funnel", "by_ats", "limits", "states", "generated_at", "errors"} <= set(body)
    assert {"discovered", "qualified", "ready", "submitted", "confirmed", "unconfirmed", "uncertain", "held", "interview", "offer",
            "rejected"} <= set(body["funnel"])
    assert set(body["limits"]) == {"daily_cap", "used_today", "total_limit", "used_total", "pilot"}
    assert all(set(v) == {"submitted", "confirmed", "held", "uncertain"} for v in body["by_ats"].values())
    assert set(body["states"]) == {"counts", "blocking", "total"} and body["funnel"]["submitted"] == 10


def test_api_reports_a_store_that_cannot_be_opened():
    def boom():
        raise RuntimeError("no store")
    body = _app(boom).get("/api/analytics/summary", headers={"x-test-login": "yes"}).json()
    assert all(body[k] is None for k in ("funnel", "by_ats", "limits", "states"))
    assert {e["section"] for e in body["errors"]} == {"funnel", "by_ats", "limits", "states"}


# --- performance --------------------------------------------------------------------------------------------------------------------------
class ListStore:
    def __init__(self, jobs):
        self.jobs, self.calls = jobs, 0

    def list_jobs(self, *a, **k):
        self.calls += 1
        return self.jobs

    def get_setting(self, key, default=None):
        return default


def test_ten_thousand_jobs_in_one_pass(empty):
    base = dataset()
    jobs = [{**base[i % len(base)], "id": f"p{i}"} for i in range(10_000)]
    s = ListStore(jobs)
    t = time.perf_counter()
    out = analytics.summary(s, CFG)
    took = time.perf_counter() - t
    assert s.calls == 1 and out["errors"] == [] and out["funnel"]["discovered"] == 10_000
    assert took < 5.0, f"took {took:.2f}s"


def test_interview_count_has_one_definition():
    """Every interview count uses store.INTERVIEW_STATUSES (phone screen, interviewing, offer; an OA is counted on its own): analytics'
    `interview - oa`, the strategist's `interviews`, and the derived states agree on one dataset with one job per status."""
    from jobai.store import INTERVIEW_STATUSES, STATUSES
    jobs = [j(f"s{i}", s, applied_at=OLD, confirmed_at=OLD) for i, s in enumerate(STATUSES)]
    counts = analytics.funnel_counts(jobs)
    expected = sum(1 for x in jobs if x["status"] in INTERVIEW_STATUSES)
    assert expected == 3
    assert counts["interview"] - counts["oa"] == expected
    assert counts["oa"] == 1
    states = [state_model.derive(x)["state"] for x in jobs if x["status"] in INTERVIEW_STATUSES]
    assert set(states) <= {state_model.INTERVIEW, state_model.OFFER}


def test_a_closed_position_is_submitted_and_counted_apart_from_rejections(empty):
    """An employer closing the position is its own outcome: the application was submitted, it is not a rejection and not an interview."""
    for jid, status in (("c1", "Position Closed"), ("r1", "Rejected")):
        empty.put_job({"id": jid, "company": f"Example {jid}", "title": "Software Engineer", "status": status, "applied_at": "2026-11-15T10:00:00+00:00",
                       "confirmed_at": "2026-11-15T10:05:00Z", "ats": "greenhouse"})
    f = analytics.summary(empty, CFG)["funnel"]
    assert f["position_closed"] == 1 and f["rejected"] == 1 and f["submitted"] == 2 and f["interview"] == 0
