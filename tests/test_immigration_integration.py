"""The immigration engine inside the real answer path: shadow mode changes nothing about an answer, enforce mode holds anything not approved, QA enforces it, the dashboard
routes are owner-only, and the Control page reports it."""
import importlib
from datetime import date

import pytest
from fastapi.testclient import TestClient

from jobai import answers, controlcenter, immigration as I, immigration_review as R, outcome_learning, qa
from jobai.config import load_config
from jobai.store import SqliteStore

FUT = "Do you currently require visa sponsorship to work in the United States?"      # supported answer No, but no one has approved this wording (the owner approved "now or in the future" only)
AMB = "Will you require sponsorship?"
APPROVABLE = "Do you currently hold H-1B status?"       # supported answer No; answered automatically only once the owner approves this exact wording
AUTH = "Are you legally eligible to work in the United States?"


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "i.sqlite"))


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def field(label, options=("Yes", "No"), ftype="select"):
    return {"label": label, "name": "", "type": ftype, "options": list(options), "required": True, "h": 1}


def test_the_owner_profile_carries_the_engine_bundle_in_enforce_mode_by_default(st, cfg):
    p = answers.owner_profile(st, cfg)
    assert p["_immigration"]["mode"] == "enforce" and p["_immigration"]["profile"]["version"] >= 1 and p["_immigration"]["kb"]["entries"]


def test_shadow_mode_returns_exactly_what_the_rules_returned_and_records_the_decision(st, cfg):
    R.set_mode(st, "shadow", by="owner")
    p = answers.owner_profile(st, cfg)
    for q in (FUT, AMB, "Are you a U.S. citizen?", "Do you currently require visa sponsorship?"):
        legacy = answers._resolve_rules(field(q), {k: v for k, v in p.items() if k != "_immigration"})
        now = answers.resolve(field(q), p)
        assert (legacy is None and now is None) or (legacy.value == now.value and legacy.rule == now.rule)
        if now is not None:
            assert now.auth and now.auth["kind"] and now.auth["state"] in I.STATES and now.auth["guidance"]


def test_shadow_mode_leaves_other_questions_untouched(st, cfg):
    R.set_mode(st, "shadow", by="owner")
    p = answers.owner_profile(st, cfg)
    a = answers.resolve({"label": "First name", "name": "first_name", "type": "text", "options": [], "required": True, "h": 2}, p)
    assert a.value == "Alex" and a.auth is None


def test_enforce_mode_holds_anything_the_engine_has_not_approved(st, cfg):
    R.set_mode(st, "enforce", by="owner")
    p = answers.owner_profile(st, cfg)
    assert answers.resolve(field(FUT), p) is None                                   # supported (No) but no approved policy for this wording
    assert answers.resolve(field(AMB), p) is None                                   # ambiguous wording: never automatic
    assert answers.resolve(field(AUTH), p) is None
    assert p["_auth_held"] and all(r["state"] != I.AUTO for r in p["_auth_held"])


def test_enforce_mode_answers_only_with_an_approved_exact_wording_policy(st, cfg):
    R.set_mode(st, "enforce", by="owner")
    R.approve(st, APPROVABLE, "No", by="owner")
    p = answers.owner_profile(st, cfg)
    a = answers.resolve(field(APPROVABLE), p)
    assert a.value == "No" and a.rule == "immigration-engine" and a.auth["state"] == I.AUTO and a.auth["policy_id"]
    assert answers.resolve(field("Are you currently an H-1B visa holder?"), p) is None     # a different wording of the same question is not covered
    R.approve(st, FUT, "No", by="owner")                                             # owner 2026-11-22: current sponsorship is held even after a per-wording approval
    assert answers.resolve(field(FUT), answers.owner_profile(st, cfg)) is None


def test_enforce_mode_does_not_touch_questions_the_engine_does_not_recognise(st, cfg):
    R.set_mode(st, "enforce", by="owner")
    p = answers.owner_profile(st, cfg)
    assert answers.resolve({"label": "Last name", "name": "last_name", "type": "text", "options": [], "required": True, "h": 3}, p).value == "Example"


def test_an_engine_error_never_breaks_form_filling_in_shadow_and_holds_in_enforce(st, cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kb unreadable")
    monkeypatch.setattr(I, "decide", boom)
    R.set_mode(st, "shadow", by="owner")
    p = answers.owner_profile(st, cfg)
    assert answers.resolve(field(FUT), p) is not None
    R.set_mode(st, "enforce", by="owner")
    assert answers.resolve(field(FUT), answers.owner_profile(st, cfg)) is None


def row(q, ans, source, auth=None):
    r = {"question": q, "answer": ans, "source": source, "status": "filled", "required": True, "type": "select"}
    if auth is not None:
        r["auth"] = auth
    return r


def test_qa_is_unchanged_in_shadow_and_blocks_unapproved_immigration_answers_in_enforce(st, cfg):
    R.set_mode(st, "shadow", by="owner")
    shadow = answers.owner_profile(st, cfg)
    legacy_row = row(FUT, "No", "sponsorship-now")
    assert qa.check_visa_answers(shadow, [legacy_row])["level"] != "BLOCK"
    R.set_mode(st, "enforce", by="owner")
    enf = answers.owner_profile(st, cfg)
    assert qa.check_visa_answers(enf, [legacy_row])["level"] == "BLOCK"                                         # answered outside the engine
    d = I.decide(enf["_immigration"]["profile"], FUT, today=date(2026, 11, 21), policies={})
    not_ok = row(FUT, "No", "immigration-engine", I.audit_record(d))
    assert qa.check_visa_answers(enf, [not_ok])["level"] == "BLOCK"                                            # the engine itself did not approve it
    R.approve(st, APPROVABLE, "No", by="owner")
    enf2 = answers.owner_profile(st, cfg)
    ok = answers.resolve(field(APPROVABLE), enf2)
    assert qa.check_visa_answers(enf2, [row(APPROVABLE, ok.value, ok.rule, ok.auth)])["level"] != "BLOCK"


def test_audit_records_ride_on_the_qa_rows_and_the_trail_can_be_replayed(st, cfg):
    R.set_mode(st, "shadow", by="owner")
    p = answers.owner_profile(st, cfg)
    a = answers.resolve(field(FUT), p)
    rec = R.log_decision(st, "j1", I.decide(p["_immigration"]["profile"], FUT, today=date(2026, 11, 21), policies={}))
    assert a.auth["rule"] == rec["rule"] and rec["guidance"] and any(e["kind"] == "immigration_decision" for e in st.list_events(10))


# --- the learning loop and the Control page --------------------------------------------------------------------------------------------------------
def test_the_control_page_reports_the_engine_run_state_and_learning(st, cfg):
    st.put_job({"id": "w", "company": "Acme", "title": "SWE", "status": "Held", "unanswered": [AUTH]})
    st.put_job({"id": "s", "company": "Beta", "title": "SWE", "status": "Applied", "confirmation": {"kind": "page"}, "applied_at": "2026-11-01T00:00:00+00:00",
                "qa": [{"question": AUTH, "answer": "Yes", "source": "memory"}]})
    outcome_learning.run(st)
    d = controlcenter.build(st, cfg=cfg)
    assert d["immigration"]["review_queue"] == 1 and d["immigration"]["audit_flags"].get("HIGH") == 1 and d["immigration"]["worst_flags"][0]["company"] == "Beta"
    assert d["run_state"]["mode"] in ("ACTIVE", "PAUSED") and d["learning"]["ran"] and d["learning"]["rates"]
    texts = " ".join(a["text"] for a in d["attention"])
    assert "immigration question" in texts and "previously submitted" in texts
    assert "pw" not in repr(d["immigration"]) and "token" not in repr(d["immigration"]).lower()


# --- the dashboard routes ----------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    c = TestClient(app_mod.app, follow_redirects=False)
    return c, app_mod


def signed_in(client):
    c, m = client
    r = c.post("/login", data={"password": "pw"})
    c.cookies.set("jobai_session", r.cookies["jobai_session"])
    return c, m


def test_the_answer_routes_refuse_an_anonymous_caller(client):
    c, _ = client
    assert c.get("/api/answers").status_code == 401
    for path in ("/api/answers/policy", "/api/answers/correction", "/api/answers/mode", "/api/answers/policy/p1/revoke"):
        assert c.post(path, json={"wording": AUTH, "answer": "No", "mode": "enforce"}).status_code == 401


def test_the_owner_can_review_approve_correct_and_revoke_through_the_dashboard(client):
    c, m = signed_in(client)
    m.store.put_job({"id": "w", "company": "Acme", "title": "SWE", "status": "Held", "unanswered": [AUTH]})
    v = c.get("/api/answers").json()
    assert v["queue"][0]["wording"] == AUTH and v["summary"]["mode"] == "enforce" and "DSO" in v["disclaimer"]
    assert "password" not in str(v).lower()
    pol = c.post("/api/answers/policy", json={"wording": AUTH, "answer": "No"}).json()
    assert pol["approved_by"] == "dashboard" and pol["supported_when_approved"]
    assert c.get("/api/answers").json()["queue"] == []                                  # approved wording is automatic now
    assert c.post("/api/answers/policy/%s/revoke" % pol["id"], json={}).json()["status"] == "revoked"
    assert c.post("/api/answers/policy", json={"wording": "", "answer": "No"}).status_code == 400
    corr = c.post("/api/answers/correction", json={"wording": AUTH, "answer": "No", "fact_updates": [{"key": "opt_status", "value": "pending", "status": "pending", "source": "owner: filed I-765"}]}).json()
    assert corr["policy"]["status"] == "active" and m.store.get_setting("immigration_profile")["version"] == 6
    assert c.post("/api/answers/correction", json={"wording": AUTH, "answer": "No", "fact_updates": [{"key": "nonsense", "value": 1}]}).status_code == 400
    assert c.post("/api/answers/mode", json={"mode": "enforce"}).json()["mode"] == "enforce"
    assert c.post("/api/answers/mode", json={"mode": "maybe"}).status_code == 400


def test_a_dashboard_fact_update_cannot_be_marked_verified_by_the_system(client):
    c, m = signed_in(client)
    r = c.post("/api/answers/correction", json={"wording": AUTH, "answer": "No", "fact_updates": [{"key": "opt_status", "value": "approved", "status": "verified", "source": "x"}]})
    assert r.status_code == 200                                                          # the owner, through the dashboard, may verify: it is recorded as their act
    assert m.store.get_setting("immigration_profile")["history"][-1]["by"] == "dashboard"
