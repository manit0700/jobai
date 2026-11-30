"""Employment-type filter: only entry-level FULL-TIME roles are applied to. No network: ATS APIs are answered by httpx.MockTransport."""
import json
from datetime import date

import httpx
import pytest

from jobai import capability, employment as em
from jobai.filters import check_eligibility
from jobai.store import SqliteStore


def client(routes: dict) -> httpx.Client:
    """routes: url-substring -> (status, body | redirect Location)"""
    def handler(req: httpx.Request) -> httpx.Response:
        for frag, (code, body) in routes.items():
            if frag in str(req.url):
                if code in (301, 302):
                    return httpx.Response(code, headers={"Location": body})
                return httpx.Response(code, json=body)
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.mark.parametrize("raw,kind", [("FullTime", "full-time"), ("Full-time", "full-time"), ("fulltime_permanent", "full-time"), ("Regular", "full-time"),
                                      ("parttime_permanent", "part-time"), ("PartTime", "part-time"), ("contract", "contract"), ("Contingent Worker", "contract"),
                                      ("Temporary", "temporary"), ("Intern", "internship"), ("other", None), (None, None), ("", None)])
def test_normalize(raw, kind):
    assert em.normalize(raw) == kind


@pytest.mark.parametrize("title,desc,kind", [
    ("AI Training - Junior Data Scientist (Contract)", "", "contract"),
    ("Software Engineer - Part-Time", "", "part-time"),
    ("Junior Developer", "This is a part-time position focused on automation.", "part-time"),
    ("Junior Developer", "Part-time opportunity focused on AI, software development.", "part-time"),
    ("Junior Developer", "A 6-month contract with a chance to convert.", "contract"),
    ("Junior Developer", "Employment type: Contract", "contract"),
    ("Junior Developer", "contract-to-hire engagement", "contract"),
])
def test_explicit_wording_is_caught(title, desc, kind):
    assert em.from_text(title, desc)[0] == kind


@pytest.mark.parametrize("title,desc", [
    ("Smart Contract Engineer", ""),                                              # blockchain, not a contract job
    ("Software Engineer I", "Experience with contract negotiation tools and government contracts."),
    ("Software Engineer", "Full-time, permanent role. No contractors."),
    ("Software Engineer", "We offer full-time employees equity; part-time schedules are not available."),
    ("Backend Engineer", "Work with subcontract management APIs."),
])
def test_ordinary_wording_is_not_a_false_positive(title, desc):
    assert em.from_text(title, desc) is None


def test_structured_fields_of_each_ats():
    c = client({
        "apply.workable.com/j/AAAA1111BB": (302, "https://apply.workable.com/ploverly/j/AAAA1111BB/"),
        "api/v2/accounts/ploverly/jobs/AAAA1111BB": (200, {"type": "contract"}),
        "api/v2/accounts/harborview/jobs/1A2B3C4D5E": (200, {"type": "contract"}),
        "brightwater.recruitee.com/api/offers/ai-dev": (200, {"offer": {"employment_type_code": "parttime_permanent"}}),
        "api.lever.co/v0/postings/acme/11111111-1111-1111-1111-111111111111": (200, {"categories": {"commitment": "Full-time"}}),
        "api.ashbyhq.com/posting-api/job-board/pinecrest": (200, {"jobs": [{"id": "22222222-2222-2222-2222-222222222222", "employmentType": "Contract"}]}),
        "boards-api.greenhouse.io/v1/boards/brackenly/jobs/1234": (200, {"metadata": [{"name": "Level", "value": "Associate"}, {"name": "Full Time/Part Time", "value": "Part Time"}]}),
        "api.smartrecruiters.com/v1/companies/NorthwindLabs/postings/7440": (200, {"typeOfEmployment": {"label": "Full-time"}}),
    })
    f = lambda ats, url: em.from_api(c, {"ats": ats, "url": url})          # noqa: E731
    assert f("workable", "https://apply.workable.com/harborview/j/1A2B3C4D5E/apply") == "contract"
    assert f("workable", "https://apply.workable.com/j/AAAA1111BB") == "contract"       # no account in the URL: resolved through the redirect
    assert f("recruitee", "https://brightwater.recruitee.com/o/ai-dev") == "part-time"
    assert f("lever", "https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111") == "full-time"
    assert f("ashby", "https://jobs.ashbyhq.com/pinecrest/22222222-2222-2222-2222-222222222222") == "contract"
    assert f("greenhouse", "https://job-boards.greenhouse.io/brackenly/jobs/1234") == "part-time"
    assert f("smartrecruiters", "https://jobs.smartrecruiters.com/NorthwindLabs/7440") == "full-time"


def test_a_failed_lookup_is_unknown_not_a_rejection():
    c = client({})                                                              # every API answers 404
    v = em.judge({"ats": "workable", "url": "https://apply.workable.com/harborview/j/1A2B3C4D5E/", "title": "Software Engineer", "description": "Build things."}, c)
    assert v["kind"] is None and em.reason(v) is None


def test_api_beats_text_and_text_is_the_fallback():
    c = client({"api/v2/accounts/harborview/jobs/1A2B3C4D5E": (200, {"type": "contract"})})
    v = em.judge({"ats": "workable", "url": "https://apply.workable.com/harborview/j/1A2B3C4D5E/", "title": "Junior Software Engineer - Harborview Residency", "description": ""}, c)
    assert v["kind"] == "contract" and v["source"] == "api"                     # the posting text said nothing: only the API knew
    v = em.judge({"ats": "other", "url": "https://x/1", "title": "Engineer (Contract)", "description": ""}, c)
    assert v["kind"] == "contract" and v["source"] == "text"


def job(i, **kw):
    return {"id": i, "company": f"Co{i}", "title": "Software Engineer, New Grad", "description": "Build backend services with Python.", "ats": "greenhouse",
            "has_jd": True, "match": 90, "sponsorship": "silent", "posted": date.today().isoformat(), "url": f"https://x.test/{i}", "apply_url": f"https://x.test/{i}",
            "status": "Not applied", "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t", **kw}


def test_screen_skips_contract_and_part_time_keeps_full_time_and_unknown(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    jobs = [job("c", title="Junior Engineer (Contract)"), job("p", description="This is a part-time position."), job("f", employment_type="full-time"),
            job("u"), job("s", title="Smart Contract Engineer")]
    for j in jobs:
        st.put_job(j)
    monkeypatch.setattr(em, "from_api", lambda c, j: None)
    seen = []
    kept = em.screen(st, jobs, say=lambda s, a, j, t: seen.append((j["id"], t)))
    assert {j["id"] for j in kept} == {"f", "u", "s"}
    assert st.get_job("c")["status"] == "Skipped" and "contract role" in st.get_job("c")["skip_reasons"][0]
    assert st.get_job("p")["status"] == "Skipped" and "part-time" in st.get_job("p")["skip_reasons"][0]
    assert st.get_job("u")["status"] == "Not applied" and st.get_job("f")["status"] == "Not applied"
    assert {i for i, _ in seen} == {"c", "p"}
    assert st.get_job("c")["employment_type"] == "contract"                      # recorded once: never looked up again


def test_capability_agent_marks_a_contract_role_as_cannot():
    a = capability.assess(job("c", title="Junior Data Scientist (Contract)"))
    assert a["verdict"] == "cannot" and any("contract" in r for r in a["cannot"])
    assert capability.assess(job("ok"))["verdict"] != "cannot" or not any("contract" in r for r in capability.assess(job("ok"))["cannot"])


def test_ingest_eligibility_rejects_contract_and_part_time():
    e = check_eligibility("AI Developer", "Part-time opportunity focused on AI.", "New Grad", "", "Brightwater")
    assert not e.ok and any("part-time" in r for r in e.reasons)
    assert check_eligibility("Software Engineer, New Grad", "Full-time. Python.", "New Grad", "", "Acme").ok


def test_pipeline_never_opens_a_contract_job(tmp_path, monkeypatch):
    """End to end: a contract role among the candidates is Skipped before preflight, tailoring or any page load."""
    from jobai import pipeline, preflight
    from jobai.config import load_config
    monkeypatch.setenv("DAILY_CAP", "5"); monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    st.put_job(job("w", title="Junior Software Engineer", ats="workable", url="https://apply.workable.com/harborview/j/1A2B3C4D5E/", apply_url="https://apply.workable.com/harborview/j/1A2B3C4D5E/"))
    st.put_job(job("g", title="Software Engineer, New Grad", ats="greenhouse"))
    monkeypatch.setattr(em, "from_api", lambda c, j: "contract" if j["id"] == "w" else None)
    loaded = []
    monkeypatch.setattr(preflight, "check_many", lambda cands, **k: loaded.extend(c["id"] for c in cands) or {})
    monkeypatch.setattr(pipeline, "apply_batch", lambda items, prof, submit, **kw: iter(()))
    pipeline.run_apply(st, load_config(), submit=True, sleep=lambda s: None)
    assert st.get_job("w")["status"] == "Skipped" and "contract" in st.get_job("w")["skip_reasons"][0]
    assert "w" not in loaded
