"""The seven unreadable forms: firewall 403s, login screens, a 'ready' page that was only a job description, and a company page that
really is a Greenhouse form. Browser tests answer every request from fixtures; nothing touches the network or submits anything."""
import json
from datetime import date

import httpx
import pytest
from playwright.sync_api import sync_playwright

from jobai import apply_url, formdiag as fd, pipeline, preflight
from jobai.config import load_config
from jobai.preflight import check_page
from jobai.store import SqliteStore


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


def page_for(browser, pages):
    ctx = browser.new_context(viewport={"width": 1280, "height": 1600})
    def handle(route):
        bare = route.request.url.split("?")[0]
        for prefix, body in pages:
            if bare.startswith(prefix):
                return route.fulfill(status=200, content_type="text/html", body=body)
        return route.abort()
    ctx.route("**/*", handle)
    return ctx, ctx.new_page()


FORBIDDEN = "<html><head><title>403 Forbidden</title></head><body><h1>403 Forbidden</h1></body></html>"
AKAMAI = ("<html><body><h1>Access Denied</h1><p>You don't have permission to access \"http://www.quorvane.example/company/careers/job.1?\" on this server."
          "</p><p>Reference #18.1a2b3c4d.1700000000.1234abc</p></body></html>")
ORACLE = ("<html><body><h1>Job application form</h1><p>Authentication screen. Please provide email address</p><p>Get started right away by simply "
          "entering your email.</p><input type=email name=e placeholder='Email'><button>Next</button></body></html>")
JOBPAGE = ("<html><body><h1>Software Development Engineer</h1><p>" + "Build and ship software at scale with a great team. " * 8 + "</p>"
           "<input type=file style='display:none'><a href='/careers/apply?pid=1'>Apply now</a></body></html>")
SIGNIN = ("<html><body><h2>Sign in to continue to apply</h2><p>Use your Microsoft or work account.</p><input type=email placeholder='Email'>"
          "<button>Next</button></body></html>")


@pytest.mark.parametrize("html,name", [(FORBIDDEN, "403"), (AKAMAI, "akamai")])
def test_firewall_pages_are_bot_protection_not_unreadable_forms(browser, html, name):
    """Four employers' career sites (403) and Quorvane's own site (Access Denied) were filed as 'form not recognised'."""
    ctx, p = page_for(browser, [("https://careers.example.test/jobs", html)])
    res = check_page(p, "https://careers.example.test/jobs/1?icims=1")
    ctx.close()
    assert res["class"] == fd.HUMAN_VERIFICATION_REQUIRED and res["code"] == fd.BOT_PROTECTION, (name, res)


def test_oracle_style_authentication_screen_is_a_login_wall(browser):
    """A bank's Oracle Apply flow opens on an email authentication screen with fewer than three fields."""
    ctx, p = page_for(browser, [("https://hcm.example.test/apply", ORACLE)])
    res = check_page(p, "https://hcm.example.test/apply/email")
    ctx.close()
    assert res["class"] == fd.AUTH_REQUIRED_PF and res["code"] == fd.AUTH_REQUIRED, res


def test_apply_link_is_followed_before_a_one_hidden_input_page_is_called_ready(browser):
    """A large employer: the job page held one hidden file input, so it was 'ready' and the Apply now link was never followed."""
    ctx, p = page_for(browser, [("https://apply.example.test/careers/apply", SIGNIN), ("https://apply.example.test/careers/job", JOBPAGE)])
    res = check_page(p, "https://apply.example.test/careers/job/1")
    ctx.close()
    assert res["diag"]["followed"] == ["Apply now"], res
    assert res["class"] == fd.AUTH_REQUIRED_PF and res["code"] == fd.AUTH_REQUIRED, res


def test_a_weak_looking_page_with_no_apply_link_is_still_taken_as_it_is(browser):
    only = "<html><body><h1>Upload your resume</h1><input type=file name=r><input name=n><button>Send</button></body></html>"
    ctx, p = page_for(browser, [("https://x.example.test/u", only)])
    res = check_page(p, "https://x.example.test/u")
    ctx.close()
    assert res["class"] == fd.AUTOMATION_READY                                    # no regression for tiny genuine forms


MS_SIGNIN = ("<html><body><h2>Sign in</h2><p>Select a method below to Sign in. This allows you to access your profile or begin a new application.</p>"
             "<button>Sign in using Microsoft</button><button>Sign in using LinkedIn</button><p>First time here? Create an account</p></body></html>")


def test_microsoft_method_picker_sign_in_page_is_a_login_wall(browser):
    ctx, p = page_for(browser, [("https://apply.example.test/careers/apply", MS_SIGNIN), ("https://apply.example.test/careers/job", JOBPAGE)])
    res = check_page(p, "https://apply.example.test/careers/job/1")
    ctx.close()
    assert res["class"] == fd.AUTH_REQUIRED_PF and res["diag"]["followed"] == ["Apply now"]


# ---- Greenhouse resolver ------------------------------------------------------------------------------------------------

REAL_CLIENT = httpx.Client                                  # captured before any test patches httpx.Client


def client(routes):
    def handler(req):
        for frag, (code, body) in routes.items():
            if frag in str(req.url):
                return httpx.Response(code, json=body)
        return httpx.Response(404, json={})
    return REAL_CLIENT(transport=httpx.MockTransport(handler), follow_redirects=True)


QUORVANE = {"company": "Quorvane", "title": "Software Engineer - Virtual Platform", "ats": "other",
          "url": "https://www.quorvane.example/company/careers/departments/job.1234567?gh_jid=1234567",
          "apply_url": "https://www.quorvane.example/company/careers/departments/job.1234567?gh_jid=1234567"}
POSTING = {"id": 1234567, "title": "Software Engineer - Virtual Platform", "company_name": "Quorvane", "absolute_url": "https://www.quorvane.example/x"}


def test_quorvane_resolves_to_the_verified_greenhouse_embed_form():
    c = client({"boards/quorvane/jobs/1234567": (200, POSTING)})
    r = apply_url.resolve(QUORVANE, c)
    assert r["apply_url"] == "https://job-boards.greenhouse.io/embed/job_app?for=quorvane&token=1234567" and r["ats"] == "greenhouse" and r["board"] == "quorvane"


def test_the_exact_job_id_and_company_must_match_or_nothing_is_substituted():
    assert apply_url.resolve(QUORVANE, client({"boards/quorvane/jobs/1234567": (200, {**POSTING, "id": 999})})) is None          # a different job
    assert apply_url.resolve(QUORVANE, client({"boards/quorvane/jobs/1234567": (200, {**POSTING, "company_name": "Quorvale"})})) is None   # a different company
    assert apply_url.resolve(QUORVANE, client({})) is None                                                                       # not published / unreachable
    assert apply_url.resolve({**QUORVANE, "company": "Acme"}, client({"boards/quorvane/jobs/1234567": (200, POSTING)})) is None      # board belongs to someone else


def test_only_company_hosted_greenhouse_links_are_touched():
    assert apply_url.gh_job_id("https://www.quorvane.example/x?gh_jid=1234567") == "1234567"
    assert apply_url.gh_job_id("https://job-boards.greenhouse.io/quorvane/jobs/1234567?gh_jid=1234567") is None      # already a Greenhouse URL
    assert apply_url.gh_job_id("https://careers.brenmoor.example/jobs/12345?icims=1") is None


def test_slug_candidates_come_from_the_company_and_the_site_name():
    assert apply_url.slug_candidates(QUORVANE)[0] == "quorvane"
    assert "tessalineinc" in apply_url.slug_candidates({"company": "Tessaline, Inc.", "url": "https://careers.tessalineinc.example/job?gh_jid=1"})


def test_upgrade_stores_the_verified_form_once_and_leaves_other_jobs_alone(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    other = {"id": "o", "company": "Brenmoor", "title": "x", "ats": "other", "url": "https://careers.brenmoor.example/jobs/12345?icims=1", "apply_url": "https://careers.brenmoor.example/jobs/12345?icims=1", "status": "Held"}
    rub = {"id": "r", "status": "Held", **QUORVANE}
    st.put_job(rub); st.put_job(other)
    monkeypatch.setattr(apply_url.httpx, "Client", lambda **k: client({"boards/quorvane/jobs/1234567": (200, POSTING)}))
    say = []
    out = apply_url.upgrade(st, [dict(rub), dict(other)], lambda s, a, j, t: say.append(t))
    r = st.get_job("r")
    assert r["apply_url"].startswith("https://job-boards.greenhouse.io/embed/job_app?for=quorvane") and r["ats"] == "greenhouse" and r["apply_resolved"]["board"] == "quorvane"
    assert st.get_job("o")["apply_url"] == other["apply_url"]                         # untouched
    assert any("verified on Greenhouse board 'quorvane'" in t for t in say)
    calls = []
    monkeypatch.setattr(apply_url.httpx, "Client", lambda **k: calls.append(1) or client({}))
    apply_url.upgrade(st, [st.get_job("r")], None)
    assert calls == []                                                                # resolved once: no second lookup
    assert out


def test_pipeline_uses_the_resolved_greenhouse_form_for_preflight_and_applying(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_CAP", "3"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    st.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
    st.put_job({"id": "r", "title": "Software Engineer, New Grad", "description": "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git.",
                "has_jd": True, "match": 95, "sponsorship": "silent", "posted": date.today().isoformat(), "status": "Not applied", "attempts": 0,
                "matched": [], "missing": [], "type": "New Grad", "source": "t", **{k: v for k, v in QUORVANE.items() if k != "title"}})
    monkeypatch.setattr(apply_url, "resolve", lambda job, c: {"apply_url": "https://job-boards.greenhouse.io/embed/job_app?for=quorvane&token=1234567", "ats": "greenhouse",
                                                               "board": "quorvane", "job_id": "1234567", "title": "x"})
    seen = []
    monkeypatch.setattr(preflight, "check_many", lambda cands, **k: seen.extend(c["apply_url"] for c in cands) or {})
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: iter(()))
    pipeline.run_apply(st, load_config(), submit=False, sleep=lambda s: None)
    assert seen and seen[0].startswith("https://job-boards.greenhouse.io/embed/job_app?for=quorvane")
    assert st.get_job("r")["ats"] == "greenhouse"
