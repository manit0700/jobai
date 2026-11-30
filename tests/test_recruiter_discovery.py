"""Recruiter discovery on synthetic postings, pages and correspondence: only published business addresses, never guessed, relevance that explains itself, duplicates merged, drafts from
verified facts, owner-only approval, and no way to send."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobai import recruiter_discovery as R
from jobai.store import SqliteStore
from tests import applicant as F

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
JOB = {"id": "j1", "company": "Acme", "title": "Backend Software Engineer, New Grad", "url": "https://acme.example/careers/4821", "req_id": "REQ-4821", "track": "Backend",
       "description": "Build FastAPI and PostgreSQL services. Contact: Jane Doe, Senior Technical Recruiter (jane.doe@acme.example) with questions."}
FREE = "gmail" + ".com"                     # a free-mail provider (built here so the file holds no address at a real domain)
FACTS = {"standing": F.PROFILE["intro"]["standing"], "standing_source": "owner profile", "signature": "Test Applicant"}


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "r.sqlite"))


def found(text, **kw):
    return R.extract_from_text(text, source=kw.pop("source", "job_posting"), source_url="https://acme.example/careers/4821", job=kw.pop("job", JOB), now=NOW)


# --- extraction ------------------------------------------------------------------------------------------------------------------------------
def test_a_recruiter_named_on_the_posting_with_a_business_address_is_found():
    c = found(JOB["description"])
    assert len(c) == 1 and c[0]["name"] == "Jane Doe" and c[0]["email"] == "jane.doe@acme.example" and c[0]["role"].startswith("Senior Technical Recruiter")
    assert c[0]["relationship"] == "listed_on_posting" and c[0]["email_source"] == "job_posting"


def test_a_name_without_an_address_stays_without_one_and_no_address_is_built_from_a_pattern():
    c = found("Recruiter: John Smith, Talent Partner")
    assert c[0]["name"] == "John Smith" and c[0]["email"] is None
    for pattern in ("john.smith@acme.example", "jsmith@acme.example", "john@acme.example", "smith.john@acme.example"):
        assert all(x["email"] != pattern for x in c)
    v = R.verify(c[0], JOB, NOW)
    assert v["confidence"] != "verified"


@pytest.mark.parametrize("text,why", [
    (f"Contact: Sam Lee (sam.lee@{FREE})", "private"),
    ("Contact: Sam Lee (sam.lee@evil-corp.test)", "not a domain known for this employer"),
    ("Contact: Sam Lee (no-reply@acme.example)", "no-reply"),
])
def test_private_automated_or_foreign_addresses_are_never_stored(text, why):
    assert FREE in R.FREE_MAIL
    c = found(text)
    assert c and c[0]["email"] is None and any(why in r["why"] for r in c[0]["rejected"])


def test_a_published_generic_mailbox_is_recorded_as_a_mailbox_not_a_recruiter():
    c = found("Send questions to careers@acme.example")
    assert c[0]["relationship"] == "generic_mailbox" and c[0]["name"] is None
    assert R.verify(c[0], JOB, NOW)["confidence"] == "unverified"


def test_correspondence_yields_real_senders_and_skips_automated_and_private_ones():
    msgs = [{"from": "Jane Doe <jane.doe@acme.example>", "date": NOW.isoformat()}, {"from": "Acme <no-reply@acme.example>", "date": NOW.isoformat()}, {"from": f"Pat <pat@{FREE}>", "date": NOW.isoformat()},
            {"from": "Other <x@unrelated.test>", "date": NOW.isoformat()}]
    c = R.from_correspondence(msgs, JOB, NOW)
    assert [x["email"] for x in c] == ["jane.doe@acme.example"] and c[0]["relationship"] == "previous_correspondence"


class Provider(R.DirectoryProvider):
    def lookup(self, company, domain, department=None):
        return [{"name": "Ann Ray", "role": "Technical Recruiter", "email": "ann.ray@acme.example", "verification": "valid", "source_url": "https://directory.example/ann"},
                {"name": "Bob Bad", "role": "Recruiter", "email": "bob@acme.example", "verification": "invalid"},
                {"name": "Cy Far", "role": "Recruiter", "email": "cy@other.test", "verification": "valid"},
                {"name": "Dee Maybe", "role": "Talent Partner", "email": "dee@acme.example", "verification": "accept_all"}]


def test_a_directory_provider_adds_only_valid_addresses_on_the_employers_domain_and_never_calls_accept_all_verified():
    c = R.from_directory(Provider(), JOB, NOW)
    assert {x["email"] for x in c} == {"ann.ray@acme.example", "dee@acme.example"}
    v = {x["name"]: R.verify(x, JOB, NOW)["confidence"] for x in c}
    assert v["Ann Ray"] == "verified" and v["Dee Maybe"] != "verified"
    assert R.DirectoryProvider().lookup("Acme", "acme.example") == []                          # no provider is connected by default


# --- verification and relevance -------------------------------------------------------------------------------------------------------------------
def test_verified_needs_a_published_address_on_the_employers_domain_a_fresh_source_and_a_name():
    c = found(JOB["description"])[0]
    v = R.verify(c, JOB, NOW)
    assert v["confidence"] == "verified" and v["company_identity_confirmed"] and not v["stale"]
    assert R.verify({**c, "source_verified_at": (NOW - timedelta(days=200)).isoformat()}, JOB, NOW)["confidence"] != "verified"
    assert R.verify({**c, "conflicts": [{"field": "email"}]}, JOB, NOW)["confidence"] != "verified"
    assert R.verify({**c, "name": None}, JOB, NOW)["confidence"] != "verified"
    assert R.verify({**c, "email_source": "guess"}, JOB, NOW)["confidence"] != "verified"


def test_relevance_is_explained_and_ranks_the_contact_named_on_the_job_above_a_general_recruiter():
    on_job = R.verify(found(JOB["description"])[0], JOB, NOW)
    general = R.verify({**found(JOB["description"])[0], "relationship": "company_recruiter", "role": "University Recruiter"}, JOB, NOW)
    assert on_job["relevance"] > general["relevance"] and any("named on this job's posting" in x for x in on_job["relevance_explained"])
    mailbox = R.verify(found("Send questions to careers@acme.example")[0], JOB, NOW)
    assert mailbox["relevance"] < 20


# --- registry: duplicates and conflicts ----------------------------------------------------------------------------------------------------------------
def test_the_same_person_found_for_two_jobs_is_one_contact_linked_to_both(st):
    j2 = {**JOB, "id": "j2", "title": "Platform Engineer"}
    a = R.add_contact(st, found(JOB["description"])[0], JOB, NOW)
    b = R.add_contact(st, R.extract_from_text(JOB["description"], source="job_posting", source_url="u", job=j2, now=NOW)[0], j2, NOW)
    assert a["id"] == b["id"] and len(R.contacts(st)) == 1 and b["job_ids"] == ["j1", "j2"] and b["duplicate_seen"] == 1


def test_conflicting_details_are_recorded_not_overwritten_and_lower_the_confidence(st):
    c = found(JOB["description"])[0]
    R.add_contact(st, c, JOB, NOW)
    other = {**c, "email": "j.doe@acme.example", "source": "careers_page", "email_source": "careers_page"}
    r = R.add_contact(st, other, JOB, NOW)
    assert r["email"] == "jane.doe@acme.example" and r["conflicts"] and r["confidence"] != "verified" and "conflicting records" in r["flags"]


def test_discover_combines_sources_ranks_by_relevance_and_logs_what_was_found(st):
    recs = R.discover(st, JOB, posting_text=JOB["description"], correspondence=[{"from": "Ann Ray <ann.ray@acme.example>", "date": NOW.isoformat()}], provider=Provider(), now=NOW)
    assert recs[0]["relevance"] >= recs[-1]["relevance"] and {r["email"] for r in recs} >= {"jane.doe@acme.example", "ann.ray@acme.example"}
    assert any(e["kind"] == "recruiter_discovery" for e in st.list_events(10))


# --- drafts ---------------------------------------------------------------------------------------------------------------------------------------------
def verified_contact(st):
    return R.add_contact(st, found(JOB["description"])[0], JOB, NOW)


def test_a_draft_names_the_exact_job_and_reference_and_only_makes_sourced_claims(st):
    c = verified_contact(st)
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    assert JOB["title"] in o["body"] and "REQ-4821" in o["body"] and o["body"].startswith("Hi Jane,") and o["to"] == "jane.doe@acme.example" and o["status"] == "drafted"
    assert o["claims"] and all(cl["source"] for cl in o["claims"]) and "Test Applicant" in o["body"]
    low = o["body"].lower()
    for bad in ("referr", "mutual", "i know", "we met", "guarantee", "authorized to work", "sponsorship", "visa", "opt", "cpt", "experience at", "internship"):
        assert not re.search(r"\b" + bad, low), bad
    assert "Nothing is sent" in o["note"]


def test_the_project_in_a_draft_comes_from_the_approved_bank_and_matches_the_posting_words(st):
    from jobai import bank
    c = verified_contact(st)
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    titles = {p["title"] for p in bank.PROJECTS.values()}
    proj = [cl for cl in o["claims"] if cl["source"].startswith("bank.PROJECTS")]
    assert proj and proj[0]["text"].split(":")[0] in titles


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: {**c, "confidence": "unverified"}, "unverified"),
    (lambda c: {**c, "email": None}, "no published business address"),
    (lambda c: {**c, "stale": True}, "stale"),
    (lambda c: {**c, "conflicts": [{"field": "email"}]}, "conflicting"),
    (lambda c: {**c, "status": "declined"}, "asked not to be contacted"),
])
def test_unsuitable_contacts_get_no_draft(st, mutate, needle):
    c = verified_contact(st)
    book = R.contacts(st)
    book[c["id"]] = mutate(book[c["id"]])
    st.set_setting(R.CONTACTS, book)
    with pytest.raises(ValueError, match=needle):
        R.draft(st, c["id"], JOB, FACTS, NOW)


def test_repeat_and_unsolicited_follow_ups_are_limited_and_need_the_owner(st):
    c = verified_contact(st)
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    with pytest.raises(ValueError, match="already waiting"):
        R.draft(st, c["id"], JOB, FACTS, NOW)
    R.approve(st, o["id"], "owner")
    R.mark_sent(st, o["id"], "owner", when=NOW.isoformat())
    with pytest.raises(ValueError, match="no second message yet"):
        R.draft(st, c["id"], JOB, FACTS, NOW + timedelta(days=3))
    f = R.draft(st, c["id"], JOB, FACTS, NOW + timedelta(days=8))
    assert f["follow_up"] and "following up" in f["body"]
    R.approve(st, f["id"], "owner"); R.mark_sent(st, f["id"], "owner", when=(NOW + timedelta(days=8)).isoformat())
    with pytest.raises(ValueError, match="no second message yet"):
        R.draft(st, c["id"], JOB, FACTS, NOW + timedelta(days=30))                         # the limit is two messages per contact and job


def test_a_reply_stops_further_drafts_and_a_decline_ends_contact(st):
    c = verified_contact(st)
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    with pytest.raises(ValueError):
        R.record_reply(st, o["id"], "owner")                                                 # nothing was sent yet
    R.approve(st, o["id"], "owner"); R.mark_sent(st, o["id"], "owner")
    R.record_reply(st, o["id"], "owner", "declined")
    assert R.contacts(st)[c["id"]]["status"] == "declined"
    with pytest.raises(ValueError):
        R.draft(st, c["id"], JOB, FACTS, NOW + timedelta(days=40))


# --- approval and sending -------------------------------------------------------------------------------------------------------------------------
def test_only_the_owner_can_approve_and_the_order_draft_approve_sent_is_enforced(st):
    c = verified_contact(st)
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    for who in ("system", "ai", "llm"):
        with pytest.raises(PermissionError):
            R.approve(st, o["id"], who)
    with pytest.raises(ValueError):
        R.mark_sent(st, o["id"], "owner")                                                    # not approved yet
    a = R.approve(st, o["id"], "owner", edited_body="Hi Jane, edited by the owner.")
    assert a["status"] == "approved" and a["body"].startswith("Hi Jane, edited") and a["edited_by_owner"]
    with pytest.raises(ValueError):
        R.approve(st, o["id"], "owner")
    assert R.mark_sent(st, o["id"], "owner")["status"] == "sent_by_owner"


def test_there_is_no_way_to_send_from_this_module():
    src = Path(R.__file__).read_text(encoding="utf-8")
    assert not re.search(r"smtplib|sendmail|messages\(\)\.send|\.send_message|httpx\.(post|put)|requests\.(post|put)|urlopen|webbrowser|\.post\(", src)
    assert not [n for n in dir(R) if n.lower().startswith("send")]


def test_analytics_count_what_happened_and_claim_no_causation(st):
    c = verified_contact(st)
    st.put_job({**JOB, "status": "Applied"})
    o = R.draft(st, c["id"], JOB, FACTS, NOW)
    R.approve(st, o["id"], "owner"); R.mark_sent(st, o["id"], "owner"); R.record_reply(st, o["id"], "owner")
    st.put_job({**JOB, "status": "Phone Screen"})
    a = R.analytics(st)
    assert (a["contacts_total"], a["verified_business_emails"], a["drafts_prepared"], a["drafts_approved"], a["messages_sent_by_owner"], a["recruiter_responses"], a["interviews_after_outreach"]) == (1, 1, 1, 1, 1, 1, 1)
    assert a["association_only"] is True and "caused" in a["note"] and "association" in a["note"]


# --- the dashboard ---------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "d.sqlite"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("SESSION_SECRET", "s3cret")
    import jobai.dashboard.app as app_mod
    app_mod = importlib.reload(app_mod)
    return TestClient(app_mod.app, follow_redirects=False), app_mod


def test_the_recruiter_routes_refuse_anonymous_callers_and_never_send(client):
    c, m = client
    assert c.get("/api/recruiters").status_code == 401 and c.post("/api/recruiters/discover/j1").status_code == 401
    assert c.post("/api/recruiters/drafts/o1/approve").status_code == 401
    r = c.post("/login", data={"password": "pw"}); c.cookies.set("jobai_session", r.cookies["jobai_session"])
    m.store.put_job({**JOB, "status": "Applied"})
    recs = c.post("/api/recruiters/discover/j1").json()
    assert recs[0]["email"] == "jane.doe@acme.example" and recs[0]["confidence"] in ("verified", "likely")
    o = c.post(f"/api/recruiters/{recs[0]['id']}/draft", json={"job_id": "j1"})
    assert o.status_code in (200, 409)
    if o.status_code == 200:
        oid = o.json()["id"]
        assert c.post(f"/api/recruiters/drafts/{oid}/approve").json()["status"] == "approved"
        assert c.post(f"/api/recruiters/drafts/{oid}/sent").json()["status"] == "sent_by_owner"
        assert c.post(f"/api/recruiters/drafts/{oid}/reply", json={"kind": "reply"}).json()["status"] == "replied"
        assert c.post(f"/api/recruiters/drafts/{oid}/dance").status_code == 404
    assert c.get("/api/recruiters").json()["analytics"]["association_only"] is True
    assert c.post("/api/recruiters/zzz/draft", json={"job_id": "j1"}).status_code == 404
