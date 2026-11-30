"""The test session's applicant, for assertions: read values from here instead of re-typing literals.

In the default session this is the fictional applicant (tests/fixtures/profile_fictional, Alex Example). In a developer session
(JOBAI_TEST_PROFILE=dev, used for the developer-evidence files) it is the developer fixture. Read from the session's profile folder
(JOBAI_PROFILE_DIR, set by conftest.py before any test module is imported). No side effects."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

FICTIONAL_DIR = Path(__file__).parent / "fixtures" / "profile_fictional"
DIR = Path(os.environ.get("JOBAI_PROFILE_DIR") or FICTIONAL_DIR)
PROFILE: dict = yaml.safe_load((DIR / "profile.yml").read_text(encoding="utf-8"))
BANK: dict = yaml.safe_load((DIR / "bank.yml").read_text(encoding="utf-8"))
EMAIL = os.environ.get("APPLICANT_EMAIL", "alex@example.com")      # the session's APPLICANT_EMAIL (conftest.py)

_id, _addr, _edu, _wa = PROFILE["identity"], PROFILE["address"], PROFILE["education"][0], PROFILE["work_authorization"]
NAME, FIRST, LAST = _id["name"], _id["first_name"], _id["last_name"]
LEGAL_NAME = _id["legal_name"]
PHONE, PHONE_DIGITS = _id["phone"], _id["phone_digits"]
LOCATION, CITY, STATE, STATE_NAME, ZIP, COUNTY = _id["location"], _addr["city"], _addr["state"], _addr["state_name"], _addr["zip"], _addr["county"]
LINKEDIN, GITHUB = _id["linkedin"], _id["github"]
GITHUB_USER = PROFILE["kb_sources"]["github_user"]
SCHOOL, SCHOOL_SHORT, DEGREE, MAJOR, GPA = _edu["school"], _edu["school_short"], _edu["degree"], _edu["major"], _edu["gpa"]
GRAD_DATE, GRAD_YEAR = _edu["grad_date"], _edu["grad_year"]
COMPANY, TITLE = PROFILE["current_role"]["company"], PROFILE["current_role"]["title"]
CITIZENSHIP = _wa["citizenship_country"]
VISA_STATUS = _wa["visa_status"]
GENDER = PROFILE["self_id"]["gender"]
RESUME_EMAIL = PROFILE["resume"]["template_email"]
FILE_STEM = PROFILE["resume"]["file_stem"]
PROJECTS = BANK["projects"]
FIRST_PROJECT = next(iter(PROJECTS))           # "tripweaver"
PROJECT_NAMES = {k: p["title"].split(" -- ")[0] for k, p in PROJECTS.items()}
EXPERIENCE = BANK["experience"]
