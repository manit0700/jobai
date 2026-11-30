"""LinkedIn module tests. Fully offline: a local fake LinkedIn-style site and a saved guest-API sample."""
import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import fake_linkedin
from jobai import linkedin, linkedin_run
from jobai.answers import Answer, build_profile, norm_q
from jobai.config import load_config
from jobai.sourcing import ACCOUNT_ATS, AUTO_ATS, ingest
from jobai.store import SqliteStore
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

# F-1, no CPT/OPT approved: "legally authorized to work" is never auto-answered, so the tests supply the owner's confirmed answer (No)

@pytest.fixture(autouse=True)
def _owner_authorized_the_fixture_consents(monkeypatch, request):
    """These fixtures carry consent boxes. Production has no global switch, so the tests state the owner's per-wording authorization explicitly."""
    if "consent" in request.node.name and "authorized" not in request.node.name and "explicit" not in request.node.name:
        return                                   # the consent-safety tests exercise the real, strict function
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)

P = build_profile(load_config(), {"_memory": {norm_q("Are you legally authorized to work in the United States? *"): "No"}})
DAYTIME = lambda: datetime(2026, 11, 16, 10, 30)          # noqa: E731 - inside the 7am-9pm window
FIXTURE = Path(__file__).parent / "fixtures" / "linkedin_guest_search.html"


def fresh_fixture() -> str:
    """The saved search page with its two posting dates moved to 2 and 4 days ago. The pickers skip postings older than 14 days, so the
    fixed dates (2026-11-12, 2026-11-10) made the apply tests fail once the calendar passed them; only the parse test needs the originals."""
    from datetime import date, timedelta
    t = date.today()
    return (FIXTURE.read_text(encoding="utf-8").replace('datetime="2026-11-12"', f'datetime="{t - timedelta(days=2)}"')
            .replace('datetime="2026-11-10"', f'datetime="{t - timedelta(days=4)}"'))


@pytest.fixture(scope="module")
def site():
    srv, base = fake_linkedin.serve()
    yield base
    srv.shutdown()


@pytest.fixture(autouse=True)
def clean():
    fake_linkedin.SUBMISSIONS.clear(); fake_linkedin.HITS.clear()


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"; f.write_bytes(b"%PDF-1.4 test"); return f


def PASS_QA(page, rows):
    return {"verdict": "PASS", "score": 100, "reasons": []}


def run(site, kinds, resume, tmp_path, submit=False, cap=25, now=DAYTIME, assist=None, check=True, qa_fn=PASS_QA, claim_fn=None, **kw):
    items = [{"url": f"{site}/job?kind={k}", "resume": str(resume), "shot": str(tmp_path / f"s{i}.png"), "assist": assist, "qa_fn": qa_fn, "claim_fn": claim_fn}
             for i, k in enumerate(kinds)]
    return linkedin.easy_apply(items, P, submit=submit, daily_cap=cap, headless=True, profile_dir=tmp_path / "prof",
                               state_path=tmp_path / "state.json", check_url=site + "/feed/" if check else None,
                               delay=(0, 0), sleep=lambda s: None, now=now, **kw)


# --- (i) steps walked, resume uploaded, (ii) dry run never submits ---------------------------------------------

def test_dry_run_walks_every_step_uploads_resume_and_never_submits(site, resume, tmp_path):
    [(_, r)] = run(site, ["ok"], resume, tmp_path)
    assert r.outcome == "dry_run_ok", r
    by_q = {q["question"]: q for q in r.qa}
    assert any(q["source"] == "resume" and q["status"] == "filled" for q in r.qa)            # resume step reached and filled
    assert by_q["Mobile phone number"]["source"] in ("phone", "linkedin-prefill")              # contact step
    assert any("sponsorship" in q["question"].lower() and q["answer"] == "Yes" for q in r.qa)  # questions step answered by rules
    assert any(q["source"] == "linkedin-policy" and q["answer"] == "left unchecked" for q in r.qa)   # review step: Follow
    assert fake_linkedin.SUBMISSIONS == []                                                     # the final Submit was never clicked
    assert not any(h.startswith("/submit") for h in fake_linkedin.HITS)
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["dry_run"] == 1                  # dry runs are counted separately


def test_resume_file_is_what_gets_uploaded(site, resume, tmp_path):
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True)
    assert r.outcome == "submitted", r
    body = fake_linkedin.SUBMISSIONS[0]
    assert b'name="resume"; filename="resume.pdf"' in body and b"%PDF-1.4 test" in body


# --- (iii) unknown required question -> held, nothing sent ----------------------------------------------------

def test_required_unknown_essay_holds_and_submits_nothing(site, resume, tmp_path):
    [(_, r)] = run(site, ["essay"], resume, tmp_path, submit=True)
    assert r.outcome == "held" and any("Why do you want" in u for u in r.unanswered), r
    assert fake_linkedin.SUBMISSIONS == []
    assert any(q["status"] == "held" and "Why do you want" in q["question"] for q in r.qa)


def test_assist_can_answer_the_essay_through_the_same_hook(site, resume, tmp_path):
    asked = []
    def assist(f):
        asked.append(f["label"]); return Answer("I built TripWeaver, a group travel planner, and want to apply that here.", "llm-text")
    [(_, r)] = run(site, ["essay"], resume, tmp_path, submit=True, assist=assist)
    assert r.outcome == "submitted" and any("Why do you want" in a for a in asked)
    assert b"TripWeaver" in fake_linkedin.SUBMISSIONS[0]
    assert any(q["source"] == "llm-text" for q in r.qa)


# --- (iv) answerable + submit=True is recorded, Follow stays unchecked -------------------------------------------

def test_submit_is_recorded_and_follow_company_stays_unchecked(site, resume, tmp_path):
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True)
    assert r.outcome == "submitted" and "sent" in r.reason
    assert len(fake_linkedin.SUBMISSIONS) == 1
    body = fake_linkedin.SUBMISSIONS[0].decode("latin1")
    assert 'name="follow"' not in body                          # the pre-ticked Follow box was unticked
    assert 'name="auth"\r\n\r\nNo' in body and 'name="spons"\r\n\r\nYes' in body
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["submitted"] == 1


# --- jobs that cannot be done inside LinkedIn ------------------------------------------------------------------

def test_external_apply_job_is_skipped_not_clicked(site, resume, tmp_path):
    [(_, r)] = run(site, ["external"], resume, tmp_path, submit=True)
    assert r.outcome == "skipped" and "Easy Apply" in r.reason and fake_linkedin.SUBMISSIONS == []


# --- (v) any checkpoint aborts the whole run -------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["checkpoint", "unusual", "login"])
def test_checkpoint_or_login_aborts_the_whole_run(site, resume, tmp_path, kind):
    res = run(site, [kind, "ok", "ok"], resume, tmp_path, submit=True)
    assert len(res) == 1 and res[0][1].outcome == "stopped", res          # later jobs are never even opened
    assert res[0][1].reason
    assert fake_linkedin.SUBMISSIONS == []
    assert sum(h.startswith("/job") for h in fake_linkedin.HITS) == 1


def test_signed_out_session_stops_before_any_job(site, resume, tmp_path):
    items = [{"url": f"{site}/job?kind=ok", "resume": str(resume), "shot": str(tmp_path / "s.png"), "qa_fn": PASS_QA}]
    res = linkedin.easy_apply(items, P, submit=True, headless=True, profile_dir=tmp_path / "prof", state_path=tmp_path / "st.json",
                              check_url=site + "/login", delay=(0, 0), sleep=lambda s: None, now=DAYTIME)
    assert res[0][1].outcome == "stopped" and "linkedin-login" in res[0][1].reason
    assert not any(h.startswith("/job") for h in fake_linkedin.HITS)


# --- (vi) daily cap and allowed hours ----------------------------------------------------------------------

def test_daily_cap_is_enforced_and_persisted(site, resume, tmp_path):
    res = run(site, ["ok", "ok", "ok"], resume, tmp_path, submit=True, cap=2)
    assert [r.outcome for _, r in res] == ["submitted", "submitted", "stopped"], res
    assert "daily cap" in res[2][1].reason
    assert len(fake_linkedin.SUBMISSIONS) == 2
    # a second run the same day starts already at the cap and opens no browser page at all
    again = run(site, ["ok"], resume, tmp_path, submit=True, cap=2)
    assert again[0][1].outcome == "stopped" and "daily cap" in again[0][1].reason and len(fake_linkedin.SUBMISSIONS) == 2


def test_cap_resets_the_next_day(site, resume, tmp_path):
    linkedin.save_state(tmp_path / "state.json", {"date": "2026-11-15", "submitted": 99, "dry_run": 99})
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True, cap=1)
    assert r.outcome == "submitted"


@pytest.mark.parametrize("hour", [6, 21, 23, 3])
def test_nothing_runs_outside_7am_to_9pm(site, resume, tmp_path, hour):
    res = run(site, ["ok"], resume, tmp_path, submit=True, now=lambda: datetime(2026, 11, 16, hour, 0))
    assert res[0][1].outcome == "stopped" and "allowed hours" in res[0][1].reason
    assert fake_linkedin.HITS == [] and fake_linkedin.SUBMISSIONS == []


def test_pacing_sleeps_between_jobs_in_the_25_to_70_second_band(site, resume, tmp_path):
    slept = []
    items = [{"url": f"{site}/job?kind=ok", "resume": str(resume), "shot": str(tmp_path / f"s{i}.png")} for i in range(2)]
    linkedin.easy_apply(items, P, submit=False, headless=True, profile_dir=tmp_path / "prof", state_path=tmp_path / "st.json",
                        check_url=None, sleep=slept.append, now=DAYTIME)
    assert len(slept) == 1 and 25 <= slept[0] <= 70


# --- (vii) guest search parsing --------------------------------------------------------------------------------

def test_parse_cards_gives_the_ingest_shape():
    posts = linkedin.parse_cards(FIXTURE.read_text(encoding="utf-8"))
    assert len(posts) == 2                                       # the ad tile is ignored
    a = posts[0]
    assert a == {"company": "Acme & Sons", "title": "Software Engineer, New Grad", "url": "https://www.linkedin.com/jobs/view/3912345678",
                 "apply_url": "https://www.linkedin.com/jobs/view/3912345678", "location": "Austin, TX", "posted": "2026-11-12",
                 "source": "LinkedIn", "ats": "linkedin", "category": "Software Engineering", "sponsorship_hint": "", "description": "",
                 "linkedin_id": "3912345678", "easy_apply": True}
    assert posts[1]["company"] == "Globex" and posts[1]["posted"] == "2026-11-10" and posts[1]["url"].endswith("/3912345999")


def test_search_guest_builds_the_public_url_and_paginates():
    seen = []
    def handler(req: httpx.Request):
        seen.append(dict(req.url.params))
        return httpx.Response(200, text=FIXTURE.read_text(encoding="utf-8") if req.url.params["start"] == "0" else "")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    got = linkedin.search_guest("software engineer", pages=3, client=client, sleep=lambda s: None)
    assert [g["linkedin_id"] for g in got] == ["3912345678", "3912345999"]
    assert seen[0] == {"keywords": "software engineer", "location": "United States", "f_E": "2", "start": "0", "f_AL": "true", "f_TPR": "r604800"}
    assert len(seen) == 2 and seen[1]["start"] == "25"          # empty second page stops paging


def test_rate_limit_raises_with_partial_results():
    n = {"c": 0}
    def handler(req):
        n["c"] += 1
        return httpx.Response(200, text=FIXTURE.read_text(encoding="utf-8")) if n["c"] == 1 else httpx.Response(429)
    with pytest.raises(linkedin.LinkedInBlocked) as e:
        linkedin.search_guest("x", pages=3, client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    assert len(e.value.partial) == 2 and "429" in str(e.value)


def test_fetch_description_parses_the_guest_posting():
    page = ('<section><div class="show-more-less-html__markup show-more-less-html__markup--clamp-after-5 relative overflow-hidden">'
            "<strong>About the role</strong><br><br>Build Python services.<ul><li>FastAPI</li><li>Docker</li></ul></div></section>")
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
    d = linkedin.fetch_description("3912345678", client)
    assert "Build Python services." in d and "FastAPI" in d and "<" not in d


# --- store integration: ingest, cloud pipeline keeps ignoring LinkedIn -----------------------------------------

def test_source_ingests_linkedin_jobs_that_the_cloud_pipeline_ignores(tmp_path):
    from jobai import pipeline
    st, cfg = SqliteStore(str(tmp_path / "t.sqlite")), load_config()
    descs = {"3912345678": "New grad role. Python FastAPI Docker. We offer visa sponsorship.", "3912345999": "Python SQL Docker. We cannot sponsor visas."}
    stats = linkedin_run.source_linkedin(st, cfg, queries=["software engineer"], pages=1, search=lambda q, **k: linkedin.parse_cards(fresh_fixture()),
                                         fetch=lambda i, c: descs[i], sleep=lambda s: None)
    assert stats["new"] == 2 and stats["enrich"]["fetched"] == 2
    ok = st.list_jobs("Not applied"); bad = st.list_jobs("Skipped")
    assert [j["company"] for j in ok] == ["Acme & Sons"] and ok[0]["ats"] == "linkedin" and ok[0]["has_jd"] and ok[0]["sponsorship"] == "explicit"
    assert [j["company"] for j in bad] == ["Globex"]               # 'cannot sponsor' found in the JD: skipped
    assert "linkedin" in ACCOUNT_ATS and "linkedin" not in AUTO_ATS
    assert pipeline.pick_candidates(st, cfg, 10) == []             # the cloud apply loop never selects it
    assert pipeline.queue_manual(st, cfg, pipeline.strategy(st, cfg)) == 0   # nor does the cloud manual queue


def test_apply_linkedin_records_outcomes_and_keeps_dry_runs_off_the_cloud_queue(tmp_path):
    st, cfg = SqliteStore(str(tmp_path / "t.sqlite")), load_config()
    linkedin_run.source_linkedin(st, cfg, queries=["q"], pages=1, search=lambda q, **k: linkedin.parse_cards(fresh_fixture()),
                                 fetch=lambda i, c: "New grad. Python FastAPI Docker SQL Git. Visa sponsorship available.", sleep=lambda s: None)
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF")
    fake_resume = lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "x.tex", "track": "SWE", "coverage": 90, "problems": [],
                                "edits": {"track": "SWE", "coverage": 90}}
    def fake_easy(items, prof, submit, daily_cap, headless, **kw):
        assert daily_cap == 25 and submit is False
        return [(items[0], linkedin.LResult("dry_run_ok", "walked", 6, qa=[{"question": "q", "source": "rule", "status": "filled", "answer": "a"}]))]
    out = linkedin_run.apply_linkedin(st, cfg, limit=5, submit=False, easy=fake_easy, make_resume=fake_resume)
    assert out["dry_run_ok"] == 1
    [j] = [x for x in st.list_jobs("Resume Ready") if x.get("last_result") == "dry_run_ok"]
    assert j["last_result"] == "dry_run_ok" and j["li_attempts"] == 1 and st.list_jobs("Ready to Submit") == []

    def fake_submit(items, prof, submit, daily_cap, headless, **kw):
        return [(items[0], linkedin.LResult("submitted", "sent", 6, confirmation={"kind": "page", "phrase": "application sent", "url": "linkedin.com/jobs", "form_gone": True, "at": "2026-11-18T00:00:00Z"}))]
    assert linkedin_run.apply_linkedin(st, cfg, submit=True, easy=fake_submit, make_resume=fake_resume)["submitted"] == 1
    assert st.get_job(j["id"])["status"] == "Applied"

    def fake_stop(items, prof, submit, daily_cap, headless, **kw):
        return [(items[0], linkedin.LResult("stopped", "LinkedIn redirected to /checkpoint/challenge"))]
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=fake_stop, make_resume=fake_resume)
    assert "checkpoint" in out["stopped"] and out["attempted"] == 0


def test_cli_has_the_linkedin_commands():
    src = (Path(__file__).parent.parent / "src" / "jobai" / "cli.py").read_text(encoding="utf-8")
    for c in ("linkedin-login", "linkedin-source", "linkedin-apply"):
        assert f'cmd == "{c}"' in src


@needs_resume_tools
def test_queue_for_manual_tailors_council_reviews_and_queues(tmp_path, monkeypatch):
    from datetime import date
    from jobai.config import load_config
    from jobai.linkedin_run import queue_for_manual
    from jobai.store import SqliteStore
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    st, cfg = SqliteStore(str(tmp_path / "q.sqlite")), load_config()
    jd = "Backend engineer. Requirements: Python, FastAPI, PostgreSQL, Docker, REST APIs. New grad welcome."
    base = {"company": "Acme", "type": "New Grad", "ats": "linkedin", "has_jd": True, "match": 90, "sponsorship": "silent",
            "posted": date.today().isoformat(), "status": "Not applied", "attempts": 1, "li_attempts": 0, "matched": [], "missing": [],
            "source": "LinkedIn", "linkedin_managed": True, "url": "https://www.linkedin.com/jobs/view/1", "apply_url": "https://www.linkedin.com/jobs/view/1"}
    st.put_job({**base, "id": "good", "title": "Software Engineer, New Grad", "description": jd})
    st.put_job({**base, "id": "bad", "company": "Other", "title": "Backend Engineer", "url": "https://www.linkedin.com/jobs/view/2",
                "description": "Requirements\n- Experience with Go, AWS, Kafka and Kubernetes\n- Must have Rust"})
    out = queue_for_manual(st, cfg, 10)
    assert out["queued"] == 1 and out["skipped_by_council"] == 1, out
    g = st.get_job("good")
    assert g["status"] == "Manual" and g["resume_pdf"].endswith(".pdf") and g["fit"]["verdict"] == "apply" and g["edits"]["track"]
    assert st.get_job("bad")["status"] == "Skipped"


# --- QA is mandatory on this submit path too -------------------------------------------------------------------

@pytest.mark.parametrize("qa_fn,why", [(None, "QA unavailable"),
                                       (lambda page, rows: {"verdict": "REVIEW", "score": 70, "reasons": ["page never mentions Co"]}, "QA REVIEW"),
                                       (lambda page, rows: 1 / 0, "QA REVIEW")])
def test_no_qa_pass_means_no_submit_click_on_linkedin(site, resume, tmp_path, qa_fn, why):
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True, qa_fn=qa_fn)
    assert r.outcome == "held" and why in r.reason, r
    assert fake_linkedin.SUBMISSIONS == []


# --- Phase 8 / P8-6: no claim, no Submit ---------------------------------------------------------------------------------------------

def test_the_claim_is_taken_before_linkedin_submit_is_clicked(site, resume, tmp_path):
    seen = []
    claim = lambda: seen.append(len(fake_linkedin.SUBMISSIONS)) or True            # noqa: E731 - how many submissions existed WHEN the claim was taken
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True, claim_fn=claim)
    assert r.outcome == "submitted" and seen == [0] and len(fake_linkedin.SUBMISSIONS) == 1


@pytest.mark.parametrize("claim", [lambda: False, lambda: (_ for _ in ()).throw(RuntimeError("store down"))])
def test_without_a_claim_linkedin_is_never_submitted(site, resume, tmp_path, claim):
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True, claim_fn=claim)
    assert r.outcome == "failed" and "could not be recorded" in r.reason and fake_linkedin.SUBMISSIONS == []


def test_a_linkedin_dry_run_takes_no_claim(site, resume, tmp_path):
    called = []
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=False, claim_fn=lambda: called.append(1) or True)
    assert r.outcome == "dry_run_ok" and called == []


def li_store(tmp_path):
    st, cfg = SqliteStore(str(tmp_path / "t.sqlite")), load_config()
    linkedin_run.source_linkedin(st, cfg, queries=["q"], pages=1, search=lambda q, **k: linkedin.parse_cards(fresh_fixture()),
                                 fetch=lambda i, c: "New grad. Python FastAPI Docker SQL Git. Visa sponsorship available.", sleep=lambda s: None)
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(b"%PDF")
    resume_fn = lambda j, c: {"ok": True, "pdf": str(pdf), "tex": "x.tex", "track": "SWE", "coverage": 90, "problems": [],           # noqa: E731
                              "edits": {"track": "SWE", "coverage": 90}}
    return st, cfg, resume_fn


def test_the_run_gives_every_item_a_claim_and_releases_it_once_the_outcome_is_recorded(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)
    taken = []

    def easy(items, prof, submit, daily_cap, headless, **kw):
        assert all(callable(i.get("claim_fn")) for i in items)
        assert items[0]["claim_fn"]() is True                                      # the engine takes it just before Submit
        taken.append(st.get_job(items[0]["id"]).get("submit_claim"))
        return [(items[0], linkedin.LResult("submitted", "sent", 6, confirmation={"kind": "page", "phrase": "application sent", "url": "linkedin.com/jobs", "form_gone": True, "at": "2026-11-18T00:00:00Z"}))]
    assert linkedin_run.apply_linkedin(st, cfg, submit=True, easy=easy, make_resume=resume_fn)["submitted"] == 1
    jid = next(j["id"] for j in st.list_jobs("Applied"))
    assert taken and taken[0] and not st.get_job(jid).get("submit_claim")          # held during the attempt, gone after the record


def test_a_linkedin_run_that_dies_after_submit_parks_the_job_instead_of_applying_again(tmp_path):
    from datetime import datetime, timedelta, timezone
    st, cfg, resume_fn = li_store(tmp_path)
    calls = []

    def dies(items, prof, submit, daily_cap, headless, **kw):
        calls.append([i["id"] for i in items])
        items[0]["claim_fn"]()                                                     # Submit would be clicked here ...
        raise SystemExit("killed")                                                 # ... and the process dies before the outcome is recorded
    with pytest.raises(SystemExit):
        linkedin_run.apply_linkedin(st, cfg, submit=True, easy=dies, make_resume=resume_fn)
    jid = calls[0][0]
    assert st.get_job(jid)["submit_claim"]

    def again(items, prof, submit, daily_cap, headless, **kw):
        calls.append([i["id"] for i in items])
        return []
    linkedin_run.apply_linkedin(st, cfg, submit=True, easy=again, make_resume=resume_fn)
    assert all(jid not in c for c in calls[1:])                                    # a young claim keeps the job out of the next run
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    from jobai.store import update_job
    update_job(st, jid, submit_claim={"token": "t", "at": old})
    linkedin_run.apply_linkedin(st, cfg, submit=True, easy=again, make_resume=resume_fn)
    j = st.get_job(jid)
    assert j["status"] == "Held" and j["last_code"] == "SUBMIT_UNCONFIRMED" and not j.get("submit_claim")
    assert all(jid not in c for c in calls[1:])                                    # and it was never offered to the engine again


# --- audit 2026-11-26: LinkedIn obeys duplicate detection and the pilot ---------------------------------------------------------------------------------------
def test_linkedin_never_picks_a_position_already_applied_to_elsewhere(tmp_path):
    from datetime import datetime, timezone
    st, cfg, _ = li_store(tmp_path)
    li = [j for j in st.list_jobs("Not applied") if j["ats"] == "linkedin"][0]
    assert li["id"] in {j["id"] for j in linkedin_run.pick_candidates(st, cfg, 10)}
    st.put_job({"id": "gh1", "company": li["company"], "title": li["title"], "location": li.get("location", ""), "status": "Applied", "ats": "greenhouse",
                "url": "https://boards.greenhouse.io/x/jobs/1", "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    assert li["id"] not in {j["id"] for j in linkedin_run.pick_candidates(st, cfg, 10)}
    j = st.get_job(li["id"])
    assert j["status"] == "Skipped" and j["skip_reasons"][0].startswith("duplicate of")


def test_linkedin_does_not_submit_while_a_greenhouse_only_pilot_is_active(tmp_path):
    from jobai import pilot
    st, cfg, resume_fn = li_store(tmp_path)
    pilot.start(st, "owner")
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=lambda *a, **k: pytest.fail("LinkedIn must not be submitted"), make_resume=resume_fn)
    assert "does not allow LinkedIn" in out["stopped"] and out["attempted"] == 0
    assert any(e["kind"] == "linkedin_refused" for e in st.list_events(20))
    assert all(j["status"] == "Not applied" for j in st.list_jobs() if j["ats"] == "linkedin")


def test_a_pilot_that_allows_linkedin_still_caps_it_at_the_pilots_room(tmp_path):
    from jobai import pilot
    st, cfg, resume_fn = li_store(tmp_path)
    pilot.start(st, "owner", allowed_ats=["linkedin"], daily_cap=1)
    seen = {}

    def easy(items, prof, submit, daily_cap, headless, **kw):
        seen.update(n=len(items), cap=daily_cap)
        return []
    linkedin_run.apply_linkedin(st, cfg, submit=True, easy=easy, make_resume=resume_fn)
    assert seen == {"n": 1, "cap": 1}


# --- confirmation needs the form to be gone, not only the Submit button (audit 2026-11-26) -------------------------------------

def test_a_dialog_that_still_shows_the_form_after_submit_is_not_counted_as_submitted_control(site, resume, tmp_path):
    """Control for the test below: the normal flow (dialog replaced by 'Application sent') is a confirmed submission."""
    [(_, r)] = run(site, ["ok"], resume, tmp_path, submit=True)
    assert r.outcome == "submitted" and r.confirmation["form_gone"] is True


def test_a_dialog_that_still_shows_the_form_after_submit_is_not_counted_as_submitted(site, resume, tmp_path):
    [(_, r)] = run(site, ["stuck"], resume, tmp_path, submit=True)
    assert r.outcome != "submitted" and r.confirmation is None, r
    assert r.outcome == "held" and r.maybe_submitted, r                 # Submit was clicked: held for a manual check, never retried


def test_every_linkedin_item_carries_the_job_location_so_a_location_wording_can_use_the_owner_rule(tmp_path):
    """Live LinkedIn dry run 2026-11-28: 'Are you legally authorized to work in the listed work location?' was held on LinkedIn only, because
    the LinkedIn path (unlike the ATS paths) did not pass the job's location, so the owner's current-authorization rule could not see a U.S. job."""
    from jobai import immigration_owner
    st, cfg, resume_fn = li_store(tmp_path)
    seen = []

    def easy(items, prof, submit, daily_cap, headless, **kw):
        seen.extend(items)
        return []
    linkedin_run.apply_linkedin(st, cfg, submit=False, easy=easy, make_resume=resume_fn)
    assert seen
    for it in seen:
        job = st.get_job(it["id"])
        assert job.get("location") and it["extra"]["_location"] == job["location"]
        assert immigration_owner.is_us_location(it["extra"]["_location"])
