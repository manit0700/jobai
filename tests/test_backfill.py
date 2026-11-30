"""Phase 15: the evidence backfill attaches a receipt already in the mailbox to an Applied job that has none, only when it is reliable and unambiguous, and
changes nothing else."""
from datetime import datetime, timedelta, timezone

import pytest

from jobai import backfill, confirmation
from jobai.store import SqliteStore

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
APPLIED = NOW - timedelta(days=5)


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "b.sqlite"))


def job(i, company="Pellucid", title="Software Engineer 1 - Backend", **kw):
    return {"id": i, "company": company, "title": title, "status": "Applied", "ats": "greenhouse", "applied_at": APPLIED.isoformat(timespec="seconds"),
            "attempt_at": APPLIED.isoformat(timespec="seconds"), **kw}


def mail(mid, company="Pellucid", subject=None, snippet="We received your application.", days=4.9, sender=None):
    return {"id": mid, "sender": sender or f"jobs@{company.lower()}.com", "subject": subject or f"Thanks for applying to {company}", "snippet": snippet,
            "ts": int((NOW - timedelta(days=days)).timestamp())}


def fetcher(*msgs):
    return lambda company, after: [m for m in msgs]


def attached(st, i):
    return confirmation.has_evidence(st.get_job(i))


def test_a_receipt_in_the_mailbox_is_found_and_attached_without_changing_anything_else(st):
    st.put_job(job("a", title="Software Engineer 1 - Backend"))
    p = backfill.plan(st, fetcher(mail("m1", subject="Your application to Pellucid: Software Engineer 1 - Backend")), NOW)
    assert [f["id"] for f in p["attach"]] == ["a"] and p["ambiguous"] == [] and p["none"] == []
    before = st.get_job("a")
    r = backfill.apply(st, p)
    after = st.get_job("a")
    assert r["attached"] == ["a"] and attached(st, "a") and after["confirmation"]["email_id"] == "m1" and after["confirmed_at"]
    for k in ("status", "applied_at", "mode", "title", "company"):
        assert after.get(k) == before.get(k)


def test_planning_writes_nothing(st):
    st.put_job(job("a"))
    before = (st.list_jobs(), st.list_events(50))
    backfill.plan(st, fetcher(mail("m1")), NOW)
    assert (st.list_jobs(), st.list_events(50)) == before


def test_a_job_that_already_has_evidence_or_was_marked_by_the_owner_is_not_touched(st):
    st.put_job(job("page", "Alpha", confirmation={"kind": "page"})); st.put_job(job("mine", "Beta", mode="manual")); st.put_job(job("bare", "Pellucid"))
    p = backfill.plan(st, fetcher(mail("m1")), NOW)
    assert p["candidates"] == 1 and [f["id"] for f in p["attach"]] == ["bare"]


def test_no_receipt_means_nothing_is_attached_and_it_is_reported(st):
    st.put_job(job("a"))
    p = backfill.plan(st, fetcher(), NOW)
    assert p["attach"] == [] and [n["id"] for n in p["none"]] == ["a"]
    assert backfill.apply(st, p)["attached"] == [] and not attached(st, "a")


@pytest.mark.parametrize("m", [
    mail("code", subject="Your Pellucid security code", snippet="Your verification code is 123456"),       # not a receipt
    mail("early", days=9),                                                                                # before the application
    mail("other", company="Someone Else", sender="jobs@someoneelse.test", subject="Thanks for applying to Someone Else"),   # another company
    mail("news", subject="Pellucid newsletter: November", snippet="Our latest product news"),
])
def test_things_that_are_not_this_applications_receipt_are_ignored(st, m):
    st.put_job(job("a"))
    p = backfill.plan(st, fetcher(m), NOW)
    assert p["attach"] == [] and [n["id"] for n in p["none"]] == ["a"]


def test_one_receipt_is_never_attached_to_two_jobs(st):
    st.put_job(job("a", title="Backend Platform Engineer")); st.put_job(job("b", title="Backend Platform Engineer"))      # two identical listings
    p = backfill.plan(st, fetcher(mail("m1", subject="Thanks for applying: Backend Platform Engineer at Pellucid")), NOW)
    assert p["attach"] == [] and sorted(a["id"] for a in p["ambiguous"]) == ["a", "b"]
    assert backfill.apply(st, p)["attached"] == [] and not attached(st, "a") and not attached(st, "b")


def test_each_of_several_role_named_receipts_goes_to_its_own_job(st):
    st.put_job(job("be", title="Software Engineer 1 - Backend")); st.put_job(job("fe", title="Software Engineer 1 - Frontend"))
    p = backfill.plan(st, fetcher(mail("m1", subject="Thanks for applying to Pellucid: Software Engineer 1 - Backend"),
                                  mail("m2", subject="Thanks for applying to Pellucid: Software Engineer 1 - Frontend")), NOW)
    got = {f["id"]: f["hit"]["email_id"] for f in p["attach"]}
    assert got == {"be": "m1", "fe": "m2"}


def test_a_plain_company_receipt_cannot_choose_between_two_applications(st):
    st.put_job(job("a", title="Data Engineer")); st.put_job(job("b", title="Site Reliability Engineer"))
    p = backfill.plan(st, fetcher(mail("m1", subject="Thanks for applying to Pellucid", snippet="We received your application.")), NOW)
    assert p["attach"] == []                                                                  # siblings in the same window: it cannot tell which one


def test_apply_changes_only_what_was_planned_and_logs_it(st):
    st.put_job(job("a")); st.put_job(job("b", company="Larkspur Orbital", title="Thermal Engineer I"))
    p = backfill.plan(st, fetcher(mail("m1", subject="Thanks for applying to Pellucid")), NOW)
    backfill.apply(st, p)
    assert attached(st, "a") and not attached(st, "b")
    assert [e["kind"] for e in st.list_events(10)] == ["evidence_backfill"]


def test_running_it_twice_does_nothing_the_second_time(st):
    st.put_job(job("a"))
    backfill.apply(st, backfill.plan(st, fetcher(mail("m1")), NOW))
    p2 = backfill.plan(st, fetcher(mail("m1")), NOW)
    assert p2["candidates"] == 0 and backfill.apply(st, p2)["attached"] == []


def test_a_job_that_gained_evidence_after_the_plan_is_left_alone(st):
    st.put_job(job("a"))
    p = backfill.plan(st, fetcher(mail("m1")), NOW)
    st.put_job({**st.get_job("a"), "confirmation": {"kind": "page"}})
    assert backfill.apply(st, p)["attached"] == [] and st.get_job("a")["confirmation"] == {"kind": "page"}


def test_the_backfill_cannot_submit_or_change_status():
    import inspect
    src = inspect.getsource(backfill)
    assert "set_status" not in src and "run_apply" not in src and "applier" not in src


def test_a_title_made_only_of_filler_words_cannot_be_matched_to_a_role(st):
    st.put_job(job("a", title="Software Engineer New Grad")); st.put_job(job("b", title="Software Engineer New Grad"))
    p = backfill.plan(st, fetcher(mail("m1", subject="Thanks for applying: Software Engineer New Grad at Pellucid")), NOW)
    assert p["attach"] == [] and p["ambiguous"] == []                                          # nothing to tell the two apart: it does not guess


def test_the_command_is_a_dry_run_unless_told_otherwise(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "c.sqlite"))
    from jobai import cli, gmail_sync, reconcile
    s = SqliteStore(str(tmp_path / "c.sqlite"))
    s.put_job(job("a"))
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: (object(), gmail_sync._status(gmail_sync.GMAIL_OK)))
    monkeypatch.setattr(reconcile, "gmail_fetcher", lambda svc, applicant=None: fetcher(mail("m1")))
    assert cli.main(["jobai", "backfill-evidence"]) == 0
    out = capsys.readouterr().out
    assert "dry run" in out and not attached(SqliteStore(str(tmp_path / "c.sqlite")), "a")
    assert cli.main(["jobai", "backfill-evidence", "--apply"]) == 0
    assert attached(SqliteStore(str(tmp_path / "c.sqlite")), "a")
    assert SqliteStore(str(tmp_path / "c.sqlite")).get_setting("budget") is None                 # no budget ledger write either way


def test_without_gmail_access_nothing_is_searched_or_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "c.sqlite"))
    from jobai import cli, gmail_sync
    SqliteStore(str(tmp_path / "c.sqlite")).put_job(job("a"))
    monkeypatch.setattr(gmail_sync, "load_service", lambda cfg: (None, gmail_sync._status(gmail_sync.GMAIL_NOT_CONFIGURED)))
    assert cli.main(["jobai", "backfill-evidence", "--apply"]) == 2
    assert not attached(SqliteStore(str(tmp_path / "c.sqlite")), "a")
