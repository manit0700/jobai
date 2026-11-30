"""What developer-only data this checkout has: the private developer profile fixture and the applicant evidence folder.
A public checkout has neither, and every test that needs one skips with a reason (conftest.py). No side effects on import."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

DEV_DIR = Path(__file__).parent / "fixtures" / "profile_dev"   # PRIVATE developer fixture: absent from a public export
NO_DEV_ENV = "JOBAI_TEST_NO_DEV_PROFILE"                       # =1 behaves as if profile_dev were absent (simulates a public checkout)
DEV_SKIP = "developer-only golden test: tests/fixtures/profile_dev is not in this checkout (or JOBAI_TEST_NO_DEV_PROFILE=1)"
SESSION_ENV = "JOBAI_TEST_PROFILE"                            # "dev": a developer session on the developer fixture
EVIDENCE_SKIP = ("developer-only: needs the applicant evidence folder in JOBAI_REF_DIR (unset or missing here) and the developer profile "
                 "fixture; it runs in a developer session (JOBAI_TEST_PROFILE=dev, started automatically when both are present)")

# Marks a test that reads the developer's evidence folder (JOBAI_REF_DIR, normally ~/.jobai-evidence). The evidence only agrees with the
# developer's own profile, so the test runs only in a developer session; elsewhere it is skipped with EVIDENCE_SKIP.
needs_evidence = pytest.mark.evidence
# Lighter: a test that only needs the evidence folder to exist (it passes on the fictional profile too). Skipped when JOBAI_REF_DIR is unset or missing.
needs_evidence_folder = pytest.mark.evidence_folder
EVIDENCE_FOLDER_SKIP = "needs the applicant evidence folder in JOBAI_REF_DIR (unset or missing here): the outcomes it pins depend on the evidence"


def dev_profile_available() -> bool:
    return (DEV_DIR / "profile.yml").is_file() and os.environ.get(NO_DEV_ENV, "").lower() not in ("1", "true", "yes")


def evidence_dir() -> Path | None:
    """JOBAI_REF_DIR when it is set and holds evidence files, else None."""
    d = os.environ.get("JOBAI_REF_DIR", "")
    return Path(d) if d and Path(d).is_dir() and any(Path(d).glob("*.json")) else None


def evidence_usable() -> bool:
    """Evidence tests run here: a developer session with the evidence folder present."""
    return evidence_dir() is not None and os.environ.get(SESSION_ENV, "") == "dev"


def require_evidence_module() -> None:
    """For a test module that reads the evidence at import time: skip the whole module unless evidence_usable()."""
    if not evidence_usable():
        pytest.skip(EVIDENCE_SKIP, allow_module_level=True)


# The developer-evidence tests name the developer's own projects (they run against their knowledge base and bank). The names live in the private
# fixture (profile_dev/evidence_terms.json), so no shipped test spells them; a public checkout gets neutral stand-ins (those tests skip there).
_TERM_DEFAULTS = {"platform_name": "Example Platform", "platform_kb": "proj.example-platform", "assistant_name": "Example Assistant",
                  "assistant_kb": "proj.example-assistant", "assistant_sub_kb": "proj.example-assistant.ui", "backend_name": "Example Backend",
                  "backend_kb": "proj.example-backend", "bank_aiml": "example_ml", "bank_fullstack": "example_web", "bank_genai": "example_genai",
                  "bank_backend": "example_backend",
                  "edu_kb": "edu.example", "grad_text": "May 2030", "claim_prefix": "example",
                  "job_title": "Example Role, Example Office", "role_a": "Example Role A", "role_b": "Example Role B"}


def _dev_terms() -> dict:
    f = DEV_DIR / "evidence_terms.json"
    try:
        found = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    except (OSError, ValueError):
        found = {}
    return {k: str(found.get(k) or v) for k, v in _TERM_DEFAULTS.items()}


DEV_TERMS = _dev_terms()
