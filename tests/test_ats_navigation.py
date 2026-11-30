"""Phase 4 / P4-5: navigation recovery and session restoration. Synthetic stateful pages; nothing here submits and nothing logs in:
a login wall or a bot check is reported, never worked around."""
import json

from jobai import formdiag as fd
from test_ats_matrix import P
from test_form_recovery import PASS_QA, browser, mount, resume, run  # noqa: F401 - shared fixtures

BASE = "https://jobs.example-nav.test"
FORM = ('<label for=name>Full name *</label><input id=name name=name required>'
        '<label for=email>Email *</label><input id=email name=email type=email required>'
        '<label for=phone>Phone</label><input id=phone name=phone>'
        '<label for=cv>Resume *</label><input id=cv type=file name=resume required>')


def doc(body: str, button: str = "<button type=submit id=go>Submit application</button>") -> str:
    return f"<html><body><form action='/submit'>{body}{button}</form></body></html>"


def step1(next_url: str) -> str:
    return ("<html><body><form onsubmit=\"return false\"><label for=name>Full name *</label><input id=name name=name required>"
            "<label for=email>Email *</label><input id=email name=email type=email required>"
            "<label for=phone>Phone</label><input id=phone name=phone>"
            f"<button type=button onclick=\"location.href='{next_url}'\">Next</button></form></body></html>")


def test_a_transient_load_failure_is_retried_once_before_anything_is_filled(mount, resume, tmp_path):
    m = mount([(BASE + "/apply", doc(FORM))])
    real = m._handle
    state = {"n": 0}

    def handle(route):                                           # the first document request fails at the network level
        if route.request.resource_type == "document" and state["n"] == 0:
            state["n"] = 1
            return route.abort("connectionreset")
        return real(route)
    m.ctx.unroute("**/*"); m.ctx.route("**/*", handle)
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and len(m.posts) == 0, r


def test_a_page_that_never_loads_is_a_result_not_an_exception(mount, resume, tmp_path):
    m = mount([("https://elsewhere.test/", "x")])                  # every request to BASE is aborted
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "failed" and r.code == fd.ENGINE_ERROR and "load" in r.reason.lower(), r


def test_a_multi_step_form_whose_next_step_is_a_real_page_load_is_filled_to_the_end(mount, resume, tmp_path):
    step2 = doc('<label for=cv>Resume *</label><input id=cv type=file name=resume required>'
                '<label for=loc>Current location</label><input id=loc name=loc>')
    m = mount([(BASE + "/apply/step2", step2), (BASE + "/apply", step1("/apply/step2"))])
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and r.diag.get("steps", 0) >= 2 and any(q["type"] == "file" and q["status"] == "filled" for q in r.qa), r
    assert len(m.posts) == 0


LOGIN = ("<html><body><h1>Sign in to continue</h1><form><label for=u>Email</label><input id=u name=u>"
         "<label for=p>Password</label><input id=p name=p type=password><button>Sign in</button></form></body></html>")


def test_a_session_that_expires_between_steps_is_reported_as_a_login_wall_not_filled_or_submitted(mount, resume, tmp_path):
    m = mount([(BASE + "/apply/step2", LOGIN), (BASE + "/apply", step1("/apply/step2"))])
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=True, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code == fd.AUTH_REQUIRED, r
    assert len(m.posts) == 0 and m.page.evaluate("document.getElementById('p') && document.getElementById('p').value") in ("", None)


def test_a_next_that_lands_on_a_page_with_no_form_is_not_called_ready(mount, resume, tmp_path):
    listing = ("<html><body><h1>Open positions</h1><p>Browse our current openings across engineering, design and sales teams.</p>"
               "<a href='/x'>Software Engineer</a></body></html>")
    m = mount([(BASE + "/jobs", listing), (BASE + "/apply", step1("/jobs"))])
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "held" and r.code in (fd.FORM_UNRECOGNISED, fd.FORM_NEVER_RENDERED), r
    assert len(m.posts) == 0


def test_a_review_step_with_no_inputs_but_a_submit_button_is_still_ready(mount, resume, tmp_path):
    first = ("<html><body><form onsubmit=\"return false\"><label for=name>Full name *</label><input id=name name=name required>"
             "<label for=email>Email *</label><input id=email name=email type=email required>"
             "<label for=cv>Resume *</label><input id=cv type=file name=resume required>"
             "<button type=button onclick=\"location.href='/apply/review'\">Continue</button></form></body></html>")
    review = ("<html><body><form action='/submit'><h2>Review your application</h2><p>Name, email and resume are attached. "
              "Check everything and submit.</p><button type=submit>Submit application</button></form></body></html>")
    m = mount([(BASE + "/apply/review", review), (BASE + "/apply", first)])
    r = run(m, BASE + "/apply", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and len(m.posts) == 0, r


def test_an_apply_link_that_opens_a_popup_is_followed_on_the_same_page(mount, resume, tmp_path):
    landing = ("<html><body><h1>Software Engineer, New Grad</h1><p>" + "Join our team and build things that matter to thousands of people. " * 4 +
               "</p><a href='/apply' target=_blank>Apply</a></body></html>")
    m = mount([(BASE + "/apply", doc(FORM)), (BASE + "/job", landing)])
    r = run(m, BASE + "/job", resume, tmp_path, profile=P, submit=False, qa_fn=PASS_QA)
    assert r.outcome == "dry_run_ok" and len(m.posts) == 0, r


# --- saved sessions -----------------------------------------------------------------------------------------------------------
def test_a_corrupt_saved_session_file_is_ignored_and_never_stops_the_batch(browser, tmp_path, monkeypatch):
    from jobai.applier import new_context
    d = tmp_path / "auth"; d.mkdir()
    (d / "jobs.example-nav.test.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("JOBAI_AUTH_DIR", str(d))
    ctx, used = new_context(browser, BASE + "/apply")
    try:
        assert ctx.new_page() and used is False
    finally:
        ctx.close()


def test_a_valid_saved_session_is_used_and_reported(browser, tmp_path, monkeypatch):
    from jobai.applier import new_context
    d = tmp_path / "auth"; d.mkdir()
    (d / "jobs.example-nav.test.json").write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    monkeypatch.setenv("JOBAI_AUTH_DIR", str(d))
    ctx, used = new_context(browser, BASE + "/apply")
    try:
        assert used is True
    finally:
        ctx.close()


def test_with_no_saved_session_the_context_is_plain(browser, monkeypatch):
    from jobai.applier import new_context
    monkeypatch.delenv("JOBAI_AUTH_DIR", raising=False)
    ctx, used = new_context(browser, BASE + "/apply")
    try:
        assert used is False
    finally:
        ctx.close()
