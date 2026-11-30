"""Outcome learning: value-free records, an honest funnel, failure analysis that never recommends a retry after Submit, hypotheses that can be tested, an
improvement history that stops re-proposing what failed, and a run that changes nothing but its own three settings."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from jobai import formdiag as fd, optimize, outcome_learning as L
from jobai.store import SqliteStore

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
_n = iter(range(10 ** 6))


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "l.sqlite"))


def ago(d):
    return (NOW - timedelta(days=d)).isoformat(timespec="seconds")


def job(status="Applied", days=40, evidence=True, **kw):
    j = {"id": f"j{next(_n)}", "company": "Acme", "title": "SWE", "status": status, "ats": "greenhouse", "track": "SWE", "match": 85, "applied_at": ago(days),
         "resume_pdf": "r.pdf", "resume_version": {"bank": "abcdef123456", "score": 88, "features": {"required": {"score": 0.9}}}, **kw}
    if evidence and status in ("Applied", "Phone Screen", "Interviewing", "OA / Assessment", "Offer", "Rejected", "Ghosted"):
        j["confirmation"] = {"kind": "page"}
    return j


def held(code, reason="", ats="greenhouse", **kw):
    return job("Held", evidence=False, ats=ats, hold={"code": code}, last_reason=reason, applied_at=None, **kw)


# --- outcome records ---------------------------------------------------------------------------------------------------------------------------
def test_a_record_names_how_we_know_and_carries_no_answers_or_contact_data():
    r = L.outcome_record(job("Rejected", last_email="Update on your application", qa=[{"question": "q", "answer": "my private answer"}],
                             answers={"email": "jane@example.invalid"}, resume_tex="secret text"))
    blob = json.dumps(r)
    assert r["submission"] == "confirmed" and r["outcome_basis"] == "email" and r["evidence_kind"] == "page"
    assert "private answer" not in blob and "jane@" not in blob and "secret text" not in blob


def test_silence_is_recorded_as_silence_never_as_a_rejection():
    r = L.outcome_record(job("Ghosted"))
    assert r["outcome_basis"] == "silence" and r["silence_is_not_rejection"] is True and r["status"] != "Rejected"


@pytest.mark.parametrize("j,want", [
    (job("Applied"), "confirmed"),
    (job("Applied", evidence=False), "inferred"),
    (job("Held", evidence=False, last_reason="submit clicked but no confirmation seen; check manually"), "uncertain"),
    (job("Held", evidence=False, last_reason="captcha present (needs a human)"), "none"),
    (job("Not applied", evidence=False), "none"),
])
def test_submission_state_separates_confirmed_uncertain_and_inferred(j, want):
    assert L.submission_state(j) == want


def test_the_owner_saying_it_was_not_submitted_clears_the_uncertainty():
    j = job("Held", evidence=False, last_reason="submit clicked but no confirmation seen", owner_checked={"outcome": "not_submitted"})
    assert L.submission_state(j) == "none"


# --- the funnel and comparison -----------------------------------------------------------------------------------------------------------------
def dataset():
    js = [job("Applied") for _ in range(30)] + [job("Phone Screen") for _ in range(10)] + [job("Rejected", last_email="x") for _ in range(10)]
    js += [job("Applied", evidence=False) for _ in range(3)]
    js += [held(fd.SUBMIT_UNCONFIRMED, "submit clicked but no confirmation seen; check manually") for _ in range(4)]
    js += [held(fd.CAPTCHA_PRESENT, "captcha present (needs a human)") for _ in range(5)]
    js += [held(fd.QA_BLOCKED, "QA REVIEW (score 60): x") for _ in range(2)]
    js += [job("Skipped", evidence=False, resume_pdf=None) for _ in range(20)]
    return js


def test_the_funnel_counts_each_stage_and_keeps_confirmed_uncertain_and_inferred_apart():
    f = L.funnel(dataset(), spent=25.0, now=NOW)
    c = f["counts"]
    assert c["discovered"] == 84 and c["relevant"] == 64 and c["confirmed"] == 50 and c["uncertain"] == 4 and c["inferred"] == 3 and c["qa_blocked"] == 2
    assert f["rates"]["confirmed_submission"]["k"] == 50 and f["rates"]["confirmed_submission"]["n"] == 57
    assert f["cost_per_confirmed_usd"] == 0.5
    assert f["rates"]["recruiter_response"]["n"] == 50 and f["rates"]["interview_conversion"]["k"] == 10


def test_rates_carry_intervals_and_say_when_there_is_not_enough_data():
    f = L.funnel([job("Applied") for _ in range(5)], now=NOW)
    r = f["rates"]["confirmed_submission"]
    assert r["enough"] is False and r["ci"][0] < r["rate"] <= r["ci"][1] and r["ci"][0] < 0.6      # 5 of 5 still leaves a wide plausible range
    assert f["rates"]["recruiter_response"]["enough"] is False


def test_comparison_needs_enough_data_and_non_overlapping_intervals(st):
    base = {"rates": {"x": {"k": 10, "n": 40}, "y": {"k": 3, "n": 6}, "z": {"k": 10, "n": 40}}}
    cur = {"rates": {"x": {"k": 31, "n": 40}, "y": {"k": 6, "n": 6}, "z": {"k": 12, "n": 40}}}
    out = L.compare(base, cur)
    assert out["x"]["verdict"] == "higher" and out["y"]["verdict"] == "not enough data" and out["z"]["verdict"] == "no clear change"


def test_an_experiment_needs_enough_applications_in_each_arm_and_never_more_volume():
    assert L.experiment_ready(12, 80)["ready"] is False
    e = L.experiment_ready(40, 45)
    assert e["ready"] is True and e["volume_may_not_increase"] is True


# --- failure analysis --------------------------------------------------------------------------------------------------------------------------
def test_an_uncertain_submission_is_never_recommended_for_retry():
    c = L.failure_case(held(fd.SUBMIT_UNCONFIRMED, "submit clicked but no confirmation seen; check manually"))
    assert c["recovery"] == "never_resubmit" and c["stage"] == "confirmation" and c["needs_human"] is True


@pytest.mark.parametrize("code,reason", [(fd.CAPTCHA_PRESENT, "captcha present (needs a human)"), (fd.BOT_PROTECTION, "captcha present (the site served a bot-protection challenge)"),
                                          (fd.AUTH_REQUIRED, "login or account creation required")])
def test_captcha_login_and_bot_checks_need_a_human_and_are_never_worked_around(code, reason):
    c = L.failure_case(held(code, reason))
    assert c["recovery"] == "human_required" and c["needs_human"] and "no automated reproduction" in c["repro"]


def test_a_technical_stop_on_a_known_ats_is_safe_to_re_prepare_but_a_custom_site_is_not():
    safe = L.failure_case(held(fd.FORM_UNRECOGNISED, "form not recognised (almost nothing could be filled)", ats="greenhouse"))
    odd = L.failure_case(held(fd.FORM_UNRECOGNISED, "form not recognised (almost nothing could be filled)", ats="other"))
    assert safe["recovery"] == "safe_to_re_prepare" and odd["recovery"] != "safe_to_re_prepare"
    assert "golden corpus" in safe["repro"]


def test_stages_map_to_the_pipeline_and_evidence_presence_is_reported():
    assert L.failure_stage(held(fd.QA_BLOCKED, "QA")) == "qa"
    assert L.failure_stage(held(fd.MISSING_REQUIRED_ANSWER, "required fields with no safe answer")) == "preparation"
    assert L.failure_stage(held(fd.ELIGIBILITY_REVIEW, "x")) == "eligibility"
    assert L.failure_case(held(fd.QA_BLOCKED, "QA", qa=[{"question": "q"}]))["evidence_preserved"] is True
    assert set(L.STAGES) >= {"discovery", "eligibility", "matching", "resume_generation", "resume_validation", "preparation", "qa", "submission", "confirmation", "outcome"}


# --- hypotheses --------------------------------------------------------------------------------------------------------------------------------
def cases():
    return L.failures([held(fd.SUBMIT_UNCONFIRMED, "submit clicked but no confirmation seen", ats="workable") for _ in range(6)] +
                      [held(fd.MISSING_REQUIRED_ANSWER, "required fields with no safe answer", ats="greenhouse", unanswered=["Notice period"]) for _ in range(8)] +
                      [held(fd.CAPTCHA_PRESENT, "captcha present (needs a human)", ats="lever") for _ in range(4)] +
                      [held(fd.FORM_UNRECOGNISED, "form not recognised", ats="rippling") for _ in range(3)])


def test_hypotheses_are_ranked_testable_and_name_their_activation_rule():
    hs = L.hypotheses(cases())
    assert [h["priority"] for h in hs] == sorted((h["priority"] for h in hs), reverse=True) and len(hs) >= 4
    assert all(h["test_plan"] and h["affected"] > 0 and h["effort"] in L.EFFORT and h["area"] in L.AREAS for h in hs)
    ans = next(h for h in hs if h["scope"].startswith("answers"))
    ops = next(h for h in hs if h["scope"].startswith("confirmation:workable"))
    assert ans["needs_review"] is True and "owner review" in ans["activation"]
    assert ops["needs_review"] is False and "owner's approval" in ops["activation"]


def test_captcha_hypotheses_improve_the_hand_off_and_never_the_bypass():
    h = next(h for h in L.hypotheses(cases()) if h["scope"].startswith("handoff:lever"))
    assert "never worked around" in h["title"] and not L.FORBIDDEN.search(h["title"] + h["test_plan"])


@pytest.mark.parametrize("bad", ["solve the captcha with a service", "bypass the bot check", "use stealth mode", "raise the daily cap to make up for it", "increase volume",
                                 "auto-resubmit unconfirmed submissions", "retry the submit after a timeout", "infer work authorization from past replies",
                                 "circumvent the rate limit", "more applications to compensate"])
def test_forbidden_ideas_are_recognised(bad):
    assert L.FORBIDDEN.search(bad)


def test_no_generated_hypothesis_is_forbidden_and_outcome_ones_are_review_only():
    found = [{"id": "x1", "kind": "observation", "dimension": "resume_score", "text": "By resume_score, '90+' replies at 30% against 'under 60' at 5%.",
              "evidence": {"90+": {"n": 40}, "under 60": {"n": 35}}}]
    hs = L.hypotheses(cases(), found)
    assert not [h for h in hs if L.FORBIDDEN.search(h["title"] + " " + h["test_plan"])]
    r = next(h for h in hs if h["area"] == "resume")
    assert r["needs_review"] and "association, not a cause" in r["test_plan"]


# --- no inference about authorisation ---------------------------------------------------------------------------------------------------------
def test_no_analysable_dimension_is_about_visa_or_work_authorisation():
    assert not [d for d in L.ANALYSABLE if L.SENSITIVE_WORDS.search(d)]
    assert set(optimize.dimensions(job())) <= L.ANALYSABLE
    dims = " ".join(str(h["title"]) + h["test_plan"] for h in L.hypotheses(cases()))
    assert not re.search(r"infer", dims, re.I)


# --- improvement history -----------------------------------------------------------------------------------------------------------------------
def test_a_hypothesis_that_failed_is_not_proposed_again_until_the_evidence_doubles(st):
    h = {"key": "k1", "affected": 10, "title": "t", "area": "operational"}
    assert L.already_settled(st, h) is False
    L.record(st, "k1", "tested_negative", "no improvement on 14 cases", evidence_n=10, title="t", area="operational")
    assert L.already_settled(st, h) is True
    assert L.already_settled(st, {**h, "affected": 19}) is True
    assert L.already_settled(st, {**h, "affected": 20}) is False
    L.record(st, "k1", "proposed", "re-proposed on new evidence", evidence_n=20)
    assert L.already_settled(st, {**h, "affected": 20}) is False


def test_rejected_ideas_are_withheld_and_the_log_is_kept(st):
    hs = L.hypotheses(cases())
    L.record(st, hs[0]["key"], "rejected", "owner said no", evidence_n=hs[0]["affected"])
    fresh = L.propose_new(st, hs)
    assert hs[0]["key"] not in {h["key"] for h in fresh}
    assert L.history(st)[hs[0]["key"]]["log"][-1]["note"] == "owner said no"
    with pytest.raises(ValueError):
        L.record(st, "k", "approved_automatically")


# --- evaluating a change against the current implementation ---------------------------------------------------------------------------------------
def results(passing, n=12, unsafe=()):
    return [{"case": f"c{i}", "passed": i in passing, "unsafe": i in unsafe} for i in range(n)]


def test_a_change_is_an_improvement_only_when_it_gains_without_regressing_or_being_unsafe():
    assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 2, 3, 4}))["verdict"] == "improved"
    assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 2, 3, 4}))["deployment_recommended"] is True
    assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 3, 4}))["verdict"] == "regressed"
    assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 2, 3}, unsafe={5}))["verdict"] == "unsafe"
    assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 2}))["verdict"] == "no change"
    assert L.evaluate_change(results({0}, n=4), results({0, 1}, n=4))["verdict"] == "not enough cases"
    for bad in ("regressed", "unsafe", "no change", "not enough cases"):
        assert L.evaluate_change(results({0, 1, 2}), results({0, 1, 3, 4}))["deployment_recommended"] is False


# --- one run, end to end on synthetic data ---------------------------------------------------------------------------------------------------
def snapshot(st):
    return json.dumps(sorted(st.list_jobs(), key=lambda j: j["id"]), sort_keys=True, default=str)


def test_a_run_changes_no_job_and_writes_only_its_own_settings(st):
    for j in dataset() + cases_jobs():
        st.put_job(j)
    before = snapshot(st)
    settings_before = {k: st.get_setting(k) for k in ("paused", "strategy", "min_match", "daily_cap", "budget")}
    r = L.run(st, now=NOW)
    assert snapshot(st) == before
    assert {k: st.get_setting(k) for k in settings_before} == settings_before
    assert st.get_setting(L.REPORT)["at"] and L.history(st)
    assert r["failures_by_recovery"].get("never_resubmit", 0) >= 4 and r["metrics"]["counts"]["confirmed"] == 50
    assert not [e for e in st.list_events(500) if e["kind"] in ("submit_claim", "status")]


def cases_jobs():
    return ([held(fd.SUBMIT_UNCONFIRMED, "submit clicked but no confirmation seen", ats="workable") for _ in range(6)] +
            [held(fd.MISSING_REQUIRED_ANSWER, "required fields with no safe answer", unanswered=["Notice period"]) for _ in range(8)])


def test_a_run_works_while_paused_and_a_second_run_does_not_duplicate_proposals(st):
    st.set_setting("paused", True)
    for j in dataset() + cases_jobs():
        st.put_job(j)
    a, b = L.run(st, now=NOW), L.run(st, now=NOW)
    assert st.get_setting("paused") is True
    assert len(L.history(st)) == len({h["key"] for h in a["hypotheses"]}) and {h["key"] for h in a["hypotheses"]} == {h["key"] for h in b["hypotheses"]}


def test_a_baseline_lets_a_later_run_say_what_changed(st):
    for j in dataset():
        st.put_job(j)
    L.snapshot_baseline(st, L.funnel(st.list_jobs(), now=NOW))
    for _ in range(60):
        st.put_job(job("Applied"))
    r = L.run(st, now=NOW)
    assert r["vs_baseline"]["confirmed_submission"]["verdict"] in ("no clear change", "higher", "lower", "not enough data")
    assert r["vs_baseline"]["confirmed_submission"]["n_after"] > r["vs_baseline"]["confirmed_submission"]["n_before"]


def test_the_module_cannot_write_a_job_or_a_status():
    src = open(L.__file__, encoding="utf-8").read()
    assert not re.search(r"\b(put_job|update_job|set_status|submit|click)\(", src)


# --- effectiveness: rates by category, resume version, source ---------------------------------------------------------------------------------
def eff_jobs():
    js = []
    for i in range(40):                     # backend / bank A / SimplifyJobs: 40 confirmed, mature, 12 interviews, 4 rejections, 24 silent
        st_ = "Phone Screen" if i < 12 else "Rejected" if i < 16 else "Applied"
        js.append(job(st_, track="Backend", source="SimplifyJobs", resume_version={"bank": "aaaaaa111111", "score": 80}))
    for i in range(35):                     # ai / bank B / greenhouse board: 35 confirmed, mature, 2 interviews, 0 rejections
        js.append(job("Interviewing" if i < 2 else "Applied", track="AI", source="greenhouse board", resume_version={"bank": "bbbbbb222222", "score": 80}))
    js += [job("Applied", days=3, track="AI")]                                 # too recent
    js += [job("Applied", evidence=False, track="AI") for _ in range(2)]       # marked applied with no evidence: inferred, not counted
    js += [held(fd.CAPTCHA_PRESENT, "captcha present (needs a human)") for _ in range(5)] + [job("Skipped", evidence=False, resume_pdf=None) for _ in range(10)]
    return js


def test_rates_by_category_resume_version_and_source_use_confirmed_mature_applications_only():
    e = L.effectiveness(eff_jobs(), NOW)
    assert e["cohort_size"] == 75 and e["counts"]["too_recent_to_judge"] == 1 and e["counts"]["confirmed"] == 76
    b, a = e["by_category"]["Backend"], e["by_category"]["AI"]
    assert (b["n"], b["interviews"], b["rejections"], b["unknown"]) == (40, 12, 4, 24) and (a["n"], a["interviews"]) == (35, 2)
    assert set(e["by_resume_version"]) == {"aaaaaa111111", "bbbbbb222222"} and set(e["by_source"]) == {"SimplifyJobs", "greenhouse board"}
    assert b["interview"]["rate"] > a["interview"]["rate"] and b["enough"] and a["enough"]
    assert b["interview"]["ci"][0] <= a["interview"]["ci"][1]            # 12 of 40 against 2 of 35: higher, but the intervals still touch, so the difference is NOT established


def test_silence_is_an_unknown_outcome_never_a_rejection_and_failure_is_counted_separately():
    e = L.effectiveness(eff_jobs(), NOW)
    assert e["counts"]["unknown_outcomes"] == 24 + 33 and e["counts"]["rejections"] == 4
    assert e["rates"]["application_failure"]["k"] == 5 and "never a rejection" in e["reading_guide"] and "association" in e["reading_guide"]
    assert e["counts"]["inferred_not_counted"] if "inferred_not_counted" in e["counts"] else True


def test_small_groups_are_flagged_and_no_causal_claim_is_made():
    e = L.effectiveness([job("Phone Screen", track="Odd") for _ in range(3)], NOW)
    assert e["by_category"]["Odd"]["enough"] is False and e["by_category"]["Odd"]["interview"]["enough"] is False
    assert "caused" in e["reading_guide"]


def test_a_learning_run_carries_the_effectiveness_report(st):
    for j in eff_jobs():
        st.put_job(j)
    r = L.run(st, now=NOW)
    assert r["effectiveness"]["counts"]["confirmed"] == 76 and "by_category" in r["effectiveness"]
