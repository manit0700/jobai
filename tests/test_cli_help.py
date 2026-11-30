"""`jobai --help` and a bare `jobai` print the command list and open no config or store (a bare call used to start a full daily pass)."""
from jobai import cli


def _no_store(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the store must not be opened for help")
    monkeypatch.setattr(cli, "load_config", boom)
    monkeypatch.setattr(cli, "open_store", boom)


def test_help_flag_prints_usage_without_opening_anything(monkeypatch, capsys):
    _no_store(monkeypatch)
    for flag in ("--help", "-h", "help"):
        assert cli.main(["jobai", flag]) == 0
        out = capsys.readouterr().out
        assert "usage: jobai" in out and "daily" in out and "init" in out


def test_bare_jobai_does_not_run_daily(monkeypatch, capsys):
    _no_store(monkeypatch)
    assert cli.main(["jobai"]) == 2
    assert "usage: jobai" in capsys.readouterr().out


def test_help_and_bare_jobai_never_create_the_home_folder(tmp_path, monkeypatch, capsys):
    """Help must work before `jobai init`: no JobAI home folder (and so no store or session secret) is created by asking for it."""
    fresh = tmp_path / "never-created"
    monkeypatch.setenv("JOBAI_HOME", str(fresh))
    _no_store(monkeypatch)
    for argv in (["jobai", "--help"], ["jobai", "-h"], ["jobai", "help"], ["jobai"]):
        assert cli.main(argv) == (2 if argv == ["jobai"] else 0)
    assert capsys.readouterr().out.count("usage: jobai") == 4
    assert not fresh.exists()
