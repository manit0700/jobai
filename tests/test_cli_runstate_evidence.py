"""`jobai pause` / `jobai resume` (the dashboard's runstate switch, from the terminal) and `jobai evidence-manifest` for a new user's own folder."""
import json
import os
import stat

import pytest

from jobai import cli, evidence_store
from jobai.store import SqliteStore


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "c.sqlite"
    monkeypatch.setenv("JOBAI_SQLITE", str(path))
    monkeypatch.delenv("JOBAI_STORE", raising=False)
    return lambda: SqliteStore(str(path))


def test_pause_sets_the_switch_and_records_an_audit_event(db, capsys):
    assert cli.main(["jobai", "pause", "--by", "alex, terminal"]) == 0
    s = db()
    assert s.get_setting("paused") is True and s.get_setting("run_state")["by"] == "alex, terminal"
    assert any(e["kind"] == "run_pause" and e.get("by") == "alex, terminal" for e in s.list_events(10))
    assert "paused" in capsys.readouterr().out


def test_resume_refuses_without_a_confirmation(db, capsys, monkeypatch):
    cli.main(["jobai", "pause"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["jobai", "resume"]) == 2
    out = capsys.readouterr().out
    assert "within the configured caps" in out and "refused" in out
    assert db().get_setting("paused") is True and not any(e["kind"] == "run_resume" for e in db().list_events(10))


def test_resume_needs_a_typed_yes_interactively(db, capsys, monkeypatch):
    cli.main(["jobai", "pause"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert cli.main(["jobai", "resume"]) == 2 and db().get_setting("paused") is True
    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    assert cli.main(["jobai", "resume", "--by=alex"]) == 0
    s = db()
    assert s.get_setting("paused") is False and any(e["kind"] == "run_resume" and e.get("by") == "alex" for e in s.list_events(10))
    assert "within the configured caps" in capsys.readouterr().out


def test_resume_with_yes_and_the_budget_stop_still_wins(db, capsys):
    cli.main(["jobai", "pause"])
    s = db()
    s.set_setting("budget", {"stopped": True})
    assert cli.main(["jobai", "resume", "--yes"]) == 2 and db().get_setting("paused") is True
    s.set_setting("budget", {})
    assert cli.main(["jobai", "resume", "--yes"]) == 0 and db().get_setting("paused") is False


def test_evidence_manifest_hashes_the_users_own_folder_owner_only(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("JOBAI_HOME", str(home))
    monkeypatch.setenv(evidence_store.REF_ENV, str(tmp_path / "developer-ref-must-not-be-read"))
    monkeypatch.delenv("JOBAI_EVIDENCE_HMAC_KEY", raising=False)
    assert cli.main(["jobai", "evidence-manifest"]) == 2 and not (home / "profile" / "evidence_manifest.json").exists()
    (home / "evidence").mkdir(parents=True)
    (home / "evidence" / "ledger.json").write_text('{"a": 1}', encoding="utf-8")
    (home / "evidence" / "notes.txt").write_text("not evidence", encoding="utf-8")
    assert cli.main(["jobai", "evidence-manifest"]) == 0
    out = home / "profile" / "evidence_manifest.json"
    m = json.loads(out.read_text(encoding="utf-8"))
    assert list(m["files"]) == ["ledger.json"] and m["files"]["ledger.json"]["sha256"] == evidence_store.sha256_file(home / "evidence" / "ledger.json")
    if os.name != "nt":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert evidence_store.verify_dir(home / "evidence", m)["ok"]
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "x.json").write_text("{}", encoding="utf-8")
    assert cli.main(["jobai", "evidence-manifest", "--dir", str(other)]) == 0
    assert list(json.loads(out.read_text(encoding="utf-8"))["files"]) == ["x.json"]
    assert "wrote" in capsys.readouterr().out
