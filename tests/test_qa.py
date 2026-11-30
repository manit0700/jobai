import sys
import types

import pytest

from jobai import qa
from jobai.store import SqliteStore

PROFILE = {"first_name": "Alex", "last_name": "Example", "full_name": "Alex Example", "legal_name": "Alex Quinn Example",
           "email": "alex@example.com", "phone": "(555) 010-0100", "phone_digits": "5550100100", "grad_date": "May 2027",
           "grad_year": "2027", "gpa": "3.6", "school": "Example State University", "requires_sponsorship": "Yes",
           "authorized_to_work_us": "Yes", "us_citizen": "No", "clearance": "No", "us_person": "No"}
JOB = {"id": "j1", "company": "Acme Robotics Inc", "title": "Software Engineer"}
RESUME = {"ok": True, "coverage": 92, "problems": [],
          "edits": {"skills": [{"group": "Languages", "items": ["Python", "Java", "SQL"], "matched_jd": ["Python"]}], "summary": "Builds APIs.",
                    "projects": [{"name": "P", "bullets": ["Built a FastAPI service."]}]}}
PAGE = {"body_text": "Acme Robotics is hiring a Software Engineer. Apply now.", "title": "Software Engineer - Acme Robotics", "url": "https://x.com/acme"}


def row(q, a, src, status="filled", typ="text", required=True):
    return {"question": q, "type": typ, "required": required, "answer": a, "source": src, "status": status}


def good_rows():
    return [row("Resume", "(tailored resume PDF uploaded)", "resume", typ="file"), row("First name", "Alex", "first-name"),
            row("Email", "alex@example.com", "email"), row("Phone", "(555) 010-0100", "phone"),
            row("Will you require visa sponsorship?", "Yes", "sponsorship")]


def run(**kw):
    args = {"job": JOB, "profile": PROFILE, "qa_rows": good_rows(), "resume": RESUME, "page": PAGE, "store": None}
    args.update(kw)
    return qa.pre_submission(args["job"], args["profile"], args["qa_rows"], args["resume"], args["page"], args["store"])


def chk(res, name):
    return next(c for c in res["checks"] if c["name"] == name)


def test_clean_application_passes():
    r = run()
    assert r["verdict"] == "PASS" and r["score"] == 100 and r["reasons"] == []
    assert {c["name"] for c in r["checks"]} >= {"resume_claims", "ats", "job_active", "right_employer", "required_complete", "resume_uploaded",
                                                 "answers_consistent", "visa_answers", "forbidden_by_model", "duplicate", "no_placeholder_text"}
    assert all(c["severity"] in ("info", "warn", "fail") for c in r["checks"])


def test_resume_claims_fail_and_verified_skills_pass():
    bad = {**RESUME, "edits": {"skills": [{"group": "Cloud", "items": ["AWS Lambda", "Rust", "Docker"]}]}}
    r = run(resume=bad)
    assert chk(r, "resume_claims")["ok"] is False and r["verdict"] == "BLOCK"
    assert "aws" in chk(r, "resume_claims")["detail"] and "rust" in chk(r, "resume_claims")["detail"]
    ok = {**RESUME, "edits": {"skills": [{"items": ["PyTorch", "Next.js", "Redis", "Python", "Retrieval-Augmented Generation (RAG)"]}]}}
    assert chk(run(resume=ok), "resume_claims")["ok"]
    prose = {**RESUME, "text": "Led Kafka pipelines"}
    assert not chk(run(resume=prose), "resume_claims")["ok"]


def test_ats():
    assert chk(run(resume={**RESUME, "ok": False, "problems": ["two pages"]}), "ats")["ok"] is False
    r = run(resume={**RESUME, "coverage": 70})
    assert chk(r, "ats")["ok"] is False and r["verdict"] == "FIX"
    assert chk(run(resume={}), "ats")["ok"] is False
    assert chk(run(resume={**RESUME, "coverage": None}), "ats")["severity"] == "warn"


def test_job_active():
    assert run(page={**PAGE, "closed": True})["verdict"] == "BLOCK"
    r = run(page={**PAGE, "body_text": "Acme Robotics. This position has been filled."})
    assert chk(r, "job_active")["ok"] is False and r["verdict"] == "BLOCK"


def test_right_employer():
    r = run(page={**PAGE, "body_text": "Globex Corporation is hiring.", "title": "Engineer", "url": "https://x.com/jobs/1"})
    assert chk(r, "right_employer")["ok"] is False and r["verdict"] == "REVIEW"
    assert chk(run(page={"body_text": "Join us", "title": "Jobs", "url": "https://boards.greenhouse.io/acmerobotics/jobs/1"}), "right_employer")["ok"]
    assert chk(run(page={"body_text": "", "title": "", "url": ""}), "right_employer")["ok"]
    # whole words only: "Acme" must not match inside another word
    assert not chk(run(job={**JOB, "company": "Ace"}, page={"body_text": "Palace hiring", "title": "t", "url": "u"}), "right_employer")["ok"]


def test_required_complete():
    rows = good_rows() + [row("Why us?", "", "none", status="held")]
    r = run(qa_rows=rows)
    assert chk(r, "required_complete")["ok"] is False and "Why us?" in chk(r, "required_complete")["detail"] and r["verdict"] == "FIX"
    rows = good_rows() + [row("Optional box", "", "none", status="held", required=False),
                          row("Source", "left unchecked", "how-heard", status="skipped", typ="checkbox")]
    assert chk(run(qa_rows=rows), "required_complete")["ok"]
    assert not chk(run(qa_rows=good_rows() + [row("Agree", "", "consent", status="could not set", typ="checkbox")]), "required_complete")["ok"]


def test_resume_uploaded():
    rows = [r for r in good_rows() if r["source"] != "resume"]
    assert chk(run(qa_rows=rows), "resume_uploaded")["ok"] is False
    rows = [{**r, "status": "could not set"} if r["source"] == "resume" else r for r in good_rows()]
    assert run(qa_rows=rows)["verdict"] == "FIX"


def test_answers_consistent():
    r = run(qa_rows=good_rows() + [row("Email address", "other@example.org", "email")])
    c = chk(r, "answers_consistent")
    assert not c["ok"] and "other@example.org" in c["detail"] and "alex@example.com" in c["detail"] and r["verdict"] == "FIX"
    assert not chk(run(qa_rows=good_rows() + [row("What is your GPA?", "3.9", "llm-text")]), "answers_consistent")["ok"]   # by keyword
    assert not chk(run(qa_rows=good_rows() + [row("Expected graduation", "December 2026", "grad-date")]), "answers_consistent")["ok"]
    assert not chk(run(qa_rows=good_rows() + [row("Mobile", "(555) 555-0199", "phone")]), "answers_consistent")["ok"]
    good = good_rows() + [row("Graduation date", "05/2027", "grad-date"), row("GPA", "3.60", "gpa"), row("School", "Example State", "school"),
                          row("Legal name", "Alex Quinn Example", "full-name"), row("Phone number", "555-010-0100", "llm-text")]
    assert chk(run(qa_rows=good), "answers_consistent")["ok"]
    noise = good_rows() + [row("Do you plan to attend school?", "Yes", "llm-choice"), row("Phone type", "Mobile", "llm-choice")]
    assert chk(run(qa_rows=noise), "answers_consistent")["ok"]


def test_visa_answers():
    q = "Will you now or in the future require visa sponsorship?"
    r = run(qa_rows=good_rows() + [row(q, "Yes", "llm-choice")])
    assert chk(r, "visa_answers")["ok"] is False and r["verdict"] == "BLOCK"
    assert run(qa_rows=good_rows() + [row(q, "Yes", "memory-unverified")])["verdict"] == "BLOCK"
    r = run(qa_rows=[x for x in good_rows() if x["source"] != "sponsorship"] + [row(q, "No", "sponsorship")])
    assert r["verdict"] == "BLOCK" and "contradicts" in chk(r, "visa_answers")["detail"]
    r = run(qa_rows=good_rows() + [row("Are you a U.S. citizen?", "Yes", "citizenship")])
    assert r["verdict"] == "BLOCK"
    assert run(qa_rows=good_rows() + [row("Are you a U.S. citizen?", "No", "citizenship")])["verdict"] == "PASS"
    inv = "Are you authorized to work in the US without sponsorship?"
    assert run(qa_rows=good_rows() + [row(inv, "No", "auth-without-sponsorship")])["verdict"] == "PASS"
    assert run(qa_rows=good_rows() + [row(inv, "Yes", "auth-without-sponsorship")])["verdict"] == "BLOCK"
    r = run(qa_rows=good_rows() + [row("Do you hold a security clearance?", "No", "some-new-rule")])
    assert chk(r, "visa_answers")["severity"] == "warn" and r["verdict"] == "REVIEW"
    assert run(qa_rows=good_rows() + [row(q, "Yes", "memory")])["verdict"] == "PASS"            # remembered, matches profile
    assert run(qa_rows=good_rows() + [row(q, "No", "memory")])["verdict"] == "BLOCK"
    assert run(qa_rows=good_rows() + [row("Citizenship status", "F-1 student (requires sponsorship)", "visa-status")])["verdict"] == "PASS"
    assert run(qa_rows=good_rows() + [row("Citizenship status", "U.S. citizen", "visa-status")])["verdict"] == "BLOCK"


def test_forbidden_by_model():
    r = run(qa_rows=good_rows() + [row("Do you have a criminal record?", "No", "llm-choice")])
    assert chk(r, "forbidden_by_model")["ok"] is False and r["verdict"] == "BLOCK"
    assert chk(run(qa_rows=good_rows() + [row("Why this role?", "Because.", "llm-text")]), "forbidden_by_model")["ok"]
    assert chk(run(qa_rows=good_rows() + [row("Criminal record?", "No", "eeo")]), "forbidden_by_model")["ok"]


def test_duplicate(monkeypatch, tmp_path):
    st = SqliteStore(str(tmp_path / "s.db"))
    import jobai
    monkeypatch.delattr(jobai, "dedupe", raising=False)              # the real module now exists; hide it to test the fallback
    monkeypatch.delitem(sys.modules, "jobai.dedupe", raising=False)
    monkeypatch.setitem(sys.modules, "jobai.dedupe", None)           # import raises ImportError
    c = chk(run(store=st), "duplicate")
    assert c["ok"] and "not available" in c["detail"]
    assert "no store" in chk(run(), "duplicate")["detail"]
    fake = types.ModuleType("jobai.dedupe")
    fake.find_duplicate = lambda store, job: {"id": "old", "company": "Acme", "title": "SWE", "status": "Applied"}
    monkeypatch.setitem(sys.modules, "jobai.dedupe", fake)
    monkeypatch.setattr("jobai.dedupe", fake, raising=False)
    r = run(store=st)
    assert chk(r, "duplicate")["ok"] is False and r["verdict"] == "BLOCK"
    fake.find_duplicate = lambda store, job: {"id": "old", "status": "Skipped"}
    assert chk(run(store=st), "duplicate")["ok"]
    fake.find_duplicate = lambda store, job: None
    assert chk(run(store=st), "duplicate")["ok"]
    fake.find_duplicate = lambda store, job: 1 / 0
    assert chk(run(store=st), "duplicate")["ok"]


def test_no_placeholder_text():
    for bad in ("N/A", "TBD", "Lorem ipsum dolor", "Dear [Hiring Manager], I", "Hello {{company}}", "undefined", "null"):
        r = run(qa_rows=good_rows() + [row("Tell us about yourself", bad, "llm-text", typ="textarea")])
        assert chk(r, "no_placeholder_text")["ok"] is False and r["verdict"] == "FIX", bad
    ok = good_rows() + [row("Tell us about yourself", "I built a FastAPI platform with 800 endpoints.", "llm-text", typ="textarea"),
                        row("Middle name", "N/A", "none-rule", typ="text", required=False)]
    assert chk(run(qa_rows=ok), "no_placeholder_text")["ok"]


def test_verdict_precedence_and_score():
    rows = good_rows() + [row("Why us?", "", "none", status="held"), row("Visa sponsorship needed?", "Yes", "llm-choice")]
    r = run(qa_rows=rows, page={**PAGE, "body_text": "Other Co hiring", "title": "t", "url": "u"})
    assert r["verdict"] == "BLOCK"                                    # block beats review and fix
    r = run(qa_rows=good_rows() + [row("Why us?", "", "none", status="held")],
            page={**PAGE, "body_text": "Other Co hiring", "title": "t", "url": "u"})
    assert r["verdict"] == "REVIEW"                                   # review beats fix
    assert run(qa_rows=good_rows() + [row("Why us?", "", "none", status="held")])["verdict"] == "FIX"
    worst = run(resume={}, qa_rows=[row("Visa?", "Yes", "llm-text"), row("x", "", "none", status="held")], page={**PAGE, "closed": True})
    assert 0 <= worst["score"] <= 40 and len(worst["reasons"]) >= 4
    assert sum(qa.WEIGHTS.values()) > 100                             # clamped at 0, never negative


def test_post_submission():
    j = {"company": "Acme"}
    assert qa.post_submission(j, {"confirmation_page": True, "application_id": "A-1", "confirmation_email": False, "reason": ""})["verified"] == "confirmed"
    assert qa.post_submission(j, {"confirmation_page": True, "confirmation_email": True})["verified"] == "confirmed"
    r = qa.post_submission(j, {"confirmation_page": True, "application_id": None, "confirmation_email": False, "reason": ""})
    assert r["verified"] == "likely" and r["evidence"]
    assert qa.post_submission(j, {"confirmation_page": False, "reason": "submit clicked but no confirmation seen"})["verified"] == "unconfirmed"
    assert qa.post_submission(j, {"confirmation_page": False, "confirmation_email": True})["verified"] == "likely"
    r = qa.post_submission(j, {"confirmation_page": False, "application_id": None, "confirmation_email": False, "reason": "timeout"})
    assert r["verified"] == "failed" and "timeout" in r["evidence"][0]
    assert qa.post_submission(j, {})["verified"] == "failed"


def test_learn_and_summary(tmp_path):
    st = SqliteStore(str(tmp_path / "s.db"))
    assert qa.summary(st) == {"checked": 0, "PASS": 0, "FIX": 0, "REVIEW": 0, "BLOCK": 0, "top_failures": [], "recent": []}
    p = run()
    qa.learn(st, JOB, p, "submitted")
    f = run(qa_rows=good_rows() + [row("Why us?", "", "none", status="held")])
    b = run(qa_rows=good_rows() + [row("Sponsorship needed?", "Yes", "llm-choice")])
    qa.learn(st, JOB, f, "held")
    qa.learn(st, {**JOB, "company": "Globex"}, b, "held")
    qa.learn(st, {**JOB, "company": "Globex"}, b, "held")
    s = qa.summary(st)
    assert (s["checked"], s["PASS"], s["FIX"], s["BLOCK"], s["REVIEW"]) == (4, 1, 1, 2, 0)
    assert ("visa_answers", 2) in s["top_failures"][:2] and ("required_complete", 1) in s["top_failures"]
    assert len(s["recent"]) == 4 and set(s["recent"][-1]) == {"ts", "company", "verdict", "reasons"} and s["recent"][-1]["company"] == "Globex"
    ev = [e for e in st.list_events(10) if e["kind"] == "agent" and e["agent"] == "QA agent"]
    assert len(ev) == 4 and all(e["text"] and "\n" not in e["text"] for e in ev)
    texts = {e["text"] for e in ev}
    assert any(t.startswith("PASS (score 100): resume claims supported, required fields complete.") for t in texts)
    assert any(t.startswith("BLOCK (score") for t in texts) and ev[0]["company"] in ("Acme Robotics Inc", "Globex")


def test_learn_keeps_settings_small(tmp_path):
    st = SqliteStore(str(tmp_path / "s.db"))
    fake = {"verdict": "FIX", "score": 50, "reasons": ["x" * 400] * 9, "checks": [{"name": f"c{i}", "ok": False} for i in range(80)]}
    for i in range(45):
        qa.learn(st, {"id": str(i), "company": f"C{i}"}, fake, "")
    recent = st.get_setting("qa_recent")
    assert len(recent) == 30 and all(len(r["reasons"]) <= 3 and len(r["reasons"][0]) <= 140 for r in recent)
    assert len(st.get_setting("qa_stats")["failures"]) <= 40
    assert qa.summary(st)["checked"] == 45


def test_a_question_about_someone_elses_name_is_not_checked_against_the_applicants_name():
    """An employer's form: 'type the full name of the referring employee' was matched to the applicant's full_name."""
    from jobai import qa
    prof = {"full_name": "Alex Example", "first_name": "Alex", "last_name": "Example", "email": "m@example.org", "phone": "5550100100"}
    other = [{"question": 'If "Employee Referral" was selected, please type the full name of the referring employee.*', "answer": "Not applicable - no referral",
              "source": "memory", "status": "filled", "required": True, "type": "text"}]
    assert qa.check_answers_consistent(prof, other)["ok"]
    mine = [{"question": "Full name *", "answer": "Someone Else", "source": "unknown", "status": "filled", "required": True, "type": "text"}]
    assert not qa.check_answers_consistent(prof, mine)["ok"]                         # their own name is still checked


def test_a_secondary_school_from_the_profile_education_list_is_consistent_and_an_unknown_school_is_not():
    """Live LinkedIn run 2026-11-29: LinkedIn's education step lists every school; QA compared each 'School' answer with the primary school only
    and held BK-Birla-style secondary entries. Any school in the applicant's education list now counts; any other school still fails."""
    prof = {**PROFILE, "schools": ["Example State University", "Riverton Community College"]}
    rows = good_rows() + [row("School", "Riverton Community College", "linkedin-prefill-edu-match")]
    assert qa.check_answers_consistent(prof, rows)["ok"]
    bad = good_rows() + [row("School", "Lakeshore Institute of Design", "linkedin-prefill-edu-match")]
    c = qa.check_answers_consistent(prof, bad)
    assert not c["ok"] and "Lakeshore" in c["detail"]


def test_without_a_schools_list_the_loaded_profile_education_entries_are_used():
    from jobai import profile as P
    names = [e.get("school") for e in P.current().data.get("education") or [] if isinstance(e, dict)]
    assert len(names) >= 2                                                       # the fictional profile has a second school
    rows = good_rows() + [row("School", names[1], "linkedin-prefill-edu-match")]
    assert qa.check_answers_consistent({**PROFILE, "school": names[0]}, rows)["ok"]
    assert not qa.check_answers_consistent({**PROFILE, "school": names[0]}, good_rows() + [row("School", "Lakeshore Institute of Design", "school")])["ok"]


def test_a_school_answered_by_its_initials_matches_and_other_initials_do_not():
    """No school is hard-coded: the initials of a school in the profile count ("Example State University" -> "ESU"), others do not."""
    prof = {**PROFILE, "schools": ["Example State University"]}
    assert qa.check_answers_consistent(prof, good_rows() + [row("School", "ESU", "school")])["ok"]
    for other in ("QRU", "XYZ", "ES"):
        assert not qa.check_answers_consistent(prof, good_rows() + [row("School", other, "school")])["ok"], other
