"""zoneinfo needs time-zone data. Windows has no system time-zone database (and slim containers may not either), so ZoneInfo("America/Chicago")
fails at import time unless the `tzdata` package is installed. The first Windows CI run failed exactly this way (29 test files could not be
collected). The package is a declared dependency, and the zones the code uses load from it alone."""
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _names(reqs: list[str]) -> set[str]:
    return {r.split(";")[0].split("[")[0].split("=")[0].split(">")[0].split("<")[0].strip().lower() for r in reqs if r.strip() and not r.startswith("#")}


def test_tzdata_is_a_declared_dependency_on_every_platform():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    assert "tzdata" in _names(deps)
    assert not [d for d in deps if d.lower().startswith("tzdata") and ";" in d]          # no platform marker: slim Linux images need it too
    assert "tzdata" in _names((ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines())


def test_the_zones_the_code_uses_load_without_a_system_time_zone_database():
    """In a fresh interpreter with no system time-zone path at all (as on Windows), the modules that build ZoneInfo objects still import."""
    pytest.importorskip("tzdata", reason="tzdata is not installed in this environment")
    code = ("import zoneinfo; zoneinfo.reset_tzpath(to=[]); "
            "assert zoneinfo.ZoneInfo.no_cache('America/Chicago').key == 'America/Chicago'; "
            "import jobai.pipeline_pick, jobai.coverletter, jobai.pipeline; print('ok')")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]), "PYTHONTZPATH": ""}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stderr[-800:]
