"""One owner-approved LinkedIn Easy Apply submission (localsubmit_linkedin.py). The real engine runs against the offline fake site
(tests/fake_linkedin.py; fake_linkedin.SUBMISSIONS is the ground truth for "Submit was clicked"). General AUTO_SUBMIT stays off throughout:
only a fresh approval naming exactly one job (and, when given, its exact resume file) lets one attempt through. Fictional data only."""
from __future__ import annotations

import pytest

import fake_linkedin
from jobai import cli, exclusions, linkedin_run, localsubmit
from jobai import localsubmit_linkedin as LL
from jobai.store import update_job
from tests.test_linkedin_safety import PASS, engine, kinds  # noqa: F401 - fixtures below reuse the safety harness
from tests.test_linkedin import li_store


@pytest.fixture(autouse=True)
def _consents(monkeypatch):
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)
    monkeypatch.delenv("LINKEDIN_DAILY_CAP", raising=False)


@pytest.fixture(scope="module")
def site():
    srv, base = fake_linkedin.serve()
    yield base
    srv.shutdown()


@pytest.fixture(autouse=True)
def clean():
    fake_linkedin.SUBMISSIONS.clear(); fake_linkedin.HITS.clear()


@pytest.fixture
def two(tmp_path):
    """Two LinkedIn jobs, each with a stored tailored resume; production (this store) paused; AUTO_SUBMIT off."""
    st, cfg, _ = li_store(tmp_path)
    jobs = [j for j in st.list_jobs() if j.get("ats") == "linkedin"]
    assert len(jobs) == 2 and cfg.auto_submit is False
    for n, j in enumerate(jobs):
        pdf = tmp_path / f"resume{n}.pdf"; pdf.write_bytes(b"%PDF-1.4 fictional " + str(n).encode())
        update_job(st, j["id"], resume_pdf=str(pdf), resume_tex="r.tex", track="SWE", ats_coverage=90, edits={"track": "SWE", "coverage": 90},
                   resume_version={"pdf_sha256": LL.file_sha256(pdf)})
    st.set_setting("paused", True)
    return st, cfg, [st.get_job(j["id"]) for j in jobs]


def test_without_an_approval_nothing_is_opened(two, site, tmp_path):
    st, cfg, (a, b) = two
    easy = engine(site, tmp_path)
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert "no owner approval" in out["refused"] and easy.calls == [] and fake_linkedin.SUBMISSIONS == []


def test_it_runs_only_while_production_is_paused(two, site, tmp_path):
    st, cfg, (a, b) = two
    st.set_setting("paused", False)
    localsubmit.approve(st, a["id"], by="owner, in chat")
    easy = engine(site, tmp_path)
    assert "not paused" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []


def test_the_approved_job_alone_is_submitted_once_and_recorded_with_its_confirmation(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat", resume_sha256=a["resume_version"]["pdf_sha256"])
    easy = engine(site, tmp_path)
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert easy.calls[0]["ids"] == [a["id"]] and easy.calls[0]["submit"] is True              # only the approved job reaches the engine
    assert len(fake_linkedin.SUBMISSIONS) == 1 and out["outcome"] == "submitted"
    ja, jb = st.get_job(a["id"]), st.get_job(b["id"])
    assert ja["status"] == "Applied" and ja.get("confirmation") and not ja.get("submit_claim")
    assert jb["status"] == "Not applied" and not jb.get("applied_at")                         # the other job is untouched
    assert st.get_setting(localsubmit.SETTING)["run"]                                         # the approval is spent
    again = LL.submit_linkedin_one(st, cfg, a["id"], easy=engine(site, tmp_path))
    assert again["refused"] and len(fake_linkedin.SUBMISSIONS) == 1


def test_an_approval_for_one_job_never_submits_another(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    easy = engine(site, tmp_path)
    assert "different job" in LL.submit_linkedin_one(st, cfg, b["id"], easy=easy)["refused"] and easy.calls == []


def test_a_different_resume_file_than_the_approved_one_is_refused(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat", resume_sha256="0" * 64)
    easy = engine(site, tmp_path)
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert "not the one the owner approved" in out["refused"] and easy.calls == [] and fake_linkedin.SUBMISSIONS == []


def test_an_excluded_company_is_never_submitted_even_when_approved_first(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    exclusions.add(st, "company", a["company"].upper(), by="owner")
    easy = engine(site, tmp_path)
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert "excluded by the owner" in out["refused"] and easy.calls == [] and fake_linkedin.SUBMISSIONS == []
    with pytest.raises(ValueError):
        localsubmit.approve(st, a["id"], by="owner, in chat")


def test_revoking_while_the_form_is_filled_stops_the_click(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    easy = engine(site, tmp_path, before_claim=lambda it: localsubmit.revoke(st))
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert fake_linkedin.SUBMISSIONS == [] and out["outcome"] in ("not_claimed", "not_attempted")
    j = st.get_job(a["id"])
    assert j["status"] != "Applied" and not j.get("submit_claim") and not j.get("applied_at")


def test_a_submit_without_a_confirmation_is_held_as_uncertain_and_never_retried(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=engine(site, tmp_path, kind="stuck"))
    j = st.get_job(a["id"])
    assert j["status"] == "Held" and not j.get("applied_at") and out["outcome"] == "held"
    localsubmit.approve(st, a["id"], by="owner, in chat")                                     # even a new approval cannot retry it
    easy = engine(site, tmp_path)
    assert "status 'Held'" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []


def test_an_approved_run_must_be_exactly_one_named_job():
    for kw in ({"only_id": None, "limit": 1, "submit": True}, {"only_id": "x", "limit": 2, "submit": True}, {"only_id": "x", "limit": 1, "submit": False}):
        with pytest.raises(ValueError):
            linkedin_run.apply_linkedin(None, None, approved_run="r", **kw)


def test_the_cli_routes_a_linkedin_job_to_the_linkedin_submit_and_approval_can_pin_the_resume(two, monkeypatch, capsys):
    st, cfg, (a, b) = two
    monkeypatch.setattr(cli, "open_store", lambda c: st, raising=False)
    assert cli.main(["jobai", "local-submit-approve", f"--id={a['id']}", "--by=owner, in chat", "--resume-sha256=" + "AB" * 32]) == 0
    assert st.get_setting(localsubmit.SETTING)["resume_sha256"] == "ab" * 32
    seen = {}
    monkeypatch.setattr(LL, "submit_linkedin_one", lambda s, c, jid, headless=True: seen.update(jid=jid, headless=headless) or {"id": jid})
    monkeypatch.setattr(localsubmit, "submit_one", lambda *a, **k: pytest.fail("a LinkedIn job must not go to the ATS submit"))
    assert cli.main(["jobai", "local-submit", f"--id={a['id']}"]) == 0
    assert seen == {"jid": a["id"], "headless": False}                                        # LinkedIn always runs in a visible window
    exclusions.add(st, "company", b["company"], by="owner")
    assert cli.main(["jobai", "local-submit-approve", f"--id={b['id']}", "--by=owner"]) == 2 and "excluded" in capsys.readouterr().out


# --- gate verification requested by the owner (2026-11-28): expiry, revocation, fingerprint, one attempt, no unrelated job ---------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402


def test_an_expired_approval_opens_nothing_and_one_inside_its_window_is_accepted(two, site, tmp_path):
    st, cfg, (a, b) = two
    past = datetime.now(timezone.utc) - timedelta(minutes=localsubmit.APPROVAL_TTL_MIN, seconds=1)
    localsubmit.approve(st, a["id"], by="owner, in chat", now=past)
    easy = engine(site, tmp_path)
    assert "expired" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []
    almost = datetime.now(timezone.utc) - timedelta(minutes=localsubmit.APPROVAL_TTL_MIN - 1)
    localsubmit.approve(st, a["id"], by="owner, in chat", now=almost)
    assert LL.submit_linkedin_one(st, cfg, a["id"], easy=engine(site, tmp_path))["outcome"] == "submitted"


def test_an_approval_that_expires_while_the_form_is_filled_stops_the_click(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")

    def expire(it):
        rec = dict(st.get_setting(localsubmit.SETTING))
        rec["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds")
        st.set_setting(localsubmit.SETTING, rec)
    LL.submit_linkedin_one(st, cfg, a["id"], easy=engine(site, tmp_path, before_claim=expire))
    assert fake_linkedin.SUBMISSIONS == [] and st.get_job(a["id"])["status"] != "Applied"


def test_revoking_before_the_start_refuses_and_opens_nothing(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    localsubmit.revoke(st)
    easy = engine(site, tmp_path)
    assert "no owner approval" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []
    assert any(e["kind"] == "submit_approval_revoked" for e in st.list_events(50))


def test_a_resume_file_changed_after_the_approval_is_refused(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat", resume_sha256=a["resume_version"]["pdf_sha256"])
    with open(a["resume_pdf"], "ab") as f:
        f.write(b"\n% edited after approval")
    easy = engine(site, tmp_path)
    assert "not the one the owner approved" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []


def test_linkedin_swapping_the_uploaded_file_holds_before_submit(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat", resume_sha256=a["resume_version"]["pdf_sha256"])
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=engine(site, tmp_path, kind="swap"))
    assert fake_linkedin.SUBMISSIONS == [] and out["outcome"] in ("held", "not_claimed", "failed") and st.get_job(a["id"])["status"] != "Applied"


def test_a_second_run_cannot_use_an_approval_another_run_reserved(two, site, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    rec = dict(st.get_setting(localsubmit.SETTING)); rec["run"] = "another-run"
    st.set_setting(localsubmit.SETTING, rec)                                   # a first attempt has already reserved it
    easy = engine(site, tmp_path)
    assert "already used" in LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)["refused"] and easy.calls == []


def test_when_the_approved_job_no_longer_qualifies_no_other_job_is_opened_instead(two, site, tmp_path):
    st, cfg, (a, b) = two
    update_job(st, a["id"], match=0)                                           # below the run's minimum: the narrowed pick is empty
    localsubmit.approve(st, a["id"], by="owner, in chat")
    easy = engine(site, tmp_path)
    out = LL.submit_linkedin_one(st, cfg, a["id"], easy=easy)
    assert easy.calls == [] and fake_linkedin.SUBMISSIONS == [] and out["outcome"] == "not_attempted"
    assert st.get_job(b["id"])["status"] == "Not applied" and st.get_setting(localsubmit.SETTING)["run"]   # nothing else; the approval is spent


def test_an_approval_never_turns_a_normal_linkedin_run_into_a_submitting_one(two, site, tmp_path):
    st, cfg, (a, b) = two
    st.set_setting("paused", False)
    localsubmit.approve(st, a["id"], by="owner, in chat")
    easy = engine(site, tmp_path)
    out = linkedin_run.apply_linkedin(st, cfg, easy=easy)                      # submit=None: AUTO_SUBMIT decides, and it is off
    assert all(c["submit"] is False for c in easy.calls) and fake_linkedin.SUBMISSIONS == [] and out["submitted"] == 0


def test_the_ats_submit_path_refuses_a_linkedin_job(two, tmp_path):
    st, cfg, (a, b) = two
    localsubmit.approve(st, a["id"], by="owner, in chat")
    out = localsubmit.submit_one(st, cfg, a["id"], apply_fn=lambda *x, **k: pytest.fail("a LinkedIn job must never reach the ATS engine"))
    assert "LinkedIn" in out["refused"]
