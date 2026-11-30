"""Applicant truth check and the release self-test gate that refuses an image without the evidence files."""
import json
import shutil
from pathlib import Path

import pytest

from jobai import immigration as I, selftest, truth
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.devdata import needs_evidence    # needs the developer's evidence folder: skipped without it

CFG = load_config()
ROOT = Path(__file__).resolve().parent.parent


@needs_evidence
def test_the_real_evidence_files_are_present_and_the_sources_agree():
    r = truth.check(CFG)
    assert r["available"] and r["ledger"]["has_education"] and r["conflicts"] == [], r


def test_an_image_without_the_evidence_files_is_detected(tmp_path):
    r = truth.ledger_status(tmp_path / "ref")
    assert r["available"] is False and set(r["missing"]) == set(truth.REQUIRED)
    c = truth.check(CFG, ref=tmp_path / "ref")
    assert c["available"] is False and "evidence layer will see an empty ledger" in c["notes"][0]


@needs_evidence
def test_the_release_self_test_fails_when_the_evidence_files_are_missing(tmp_path, monkeypatch):
    st = SqliteStore(str(tmp_path / "s.sqlite"))
    ok = selftest._run("applicant_evidence", lambda: selftest.check_applicant_evidence(CFG, st))
    assert ok["ok"] is True
    monkeypatch.setattr(truth, "REF", tmp_path / "nowhere")
    monkeypatch.setattr(truth, "ledger_status", lambda ref=tmp_path / "nowhere": truth.ledger_status.__wrapped__(ref) if hasattr(truth.ledger_status, "__wrapped__") else {"available": False, "missing": list(truth.REQUIRED), "has_education": False, "keys": [], "ref_dir": str(ref)})
    bad = selftest._run("applicant_evidence", lambda: selftest.check_applicant_evidence(CFG, st))
    assert bad["ok"] is False and "missing from this image" in bad["detail"]
    assert "applicant_evidence" in selftest.CHECKS


def test_contradicting_sources_are_reported(tmp_path):
    st = SqliteStore(str(tmp_path / "t.sqlite"))
    I.update_fact(st, "sponsorship_needed_future", False, I.VERIFIED, "owner correction", "owner")
    r = truth.check(CFG, st)
    assert any("sponsorship" in c for c in r["conflicts"])
    st2 = SqliteStore(str(tmp_path / "t2.sqlite"))
    I.update_fact(st2, "citizenship_countries", ["United States"], I.VERIFIED, "owner", "owner")
    assert any("citizen" in c for c in truth.check(CFG, st2)["conflicts"])


def test_unknown_facts_are_listed_not_filled(tmp_path):
    r = truth.check(CFG, SqliteStore(str(tmp_path / "u.sqlite")))
    assert {"opt_ead_start", "stem_opt_eligible", "preferred_locations"} <= set(r["unknown"])
