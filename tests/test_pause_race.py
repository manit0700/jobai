"""Pause is airtight at the one place that matters: the claim taken just before the Submit click.
Once PAUSED has been reported (paused setting persisted AND no attempt holds a claim), no new submission can begin. An attempt that already held a claim is in flight and finishes."""
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest

import fake_ats
from jobai import applier, formdiag as fd, lifecycle, pipeline, runstate
from jobai.config import load_config
from jobai.store import SqliteStore, update_job
from tests.tooling import needs_resume_tools    # skipped without tectonic and poppler

JD = "Build backend services with Python, FastAPI, PostgreSQL, Docker, REST APIs and Git. New grad welcome."


def mk(tmp_path, n=1):
    st = SqliteStore(str(tmp_path / "p.sqlite"))
    for i in range(n):
        st.put_job({"id": f"j{i}", "company": f"Co{i}", "title": "SWE", "status": "Not applied", "ats": "greenhouse"})
    return st


class FlipAfterNthRead:
    """A store that lets Pause land at an exact point: just before the Nth read of the `paused` setting."""
    def __init__(self, inner, n):
        self._inner, self._n, self._reads = inner, n, 0

    def get_setting(self, key, default=None):
        if key == "paused":
            self._reads += 1
            if self._reads == self._n:
                runstate.pause(self._inner, by="owner", reason="mid-claim")
        return self._inner.get_setting(key, default)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_a_claim_is_refused_while_paused_and_nothing_is_written(tmp_path):
    st = mk(tmp_path)
    runstate.pause(st)
    c = lifecycle.Claim(st, "j0")
    assert c() is False and c.refused == "paused" and not c.acquired
    assert not st.get_job("j0").get("submit_claim")
    assert runstate.get(st)["mode"] == "PAUSED" and runstate.get(st)["in_flight"] == 0


def test_pause_landing_before_the_first_read_refuses(tmp_path):
    st = mk(tmp_path)
    c = lifecycle.Claim(FlipAfterNthRead(st, 1), "j0")
    assert c() is False and c.refused == "paused" and not st.get_job("j0").get("submit_claim")


def test_pause_landing_between_the_check_and_the_claim_gives_the_claim_back(tmp_path):
    """The old race: the paused check passed, Pause landed, then the claim was written and the click went ahead."""
    st = mk(tmp_path)
    c = lifecycle.Claim(FlipAfterNthRead(st, 2), "j0")           # read 1 sees ACTIVE, Pause lands, the claim is written, read 2 sees PAUSED
    assert c() is False and c.refused == "paused" and not c.acquired
    assert not st.get_job("j0").get("submit_claim"), "a stood-down attempt must not leave a claim behind (it would become a false uncertain submission)"
    assert runstate.get(st)["mode"] == "PAUSED"
    assert any(e["kind"] == "submit_claim" and e.get("why", "").startswith("paused") for e in st.list_events(20))


def test_an_attempt_that_claimed_before_pause_is_in_flight_and_finishes(tmp_path):
    st = mk(tmp_path)
    c = lifecycle.Claim(st, "j0")
    assert c() is True
    r = runstate.pause(st)
    assert r["mode"] == "PAUSING" and r["in_flight"] == 1          # never reported PAUSED while an attempt can still finish
    c.release()                                                   # its outcome is recorded
    assert runstate.get(st)["mode"] == "PAUSED"


def test_other_jobs_cannot_start_while_one_is_in_flight(tmp_path):
    st = mk(tmp_path, 2)
    a = lifecycle.Claim(st, "j0")
    assert a()
    runstate.pause(st)
    b = lifecycle.Claim(st, "j1")
    assert b() is False and b.refused == "paused"
    a.release()
    assert runstate.get(st)["mode"] == "PAUSED"


def test_resume_allows_claims_again(tmp_path):
    st = mk(tmp_path)
    runstate.pause(st)
    assert lifecycle.Claim(st, "j0")() is False
    runstate.resume(st)
    assert lifecycle.Claim(st, "j0")() is True


def test_concurrent_workers_never_acquire_after_paused_is_acknowledged(tmp_path):
    """Many workers claim in a tight loop while Pause lands at a random moment. Once PAUSED is acknowledged the number of acquired claims must never grow."""
    workers, per = 8, 40
    st = mk(tmp_path, workers * per)
    acquired, lock, stop = [], threading.Lock(), threading.Event()
    start = threading.Barrier(workers + 1)

    def work(w):
        start.wait()
        for k in range(per):
            c = lifecycle.Claim(st, f"j{w * per + k}")
            if c():
                with lock:
                    acquired.append(c.job_id)
                time.sleep(0.002)                                  # the attempt
                c.release()
            if stop.is_set():
                time.sleep(0.001)

    ts = [threading.Thread(target=work, args=(w,)) for w in range(workers)]
    for t in ts:
        t.start()
    start.wait()
    time.sleep(0.05)
    runstate.pause(st)
    deadline = time.time() + 20
    while runstate.get(st)["mode"] != "PAUSED" and time.time() < deadline:
        time.sleep(0.001)
    assert runstate.get(st)["mode"] == "PAUSED", "PAUSED was never reached (an attempt never finished)"
    with lock:
        at_ack = len(acquired)
    for t in ts:
        t.join(30)
    stop.set()
    with lock:
        final = len(acquired)
    assert final == at_ack, f"{final - at_ack} claim(s) were acquired after PAUSED was acknowledged"
    assert at_ack >= 0 and not [j for j in st.list_jobs() if j.get("submit_claim")], "no claim may be left behind"


def test_crash_while_pausing_recovers_as_an_uncertain_submission_and_pause_survives(tmp_path):
    p = tmp_path / "c.sqlite"
    st = SqliteStore(str(p))
    st.put_job({"id": "j0", "company": "Acme", "title": "SWE", "status": "Not applied", "ats": "greenhouse", "url": "https://boards.greenhouse.io/a/jobs/1"})
    assert lifecycle.Claim(st, "j0")()
    assert runstate.pause(st)["mode"] == "PAUSING"
    # the process dies mid-attempt; a new process starts. Pause is still on, the stale claim becomes an uncertain submission, never a retry.
    s2 = SqliteStore(str(p))
    assert runstate.get(s2)["mode"] == "PAUSING" and runstate.submissions_allowed(s2) is False
    old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat(timespec="seconds")
    update_job(s2, "j0", submit_claim={"token": "dead", "at": old})
    assert lifecycle.recover_stale_claims(s2) == ["j0"]
    j = s2.get_job("j0")
    assert j["status"] == "Held" and j["last_code"] == fd.SUBMIT_UNCONFIRMED and not j.get("submit_claim")
    assert runstate.get(s2)["mode"] == "PAUSED"                     # nothing left in flight
    assert lifecycle.Claim(s2, "j0")() is False                      # and still nothing may start


# ---- through the real apply loop, against the fake employer site -------------------------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DAILY_CAP", "3")
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    srv, base = fake_ats.serve()
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    st.set_setting("qa_memory", {"are you legally authorized to work in the united states": "No"})
    from jobai import answers
    monkeypatch.setattr(answers, "consent_authorized", lambda field, p: True)
    for i, m in (("a", 95), ("b", 94), ("c", 93)):
        st.put_job({"id": i, "company": f"Co{i}", "title": "Software Engineer, New Grad", "description": JD, "ats": "greenhouse", "has_jd": True, "match": m,
                    "sponsorship": "silent", "posted": date.today().isoformat(), "url": base + f"/?co=Co{i}", "apply_url": base + f"/?co=Co{i}", "status": "Not applied",
                    "attempts": 0, "matched": [], "missing": [], "type": "New Grad", "source": "t"})
    yield load_config(), st
    srv.shutdown()


@needs_resume_tools
def test_pause_during_the_gap_between_jobs_starts_no_further_application(env):
    cfg, st = env
    r = pipeline.run_apply(st, cfg, submit=True, sleep=lambda s: runstate.pause(st, by="owner"))      # Pause lands in the inter-job sleep, the old race window
    assert r["attempted"] == 1, r
    started = [j for j in st.list_jobs() if int(j.get("attempts") or 0) > 0 or j.get("status") in ("Applied", "Held")]
    assert len(started) == 1, [(j["id"], j["status"]) for j in st.list_jobs()]
    assert runstate.get(st)["mode"] == "PAUSED"


@needs_resume_tools
def test_the_claim_alone_stops_a_job_even_if_the_loop_misses_the_pause(env, monkeypatch):
    """Defense in depth: remove the loop-level stop check; the claim gate must still keep the click from happening."""
    cfg, st = env
    real = applier.apply_batch
    monkeypatch.setattr(applier, "apply_batch", lambda items, profile, submit, headless=True, should_stop=None: real(items, profile, submit, headless))
    monkeypatch.setattr(pipeline, "apply_batch", applier.apply_batch)
    r = pipeline.run_apply(st, cfg, submit=True, sleep=lambda s: runstate.pause(st, by="owner"))
    assert r["attempted"] == 1 and r.get("paused_before_submit") == 1, r
    stopped = [j for j in st.list_jobs() if j["id"] != "a" and j["status"] != "Not applied"]
    for j in st.list_jobs():
        assert not j.get("submit_claim")
    assert all(int(j.get("attempts") or 0) == 0 for j in st.list_jobs() if j["status"] == "Resume Ready"), "a paused job is not an attempt or a failure"
    assert not [j for j in stopped if j["status"] in ("Applied", "Held", "Failed")]
    assert runstate.get(st)["mode"] == "PAUSED"
