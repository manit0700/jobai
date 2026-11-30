"""LinkedIn posting check at apply time. No network: LinkedIn's guest endpoints are answered by httpx.MockTransport."""
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from jobai import linkedin_check as lc, pipeline
from jobai.config import load_config
from jobai.store import SqliteStore

REAL = httpx.Client


def card(title, company, loc, jid, when="2026-10-25"):
    return (f'<li><div class="base-card"><a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/{title.lower().replace(" ", "-")}-at-{company.lower()}-{jid}?trk=x"></a>'
            f'<h3 class="base-search-card__title">{title}</h3><h4 class="base-search-card__subtitle"><a>{company}</a></h4>'
            f'<span class="job-search-card__location">{loc}</span><time datetime="{when}"></time></div></li>')


def posting(seniority="Not Applicable", body="Build services in Python.", closed=False, applicants="Over 200 applicants"):
    note = "No longer accepting applications" if closed else ""
    return (f"<div><h1>Role</h1><span>3 weeks ago</span><span>{applicants}</span><div>{body} {note}</div>"
            f"<ul><li>Seniority level {seniority}</li><li>Employment type Full-time</li><li>Job function Engineering</li></ul></div>")


def client(search_html, posting_html):
    def handler(req):
        if "seeMoreJobPostings" in str(req.url):
            return httpx.Response(200, text=search_html)
        if "jobPosting/" in str(req.url):
            return httpx.Response(200, text=posting_html)
        return httpx.Response(404)
    return REAL(transport=httpx.MockTransport(handler))


JOB = {"id": "j", "company": "iKelvane", "title": "Python Engineer and Developer - Associate", "status": "Not applied"}
SEARCH = "<ul>" + card("Python Engineer and Developer - Associate", "iKelvane", "Stamford, CT", 4100000011) + card("Software Engineer", "Brookhurst Kelvane Management", "New York, NY", 4100000022) + "</ul>"


def test_cards_are_parsed_and_only_the_right_company_and_title_match():
    cards = lc.parse_cards(SEARCH)
    assert [c["id"] for c in cards] == ["4100000011", "4100000022"] and cards[0]["location"] == "Stamford, CT"
    assert lc.match_card(JOB, cards)["id"] == "4100000011"
    assert lc.match_card({**JOB, "company": "Kelvane One"}, cards) is None                       # another company never matches
    assert lc.match_card({**JOB, "title": "Quantum Chef"}, cards) is None                        # a different title at the right company does not match


def test_posting_details_are_read():
    p = lc.parse_posting(posting("Mid-Senior level", "Qualifications: 5+ years of Python development experience and 2 years of SQL experience."))
    assert p["seniority"] == "Mid-Senior level" and p["years_required"] == 5 and p["applicants"] == "Over 200" and not p["closed"]
    assert lc.parse_posting(posting(closed=True))["closed"]
    assert lc.parse_posting(posting(body="No experience required."))["years_required"] is None


@pytest.mark.parametrize("res,approved,override,expect", [
    ({"found": True, "closed": True}, False, False, ("skip", "no longer accepting")),
    ({"found": True, "closed": True}, True, True, ("skip", "no longer accepting")),                # closed beats approval and override
    ({"found": True, "seniority": "Mid-Senior level"}, False, False, ("skip", "seniority")),
    ({"found": True, "seniority": "Mid-Senior level"}, True, False, ("confirm", "seniority")),      # approved: held for their word
    ({"found": True, "seniority": "Mid-Senior level"}, True, True, None),                           # they looked and approved anyway
    ({"found": True, "years_required": 10}, True, False, ("confirm", "10+ years")),
    ({"found": True, "years_required": 5}, False, False, ("skip", "5+ years")),
    ({"found": True, "years_required": 2, "seniority": "Associate"}, False, False, None),
    ({"found": True, "seniority": "Entry level", "years_required": None}, False, False, None),
    ({"found": False}, False, False, None),                                                          # not on LinkedIn: carry on
    ({}, False, False, None),
])
def test_verdict_rules(res, approved, override, expect):
    v = lc.verdict(res, approved, override)
    assert (v is None) if expect is None else (v[0] == expect[0] and expect[1] in v[1])


def mk_store(tmp_path, *jobs):
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    for j in jobs:
        st.put_job({"ats": "greenhouse", "matched": [], "missing": [], **j})
    return st


def test_screen_skips_a_closed_and_a_senior_posting_and_keeps_a_normal_one(tmp_path):
    st = mk_store(tmp_path, JOB, {**JOB, "id": "k", "company": "Other Co", "title": "Junior Engineer"})
    saw = []
    kept = lc.screen(st, [dict(JOB)], lambda s, a, j, t: saw.append(t), client(SEARCH, posting(closed=True)), sleep=lambda s: None)
    assert kept == [] and st.get_job("j")["status"] == "Skipped" and "no longer accepting" in st.get_job("j")["skip_reasons"][0]
    st2 = mk_store(tmp_path / "b", dict(JOB))
    assert lc.screen(st2, [dict(JOB)], None, client(SEARCH, posting("Mid-Senior level")), sleep=lambda s: None) == []
    st3 = mk_store(tmp_path / "c", dict(JOB))
    kept = lc.screen(st3, [dict(JOB)], lambda s, a, j, t: saw.append(t), client(SEARCH, posting("Associate", "2 years of Python development experience")), sleep=lambda s: None)
    assert [j["id"] for j in kept] == ["j"] and st3.get_job("j")["linkedin"]["found"] and any("LinkedIn check" in t for t in saw)


def test_a_job_not_listed_or_an_unreachable_linkedin_never_blocks_applying(tmp_path):
    st = mk_store(tmp_path, JOB)
    assert len(lc.screen(st, [dict(JOB)], None, client("<ul></ul>", ""), sleep=lambda s: None)) == 1
    down = REAL(transport=httpx.MockTransport(lambda req: httpx.Response(429)))
    st2 = mk_store(tmp_path / "b", dict(JOB))
    assert len(lc.screen(st2, [dict(JOB)], None, down, sleep=lambda s: None)) == 1
    assert "error" in st2.get_job("j")["linkedin"]                                       # recorded, and retried next time (errors are not cached)


def test_results_are_cached_for_a_week_and_lookups_are_capped(tmp_path):
    fresh = {**JOB, "linkedin": {"found": True, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
    st = mk_store(tmp_path, JOB)
    calls = []
    c = REAL(transport=httpx.MockTransport(lambda req: calls.append(1) or httpx.Response(200, text="<ul></ul>")))
    lc.screen(st, [fresh], None, c, sleep=lambda s: None)
    assert calls == []                                                                  # cached: no request at all
    old = {**JOB, "linkedin": {"found": True, "checked_at": (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")}}
    lc.screen(st, [old], None, c, sleep=lambda s: None)
    assert calls                                                                        # stale: looked up again
    many = [{**JOB, "id": f"m{i}"} for i in range(40)]
    for j in many:
        st.put_job({**j, "ats": "greenhouse", "matched": [], "missing": []})
    calls.clear()
    lc.screen(st, many, None, c, sleep=lambda s: None)
    assert len(calls) == lc.MAX_LOOKUPS                                                 # one search per job, capped (a miss needs no second request)


def test_pipeline_drops_a_job_linkedin_contradicts_before_any_page_load(tmp_path, monkeypatch):
    from jobai import preflight
    monkeypatch.setenv("DAILY_CAP", "3"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path)); monkeypatch.setenv("JOBAI_LINKEDIN_CHECK", "1")
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    st.put_job({"id": "g", "company": "Acme", "title": "Software Engineer, New Grad", "description": "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git.",
                "has_jd": True, "match": 95, "sponsorship": "silent", "posted": date.today().isoformat(), "status": "Not applied", "attempts": 0, "ats": "greenhouse",
                "url": "https://job-boards.greenhouse.io/acme/jobs/1", "apply_url": "https://job-boards.greenhouse.io/acme/jobs/1", "matched": [], "missing": [], "type": "New Grad", "source": "t"})
    monkeypatch.setattr(lc, "lookup", lambda c, j: {"found": True, "seniority": "Director", "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    loaded = []
    monkeypatch.setattr(preflight, "check_many", lambda cands, **k: loaded.extend(c["id"] for c in cands) or {})
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: iter(()))
    pipeline.run_apply(st, load_config(), submit=True, sleep=lambda s: None)
    assert st.get_job("g")["status"] == "Skipped" and "Director" in st.get_job("g")["skip_reasons"][0] and "g" not in loaded


def test_an_approved_job_that_linkedin_contradicts_is_held_for_the_owner_and_his_approval_overrides(tmp_path):
    st = mk_store(tmp_path, {**JOB, "approved": True, "status": "Ready to Submit"})
    senior = client(SEARCH, posting("Mid-Senior level", "10+ years of Python development experience"))
    kept = lc.screen(st, [dict(st.get_job("j"))], None, senior, sleep=lambda s: None)
    j = st.get_job("j")
    assert kept == [] and j["status"] == "Held" and j["hold"]["code"] == "LINKEDIN_CONFLICT" and j["hold"]["who"] == "you"
    st.put_job({**j, "status": "Ready to Submit", "linkedin_override": True, "hold": None})               # what the dashboard's Approve does
    kept = lc.screen(st, [dict(st.get_job("j"))], None, senior, sleep=lambda s: None)
    assert [x["id"] for x in kept] == ["j"]


def test_dashboard_approve_of_a_linkedin_conflict_sets_the_override(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    from jobai import formdiag as fd
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite")); monkeypatch.setenv("DASHBOARD_PASSWORD", "pw"); monkeypatch.setenv("SESSION_SECRET", "s")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    app_mod.store.put_job({**JOB, "ats": "greenhouse", "status": "Held", "hold": fd.hold_card(fd.LINKEDIN_CONFLICT, "senior"), "matched": [], "missing": []})
    c = TestClient(app_mod.app, follow_redirects=False)
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    assert c.post("/api/jobs/j/approve").json()["ok"] is True
    j = app_mod.store.get_job("j")
    assert j["status"] == "Ready to Submit" and j["linkedin_override"] and j["hold"] is None
