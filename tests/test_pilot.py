"""The controlled pilot: off by default, owner-only, narrows platforms and cap while on, and pauses by itself (never retrying) when a trip condition is met."""
from datetime import datetime, timezone

import pytest

from jobai import pilot, pipeline, runstate
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.test_apply_safety import open_job

CFG = load_config()


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "p.sqlite"))


def ids(st, n=10):
    return {j["id"] for j in pipeline.pick_candidates(st, CFG, n)}


def test_a_pilot_is_off_by_default_and_changes_nothing(st):
    assert pilot.active(st) is False and pilot.effective_cap(st, 15) == 15 and pilot.allows(st, {"ats": "lever"}) and pilot.trip_reason(st) is None
    st.put_job(open_job("g1")); st.put_job(open_job("l1", company="Beta", ats="lever"))
    assert ids(st) == {"g1", "l1"}


def test_only_the_owner_starts_and_ends_a_pilot_and_limits_are_recorded(st):
    with pytest.raises(PermissionError):
        pilot.start(st, "system")
    p = pilot.start(st, "owner", allowed_ats=["Greenhouse"], daily_cap=3, total_limit=5)
    assert p["active"] and p["allowed_ats"] == ["greenhouse"] and p["daily_cap"] == 3 and any(e["kind"] == "pilot_started" for e in st.list_events(10))
    with pytest.raises(PermissionError):
        pilot.stop(st, "ai")
    assert pilot.stop(st, "owner", "done")["active"] is False


def test_while_active_only_the_allowed_platforms_are_tried_and_the_cap_is_the_pilots(st):
    st.put_job(open_job("g1")); st.put_job(open_job("l1", company="Beta", ats="lever")); st.put_job(open_job("a1", company="Gamma", ats="ashby"))
    pilot.start(st, "owner", allowed_ats=["greenhouse"], daily_cap=2)
    assert ids(st) == {"g1"} and pilot.effective_cap(st, 15) == 2 and pilot.effective_cap(st, 1) == 1          # never above the normal cap
    pilot.stop(st, "owner")
    assert ids(st) == {"g1", "l1", "a1"} and pilot.effective_cap(st, 15) == 15


def sent(st, jid, company, **kw):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    st.put_job({"id": jid, "company": company, "title": "SWE", "status": "Applied", "applied_at": now, "attempt_at": now, "confirmation": {"kind": "page"}, "resume_pdf": "r.pdf", "ats": "greenhouse", **kw})


def test_an_uncertain_submission_trips_the_pilot_which_pauses_and_records_why(st):
    runstate.resume(st)
    pilot.start(st, "owner", total_limit=10)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    st.put_job({"id": "u1", "company": "Acme", "title": "SWE", "status": "Held", "last_reason": "submit clicked but no confirmation seen", "attempt_at": now, "attempts": 1, "ats": "greenhouse"})
    why = pilot.check_and_trip(st)
    assert "uncertain" in why and st.get_setting("paused") is True and pilot.get(st)["tripped"]["why"] == why
    assert runstate.get(st)["by"] == "pilot-guard" and any(e["kind"] == "pilot_tripped" for e in st.list_events(10))
    assert st.get_job("u1")["status"] == "Held"                                           # nothing was retried or changed


@pytest.mark.parametrize("build,needle", [
    (lambda st: (sent(st, "a", "Acme"), sent(st, "b", "Acme", title="SWE")), "duplicate"),
    (lambda st: sent(st, "a", "Acme", confirmation=None), "without recorded evidence"),
    (lambda st: sent(st, "a", "Acme", qa=[{"question": "Are you authorized?", "answer": "Yes", "auth": {"state": "REQUIRES_USER_CONFIRMATION"}}]), "immigration answer"),
    (lambda st: [sent(st, f"s{i}", f"Co{i}") for i in range(10)], "total of 10"),
])
def test_each_trip_condition_pauses_the_pilot(st, build, needle):
    pilot.start(st, "owner", total_limit=10)
    build(st)
    assert needle in (pilot.trip_reason(st) or "")
    assert pilot.check_and_trip(st) and st.get_setting("paused") is True


def test_a_clean_pilot_does_not_trip_and_the_report_lists_what_the_owner_needs(st):
    pilot.start(st, "owner", total_limit=10)
    sent(st, "a", "Acme", qa=[{"question": "Will you now or in the future require sponsorship?", "answer": "Yes", "auth": {"state": "AUTO_ANSWER_APPROVED", "policy_id": "p1"}}])
    sent(st, "b", "Beta")
    assert pilot.check_and_trip(st) is None and not st.get_setting("paused")
    r = pilot.report(st)
    assert (r["attempted"], r["submitted_with_record"], r["uncertain"], r["without_evidence"], r["resume_attached"], r["immigration_answers"], r["immigration_answers_not_auto_approved"]) == (2, 2, 0, 0, 2, 1, 0)


def test_applications_before_the_pilot_started_are_not_counted(st):
    sent(st, "old", "Acme", applied_at="2026-01-01T00:00:00+00:00", attempt_at="2026-01-01T00:00:00+00:00")
    pilot.start(st, "owner")
    assert pilot.report(st)["attempted"] == 0


def test_the_pilot_routes_are_owner_only_and_report_state(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    c = TestClient(app_mod.app, follow_redirects=False)
    assert c.get("/api/pilot").status_code == 401 and c.post("/api/pilot/start", json={}).status_code == 401 and c.post("/api/pilot/stop").status_code == 401
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.get("/api/pilot").json()["settings"]["active"] is False
    s = c.post("/api/pilot/start", json={"allowed_ats": ["greenhouse"], "daily_cap": 3, "total_limit": 5}).json()
    assert s["active"] and s["started_by"] == "dashboard" and c.get("/api/pilot").json()["report"]["active"] is True
    assert c.post("/api/pilot/stop").json()["active"] is False


# --- owner decision 2026-11-23: 26 uncertain + 4 weak-evidence applications are "unresolved" ---------------------------------------------------------------------------------

def test_the_unresolved_list_has_the_26_and_4_the_owner_named():
    u = pilot.unresolved()
    assert len(u["uncertain"]) == 26 and len(u["weak_evidence"]) == 4 and not set(u["uncertain"]) & set(u["weak_evidence"])


def test_unresolved_applications_never_count_as_pilot_results_but_are_reported(st):
    from jobai import dedupe
    uid = pilot.unresolved()["weak_evidence"][0]
    pilot.start(st, "owner")
    old = open_job(uid, company="Zeta"); old.update(status="Applied", applied_at=datetime.now(timezone.utc).isoformat(), confirmed_at="2026-11-10T00:00:00+00:00")
    st.put_job(old)
    r = pilot.report(st)
    assert r["submitted_with_record"] == 0 and r["attempted"] == 0 and r["unresolved_prior"]["count"] == 30 and r["unresolved_prior"]["status"] == "unresolved"
    assert pilot.trip_reason(st) is None                      # an old record is not a pilot result in either direction
    twin = open_job("twin", company="Zeta", title=old.get("title", "Engineer"))
    assert dedupe.find_duplicate(st, twin) is not None        # still an anchor: a re-listed copy is never applied to again


def test_a_new_uncertain_submission_still_trips_the_pilot_and_the_old_ones_do_not_hide_it(st):
    uid = pilot.unresolved()["uncertain"][0]
    pilot.start(st, "owner")
    old = open_job(uid, company="Eta"); old.update(status="Held", last_reason="Submit clicked; no confirmation", attempt_at=datetime.now(timezone.utc).isoformat())
    new = open_job("fresh1", company="Theta"); new.update(status="Held", last_reason="Submit clicked; no confirmation", attempt_at=datetime.now(timezone.utc).isoformat())
    st.put_job(old); st.put_job(new)
    assert pilot.report(st)["uncertain"] == 1 and "uncertain" in (pilot.trip_reason(st) or "")


# --- the pilot's limits hold in the run itself (audit 2026-11-26) -----------------------------------------------------------------------------------------------------

def uncertain_now(st, jid, company):
    st.put_job({"id": jid, "company": company, "title": "SWE", "status": "Held", "last_reason": "submit clicked but no confirmation seen",
                "attempt_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "attempts": 1, "ats": "greenhouse"})


def test_remaining_counts_recorded_and_uncertain_pilot_applications(st):
    assert pilot.remaining(st) == pilot.NO_LIMIT                             # no pilot, no pilot total
    pilot.start(st, "owner", total_limit=3)
    assert pilot.remaining(st) == 3
    sent(st, "a", "Acme"); uncertain_now(st, "u", "Beta")
    assert pilot.used(st) == 2 and pilot.remaining(st) == 1
    sent(st, "b", "Gamma"); sent(st, "c", "Delta")
    assert pilot.remaining(st) == 0                                          # never negative


def test_a_dry_run_result_outside_the_allowlist_is_not_picked_while_a_pilot_is_active(st):
    st.put_job(open_job("r1", company="Beta", ats="lever", status="Ready to Submit", approved=True))
    st.put_job(open_job("r2", company="Gamma", status="Ready to Submit", approved=True))
    assert ids(st) == {"r1", "r2"}                                           # no pilot: an approved dry run goes ahead as before
    pilot.start(st, "owner")
    assert ids(st) == {"r2"}


def test_dry_run_results_count_against_the_company_limit_while_a_pilot_is_active(st):
    for i in range(3):
        st.put_job(open_job(f"r{i}", company="Acme", title=f"Engineer {i}", status="Ready to Submit", approved=True))
    pilot.start(st, "owner")
    assert len(ids(st)) == pipeline.strategy(st, CFG)["company_limit"]


def test_a_pilot_runs_on_worker_0_alone_and_worker_0_sees_every_company(st, monkeypatch):
    for i in range(6):
        st.put_job(open_job(f"g{i}", company=f"Co{i}"))
    monkeypatch.setenv("CLOUD_RUN_TASK_COUNT", "3")
    pilot.start(st, "owner")
    monkeypatch.setenv("CLOUD_RUN_TASK_INDEX", "0")
    assert ids(st) == {f"g{i}" for i in range(6)}
    monkeypatch.setenv("CLOUD_RUN_TASK_INDEX", "1")
    assert ids(st) == set()
    out = pipeline.run_apply(st, CFG, submit=True, sleep=lambda s: None)
    assert out["attempted"] == 0 and "only worker 0" in out["skipped_reason"]


def test_a_trip_condition_left_from_before_pauses_the_run_at_its_start(st):
    runstate.resume(st)
    pilot.start(st, "owner")
    uncertain_now(st, "u1", "Acme")
    out = pipeline.run_apply(st, CFG, submit=True, sleep=lambda s: None)
    assert out["attempted"] == 0 and out["skipped_reason"].startswith("pilot paused") and "uncertain" in out["skipped_reason"]
    assert st.get_setting("paused") is True and pilot.get(st)["tripped"]


# a stubbed apply run: no browser, no resume build, no model; the stub engine returns the outcomes it is given, in order
@pytest.fixture
def stub_run(st, tmp_path, monkeypatch):
    from jobai import applier, blobs, coverletter, evidence_store
    from jobai import notify
    monkeypatch.setenv("JOBAI_PREFLIGHT", "0")
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(evidence_store, "ensure", lambda *a, **k: None)
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF-1.4 t")
    edits = {"track": "SWE", "projects": [], "skills": [], "mirrored": [], "coverage": 90, "not_claimed": []}
    monkeypatch.setattr(pipeline, "tailor", lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "r.tex", "track": "SWE", "coverage": 90, "missing": [], "edits": edits, "problems": []})
    monkeypatch.setattr(pipeline, "review", lambda j, r, m: {"verdict": "apply", "transcript": ["ok"], "agents": [], "total": 90, "vetoes": []})
    monkeypatch.setattr(coverletter, "write", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no cover letter in tests")))
    monkeypatch.setattr(blobs, "publish", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "make_assist", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "make_qa", lambda *a, **k: (lambda page, rows: {"verdict": "PASS"}))
    monkeypatch.setattr(pipeline, "queue_manual", lambda *a, **k: 0)
    monkeypatch.setattr(notify, "scan", lambda *a, **k: None)
    seen = {"items": [], "attempted": []}

    def run(outcomes, **kw):
        todo = list(outcomes)

        def engine(items, prof, submit, should_stop=None, **k):
            seen["items"].extend(it["id"] for it in items)
            for it in items:
                if should_stop and should_stop():                    # as the real engine: Pause before the click sends nothing
                    yield it, applier.Result("paused", "paused before submit")
                    continue
                res = todo.pop(0) if todo else applier.Result("failed", "no more outcomes")
                assert it["claim_fn"]() is True
                seen["attempted"].append(it["id"])
                yield it, res
        monkeypatch.setattr(pipeline, "apply_batch", engine)
        return pipeline.run_apply(st, kw.pop("cfg", CFG), submit=True, sleep=kw.pop("sleep", lambda s: None), **kw)
    return run, seen


OK = {"kind": "confirmation_page", "text": "Thank you for applying", "form_gone": True}


def test_the_run_is_capped_at_the_pilots_remaining_total(st, stub_run):
    from jobai.applier import Result
    import dataclasses
    run, seen = stub_run
    for i in range(3):
        st.put_job(open_job(f"g{i}", company=f"Co{i}"))
    pilot.start(st, "owner", daily_cap=3, total_limit=2)
    sent(st, "prior", "Prior", applied_at="2026-01-01T00:00:00+00:00")       # counted by the pilot, not by today's cap
    st.put_job({**st.get_job("prior"), "attempt_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "applied_at": pilot.get(st)["started_at"]})
    assert pilot.report(st)["submitted_with_record"] == 1                     # 1 of the 2 is used
    out = run([Result("submitted", "confirmation page", 20, [], confirmation=OK)] * 3, cfg=dataclasses.replace(CFG, daily_cap=10))
    assert seen["items"] == ["g0"] and out["submitted"] == 1                 # only one item was ever prepared for the engine


def test_a_held_uncertain_outcome_uses_up_the_pilot_and_no_further_item_starts(st, stub_run):
    from jobai.applier import Result
    from jobai import formdiag as fd
    run, seen = stub_run
    for i in range(3):
        st.put_job(open_job(f"g{i}", company=f"Co{i}"))
    pilot.start(st, "owner", daily_cap=3, total_limit=10)
    out = run([Result("held", "submit clicked, but no confirmation was seen", 20, [], code=fd.SUBMIT_UNCONFIRMED)] + [Result("submitted", "c", 20, [], confirmation=OK)] * 2)
    assert seen["attempted"] == ["g0"] and out["attempted"] == 1 and st.get_setting("paused") is True and "uncertain" in pilot.get(st)["tripped"]["why"]


def test_nothing_outside_the_allowlist_reaches_the_engine_even_if_the_pool_lets_it_through(st, stub_run, monkeypatch):
    from jobai.applier import Result
    run, seen = stub_run
    st.put_job(open_job("l1", company="Beta", ats="lever"))
    pilot.start(st, "owner")
    monkeypatch.setattr(pipeline, "pick_candidates", lambda store, cfg, n, per_site=None: [st.get_job("l1")])
    out = run([Result("submitted", "c", 20, [], confirmation=OK)])
    assert seen["items"] == [] and out["attempted"] == 0 and st.get_job("l1")["status"] == "Not applied"
    assert any(e["kind"] == "pilot_refused" for e in st.list_events(50, "l1"))


def test_jobs_prepared_but_never_attempted_go_back_to_not_applied(st, stub_run):
    from jobai.applier import Result
    run, seen = stub_run
    for i in range(3):
        st.put_job(open_job(f"g{i}", company=f"Co{i}"))
    out = run([Result("submitted", "c", 20, [], confirmation=OK)] * 3, sleep=lambda s: runstate.pause(st, by="owner"))     # Pause lands after the first one
    assert seen["attempted"] == ["g0"] and st.get_job("g0")["status"] == "Applied"
    assert [st.get_job(f"g{i}")["status"] for i in (1, 2)] == ["Not applied", "Not applied"] and out["returned_unattempted"] == 2
    assert all(any(e["kind"] == "resume_ready_returned" for e in st.list_events(50, f"g{i}")) for i in (1, 2))
    assert all(int(st.get_job(f"g{i}").get("attempts") or 0) == 0 and not st.get_job(f"g{i}").get("submit_claim") for i in (1, 2))
    runstate.resume(st)
    assert {"g1", "g2"} <= ids(st)                                           # the next run can pick them again


def test_a_prepared_job_with_a_claim_or_a_possible_submission_is_never_put_back(st):
    from jobai.store import update_job
    st.put_job(open_job("c1", status="Resume Ready", submit_claim={"token": "t", "at": "2026-11-26T00:00:00+00:00"}))
    st.put_job(open_job("u1", company="Beta", status="Resume Ready", last_reason="captcha challenge after submit"))
    st.put_job(open_job("a1", company="Gamma", status="Resume Ready"))
    update_job(st, "a1", attempts=1, attempt_at="2026-11-26T00:00:00+00:00")
    snap = {"attempts": 0, "attempt_at": None}
    assert pipeline._return_unattempted(st, {"c1": snap, "u1": snap, "a1": snap}, set()) == 0
    assert {st.get_job(j)["status"] for j in ("c1", "u1", "a1")} == {"Resume Ready"}

# --- input validation: only known platforms and small whole-number limits ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw", [{"allowed_ats": "greenhouse"}, {"allowed_ats": []}, {"allowed_ats": ["greenhouse", "evil-ats"]}, {"allowed_ats": [3]},
                                {"daily_cap": 0}, {"daily_cap": 11}, {"daily_cap": "3"}, {"daily_cap": True}, {"daily_cap": 2.5},
                                {"total_limit": 0}, {"total_limit": 51}, {"total_limit": "ten"}])
def test_a_pilot_with_bad_limits_or_platforms_is_refused_and_not_started(st, kw):
    with pytest.raises(ValueError):
        pilot.start(st, "owner", **kw)
    assert pilot.active(st) is False and not any(e["kind"] == "pilot_started" for e in st.list_events(10))


def test_known_platforms_and_the_maximum_limits_are_accepted(st):
    p = pilot.start(st, "owner", allowed_ats=["Greenhouse", "lever", "greenhouse"], daily_cap=10, total_limit=50)
    assert p["allowed_ats"] == ["greenhouse", "lever"] and p["daily_cap"] == 10 and p["total_limit"] == 50


@pytest.mark.parametrize("body", [{"allowed_ats": "greenhouse"}, {"allowed_ats": ["nope"]}, {"daily_cap": 99}, {"total_limit": -1}, {"daily_cap": "x"}, ["greenhouse"]])
def test_the_pilot_start_route_answers_bad_input_with_400(tmp_path, monkeypatch, body):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.post("/api/pilot/start", json=body).status_code == 400 and c.get("/api/pilot").json()["settings"]["active"] is False
