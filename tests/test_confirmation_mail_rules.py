"""Receipt matching rules, end to end through gmail_sync.sync with a fake mailbox (fictional Example Co / Alex Example data):
the recipient must be the applicant; an empty applicant email matches nothing; a company-level receipt must name the employer in its sender or subject;
a receipt must be dated after the submit; a receipt naming another role is refused; the title named most fully wins."""
import time

from jobai import confirmation, gmail_sync
from jobai.store import SqliteStore
from test_gmail_recruiter import APPLICANT, _cfg, _fake_gmail, _job, _msg

RECEIPT = "Thank you for applying to Example Co"


def _now_ms(minutes=0):
    return int((time.time() + minutes * 60) * 1000)


def _uncertain(id="a", company="Example Co", title="Software Engineer"):
    return {**_job(id, company, status="Held"), "title": title, "last_reason": "submit clicked but no confirmation seen; check manually"}


def _sync(st, monkeypatch, msgs, cfg=None):
    monkeypatch.setattr(gmail_sync, "_service", lambda cfg: _fake_gmail(msgs))
    return gmail_sync.sync(st, cfg or _cfg())


def test_addressed_to_needs_the_exact_applicant_address():
    assert confirmation.addressed_to(f"Alex Example <{APPLICANT}>", APPLICANT)
    assert confirmation.addressed_to(f"hr@example.com, {APPLICANT.upper()}", APPLICANT)
    assert not confirmation.addressed_to(f"{APPLICANT}.other@example.com", APPLICANT)
    assert not confirmation.addressed_to(APPLICANT, "") and not confirmation.addressed_to("", "") and not confirmation.addressed_to(None, None)
    assert not confirmation.addressed_to("undisclosed-recipients:;", APPLICANT)


def test_an_empty_applicant_email_matches_nothing(tmp_path, monkeypatch):
    import dataclasses
    st = SqliteStore(str(tmp_path / "e.sqlite")); st.put_job(_uncertain())
    msgs = {"1": _msg("1", "jobs@example.com", RECEIPT, "We received your application.", to="", ts_ms=_now_ms())}
    out = _sync(st, monkeypatch, msgs, dataclasses.replace(_cfg(), applicant_email=""))
    assert out["code"] == gmail_sync.GMAIL_NO_APPLICANT_EMAIL and st.get_job("a")["status"] == "Held"


def test_a_company_level_receipt_must_name_the_employer_in_the_sender_or_subject(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "n.sqlite")); st.put_job(_uncertain(company="Gazebo"))
    msgs = {"1": _msg("1", "Other Corp Careers <careers@othercorp.example>", "Thank you for applying to Other Corp",
                      "We received your application. Meet us by the gazebo at the career fair for updates.", ts_ms=_now_ms())}
    stats = _sync(st, monkeypatch, msgs)
    got = st.get_job("a")
    assert stats["matched"] == 0 and got["status"] == "Held" and not got.get("confirmed_at")       # 'gazebo' in passing is not Gazebo's receipt
    msgs["2"] = _msg("2", "Gazebo Recruiting <no-reply@greenhouse.example>", "Thank you for applying", "We received your application.", ts_ms=_now_ms())
    _sync(st, monkeypatch, msgs)
    assert st.get_job("a")["status"] == "Applied" and st.get_job("a")["confirmation"]["strength"] == "company"


def test_an_undated_receipt_is_no_evidence(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "u.sqlite")); st.put_job(_uncertain())
    stats = _sync(st, monkeypatch, {"1": _msg("1", "jobs@example.com", RECEIPT, "We received your application.", ts_ms=0)})
    assert stats["matched"] == 0 and st.get_job("a")["status"] == "Held" and not st.get_job("a").get("confirmed_at")


def test_a_receipt_from_before_the_attempt_window_is_no_evidence(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "w.sqlite")); st.put_job(_uncertain())
    _sync(st, monkeypatch, {"1": _msg("1", "jobs@example.com", RECEIPT, "We received your application.", ts_ms=_now_ms(-3 * 24 * 60))})
    assert st.get_job("a")["status"] == "Held" and not st.get_job("a").get("confirmed_at")
    _sync(st, monkeypatch, {"2": _msg("2", "jobs@example.com", RECEIPT, "We received your application.", ts_ms=_now_ms(1))})
    assert st.get_job("a")["status"] == "Applied"


def test_a_receipt_naming_another_role_is_refused_even_for_an_uncertain_submission(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "o.sqlite"))
    st.put_job(_uncertain(title="Backend Engineer"))
    st.put_job({**_job("b", "Example Co", status="Skipped"), "title": "Data Scientist"})
    stats = _sync(st, monkeypatch, {"1": _msg("1", "jobs@example.com", RECEIPT, "We received your application for Data Scientist.", ts_ms=_now_ms())})
    assert stats["matched"] == 0 and st.get_job("a")["status"] == "Held"
    ev = [e for e in st.list_events(20) if e["kind"] == "email_ambiguous"]
    assert ev and ev[0]["email_kind"] == "received" and ev[0]["message_hash"]


def test_the_title_named_most_fully_wins_among_titled_applications():
    a = {**_job("a", "Example Co"), "title": "Backend Engineer", "applied_at": "2026-11-20T10:00:00+00:00"}
    b = {**_job("b", "Example Co"), "title": "Backend Engineer, Payments", "applied_at": "2026-11-10T10:00:00+00:00"}
    j, how = confirmation.pick_job([a, b], "jobs@example.com", RECEIPT, "We received your application for Backend Engineer, Payments.")
    assert (j["id"], how) == ("b", "title")
    j, how = confirmation.pick_job([a, b], "jobs@example.com", RECEIPT, "We received your application for Backend Engineer.")
    assert (j["id"], how) == ("a", "title")


def test_names_employer():
    job = {"company": "Example Co, Inc."}
    assert confirmation.names_employer(job, "Example Co Careers <x@ats.invalid>", "Thanks")
    assert confirmation.names_employer(job, "jobs@example.com", "Thanks")
    assert not confirmation.names_employer(job, "jobs@ats.invalid", "Thank you for applying")
    assert not confirmation.names_employer({"company": "QZ"}, "QZ <x@qz.example>", "QZ")                 # too short to tell from noise
