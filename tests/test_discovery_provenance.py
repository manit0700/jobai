"""Phase 5: every discovered job has identity, provenance and a processing state; descriptions are never invented; vanished postings are
flagged, not applied to; a failing source is reported, not mistaken for an empty one."""
from datetime import date

import httpx
import pytest

from jobai import alerts, pipeline, provenance, sourcing
from jobai.config import load_config
from jobai.store import SqliteStore

BASE = {"company": "Acme", "location": "Austin, TX", "posted": date.today().isoformat(), "source": "SimplifyJobs", "apply_url": "",
        "category": "Software", "sponsorship_hint": "", "ats": "other"}
JD = "Build Python APIs with FastAPI and Docker. Entry level welcome. Visa sponsorship available."


@pytest.fixture
def st(tmp_path):
    return SqliteStore(str(tmp_path / "p.sqlite"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(sourcing, "fetch_description", lambda *a, **k: "")


def post(url="https://x.test/a", **kw):
    return {**BASE, "title": "Software Engineer, New Grad", "url": url, "description": JD, **kw}


def ingest(st, *posts):
    return sourcing.ingest(st, load_config(), list(posts), client=httpx.Client())


def job_of(st, url="https://x.test/a"):
    return st.get_job(sourcing.job_id_for(url))


# --- identity and provenance on every new job -------------------------------------------------------------------------------------
def test_a_new_job_has_identity_provenance_and_a_processing_state(st):
    ingest(st, post())
    j = job_of(st)
    assert j["identity_key"] and j["status"] == "Not applied"
    p = j["provenance"]
    assert p["source"] == "SimplifyJobs" and p["discovered_at"] and p["last_seen_at"] and p["seen_count"] == 1
    assert p["description_source"] == "listing" and p["description_fetched_at"]
    assert provenance.gaps(j) == []


def test_identity_ignores_tracking_parameters_and_the_apply_suffix_and_follows_the_requisition():
    k = provenance.identity_key
    assert k("https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000") == k("https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000/apply?utm_source=x")
    assert k("https://boards.greenhouse.io/acme/jobs/777") == k("https://job-boards.greenhouse.io/acme/jobs/777?gh_src=abc") == "greenhouse:777"
    assert k("https://x.test/careers/42?ref=abc") == k("https://x.test/careers/42")


# --- no invented descriptions -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("blank", ["", "   ", "\n\n", " \n "])
def test_a_blank_description_is_not_a_description(st, blank):
    ingest(st, post(description=blank))
    j = job_of(st)
    assert j["has_jd"] is False and j["description"] == "" and j["provenance"]["description_source"] == "none"
    assert j["provenance"]["description_fetched_at"] is None


def test_a_fetched_description_is_recorded_as_fetched(st, monkeypatch):
    monkeypatch.setattr(sourcing, "fetch_description", lambda *a, **k: "  " + JD + "  ")
    ingest(st, post(description=""))
    j = job_of(st)
    assert j["has_jd"] is True and j["description"] == JD and j["provenance"]["description_source"] == "fetched"


def test_a_job_without_a_description_is_never_a_candidate(st):
    ingest(st, post(description="  "))
    assert pipeline.pick_candidates(st, load_config(), 5) == []


def test_a_description_found_later_is_recorded_as_fetched(st, monkeypatch):
    ingest(st, post(description=""))
    monkeypatch.setattr(sourcing, "fetch_description", lambda *a, **k: JD)
    assert sourcing.backfill(st) == 1
    j = job_of(st)
    assert j["has_jd"] is True and j["provenance"]["description_source"] == "fetched" and j["provenance"]["description_fetched_at"]


# --- seen again ---------------------------------------------------------------------------------------------------------------------
def test_seeing_a_job_again_updates_last_seen_once_a_day_and_never_its_status(st):
    ingest(st, post())
    j = job_of(st)
    assert provenance.note_seen(st, j, "SimplifyJobs", now="2026-11-18T10:00:00+00:00") is True
    assert provenance.note_seen(st, job_of(st), "SimplifyJobs", now="2026-11-18T18:00:00+00:00") is False          # same day: no write
    assert provenance.note_seen(st, job_of(st), "SimplifyJobs", now="2026-11-19T10:00:00+00:00") is True
    p = job_of(st)["provenance"]
    assert p["seen_count"] == 3 and p["last_seen_at"].startswith("2026-11-19") and job_of(st)["status"] == "Not applied"


def test_the_same_position_from_a_second_source_is_one_job_with_both_sources_recorded(st):
    ingest(st, post("https://boards.greenhouse.io/acme/jobs/777", source="SimplifyJobs"))
    s = ingest(st, post("https://job-boards.greenhouse.io/acme/jobs/777", source="greenhouse board"))
    assert s["duplicate"] == 1 and s["new"] == 0 and len(st.list_jobs()) == 1
    p = job_of(st, "https://boards.greenhouse.io/acme/jobs/777")["provenance"]
    assert p["source"] == "SimplifyJobs" and p["seen_on"] == ["greenhouse board"]


def test_a_rerun_in_the_same_batch_does_not_crash_on_an_unsaved_match(st):
    s = ingest(st, post("https://boards.greenhouse.io/acme/jobs/5"), post("https://job-boards.greenhouse.io/acme/jobs/5", source="other"))
    assert s["new"] == 1 and s["duplicate"] == 1


# --- freshness: a posting its board no longer lists --------------------------------------------------------------------------------
GH = "https://boards.greenhouse.io/acme/jobs/999"


def put(st, jid="g1", status="Not applied", url=GH, **kw):
    st.put_job({"id": jid, "company": "Acme", "title": "Software Engineer", "status": status, "url": url, "apply_url": url,
                "identity_key": provenance.identity_key(url), "attempts": 0, **kw})
    return jid


def crawl(st, listed):
    return provenance.mark_unseen(st, {("greenhouse", "acme"): {provenance.identity_key(u) for u in listed}}, sourcing.board_of)


def test_a_posting_is_called_gone_only_after_two_successful_crawls_without_it(st):
    jid = put(st)
    other = "https://boards.greenhouse.io/acme/jobs/1"
    assert crawl(st, [other])["gone"] == 0 and not st.get_job(jid).get("listing_gone_at")          # once could be a glitch
    assert crawl(st, [other])["gone"] == 1 and st.get_job(jid)["listing_gone_at"]
    assert st.get_job(jid)["status"] == "Not applied"                                              # flagged, never re-statused
    assert [e for e in st.list_events(50, jid) if e["kind"] == "listing_gone"]


def test_a_posting_that_comes_back_is_cleared(st):
    jid = put(st)
    for _ in range(2):
        crawl(st, ["https://boards.greenhouse.io/acme/jobs/1"])
    assert st.get_job(jid)["listing_gone_at"]
    assert crawl(st, [GH])["back"] == 1
    j = st.get_job(jid)
    assert not j["listing_gone_at"] and j["provenance"]["unseen_runs"] == 0


def test_a_board_that_was_not_crawled_changes_nothing(st):
    jid = put(st)
    assert provenance.mark_unseen(st, {}, sourcing.board_of) == {"gone": 0, "back": 0, "checked": 0}
    assert provenance.mark_unseen(st, {("lever", "other"): {"x"}}, sourcing.board_of)["checked"] == 0
    assert "provenance" not in st.get_job(jid)


def test_submitted_and_held_jobs_are_never_touched_by_freshness(st):
    ids = [put(st, jid=f"s-{s}", status=s, url=f"https://boards.greenhouse.io/acme/jobs/{i}") for i, s in enumerate(["Applied", "Held", "Skipped", "Rejected"])]
    for _ in range(3):
        crawl(st, ["https://boards.greenhouse.io/acme/jobs/1000"])
    assert all(not st.get_job(i).get("listing_gone_at") for i in ids)


def test_a_job_whose_listing_is_gone_is_not_picked_for_an_application(st):
    base = {"company": "Acme", "title": "Software Engineer, New Grad", "description": "Python APIs", "ats": "greenhouse", "has_jd": True, "match": 95,
            "sponsorship": "silent", "posted": date.today().isoformat(), "status": "Not applied", "attempts": 0, "matched": [], "missing": [],
            "type": "New Grad", "source": "t"}
    st.put_job({**base, "id": "live", "url": "https://x.test/live", "apply_url": "https://x.test/live"})
    st.put_job({**base, "id": "gone", "company": "Beta", "url": "https://x.test/gone", "apply_url": "https://x.test/gone", "listing_gone_at": "2026-11-18T00:00:00+00:00"})
    ids = {j["id"] for j in pipeline.pick_candidates(st, load_config(), 5)}
    assert "gone" not in ids


# --- board crawl: failed is not empty -----------------------------------------------------------------------------------------------
class Resp:
    def __init__(self, code, data):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


class Client:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc = resp, exc

    def get(self, *a, **k):
        if self.exc:
            raise self.exc
        return self.resp


def gh_board():
    return {"jobs": [{"title": "Software Engineer, New Grad", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "location": {"name": "Austin, TX"},
                      "first_published": "2026-11-17T00:00:00Z", "content": "Python"},
                     {"title": "Staff Accountant", "absolute_url": "https://boards.greenhouse.io/acme/jobs/2", "location": {"name": "Austin, TX"},
                      "first_published": "2026-11-17T00:00:00Z", "content": "Books"}]}


def test_crawl_board_reports_every_listed_posting_even_the_ones_it_does_not_keep():
    kept, ok, listed = sourcing.crawl_board(Client(Resp(200, gh_board())), "greenhouse", "Acme", "Acme")
    assert ok and len(kept) == 1 and len(listed) == 2 and kept[0]["board"] == "greenhouse:acme"


@pytest.mark.parametrize("client", [Client(exc=httpx.ConnectError("down")), Client(Resp(404, {})), Client(Resp(500, {})), Client(Resp(200, "not a board"))])
def test_a_failed_crawl_is_reported_as_failed_with_nothing_listed(client):
    kept, ok, listed = sourcing.crawl_board(client, "greenhouse", "acme", "Acme")
    assert (kept, ok, listed) == ([], False, [])


# --- source health ----------------------------------------------------------------------------------------------------------------
def codes(st):
    return [a["code"] for a in alerts.recent(st)]


def test_a_failing_source_is_alerted_at_the_first_and_third_failure_and_resets_on_success(st):
    for n in range(4):
        provenance.record_source(st, "SimplifyJobs", False, error="boom")
    assert codes(st).count("SOURCE_FAILED") == 2
    h = provenance.record_source(st, "SimplifyJobs", True, 30)
    assert h["consecutive_failures"] == 0 and h["last_count"] == 30 and h["last_error"] == ""


def test_a_source_that_suddenly_returns_nothing_is_reported(st):
    provenance.record_source(st, "speedyapply", True, 60)
    provenance.record_source(st, "speedyapply", True, 0)
    assert "SOURCE_EMPTY" in codes(st)
    provenance.record_source(st, "small", True, 3)
    provenance.record_source(st, "small", True, 0)
    assert codes(st).count("SOURCE_EMPTY") == 1                      # a small source going quiet is normal


def test_run_source_turns_a_download_error_into_a_recorded_failure(st):
    def down():
        raise httpx.ConnectError("no route")
    assert provenance.run_source(st, "SimplifyJobs", down) == []
    assert st.get_setting("source_health")["SimplifyJobs"]["consecutive_failures"] == 1
    assert provenance.run_source(st, "SimplifyJobs", lambda: [1, 2]) == [1, 2]


def test_speedy_fetch_raises_when_the_list_cannot_be_read():
    with pytest.raises(httpx.HTTPError):
        sourcing.fetch_speedy(Client(Resp(503, "")))
    with pytest.raises(httpx.HTTPError):
        sourcing.fetch_speedy(Client(exc=httpx.ConnectError("x")))


# --- legacy jobs and the census -----------------------------------------------------------------------------------------------------
def test_legacy_jobs_get_an_identity_and_an_honest_provenance_without_any_status_change(st):
    put(st, jid="old1", status="Applied", url="https://x.test/o1", source="SimplifyJobs", created_at="2026-11-10T00:00:00+00:00", description="real text", has_jd=True)
    put(st, jid="old2", status="Not applied", url="https://x.test/o2", source="greenhouse board", created_at="2026-11-11T00:00:00+00:00", description="", has_jd=True)
    for jid in ("old1", "old2"):
        j = st.get_job(jid); j.pop("identity_key"); st.put_job(j)
    before = provenance.audit(st)
    assert before["gaps"] == {"identity": 2, "provenance": 2, "hollow_description": 1} and before["clean"] == 0
    assert provenance.fill_legacy(st) == 2
    a, b = st.get_job("old1"), st.get_job("old2")
    assert a["status"] == "Applied" and b["status"] == "Not applied"
    assert a["provenance"]["legacy"] and a["provenance"]["source"] == "SimplifyJobs" and a["provenance"]["discovered_at"] == "2026-11-10T00:00:00+00:00"
    assert a["provenance"]["description_source"] == "unknown" and b["provenance"]["description_source"] == "none"
    assert b["has_jd"] is False                                              # claimed a description it does not have
    assert provenance.audit(st)["gaps"] == {} and provenance.fill_legacy(st) == 0


def test_the_audit_is_read_only_and_counts_sources_and_gone_listings(st):
    put(st, jid="a", source="SimplifyJobs", listing_gone_at="2026-11-18T00:00:00+00:00", provenance={"source": "SimplifyJobs"})
    before = st.get_job("a")
    rep = provenance.audit(st)
    assert rep["jobs"] == 1 and rep["listing_gone"] == 1 and rep["by_source"] == {"SimplifyJobs": 1} and st.get_job("a") == before


# --- the whole sourcing run -----------------------------------------------------------------------------------------------------------
def test_run_sourcing_survives_a_dead_source_records_health_and_flags_a_vanished_posting(st, monkeypatch):
    jid = put(st, url=GH, title="Data Platform Engineer")                # a different position from the one the board lists, so it is not a duplicate
    listed = {"jobs": [{"title": "Software Engineer, New Grad", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "location": {"name": "Austin, TX"},
                        "first_published": date.today().isoformat() + "T00:00:00Z", "content": JD}]}
    monkeypatch.setattr(sourcing, "simplify_rows", lambda c: (_ for _ in ()).throw(httpx.ConnectError("github down")))
    monkeypatch.setattr(sourcing, "fetch_speedy", lambda c: [])
    monkeypatch.setattr(sourcing, "load_targets", lambda p="": [{"name": "Acme", "ats": "greenhouse", "token": "acme"}])
    real = sourcing.crawl_board
    monkeypatch.setattr(sourcing, "crawl_board", lambda c, ats, tok, co: real(Client(Resp(200, listed)), ats, tok, co))
    monkeypatch.setattr(sourcing.sponsors, "load", lambda: {})
    monkeypatch.setattr(sourcing.discover, "discover", lambda *a, **k: {})
    monkeypatch.setattr(sourcing, "backfill", lambda *a, **k: 0)
    cfg = load_config()
    first = sourcing.run_sourcing(st, cfg)
    assert first["new"] == 1 and first["freshness"]["gone"] == 0
    second = sourcing.run_sourcing(st, cfg)
    assert second["freshness"]["gone"] == 1 and st.get_job(jid)["listing_gone_at"]
    h = st.get_setting("source_health")
    assert h["SimplifyJobs"]["consecutive_failures"] == 2 and h["speedyapply"]["consecutive_failures"] == 0
    assert h["greenhouse boards"]["boards_ok"] == 1 and "SOURCE_FAILED" in codes(st)
    assert not [j for j in st.list_jobs() if provenance.gaps(j) and j["id"] != jid]


def test_a_board_that_fails_during_the_run_never_flags_its_postings_as_gone(st, monkeypatch):
    jid = put(st, url=GH)
    monkeypatch.setattr(sourcing, "simplify_rows", lambda c: [])
    monkeypatch.setattr(sourcing, "fetch_speedy", lambda c: [])
    monkeypatch.setattr(sourcing, "load_targets", lambda p="": [{"name": "Acme", "ats": "greenhouse", "token": "acme"}])
    monkeypatch.setattr(sourcing, "crawl_board", lambda *a: ([], False, []))
    monkeypatch.setattr(sourcing.sponsors, "load", lambda: {})
    monkeypatch.setattr(sourcing.discover, "discover", lambda *a, **k: {})
    monkeypatch.setattr(sourcing, "backfill", lambda *a, **k: 0)
    for _ in range(3):
        sourcing.run_sourcing(st, load_config())
    assert not st.get_job(jid).get("listing_gone_at")
    assert st.get_setting("source_health")["greenhouse boards"]["consecutive_failures"] == 3
