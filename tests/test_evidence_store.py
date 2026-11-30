"""Applicant evidence: private bucket download, manifest verification, fail-closed behaviour, and nothing private in the image or in git."""
import json
import re
from pathlib import Path

import pytest

from jobai import evidence_store as E, pipeline
from jobai.config import load_config
from jobai.store import SqliteStore

FILES = {"profile_ledger.json": {"education": {"in_progress": {"degree": "BS"}}}, "resume_facts.json": {"a": 1}}


def make_dir(d: Path, files=FILES):
    d.mkdir(parents=True, exist_ok=True)
    for n, v in files.items():
        (d / n).write_text(json.dumps(v), encoding="utf-8")
    return d


class FakeBucket:
    """Read-only fake of a Cloud Storage client: serves blobs from a dict and records every call."""
    def __init__(self, blobs):
        self.blobs, self.calls = blobs, []

    def bucket(self, name):
        outer = self
        class B:
            def blob(self, path):
                class Blob:
                    def download_to_filename(self, dest):
                        outer.calls.append(("download", name, path))
                        if path not in outer.blobs:
                            raise FileNotFoundError(path)
                        Path(dest).write_text(outer.blobs[path], encoding="utf-8")
                return Blob()
        return B()


def test_manifest_contains_hashes_only_and_matches_the_files(tmp_path):
    m = E.build_manifest(make_dir(tmp_path / "ref"))
    assert set(m["files"]) == set(FILES) and all(set(v) == {"sha256", "size"} for v in m["files"].values())
    assert "BS" not in json.dumps(m) and "degree" not in json.dumps(m)                       # no facts in the manifest
    assert E.verify_dir(tmp_path / "ref", m)["ok"] is True


def test_missing_changed_and_unlisted_files_are_detected(tmp_path):
    d = make_dir(tmp_path / "ref"); m = E.build_manifest(d)
    (d / "resume_facts.json").write_text('{"a": 2}', encoding="utf-8")
    (d / "extra.json").write_text("{}", encoding="utf-8")
    (d / "profile_ledger.json").unlink()
    r = E.verify_dir(d, m)
    assert not r["ok"] and r["missing"] == ["profile_ledger.json"] and r["changed"] == ["resume_facts.json"] and r["unlisted"] == ["extra.json"]


def test_a_signed_manifest_fails_when_the_signature_is_wrong_and_the_key_is_given(tmp_path):
    d = make_dir(tmp_path / "ref"); m = E.build_manifest(d, key="k1")
    assert E.verify_dir(d, m, key="k1")["signature"] == "valid" and E.verify_dir(d, m, key="k1")["ok"]
    assert E.verify_dir(d, m, key="other")["signature"] == "INVALID" and not E.verify_dir(d, m, key="other")["ok"]
    assert E.verify_dir(d, m)["signature"].startswith("present, not checked") and E.verify_dir(d, m)["ok"]       # hashes still verified without the key
    forged = {**m, "files": {**m["files"], "resume_facts.json": {"sha256": "0" * 64, "size": 1}}}
    assert not E.verify_dir(d, forged, key="k1")["ok"]


def test_fetch_downloads_verifies_and_only_reads(tmp_path):
    src = make_dir(tmp_path / "src"); m = E.build_manifest(src)
    client = FakeBucket({f"evidence/{n}": (src / n).read_text(encoding="utf-8") for n in FILES})
    r = E.fetch("private-bucket", "evidence", tmp_path / "dl", m, client)
    assert r["ok"] and all(c[0] == "download" for c in client.calls) and len(client.calls) == len(FILES)


def test_a_tampered_object_in_the_bucket_is_rejected(tmp_path):
    src = make_dir(tmp_path / "src"); m = E.build_manifest(src)
    blobs = {f"evidence/{n}": (src / n).read_text(encoding="utf-8") for n in FILES}
    blobs["evidence/profile_ledger.json"] = '{"education": {"in_progress": {"degree": "PhD"}}}'
    assert E.fetch("b", "evidence", tmp_path / "dl", m, FakeBucket(blobs))["changed"] == ["profile_ledger.json"]


def test_ensure_with_a_bucket_is_strict_points_the_modules_at_the_verified_download_and_fails_closed(tmp_path, monkeypatch):
    src = make_dir(tmp_path / "src"); m = E.build_manifest(src)
    mp = tmp_path / "manifest.json"; mp.write_text(json.dumps(m), encoding="utf-8")
    monkeypatch.setattr(E, "MANIFEST_PATH", mp)
    monkeypatch.setenv("JOBAI_EVIDENCE_BUCKET", "private-bucket")
    monkeypatch.delenv("JOBAI_REF_DIR", raising=False)
    monkeypatch.setattr(E, "_verified_dir", None)
    good = FakeBucket({f"evidence/{n}": (src / n).read_text(encoding="utf-8") for n in FILES})
    r = E.ensure(client=good, data_dir=str(tmp_path / "run"))
    assert r["ok"] and r["strict"] and E.ref_dir() == tmp_path / "run" / "evidence"
    monkeypatch.setattr(E, "_verified_dir", None)
    with pytest.raises(E.EvidenceError):
        E.ensure(client=FakeBucket({}), data_dir=str(tmp_path / "run2"))                 # bucket unreadable: fail closed, never a silent empty evidence layer


def test_inside_cloud_run_a_missing_evidence_directory_is_fatal(tmp_path, monkeypatch):
    monkeypatch.delenv("JOBAI_EVIDENCE_BUCKET", raising=False)
    monkeypatch.setenv("JOBAI_REF_DIR", str(tmp_path / "nowhere"))
    monkeypatch.setenv("CLOUD_RUN_JOB", "jobai-apply")
    with pytest.raises(E.EvidenceError):
        E.ensure()
    monkeypatch.delenv("CLOUD_RUN_JOB")
    assert E.ensure()["ok"] is False                                                        # in development it is reported, not fatal


def test_the_apply_run_refuses_to_start_without_verified_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBAI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JOBAI_REF_DIR", str(tmp_path / "nowhere"))
    monkeypatch.setenv("JOBAI_EVIDENCE_STRICT", "1")
    st = SqliteStore(str(tmp_path / "e.sqlite"))
    out = pipeline.run_apply(st, load_config(), submit=True, sleep=lambda s: None)
    assert out["skipped_reason"] == "applicant evidence unavailable" and out["attempted"] == 0
    assert any(e["kind"] == "alert" and e.get("code") == "EVIDENCE_UNAVAILABLE" for e in st.list_events(10))


def test_the_committed_manifest_lists_the_real_evidence_files_and_no_facts():
    m = E.load_manifest()
    assert {"profile_ledger.json", "resume_facts.json"} <= set(m["files"])
    assert not re.search(r"@|\(\d{3}\)|\d{3}-\d{4}", json.dumps(m))                      # no email address, no phone number


def test_the_image_and_git_exclude_private_evidence():
    root = Path(__file__).resolve().parents[1]
    assert "ref" in (root / ".dockerignore").read_text(encoding="utf-8").split() and "COPY ref" not in (root / "Dockerfile").read_text(encoding="utf-8")
    assert "/ref/" in (root / ".gitignore").read_text(encoding="utf-8")
