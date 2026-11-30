"""The submit claim is atomic (store.claim_submit: set only when empty, in one transaction) and a run lease keeps two apply executions from overlapping.

The old claim was a read-modify-write: two attempts could both write a claim, and the first one had already read back its own token before the
second overwrote it, so both clicked. Now only one write can ever land; the read-back stays as a second check."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from jobai import lifecycle, localsubmit, pipeline, runlease
from jobai.applier import Result
from jobai.store import FirestoreStore, SqliteStore, update_job
from tests.test_localsubmit import cfg, engine_returning, job, store  # noqa: F401 - pytest fixtures reused for the local-submit case

T0 = datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)


def mk(path, n=1):
    st = SqliteStore(str(path))
    for i in range(n):
        st.put_job({"id": f"j{i}", "company": f"Co{i}", "title": "SWE", "status": "Not applied", "ats": "greenhouse"})
    return st


def race(fns):
    """Start every callable at the same instant; return their results in order."""
    gate, out = threading.Barrier(len(fns)), [None] * len(fns)

    def run(i, fn):
        gate.wait()
        out[i] = fn()
    ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    return out


# ---------------------------------------------------------------- SQLite: atomic claim

def test_concurrent_claims_on_one_store_have_exactly_one_winner(tmp_path):
    st = mk(tmp_path / "c.sqlite")
    claims = [lifecycle.Claim(st, "j0") for _ in range(12)]
    got = race(claims)
    assert got.count(True) == 1
    winner = claims[got.index(True)]
    assert st.get_job("j0")["submit_claim"]["token"] == winner.token
    assert [c.acquired for c in claims].count(True) == 1


def test_concurrent_claims_from_separate_connections_have_exactly_one_winner(tmp_path):
    """Separate connections on one file stand in for separate processes: BEGIN IMMEDIATE, not the thread lock, is what serialises them."""
    path = tmp_path / "c.sqlite"
    mk(path)
    stores = [SqliteStore(str(path)) for _ in range(8)]
    for _ in range(5):                                                   # several rounds so a lucky interleaving cannot hide a race
        update_job(stores[0], "j0", submit_claim=None)
        got = race([lambda s=s, i=i: s.claim_submit("j0", {"token": f"t{i}", "at": "x"}) for i, s in enumerate(stores)])
        assert got.count(True) == 1
        assert stores[0].get_job("j0")["submit_claim"]["token"] == f"t{got.index(True)}"


def test_the_primitive_never_overwrites_a_claim_and_refuses_a_missing_job(tmp_path):
    st = mk(tmp_path / "c.sqlite")
    assert st.claim_submit("j0", {"token": "a", "at": "x"}) is True
    assert st.claim_submit("j0", {"token": "b", "at": "x"}) is False
    assert st.get_job("j0")["submit_claim"]["token"] == "a"
    assert st.claim_submit("nope", {"token": "c"}) is False and st.get_job("nope") is None
    assert st.list_jobs(["Not applied"])[0]["id"] == "j0"                  # the status column is kept in step with the data


def test_release_only_clears_a_claim_with_the_same_token(tmp_path):
    st = mk(tmp_path / "c.sqlite")
    st.claim_submit("j0", {"token": "theirs", "at": "x"})
    assert st.release_submit("j0", "mine") is False and st.release_submit("j0", "") is False
    assert st.get_job("j0")["submit_claim"]["token"] == "theirs"
    assert st.release_submit("j0", "theirs") is True and st.get_job("j0")["submit_claim"] is None


def test_a_claim_object_never_releases_a_claim_it_does_not_hold(tmp_path):
    st = mk(tmp_path / "c.sqlite")
    a = lifecycle.Claim(st, "j0")
    assert a() is True
    update_job(st, "j0", submit_claim={"token": "someone-else", "at": "x"})   # e.g. recovery cleared ours and another attempt claimed
    a.release()
    assert st.get_job("j0")["submit_claim"]["token"] == "someone-else"
    assert not a.acquired


def test_a_lost_write_is_refused_even_when_the_pre_check_passed(tmp_path):
    """The window the old code lost: the pre-check sees no claim, then another attempt claims before this one writes."""
    st = mk(tmp_path / "c.sqlite")
    real = st.claim_submit

    def sneaky(job_id, claim):
        real(job_id, {"token": "other", "at": "x"})                      # the other attempt lands first
        return real(job_id, claim)
    st.claim_submit = sneaky
    c = lifecycle.Claim(st, "j0")
    assert c() is False and not c.acquired
    assert st.get_job("j0")["submit_claim"]["token"] == "other"
    assert any(e.get("why") == "another attempt claimed this job first" for e in st.list_events(10))


# ---------------------------------------------------------------- Firestore: the same primitives through a transaction

class _Snap:
    def __init__(self, data):
        self._d = None if data is None else dict(data)
        self.exists = data is not None

    def to_dict(self):
        return dict(self._d) if self._d is not None else None


class _Ref:
    def __init__(self, db, col, key):
        self.db, self.col, self.key = db, col, key

    def get(self, transaction=None):
        assert transaction is None or transaction.active, "a transactional read outside its transaction"
        with self.db.mu:
            return _Snap(self.db.data.get((self.col, self.key)))

    def set(self, data):
        with self.db.mu:
            self.db.data[(self.col, self.key)] = dict(data)


class _Col:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def document(self, key):
        return _Ref(self.db, self.name, key)


class _Tx:
    def __init__(self, db):
        self.db, self.active, self.writes = db, False, []

    def update(self, ref, fields):
        self.writes.append(("update", ref, dict(fields)))

    def set(self, ref, data):
        self.writes.append(("set", ref, dict(data)))


class FakeFirestoreClient:
    """Just enough of google.cloud.firestore.Client for FirestoreStore's transactional paths. A transaction holds one global lock from its first
    read to its commit, which gives the same guarantee the real service does (serialisable read-then-write) without retries."""

    def __init__(self):
        self.data, self.mu, self.txlock = {}, threading.RLock(), threading.Lock()

    def collection(self, name):
        return _Col(self, name)

    def transaction(self):
        return _Tx(self)


class FakeFirestoreModule:
    @staticmethod
    def transactional(fn):
        def run(tx):
            with tx.db.txlock:
                tx.active, tx.writes = True, []
                try:
                    result = fn(tx)
                    with tx.db.mu:
                        for kind, ref, fields in tx.writes:
                            key = (ref.col, ref.key)
                            if kind == "set":
                                tx.db.data[key] = dict(fields)
                            else:
                                assert key in tx.db.data, "update() of a missing document"
                                tx.db.data[key] = {**tx.db.data[key], **fields}
                    return result
                finally:
                    tx.active = False
        return run


def fs_store():
    st = object.__new__(FirestoreStore)
    st._fs, st._firestore = FakeFirestoreClient(), FakeFirestoreModule()
    st.add_event = lambda *a, **k: None                    # events go through .add(), which the fake does not model
    st.put_job({"id": "j0", "company": "Co", "title": "SWE", "status": "Not applied"})
    return st


def test_firestore_claim_is_transactional_with_exactly_one_winner():
    st = fs_store()
    got = race([lambda i=i: st.claim_submit("j0", {"token": f"t{i}", "at": "x"}) for i in range(10)])
    assert got.count(True) == 1
    assert st.get_job("j0")["submit_claim"]["token"] == f"t{got.index(True)}"
    assert st.claim_submit("missing", {"token": "z"}) is False


def test_firestore_release_needs_the_matching_token_and_claim_objects_work():
    st = fs_store()
    claims = [lifecycle.Claim(st, "j0") for _ in range(6)]
    got = race(claims)
    assert got.count(True) == 1
    w = claims[got.index(True)]
    assert st.release_submit("j0", "not-it") is False and st.get_job("j0")["submit_claim"]["token"] == w.token
    w.release()
    assert st.get_job("j0")["submit_claim"] is None


def test_firestore_transact_setting_and_lease():
    st = fs_store()
    a, b = runlease.Lease(st, holder="cloud:A"), runlease.Lease(st, holder="cloud:B")
    assert race([a.acquire, b.acquire]).count(True) == 1
    winner, loser = (a, b) if a.held else (b, a)
    assert st.get_setting(runlease.KEY)["holder"] == winner.holder and not loser.held
    assert winner.release() and st.get_setting(runlease.KEY) is None


# ---------------------------------------------------------------- run lease

class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def test_a_live_lease_refuses_another_holder_with_an_audit_event_and_alert(tmp_path):
    st = mk(tmp_path / "l.sqlite")
    clk = Clock()
    a = runlease.Lease(st, holder="cloud:exec-1", task="0", clock=clk)
    assert a.acquire() and st.get_setting(runlease.KEY)["holder"] == "cloud:exec-1"
    b = runlease.Lease(st, holder="local:abc", task="0", clock=clk)
    assert b.acquire() is False and not b.held and "exec-1" in b.refused
    ev = st.list_events(10)
    assert any(e["kind"] == "run_lease_refused" and e["held_by"] == "cloud:exec-1" for e in ev)
    assert any(e["kind"] == "alert" and e["code"] == "RUN_LEASE_HELD" for e in ev)
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:exec-1"          # untouched


def test_an_expired_lease_is_taken_over_and_the_old_holder_cannot_renew_or_release_it(tmp_path):
    st = mk(tmp_path / "l.sqlite")
    clk = Clock()
    dead = runlease.Lease(st, holder="cloud:dead", clock=clk)
    assert dead.acquire()
    clk.t = T0 + timedelta(minutes=runlease.TTL_MIN + 1)
    assert runlease.current(st, clk.t) is None
    new = runlease.Lease(st, holder="cloud:new", clock=clk)
    assert new.acquire()
    assert any(e["kind"] == "run_lease_expired" and e["holder"] == "cloud:dead" for e in st.list_events(10))
    assert dead.renew() is False and not dead.held                    # a run that outlived its lease stops
    assert dead.release() is False
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:new"


def test_only_the_holder_releases_and_release_clears_the_lease(tmp_path):
    st = mk(tmp_path / "l.sqlite")
    a = runlease.Lease(st, holder="cloud:A")
    assert a.acquire()
    impostor = runlease.Lease(st, holder="cloud:B")
    impostor.held = True                                               # even a confused object that thinks it holds the lease
    assert impostor.release() is False and st.get_setting(runlease.KEY)["holder"] == "cloud:A"
    assert a.release() is True and st.get_setting(runlease.KEY) is None
    assert runlease.Lease(st, holder="cloud:B").acquire()


def test_renewal_extends_the_expiry(tmp_path):
    st = mk(tmp_path / "l.sqlite")
    clk = Clock()
    a = runlease.Lease(st, holder="cloud:A", clock=clk)
    a.acquire()
    clk.t = T0 + timedelta(minutes=runlease.TTL_MIN - 1)
    assert a.renew()
    clk.t = T0 + timedelta(minutes=runlease.TTL_MIN + 5)                # past the first expiry, inside the renewed one
    assert runlease.Lease(st, holder="cloud:B", clock=clk).acquire() is False


def test_parallel_tasks_of_one_execution_share_the_lease_until_the_last_releases(tmp_path, monkeypatch):
    st = mk(tmp_path / "l.sqlite")
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "jobai-apply-xyz")
    t0, t1 = runlease.Lease(st, task="0"), runlease.Lease(st, task="1")
    assert t0.holder == t1.holder == "cloud:jobai-apply-xyz"
    assert t0.acquire() and t1.acquire()
    assert st.get_setting(runlease.KEY)["tasks"] == ["0", "1"]
    t0.release()
    assert st.get_setting(runlease.KEY)["tasks"] == ["1"]
    monkeypatch.delenv("CLOUD_RUN_EXECUTION")
    assert runlease.Lease(st).acquire() is False                       # a local run while task 1 is still going
    t1.release()
    assert st.get_setting(runlease.KEY) is None


def test_concurrent_acquire_from_separate_connections_has_one_winner(tmp_path):
    path = tmp_path / "l.sqlite"
    mk(path)
    leases = [runlease.Lease(SqliteStore(str(path)), holder=f"local:{i}") for i in range(8)]
    assert race([le.acquire for le in leases]).count(True) == 1


def test_a_claim_refuses_once_the_run_lease_is_lost(tmp_path):
    st = mk(tmp_path / "l.sqlite")
    clk = Clock()
    mine = runlease.Lease(st, holder="cloud:A", clock=clk)
    mine.acquire()
    clk.t = T0 + timedelta(minutes=runlease.TTL_MIN + 1)
    runlease.Lease(st, holder="cloud:B", clock=clk).acquire()
    c = lifecycle.Claim(st, "j0", lease=mine)
    assert c() is False and c.refused == "lease" and not st.get_job("j0").get("submit_claim")


def test_an_apply_run_refused_by_the_lease_applies_nothing(tmp_path, monkeypatch):
    st = mk(tmp_path / "l.sqlite")
    runlease.Lease(st, holder="cloud:other").acquire()
    monkeypatch.setattr(pipeline, "_run_apply", lambda *a, **k: pytest.fail("must not run while another execution holds the lease"))
    monkeypatch.setattr(lifecycle, "recover_stale_claims", lambda *a, **k: pytest.fail("recovery belongs to the lease holder"))
    out = pipeline.run_apply(st, cfg=None)
    assert out["attempted"] == 0 and "run lease" in out["skipped_reason"]
    kinds = [e["kind"] for e in st.list_events(20)]
    assert "run_lease_refused" in kinds and "apply_run_start" not in kinds
    assert st.get_setting(runlease.KEY)["holder"] == "cloud:other"


def test_an_apply_run_holds_the_lease_while_it_runs_and_releases_it_even_on_a_crash(tmp_path, monkeypatch):
    st = mk(tmp_path / "l.sqlite")
    seen = {}

    def fake(store, cfg, limit, submit, sleep, diverse, lease=None):
        seen["lease"] = store.get_setting(runlease.KEY)
        seen["obj"] = lease
        return {"attempted": 0}
    monkeypatch.setattr(pipeline, "_run_apply", fake)

    class C:
        auto_submit = False
    pipeline.run_apply(st, C())
    assert seen["lease"]["holder"] == seen["obj"].holder and st.get_setting(runlease.KEY) is None

    monkeypatch.setattr(pipeline, "_run_apply", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        pipeline.run_apply(st, C())
    assert st.get_setting(runlease.KEY) is None


def test_a_local_submit_is_refused_while_an_apply_run_holds_the_lease(store, cfg, job):  # noqa: F811
    localsubmit.approve(store, "v1", by="owner, in chat")
    runlease.Lease(store, holder="cloud:still-finishing").acquire()
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=lambda *a, **k: pytest.fail("must not run"))
    assert "run lease" in out["refused"] and out["submit"] is False
    assert not (store.get_setting(localsubmit.SETTING) or {}).get("run")    # the approval is not spent by a refused attempt
    assert not store.get_job("v1").get("submit_claim")


def test_a_local_submit_takes_and_releases_the_lease(store, cfg, job):  # noqa: F811
    localsubmit.approve(store, "v1", by="owner, in chat")
    out = localsubmit.submit_one(store, cfg, "v1", apply_fn=engine_returning(Result("submitted", "confirmation page detected", 27, [],
                                                                                    confirmation={"kind": "confirmation_page", "form_gone": True})))
    assert out["outcome"] == "submitted" and store.get_setting(runlease.KEY) is None
    assert {"run_lease_acquired", "run_lease_released"} <= {e["kind"] for e in store.list_events(50)}
