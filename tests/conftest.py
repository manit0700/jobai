import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.devdata import DEV_DIR, DEV_SKIP, EVIDENCE_FOLDER_SKIP, EVIDENCE_SKIP, SESSION_ENV, dev_profile_available, evidence_dir, evidence_usable

ROOT = Path(__file__).resolve().parents[1]
FICTIONAL_DIR = Path(__file__).parent / "fixtures" / "profile_fictional"   # the default test applicant, invented top to bottom (tests/applicant.py)
_ORIG_ENV = dict(os.environ)                  # the environment before this file changed it (handed to developer-session subprocesses)
DEV_SESSION = os.environ.get(SESSION_ENV, "") == "dev"
if DEV_SESSION and not dev_profile_available():
    raise pytest.UsageError(f"{SESSION_ENV}=dev needs tests/fixtures/profile_dev (absent here, or JOBAI_TEST_NO_DEV_PROFILE=1)")


def _dev_env() -> dict:
    f = DEV_DIR / "test_env.json"
    return {k: str(v) for k, v in json.loads(f.read_text(encoding="utf-8")).items() if k.isupper()} if f.exists() else {}


# Set before any test module imports jobai (several modules read the configuration and the profile at import time).
# Tests never touch the real ~/.jobai: the home folder is a throwaway directory for the whole run.
os.environ["JOBAI_HOME"] = _TEST_HOME = tempfile.mkdtemp(prefix="jobai-test-home-")
atexit.register(shutil.rmtree, _TEST_HOME, True)
# The code has no personal defaults; the default session runs as the fictional applicant with a generic sprint.
for _k, _v in {"APPLICANT_EMAIL": "alex@example.com", "SPRINT_START": "2026-11-14", "SPRINT_DEADLINE": "2027-01-14", "TARGET_INTERVIEWS": "10"}.items():
    os.environ.setdefault(_k, _v)
if DEV_SESSION:
    os.environ.update(_dev_env())

# The session reads the applicant profile (profile.yml, bank.yml, and the fictional master_resume.tex) from a temporary copy of the fixture,
# never from the real ~/.jobai. Set before any jobai module is imported, because bank.py and friends load their values at import time.
_PROFILE_TMP = tempfile.mkdtemp(prefix="jobai-test-profile-")
if DEV_SESSION:
    for _n in ("profile.yml", "bank.yml"):
        shutil.copyfile(DEV_DIR / _n, Path(_PROFILE_TMP) / _n)
else:
    shutil.copytree(FICTIONAL_DIR, _PROFILE_TMP, dirs_exist_ok=True)
os.environ["JOBAI_PROFILE_DIR"] = _PROFILE_TMP
atexit.register(shutil.rmtree, _PROFILE_TMP, True)


def _jobai_modules() -> dict:
    return {k: m for k, m in sys.modules.items() if k == "jobai" or k.startswith("jobai.")}


@pytest.fixture
def dev_profile():
    """Run one test against a temporary copy of the PRIVATE developer fixture (tests/fixtures/profile_dev): the golden equivalence tests.

    Skips when the folder is absent (a public export) or JOBAI_TEST_NO_DEV_PROFILE=1. Several jobai modules read the profile at import time
    (bank, filters, immigration, eligibility, resume ...), so the fixture takes every jobai module out of sys.modules for the test: whatever the
    test imports inside its body (`from jobai import bank`) is a fresh import that sees the developer profile and the environment it was
    captured with (profile_dev/test_env.json). Module-level imports in a test file still point at the session's fictional modules. Afterwards
    the session's modules and environment are put back unchanged."""
    yield from _dev_profile()


@pytest.fixture(scope="class")
def dev_profile_class():
    """dev_profile for a whole test class (one fresh import for many parametrized cases)."""
    yield from _dev_profile()


def _dev_profile():
    if not dev_profile_available():
        pytest.skip(DEV_SKIP)
    with pytest.MonkeyPatch.context() as monkeypatch:
        yield from _swap_to_dev(monkeypatch)


def _swap_to_dev(monkeypatch):
    env = _dev_env()
    tmp = Path(tempfile.mkdtemp(prefix="jobai-test-devprofile-"))
    for name in ("profile.yml", "bank.yml"):
        shutil.copyfile(DEV_DIR / name, tmp / name)
    monkeypatch.setenv("JOBAI_PROFILE_DIR", str(tmp))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    saved = _jobai_modules()
    for k in saved:
        del sys.modules[k]
    try:
        from jobai import llm, profile
        profile.reset()
        monkeypatch.setattr(llm, "try_json", lambda *a, **k: None)          # the fresh llm module must never reach Gemini either
        yield SimpleNamespace(dir=tmp, fixture=DEV_DIR, email=env.get("APPLICANT_EMAIL", ""), env=env,
                              golden=lambda name: json.loads((DEV_DIR / name).read_text(encoding="utf-8")))
    finally:
        for k in list(_jobai_modules()):
            del sys.modules[k]
        sys.modules.update(saved)
        if "jobai.profile" in saved:
            saved["jobai.profile"].reset()
        shutil.rmtree(tmp, True)


# --- the developer's evidence folder (JOBAI_REF_DIR, normally ~/.jobai-evidence) ------------------------------------------------------------
# The evidence is the developer's, so the files that read it (scripts/cloud_test/local_only.txt) only agree with the developer's profile.
# * No evidence (a public checkout): those files run here on the fictional profile; tests marked `evidence` skip with a reason.
# * Evidence + developer fixture, default session: each such file runs once in a developer-session subprocess (JOBAI_TEST_PROFILE=dev) and
#   its results are reported here test by test, so the one command still runs everything.
# * JOBAI_TEST_PROFILE=dev: they run here directly on the developer fixture.
LOCAL_ONLY = ROOT / "scripts" / "cloud_test" / "local_only.txt"


def _evidence_files() -> set[str]:
    return {ln.strip() for ln in LOCAL_ONLY.read_text(encoding="utf-8").splitlines() if ln.strip()} if LOCAL_ONLY.exists() else set()


def pytest_pycollect_makemodule(module_path, parent):
    if DEV_SESSION or evidence_dir() is None or not dev_profile_available():
        return None
    try:
        rel = Path(module_path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return None
    if rel in _evidence_files():
        return DevSessionFile.from_parent(parent, path=Path(module_path))
    return None


class DevSessionFile(pytest.File):
    """A developer-evidence test file, run in a developer-session subprocess; one reported item per test it ran."""

    def collect(self):
        import subprocess
        import xml.etree.ElementTree as ET
        xml = Path(tempfile.mkdtemp(prefix="jobai-devsession-")) / "r.xml"
        env = {**_ORIG_ENV, SESSION_ENV: "dev"}
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(self.path), f"--junitxml={xml}", "-o", "junit_family=xunit2"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=1800, encoding="utf-8", errors="replace")
        cases = ET.parse(xml).getroot().iter("testcase") if xml.exists() else []
        n = 0
        for c in cases:
            cls = c.get("classname", "").rsplit(".", 1)[-1]
            name = c.get("name", "?")
            if cls[:1].isupper():                                   # a test class: keep it in the reported name
                name = f"{cls}::{name}"
            outcome, message = "passed", ""
            for child in c:
                if child.tag in ("failure", "error"):
                    outcome, message = "failed", (child.get("message", "") + "\n" + (child.text or "")).strip()
                elif child.tag == "skipped":
                    outcome, message = "skipped", child.get("message", "") or "skipped in the developer session"
            n += 1
            yield DevSessionItem.from_parent(self, name=name, outcome=outcome, message=message)
        shutil.rmtree(xml.parent, True)
        if not n:
            yield DevSessionItem.from_parent(self, name="developer_session", outcome="failed",
                                             message=f"the developer-session run reported no tests (exit {r.returncode})\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")


class DevSessionFailure(Exception):
    pass


class DevSessionItem(pytest.Item):
    def __init__(self, *, outcome: str, message: str, **kw):
        super().__init__(**kw)
        self.outcome, self.message = outcome, message

    def runtest(self):
        if self.outcome == "skipped":
            pytest.skip(self.message)
        if self.outcome == "failed":
            raise DevSessionFailure(self.message)

    def repr_failure(self, excinfo):
        if isinstance(excinfo.value, DevSessionFailure):
            return f"[developer session, JOBAI_TEST_PROFILE=dev]\n{excinfo.value}"
        return super().repr_failure(excinfo)

    def reportinfo(self):
        return self.path, None, f"{self.name} (developer session)"


def pytest_configure(config):
    config.addinivalue_line("markers", "evidence: needs the developer's evidence and profile; runs only in a developer session (JOBAI_TEST_PROFILE=dev)")
    config.addinivalue_line("markers", "evidence_folder: needs the evidence folder (JOBAI_REF_DIR) to exist; skipped when it is unset or missing")


def pytest_runtest_setup(item):
    if item.get_closest_marker("evidence") and not evidence_usable():
        pytest.skip(EVIDENCE_SKIP)
    if item.get_closest_marker("evidence_folder") and evidence_dir() is None:
        pytest.skip(EVIDENCE_FOLDER_SKIP)


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Tests must never call Gemini (it costs money and makes results nondeterministic)."""
    from jobai import llm
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: None)
    monkeypatch.setenv("JOBAI_LINKEDIN_CHECK", "0")          # tests never reach LinkedIn; test_linkedin_check calls the module directly
