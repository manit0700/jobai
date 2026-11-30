from jobai.fit import review, split_requirements

GOOD_RPT = {"coverage": 95, "ok": True, "problems": [], "missing": [], "projects": ["TripWeaver", "ShiftSwap"]}
JD_GOOD = """Software Engineer, New Grad
Requirements
- Proficiency in Python and SQL
- Experience with REST APIs and Docker
Preferred
- Familiarity with Kubernetes
"""
JD_BAD = """Backend Engineer
Minimum Qualifications
- Experience with Go, AWS and Kafka in production
- Strong knowledge of Python
"""


def test_split_requirements_separates_must_from_nice():
    must, nice = split_requirements(JD_GOOD)
    assert {"python", "sql", "docker"} <= must and "kubernetes" in nice and "kubernetes" not in must


def test_good_fit_applies_and_transcript_names_all_four_roles():
    r = review({"title": "Software Engineer, New Grad", "description": JD_GOOD, "sponsorship": "explicit", "match": 90}, GOOD_RPT)
    assert r["verdict"] == "apply" and r["total"] >= 80
    roles = [a["role"] for a in r["agents"]]
    assert roles == ["ATS reviewer", "Recruiter", "Hiring manager", "Visa and eligibility"]
    assert r["transcript"][-1].startswith("Council verdict: APPLY")


def test_missing_hard_requirements_veto():
    r = review({"title": "Backend Engineer", "description": JD_BAD, "sponsorship": "silent", "match": 70}, GOOD_RPT)
    assert r["verdict"] == "skip" and any("missing hard requirements" in v for v in r["vetoes"])
    assert "go" in " ".join(r["agents"][2]["notes"]).lower()


def test_visa_denied_and_parse_problems_veto():
    assert review({"title": "SWE", "description": JD_GOOD, "sponsorship": "denied", "match": 90}, GOOD_RPT)["verdict"] == "skip"
    bad = {**GOOD_RPT, "ok": False, "problems": ["2 pages"]}
    assert review({"title": "SWE", "description": JD_GOOD, "sponsorship": "silent", "match": 90}, bad)["verdict"] == "skip"


def test_three_plus_years_vetoes_and_bar_is_adjustable():
    r = review({"title": "Software Engineer", "description": "Requires 4+ years of experience with Python.", "sponsorship": "silent", "match": 80}, GOOD_RPT)
    assert r["verdict"] == "skip" and "not entry-level" in r["vetoes"]
    ok = {"title": "Software Engineer", "description": "Python and SQL. New grad.", "sponsorship": "silent", "match": 60}
    assert review(ok, {**GOOD_RPT, "coverage": 40}, min_fit=90)["verdict"] == "skip"
    assert review(ok, {**GOOD_RPT, "coverage": 40}, min_fit=40)["verdict"] == "apply"


def test_no_description_is_neutral_not_a_skip():
    r = review({"title": "Software Engineer", "description": "", "sponsorship": "silent", "match": 0, "source": "SimplifyJobs"}, GOOD_RPT)
    assert r["verdict"] == "apply" and "title only" in " ".join(r["agents"][2]["notes"])
