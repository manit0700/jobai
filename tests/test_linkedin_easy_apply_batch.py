"""Batch-level LinkedIn Easy Apply safety (linkedin.easy_apply) against the offline fake: errors after the Submit click are uncertain
submissions, a pause / lost lease at the claim stops the batch, and on_result reports each job as it finishes. Never touches linkedin.com."""
from datetime import datetime

import pytest

import fake_linkedin
from jobai import formdiag as fd
from jobai import linkedin
from jobai.answers import build_profile, norm_q
from jobai.config import load_config

P = build_profile(load_config(), {"_memory": {norm_q("Are you legally authorized to work in the United States? *"): "No"}})
DAYTIME = lambda: datetime(2026, 11, 16, 10, 30)          # noqa: E731


def PASS_QA(page, rows):
    return {"verdict": "PASS", "score": 100, "reasons": []}


class Refusing:
    """Stands in for lifecycle.Claim: refuses with the given reason, like Claim.refused after a failed claim."""
    def __init__(self, why):
        self.why, self.refused, self.calls = why, "", 0

    def __call__(self):
        self.calls += 1
        self.refused = self.why
        return False


@pytest.fixture(scope="module")
def site():
    srv, base = fake_linkedin.serve()
    yield base
    srv.shutdown()


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    fake_linkedin.SUBMISSIONS.clear(); fake_linkedin.HITS.clear()
    monkeypatch.setattr(linkedin, "_pause", lambda page, lo=0.5, hi=1.4: page.wait_for_timeout(50))


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"; f.write_bytes(b"%PDF-1.4 Alex Example"); return f


def run(site, kinds, resume, tmp_path, claim=None, **kw):
    items = [{"url": f"{site}/job?kind={k}", "resume": str(resume), "shot": "", "qa_fn": PASS_QA, "claim_fn": claim, "id": f"j{i}"}
             for i, k in enumerate(kinds)]
    return linkedin.easy_apply(items, P, submit=True, headless=True, profile_dir=tmp_path / "prof", state_path=tmp_path / "state.json",
                               check_url=None, delay=(0, 0), sleep=lambda s: None, now=DAYTIME, **kw)


def job_hits():
    return sum(h.startswith("/job") for h in fake_linkedin.HITS)


def test_an_exception_after_the_submit_click_is_an_uncertain_submission_never_a_failure(site, resume, tmp_path, monkeypatch):
    def click_then_crash(page, sub, out):
        sub.click()
        raise RuntimeError("Target page, context or browser has been closed")
    monkeypatch.setattr(linkedin, "_after_submit", click_then_crash)
    [(_, r)] = run(site, ["ok"], resume, tmp_path)
    assert r.outcome == "held" and r.maybe_submitted and r.code == fd.SUBMIT_UNCONFIRMED and r.confirmation is None, r
    assert len(fake_linkedin.SUBMISSIONS) == 1                                  # it really was sent: and it is never retried


def test_an_exception_before_the_click_is_still_a_plain_failure(site, resume, tmp_path, monkeypatch):
    monkeypatch.setattr(linkedin, "fill_step", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    [(_, r)] = run(site, ["ok"], resume, tmp_path)
    assert r.outcome == "failed" and not r.maybe_submitted and r.code == fd.ENGINE_ERROR and fake_linkedin.SUBMISSIONS == []


@pytest.mark.parametrize("why", ["paused", "lease"])
def test_a_pause_or_lost_lease_at_the_claim_stops_the_batch(site, resume, tmp_path, why):
    claim = Refusing(why)
    res = run(site, ["ok", "ok", "ok"], resume, tmp_path, claim=claim)
    assert len(res) == 1 and res[0][1].outcome == "stopped" and not res[0][1].maybe_submitted, res
    assert why in res[0][1].reason and claim.calls == 1
    assert job_hits() == 1 and fake_linkedin.SUBMISSIONS == []                  # the later jobs were never opened


@pytest.mark.parametrize("why", ["excluded", "claimed", "missing", "unconfirmed"])
def test_a_claim_refused_for_this_job_only_does_not_stop_the_batch(site, resume, tmp_path, why):
    res = run(site, ["ok", "ok"], resume, tmp_path, claim=Refusing(why))
    assert [r.outcome for _, r in res] == ["failed", "failed"] and fake_linkedin.SUBMISSIONS == [], res


def test_on_result_reports_each_job_before_the_next_one_is_opened(site, resume, tmp_path):
    seen = []
    res = run(site, ["ok", "external", "essay"], resume, tmp_path, on_result=lambda it, r: seen.append((it["id"], r.outcome, job_hits())))
    assert seen == [("j0", "submitted", 1), ("j1", "skipped", 2), ("j2", "held", 3)]
    assert [(it["id"], r.outcome) for it, r in res] == [(i, o) for i, o, _ in seen]     # the returned list is unchanged


def test_on_result_also_gets_the_stop_entry(site, resume, tmp_path):
    seen = []
    res = run(site, ["ok", "checkpoint", "ok"], resume, tmp_path, on_result=lambda it, r: seen.append(r.outcome))
    assert seen == ["submitted", "stopped"] == [r.outcome for _, r in res]


def test_a_crash_later_in_the_batch_cannot_erase_an_outcome_already_reported(site, resume, tmp_path):
    seen = []

    def record(it, r):
        if it["id"] == "j1":
            raise RuntimeError("store down")
        seen.append((it["id"], r.outcome, r.confirmation is not None))
    with pytest.raises(RuntimeError):
        run(site, ["ok", "ok", "ok"], resume, tmp_path, on_result=record)
    assert seen == [("j0", "submitted", True)]                                 # the confirmed first job was recorded as confirmed
    assert job_hits() == 2                                                     # a recording failure ends the batch: the third job is never opened
