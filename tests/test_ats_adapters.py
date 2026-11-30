"""P4-2: the ATS adapter interface (extract, fill, validate, detect_restriction) around the generic engine. Nothing here submits."""
import pytest

from jobai import ats, formdiag as fd
from jobai.answers import build_profile
from jobai.config import load_config
from test_ats_matrix import LEVER, UNKNOWN, page
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - shared fixtures

P = build_profile(load_config())


@pytest.mark.parametrize("url,name", [
    ("https://boards.greenhouse.io/acme/jobs/1", "greenhouse"),
    ("https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1", "greenhouse"),
    ("https://jobs.lever.co/acme/abc/apply", "lever"),
    ("https://jobs.ashbyhq.com/acme/abc/application", "ashby"),
    ("https://apply.workable.com/acme/j/ABC123/", "workable"),
    ("https://acme.recruitee.com/o/engineer", "recruitee"),
    ("https://acme.applytojob.com/apply/abc", "jazzhr"),
    ("https://acme.breezy.hr/p/abc", "breezy"),
    ("https://ats.rippling.com/acme/jobs/1", "rippling"),
])
def test_each_supported_ats_host_gets_its_adapter(url, name):
    assert ats.adapter_for(url).name == name


def test_unknown_missing_or_lookalike_hosts_get_the_generic_adapter_and_never_raise():
    for url in ("https://careers.example.com/apply", "", None, "not a url", "https://notworkable.com/x", "https://workable.com.evil.test/x",
                "https://evil.test/?u=https://jobs.lever.co/"):
        assert ats.adapter_for(url) is ats.GENERIC, url


def test_adapter_names_and_hosts_are_unique():
    names = ats.names()
    assert len(names) == len(set(names))
    hosts = [h for a in ats.ADAPTERS for h in a.hosts]
    assert len(hosts) == len(set(hosts))


def test_workable_entry_url_points_at_the_apply_form_once_and_others_are_unchanged():
    w = ats.adapter_for("https://apply.workable.com/acme/j/ABC123/")
    assert w.entry_url("https://apply.workable.com/acme/j/ABC123/") == "https://apply.workable.com/acme/j/ABC123/apply"
    assert w.entry_url("https://apply.workable.com/acme/j/ABC123/apply") == "https://apply.workable.com/acme/j/ABC123/apply"
    assert ats.adapter_for("https://jobs.lever.co/acme/abc").entry_url("https://jobs.lever.co/acme/abc") == "https://jobs.lever.co/acme/abc"
    assert w.known_risks, "the documented Workable submit risk is carried on the adapter"


def snap(**kw):
    return {"fields": 0, "files": 0, "password": False, "text": "", "frame_urls": [], "captcha": False, **kw}


def test_detect_restriction_reports_login_bot_check_and_captcha_and_passes_a_ready_form():
    a = ats.GENERIC
    assert a.detect_restriction(snap(fields=6, files=1, text="Apply for this job " * 5)) is None
    login = a.detect_restriction(snap(password=True, fields=2, text="Sign in to continue " * 4))
    assert login and login.code == fd.AUTH_REQUIRED
    bot = a.detect_restriction(snap(text="Access is temporarily restricted. We detected unusual activity."))
    assert bot and bot.code == fd.BOT_PROTECTION and "needs a human" in bot.reason
    cap = a.detect_restriction(snap(fields=6, files=1, captcha=True, text="Apply " * 20))
    assert cap and cap.code == fd.CAPTCHA_PRESENT


def test_the_four_operations_work_through_an_adapter_on_a_live_page_without_submitting(mount, resume):
    url = "https://jobs.lever.co/acme/abc/apply"
    m = mount([(url, page("lever"))])
    a = ats.adapter_for(url)
    m.page.goto(url)
    snapshot, path = a.extract(m.page)
    assert snapshot["fields"] >= 5 and snapshot["files"] == 1 and a.detect_restriction(snapshot) is None
    before = a.validate(snapshot["frame"])
    assert before, "required fields start empty"
    filled, req, opt = a.fill(m.page, P, str(resume), frame=snapshot["frame"])
    assert filled >= 4 and req == []
    assert a.validate(snapshot["frame"]) == [] and len(m.posts) == 0


def test_validate_names_a_required_question_the_fill_could_not_answer(mount, resume):
    url = "https://jobs.lever.co/acme/abc/apply"
    m = mount([(url, page("lever", UNKNOWN))])
    a = ats.adapter_for(url)
    m.page.goto(url)
    snapshot, _ = a.extract(m.page)
    _, req, _ = a.fill(m.page, P, str(resume), frame=snapshot["frame"])
    assert any("programming paradigm" in x.lower() for x in req)
    assert any("programming paradigm" in x.lower() for x in a.validate(snapshot["frame"]))


def test_a_real_host_url_goes_through_its_adapter_and_is_prepared_never_submitted(mount, resume, tmp_path):
    url = "https://jobs.lever.co/acme/abc/apply"
    m = mount([(url, page("lever"))])
    r = run(m, url, resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and r.diag.get("qa_verdict") == "PASS" and len(m.posts) == 0


def test_an_adapter_cannot_skip_the_qa_gate(mount, resume, tmp_path):
    url = "https://jobs.lever.co/acme/abc/apply"
    m = mount([(url, page("lever"))])
    r = run(m, url, resume, tmp_path, profile=P, submit=True, qa_fn=None)
    assert r.outcome == "held" and r.code == fd.QA_BLOCKED and len(m.posts) == 0
