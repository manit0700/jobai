"""Owner tools for the run lease (`jobai lease show|clear`), the lease in the run-state summary, and the LinkedIn run taking the same lease as run_apply.
Fully offline: SQLite stores, fake Easy Apply engines, no browser and no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jobai import controlcenter, linkedin, linkedin_run, runlease, runstate, status
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.test_linkedin import li_store

NOW = datetime.now(timezone.utc)
CONFIRM = {"kind": "page", "phrase": "application sent", "url": "linkedin.com/jobs", "form_gone": True, "at": "2026-11-18T00:00:00Z"}


def put_lease(st, holder="cloud:exec-1", minutes=30, tasks=("0",)):
    """A lease record as an apply run leaves it; minutes < 0 makes it expired."""
    iso = lambda d: d.isoformat(timespec="seconds")  # noqa: E731
    now = datetime.now(timezone.utc)                 # when the record is written, not when the module was imported (a long run outlives a 20-minute lease)
    st.set_setting(runlease.KEY, {"holder": holder, "tasks": list(tasks), "acquired_at": iso(now - timedelta(minutes=100)),
                                  "renewed_at": iso(now - timedelta(minutes=5)), "expires_at": iso(now + timedelta(minutes=minutes))})


def kinds(st, kind):
    return [e for e in st.list_events(200) if e["kind"] == kind]


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "l.sqlite"))


# ---------------------------------------------------------------- view

def test_view_is_none_without_a_lease_and_flags_expiry(st):
    assert runlease.view(st) is None
    put_lease(st)
    v = runlease.view(st)
    assert v["holder"] == "cloud:exec-1" and v["tasks"] == ["0"] and v["expires_at"] and v["acquired_at"] and v["renewed_at"] and v["expired"] is False
    put_lease(st, minutes=-1)
    assert runlease.view(st)["expired"] is True
    st.set_setting(runlease.KEY, {"holder": "x", "expires_at": "not a date"})
    assert runlease.view(st)["expired"] is True                         # unreadable expiry binds nobody (runlease.live) and shows as expired


# ---------------------------------------------------------------- clear

def test_clear_needs_who_and_why(st):
    put_lease(st, minutes=-5)
    for by, reason in (("", "r"), ("owner", ""), ("  ", "  ")):
        r = runlease.clear(st, by, reason)
        assert r["ok"] is False and "--by" in r["refused"]
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-1"


def test_an_expired_lease_is_cleared_with_an_audit_event(st):
    put_lease(st, holder="cloud:dead-run", minutes=-10)
    r = runlease.clear(st, "owner", "the run was killed")
    assert r["ok"] and r["cleared"] and not r["forced"] and "warning" not in r and r["previous"]["holder"] == "cloud:dead-run"
    assert st.get_setting(runlease.KEY) is None and runlease.view(st) is None
    [e] = kinds(st, "run_lease_cleared")
    assert e["by"] == "owner" and e["reason"] == "the run was killed" and e["previous_holder"] == "cloud:dead-run" and e["was_live"] is False


def test_a_live_lease_is_never_cleared_without_force(st):
    put_lease(st, holder="cloud:live-run", minutes=60)
    r = runlease.clear(st, "owner", "looks stuck")
    assert r["ok"] is False and not r["cleared"] and "--force" in r["refused"]
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:live-run"
    [e] = kinds(st, "run_lease_clear_refused")
    assert e["by"] == "owner" and e["reason"] == "looks stuck" and e["previous_holder"] == "cloud:live-run"
    assert not kinds(st, "run_lease_cleared")


def test_force_clears_a_live_lease_with_a_warning_and_the_live_run_then_stops(st):
    live = runlease.Lease(st, holder="cloud:live-run", task="0")
    assert live.acquire()
    r = runlease.clear(st, "owner", "run is wedged", force=True)
    assert r["ok"] and r["cleared"] and r["forced"] and "may still be applying" in r["warning"]
    [e] = kinds(st, "run_lease_cleared")
    assert e["previous_holder"] == "cloud:live-run" and e["was_live"] is True and e["forced"] is True
    assert any(a.get("code") == "RUN_LEASE_FORCE_CLEARED" for a in kinds(st, "alert"))
    assert live.renew() is False and live.held is False                 # the live run cannot renew: it clicks nothing more
    assert kinds(st, "run_lease_lost")


def test_clearing_nothing_is_harmless(st):
    r = runlease.clear(st, "owner", "check")
    assert r["ok"] and r["cleared"] is False and r["previous"] is None and not kinds(st, "run_lease_cleared")


# ---------------------------------------------------------------- CLI

@pytest.fixture
def cli_store(tmp_path, monkeypatch):
    path = tmp_path / "c.sqlite"
    monkeypatch.setenv("JOBAI_SQLITE", str(path))
    return path


def test_cli_lease_show_and_clear(cli_store, capsys):
    from jobai import cli
    assert cli.main(["jobai", "lease", "show"]) == 0 and "no apply run" in capsys.readouterr().out
    put_lease(SqliteStore(str(cli_store)), holder="cloud:exec-9", minutes=45)
    assert cli.main(["jobai", "lease", "show"]) == 0
    out = capsys.readouterr().out
    assert "cloud:exec-9" in out and '"expired": false' in out
    assert cli.main(["jobai", "lease", "clear"]) == 2                                                   # usage: --by and --reason required
    assert cli.main(["jobai", "lease", "clear", "--by", "owner", "--reason", "stuck"]) == 2             # live, no --force: refused
    assert SqliteStore(str(cli_store)).get_setting(runlease.KEY)["holder"] == "cloud:exec-9"
    capsys.readouterr()
    assert cli.main(["jobai", "lease", "clear", "--by=owner", "--reason=run wedged", "--force"]) == 0
    io = capsys.readouterr()
    assert "WARNING" in io.err and "may still be applying" in io.err and '"cleared": true' in io.out
    s = SqliteStore(str(cli_store))
    assert s.get_setting(runlease.KEY) is None and s.get_setting("budget") is None                       # no budget ledger write
    [e] = [e for e in s.list_events(50) if e["kind"] == "run_lease_cleared"]
    assert e["by"] == "owner" and e["reason"] == "run wedged" and e["previous_holder"] == "cloud:exec-9"


def test_the_dashboard_cannot_clear_the_lease():
    root = Path(__file__).parent.parent / "src" / "jobai" / "dashboard"
    for f in root.rglob("*"):
        if f.is_file() and f.suffix in (".py", ".html", ".js"):
            text = f.read_text(encoding="utf-8", errors="ignore")
            assert "runlease.clear" not in text and "lease clear" not in text and "/lease" not in text, f


# ---------------------------------------------------------------- run-state summary

def test_run_state_and_status_show_the_lease_read_only(st):
    assert runstate.get(st)["lease"] is None
    put_lease(st, holder="cloud:exec-2", minutes=20)
    rs = runstate.get(st)
    assert rs["lease"]["holder"] == "cloud:exec-2" and rs["lease"]["expired"] is False and rs["lease"]["expires_at"]
    assert controlcenter.run_state_block(st)["lease"]["holder"] == "cloud:exec-2"
    st.add_event(None, "apply_run", ok=True)
    h = status.health(st, load_config(), datetime.now(timezone.utc))
    assert h["run_state"]["lease"]["holder"] == "cloud:exec-2"
    put_lease(st, minutes=-1)
    assert runstate.get(st)["lease"]["expired"] is True
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-1"                                     # reading changed nothing


# ---------------------------------------------------------------- LinkedIn takes the run lease

def test_linkedin_applies_nothing_while_another_run_holds_the_lease(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)
    put_lease(st, holder="cloud:exec-other", minutes=60)
    built = []
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=lambda *a, **k: pytest.fail("LinkedIn must not run"),
                                      make_resume=lambda j, c: built.append(j) or resume_fn(j, c))
    assert out["attempted"] == 0 and "run lease" in out["stopped"] and out["skipped_reason"] == out["stopped"] and built == []
    [e] = kinds(st, "run_lease_refused")
    assert e["held_by"] == "cloud:exec-other"
    assert any(a.get("code") == "RUN_LEASE_HELD" for a in kinds(st, "alert"))
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-other"                                 # the other run's lease is untouched


def test_linkedin_acquires_renews_before_each_claim_and_releases(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)
    seen = {}

    def easy(items, prof, submit, daily_cap, headless, **kw):
        rec = st.get_setting(runlease.KEY)
        seen["holder"], seen["before"] = rec["holder"], len(kinds(st, "run_lease_acquired"))
        assert items[0]["claim_fn"].lease is not None and items[0]["claim_fn"]() is True
        res = linkedin.LResult("submitted", "sent", 6, confirmation=CONFIRM)
        kw["on_result"](items[0], res)                                     # the engine reports each job as it finishes
        return [(items[0], res)]
    calls = []
    orig = runlease.Lease.renew
    def spy(self):
        calls.append(self.holder)
        return orig(self)
    try:
        runlease.Lease.renew = spy
        assert linkedin_run.apply_linkedin(st, cfg, submit=True, easy=easy, make_resume=resume_fn)["submitted"] == 1
    finally:
        runlease.Lease.renew = orig
    assert seen["holder"].startswith("local:") and seen["before"] == 1
    assert len(calls) >= 2 and set(calls) == {seen["holder"]}            # before the job's preparation and again inside the claim
    assert st.get_setting(runlease.KEY) is None and kinds(st, "run_lease_released")


def test_linkedin_releases_the_lease_when_the_run_dies(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)

    def dies(items, prof, submit, daily_cap, headless, **kw):
        raise SystemExit("killed")
    with pytest.raises(SystemExit):
        linkedin_run.apply_linkedin(st, cfg, submit=True, easy=dies, make_resume=resume_fn)
    assert st.get_setting(runlease.KEY) is None


def test_linkedin_stops_preparing_and_opens_nothing_once_the_lease_is_lost(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)

    def steal(j, c):                                                       # the owner force-clears and another run takes the lease mid-run
        st.set_setting(runlease.KEY, {"holder": "cloud:thief", "tasks": ["0"], "expires_at": (NOW + timedelta(hours=1)).isoformat()})
        return resume_fn(j, c)
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=lambda *a, **k: pytest.fail("nothing may be opened"), make_resume=steal)
    assert out["attempted"] == 0 and "no longer holds the run lease" in out["stopped"]
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:thief"         # release never touches another holder's lease


def test_a_linkedin_claim_is_refused_once_the_lease_is_lost(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)
    got = {}

    def easy(items, prof, submit, daily_cap, headless, **kw):
        runlease.clear(st, "owner", "test", force=True)                    # cleared while the engine is filling the form
        got["claimed"] = items[0]["claim_fn"]()
        res = linkedin.LResult("stopped", "not submitted: the last check before Submit refused (lease); nothing was clicked and the run stops")
        kw["on_result"](items[0], res)
        return [(items[0], res)]
    out = linkedin_run.apply_linkedin(st, cfg, submit=True, easy=easy, make_resume=resume_fn)
    assert got["claimed"] is False and out["submitted"] == 0
    assert any(e.get("why") == "this run no longer holds the run lease" for e in kinds(st, "submit_claim"))


def test_a_paused_linkedin_run_takes_no_lease(tmp_path):
    st, cfg, resume_fn = li_store(tmp_path)
    st.set_setting("paused", True)
    assert linkedin_run.apply_linkedin(st, cfg, submit=True, easy=lambda *a, **k: pytest.fail("paused"), make_resume=resume_fn)["stopped"] == "paused"
    assert st.get_setting(runlease.KEY) is None and not kinds(st, "run_lease_acquired")
