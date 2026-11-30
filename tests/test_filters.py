from jobai.filters import check_eligibility, score_match, classify_type


def E(title, jd="", typ="New Grad", hint=""):
    return check_eligibility(title, jd, typ, hint)


def test_internships_excluded():
    assert not E("Software Engineer Intern", "Spring 2027", "Intern").ok
    assert not E("Software Engineer, Co-op", "", "New Grad").ok


def test_citizenship_clearance_itar_blocked():
    assert not E("SWE", "Must be a U.S. citizen. Active security clearance.").ok
    assert not E("SWE", "Work is subject to ITAR.").ok


def test_no_sponsorship_blocked_and_marked_denied():
    e = E("Software Engineer", "We are unable to sponsor visas now or in the future.")
    assert not e.ok and e.sponsorship == "denied"


def test_sponsorship_explicit_vs_silent():
    assert E("Software Engineer", "We provide visa sponsorship for qualified candidates.").sponsorship == "explicit"
    assert E("Software Engineer", "Build things with Python.").sponsorship == "silent"
    # negation must not count as explicit
    e = E("Software Engineer", "We will not provide sponsorship.")
    assert not e.ok and e.sponsorship == "denied"


def test_source_hint_drives_sponsorship():
    assert not E("SWE", "x", hint="Does Not Offer Sponsorship").ok
    assert not E("SWE", "x", hint="U.S. Citizenship is Required").ok
    assert E("SWE", "x", hint="Offers Sponsorship").sponsorship == "explicit"


def test_senior_and_years_and_level_blocked():
    assert not E("Senior Software Engineer").ok
    assert not E("Software Engineer II").ok
    assert not E("Software Engineer", "Requires 3+ years of professional experience.").ok
    assert E("Software Engineer", "0-2 years of experience preferred.").ok


def test_graduate_degree_required_blocked():
    assert not E("Research Engineer", "PhD required.").ok
    assert E("Software Engineer", "Bachelor's degree in CS. Master's a plus.").ok


def test_class_of_2026_blocked():
    assert not E("Software Engineer", "Open to the class of 2026.").ok


def test_clean_newgrad_ok():
    e = E("Software Engineer, New Grad", "Python, FastAPI. Visa sponsorship available.")
    assert e.ok and not e.reasons and e.sponsorship == "explicit"


def test_score_counts_overlap_and_penalises_seniority():
    jd = "Python, FastAPI, PostgreSQL, Docker and Go. 1+ years."
    pct, mine, missing = score_match("Backend Engineer", jd)
    assert pct == 80 and "go" in missing and "python" in mine
    assert score_match("Senior Backend Engineer", jd)[0] < pct


def test_score_word_boundaries():
    pct, mine, missing = score_match("Engineer", "good communication and ci pipelines")
    assert "go" not in missing


def test_classify_type():
    assert classify_type("Software Engineer Intern") == "Intern"
    assert classify_type("Software Engineer I") == "New Grad"


def test_defense_and_us_person_blocked():
    from jobai.filters import check_eligibility
    assert not check_eligibility("Software Engineer", "Python", "New Grad", "", "Anduril Industries").ok
    assert not check_eligibility("Software Engineer", "Applicants must be a U.S. person under export control.", "New Grad").ok
    assert check_eligibility("Software Engineer", "Python", "New Grad", "", "Acme").ok
