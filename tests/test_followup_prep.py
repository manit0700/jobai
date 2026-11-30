"""Follow-up agent and interview prep agent: deterministic, offline."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from jobai import followup, prep
from jobai.bank import EXPERIENCE, PROJECTS
from jobai.filters import MY_SKILLS, OTHER_SKILLS
from jobai.llm_assist import FACTS
from jobai.store import SqliteStore, update_job

APPLIED = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def at(days: int, hours: int = 0) -> datetime:
    return APPLIED + timedelta(days=days, hours=hours)


def job(**kw) -> dict:
    base = {"id": "j1", "company": "Acme Robotics", "title": "Software Engineer, New Grad", "status": "Applied",
            "applied_at": APPLIED.isoformat(), "track": "Backend", "description": "Build FastAPI REST services on PostgreSQL."}
    base.update(kw)
    return base


@pytest.fixture
def store(tmp_path):
    return SqliteStore(str(tmp_path / "s.db"))


# ---- due() ----

@pytest.mark.parametrize("days,stage", [(7, 1), (10, 1), (14, 2), (20, 2), (21, 3), (60, 3)])
def test_due_stage_timing(days, stage):
    d = followup.due(job(), at(days))
    assert d["stage"] == stage and d["days"] == days
    assert datetime.fromisoformat(d["due_at"]) == APPLIED + timedelta(days=followup.SCHEDULE[stage])


@pytest.mark.parametrize("days", [0, 3, 6])
def test_not_due_before_seven_days(days):
    assert followup.due(job(), at(days)) is None


def test_just_under_seven_days_not_due():
    assert followup.due(job(), at(6, 23)) is None


@pytest.mark.parametrize("status", ["OA / Assessment", "Phone Screen", "Interviewing", "Offer", "Rejected",
                                    "Ghosted", "Withdrawn", "Held", "Resume Ready", "Not applied"])
def test_never_due_when_not_applied_status(status):
    assert followup.due(job(status=status), at(30)) is None


def test_exclusions_replies_and_missing_data():
    assert followup.due(job(applied_at=None), at(30)) is None
    assert followup.due(job(applied_at="garbage"), at(30)) is None
    assert followup.due(job(needs_reply=True), at(30)) is None
    assert followup.due(job(last_email="Interview invitation from Acme"), at(30)) is None
    assert followup.due(job(last_email="Thank you for applying to Acme"), at(30)) is not None    # receipt only


def test_sent_stage_blocks_same_and_earlier_stage():
    assert followup.due(job(followup_sent_stage=1), at(8)) is None
    assert followup.due(job(followup_sent_stage=1), at(14))["stage"] == 2
    assert followup.due(job(followup_sent_stage=2), at(15)) is None
    assert followup.due(job(followup_sent_stage=2), at(21))["stage"] == 3
    assert followup.due(job(followup_sent_stage=3), at(90)) is None
    assert followup.due(job(followup_sent_stage=2), at(40))["stage"] == 3


def test_naive_and_zulu_dates_ok():
    naive = job(applied_at="2026-11-01T12:00:00")
    assert followup.due(naive, datetime(2026, 11, 8, 12, 0))["stage"] == 1
    assert followup.due(job(applied_at="2026-11-01T12:00:00Z"), at(7))["stage"] == 1


# ---- draft() ----

BAD = re.compile(r"visa|sponsor|immigra|h-?1b|opt\b|work authori", re.I)


@pytest.mark.parametrize("stage", [1, 2, 3])
@pytest.mark.parametrize("track", ["AI", "ML", "Data", "Backend", "Full Stack", "SWE"])
def test_draft_content_constraints(stage, track):
    j = job(track=track)
    d = followup.draft(j, stage)
    assert set(d) == {"subject", "body", "channel", "note"} and d["channel"] in {"email", "linkedin"}
    assert 60 <= len(d["body"].split()) <= 110
    assert "Acme Robotics" in d["body"] and "Software Engineer, New Grad" in d["body"]
    assert "November 1" in d["body"]
    assert not BAD.search(d["body"] + d["subject"] + d["note"])
    assert "Best,\nAlex Example\nalex@example.com" in d["body"]
    assert d["body"].rstrip().endswith(followup.CONTACT)
    assert "?" in d["body"] and d["body"].count("?") == 1
    assert len(d["note"]) <= 300 and "Acme Robotics" in d["note"]
    assert any(name in d["body"] for name, _ in followup.PROJECT_LINES.values())


def test_project_facts_are_real():
    assert set(followup.PROJECT_LINES) <= set(PROJECTS)
    for key, (name, fact) in followup.PROJECT_LINES.items():
        assert PROJECTS[key]["title"].startswith(name) or PROJECTS[key].get("title_ai", "").startswith(name), name
        nums = re.findall(r"\d[\d,.]*\+?%?", fact)
        bank_text = " ".join(b for b, _ in PROJECTS[key]["bullets"])
        assert all(n in bank_text for n in nums), (key, nums)


def test_stages_differ_and_stage2_adds_new_project():
    j = job()
    b1, b2, b3 = (followup.draft(j, s)["body"] for s in (1, 2, 3))
    assert len({b1, b2, b3}) == 3
    first, second = followup.pick_projects(j)[:2]
    assert followup.PROJECT_LINES[first][0] in b1
    assert followup.PROJECT_LINES[second][0] in b2 and followup.PROJECT_LINES[first][0] not in b2
    assert "last note" in b3 and "pressure" not in b3.lower()


def test_project_chosen_by_jd_keywords_and_track():
    ai = job(track="AI", title="AI Engineer", description="Build LLM agents with RAG and LangChain, embeddings, FAISS.")
    assert followup.pick_projects(ai)[0] in {"syllabot", "tripweaver", "budgetnest"}
    ml = job(track="ML", title="ML Engineer", description="Train deep learning time series models on sensor data in PyTorch.")
    assert followup.pick_projects(ml)[0] == "gaitguard"
    plain = job(track="Full Stack", description="")
    assert followup.pick_projects(plain)[0] == "shiftswap"


def test_long_title_still_fits_note():
    d = followup.draft(job(title="Software Development Engineer in Test, Platform Infrastructure " * 2), 1)
    assert len(d["note"]) <= 300 and 60 <= len(d["body"].split()) <= 130


def test_channel_email_when_contact_known():
    assert followup.draft(job(), 1)["channel"] == "linkedin"
    assert followup.draft(job(recruiter_email="r@acme.test"), 1)["channel"] == "email"


# ---- run / mark_sent / summary ----

def test_run_idempotent_and_events(store):
    store.put_job(job(id="a"))
    store.put_job(job(id="b", status="Phone Screen"))
    store.put_job(job(id="c", applied_at=at(3).isoformat()))
    r = followup.run(store, now=at(8))
    assert r["drafted"] == 1
    a = store.get_job("a")
    fd = a["followup_draft"]
    assert fd["stage"] == 1 and fd["subject"] and fd["body"] and fd["note"] and fd["due_at"] and fd["created_at"]
    assert "followup_draft" not in store.get_job("b") and "followup_draft" not in store.get_job("c")
    ev = [e for e in store.list_events() if e.get("agent") == "Follow-up agent"]
    assert len(ev) == 1
    assert ev[0]["text"] == "Drafted stage-1 follow-up for Acme Robotics (applied 8 days ago, no reply)."
    assert followup.run(store, now=at(8))["drafted"] == 0               # idempotent
    assert store.get_job("a")["followup_draft"] == fd
    assert len([e for e in store.list_events() if e.get("agent") == "Follow-up agent"]) == 1


def test_run_max_new_and_lifecycle(store):
    for i in range(5):
        store.put_job(job(id=f"j{i}", company=f"Co{i}"))
    assert followup.run(store, now=at(8), max_new=2)["drafted"] == 2
    assert followup.run(store, now=at(8), max_new=2)["drafted"] == 2
    assert followup.run(store, now=at(8), max_new=2)["drafted"] == 1
    assert followup.summary(store, at(8)) == {"due": 5, "drafted": 5, "sent": 0}
    followup.mark_sent(store, "j0", 1)
    j0 = store.get_job("j0")
    assert j0["followup_sent_stage"] == 1 and j0["followup_sent_at"]
    assert followup.summary(store, at(8)) == {"due": 4, "drafted": 4, "sent": 1}
    assert followup.run(store, now=at(8))["drafted"] == 0
    assert followup.run(store, now=at(14))["drafted"] == 5            # stage 2 for all (j0 included)
    assert store.get_job("j0")["followup_draft"]["stage"] == 2
    assert store.get_job("j1")["followup_draft"]["stage"] == 2        # unsent stage-1 draft is replaced, not stacked


def test_run_skips_replied_jobs(store):
    store.put_job(job(id="x", needs_reply=True))
    assert followup.run(store, now=at(30))["drafted"] == 0


# ---- prep ----

ALL_BULLETS = {b for p in PROJECTS.values() for b, _ in p["bullets"]} | {b for e in EXPERIENCE for b in e["bullets"]}
PREP_JD = ("Build backend services that power our data platform. You will design REST APIs and own services end to end. "
           "Requirements: Python, PostgreSQL, Docker. Nice to have: Go, Kafka, AWS, Redis, Terraform.")


def pj(**kw) -> dict:
    return job(**{"status": "Phone Screen", "description": PREP_JD, **kw})


def test_build_has_all_sections():
    p = prep.build(pj())
    assert p["company"] == "Acme Robotics" and p["role"] == "Software Engineer, New Grad"
    assert p["summary"].startswith("Build backend services") and len(p["summary"]) <= 360
    assert 8 <= len(p["technical_topics"]) <= 12
    assert all(t["topic"] and t["review"] for t in p["technical_topics"])
    assert len(p["practice_questions"]) == 10 and len(set(p["practice_questions"])) == 10
    assert len(p["behavioral"]) == 5 and len(p["questions_to_ask"]) == 6
    assert p["logistics"] and p["stage"] == "phone"
    assert any("TripWeaver's tool-call guardrails" in q for q in prep.build(pj(track="AI"))["practice_questions"]) or \
        any("TripWeaver's tool-call guardrails" in q for q in p["practice_questions"])
    assert not BAD.search(str(p))


@pytest.mark.parametrize("track", ["AI", "ML", "Data", "Backend", "Full Stack", "SWE", None])
def test_build_sizes_for_every_track(track):
    p = prep.build(pj(track=track, description=""))
    assert len(p["practice_questions"]) == 10 and 8 <= len(p["technical_topics"]) <= 12
    assert "No job description" in p["summary"]


def test_stage_from_status():
    assert prep.build(job(status="OA / Assessment"))["stage"] == "oa"
    assert prep.build(job(status="Interviewing"))["stage"] == "onsite"
    assert "OA" in prep.build(job(status="OA / Assessment"))["logistics"]


def test_gaps_never_claimed_as_skills():
    p = prep.build(pj())
    have, gaps = p["stack"]["you_have"], p["stack"]["gaps"]
    assert {"python", "postgresql", "docker"} <= set(have)
    assert {g["skill"] for g in gaps} == {"go", "kafka", "aws", "terraform"}
    assert not {g["skill"] for g in gaps} & MY_SKILLS
    assert {g["skill"] for g in gaps} <= OTHER_SKILLS
    assert not set(have) & {g["skill"] for g in gaps}
    for g in gaps:
        t = g["talking_point"]
        assert "not" in t.lower() and "ramp" in t.lower()
        assert not re.search(rf"\bI (have|use|used|know) {re.escape(g['skill'])}\b", t, re.I)
        assert not re.search(r"\b(expert|proficient|experienced)\b", t, re.I)


def test_pytorch_and_next_js_are_haves_and_go_is_not_a_plain_word():
    p = prep.build(job(status="Phone Screen", description="We go beyond. Use PyTorch and Next.js, then go to production."))
    assert {"pytorch", "next.js"} <= set(p["stack"]["you_have"])
    assert "go" not in {g["skill"] for g in p["stack"]["gaps"]}


def test_behavioral_only_verified_facts():
    known = prep.known_facts()
    assert set(prep.SENIOR_DESIGN) and "team of four" in FACTS and "owns the ML pipeline" in FACTS
    stories = prep.build(pj())["behavioral"]
    prompts = " ".join(s["prompt"] for s in stories).lower()
    assert "conflict" in prompts and "owned" in prompts
    allowed_numbers = set(re.findall(r"\d[\d,.]*\+?%?", " ".join(ALL_BULLETS) + FACTS))
    names = " ".join(s["story"] for s in stories)
    assert "Peer Tutor" in names and "Capstone" in names and "TripWeaver" in names
    for s in stories:
        for part in ("situation", "task", "action", "result"):
            assert s[part], (s["story"], part)
            for line in s[part]:
                assert line in known, line
                assert set(re.findall(r"\d[\d,.]*\+?%?", line)) <= allowed_numbers, line
    assert known - set(prep.SENIOR_DESIGN) - set(prep.DERIVED) == ALL_BULLETS


def test_run_only_interview_statuses_and_idempotent(store):
    for i, st in enumerate(["OA / Assessment", "Phone Screen", "Interviewing", "Applied", "Offer", "Rejected", "Resume Ready"]):
        store.put_job(job(id=f"s{i}", status=st, description=PREP_JD, company=f"Co{i}"))
    r = prep.run(store)
    assert r == {"built": 3}
    for i in (0, 1, 2):
        assert store.get_job(f"s{i}")["prep"]["company"] == f"Co{i}"
    for i in (3, 4, 5, 6):
        assert "prep" not in store.get_job(f"s{i}")
    ev = [e for e in store.list_events() if e.get("agent") == "Interview prep agent"]
    assert len(ev) == 3
    gaps = len(store.get_job("s1")["prep"]["stack"]["gaps"])
    assert any(e["text"] == f"Built prep for Co1: 10 practice questions, {gaps} gaps to address." for e in ev)
    assert prep.run(store) == {"built": 0}
    assert len([e for e in store.list_events() if e.get("agent") == "Interview prep agent"]) == 3
    assert prep.summary(store) == {"built": 3, "pending": 0, "interviews": 3}


def test_run_max_new(store):
    for i in range(4):
        store.put_job(job(id=f"p{i}", status="Phone Screen"))
    assert prep.run(store, max_new=2) == {"built": 2}
    assert prep.summary(store) == {"built": 2, "pending": 2, "interviews": 4}


def test_weak_areas(store):
    assert prep.weak_areas(store) == []
    store.set_setting("prep_practice", [
        {"topic": "SQL", "correct": False}, {"topic": "SQL", "correct": True},
        {"topic": "Graphs", "correct": False}, {"topic": "Graphs", "correct": False},
        {"topic": "Python", "correct": True}, {"bad": 1}])
    w = prep.weak_areas(store)
    assert [x["topic"] for x in w] == ["Graphs", "SQL"]
    assert w[0] == {"topic": "Graphs", "attempts": 2, "misses": 2, "miss_rate": 1.0}
    assert w[1]["miss_rate"] == 0.5
