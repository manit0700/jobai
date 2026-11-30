"""School answers: the full name and the school's own names win, a short alias never selects a sibling school, a look-alike or an ambiguous
choice is held (None), and a 'student / graduate of <school>' question is read for any way a school is named."""
import pytest

from jobai.answers import fuzzy_option, pick_option, pick_school, resolve, which_school
from tests import applicant as F

YN = ["Yes", "No"]
ALIASES = ("Example State University", "Example State", "ESU")
PATTERNS = ("example state", r"\besu\b")


def ask(label, ftype="radio", options=YN):
    from jobai.answers import build_profile
    from jobai.config import load_config
    return resolve({"label": label, "type": ftype, "options": options, "required": True}, build_profile(load_config()))


def test_the_full_name_wins_over_a_sibling_that_contains_the_short_alias():
    opts = ["The Example State College", "Example State University", "The Example State Institute of Technology"]
    assert pick_school(opts, F.SCHOOL, ALIASES, F.SCHOOL_SHORT) == "Example State University"
    assert pick_school(["The Example State College", "The Example State Institute of Technology"], F.SCHOOL, ALIASES, F.SCHOOL_SHORT) is None
    assert pick_option(["Example State College"], "Example State") is None                  # the generic picker: an added institution word is another school


def test_campus_and_reordered_names_are_the_same_school_and_two_campuses_are_held():
    assert pick_school(["Example Tech University", "Example State University - Riverton"], F.SCHOOL, ALIASES) == "Example State University - Riverton"
    assert pick_school(["Example State University - Riverton", "Example State University - Lakeview"], F.SCHOOL, ALIASES) is None
    assert pick_school(["ESU", "Other College"], F.SCHOOL, ALIASES) == "ESU"
    assert pick_school(["University, Example State"], F.SCHOOL, ALIASES) == "University, Example State"
    assert pick_school(["Example State Univ. of Riverton"], F.SCHOOL, ALIASES) is None      # a distinctive word their school's names never use: held, not guessed


def test_a_school_dropdown_answers_with_his_school_or_holds():
    a = ask("School", "select", ["The Example State College", "Example State University", "Example Valley College"])
    assert a and a.value == "Example State University"
    assert ask("School", "select", ["The Example State College", "Example Valley College"]) is None


def test_a_multi_line_typeahead_option_is_matched_on_its_first_line():
    opts = ["The Example Tech University\nUnited States\nexample.edu", "The Example State University\nUnited States\nexample.edu"]
    assert fuzzy_option(opts, [F.SCHOOL, *ALIASES]) == opts[1]
    assert fuzzy_option([opts[1], opts[1].replace("United States", "Canada")], [F.SCHOOL]) is None    # the same school twice: ambiguous


@pytest.mark.parametrize("q, want", [
    ("Are you currently attending or a recent graduate of Example State University?", "Yes"),
    ("Are you a current student at Example State?", "Yes"),
    ("Have you graduated from ESU?", "Yes"),
    ("Are you currently enrolled in a degree program at Example State University?", "Yes"),
    ("Are you an alumnus of the University of Miami?", "No"),
    ("Are you a recent graduate of Ohio State University?", "No"),
    ("Are you a student at Northfield College?", "No"),
    ("Are you a recent graduate of The Example State College?", "hold"),          # their patterns match, but it is not one of their school's names
    ("Are you a student at a university?", None),
    ("Have you graduated from high school?", None),
])
def test_which_school_reads_every_way_a_school_is_named(q, want):
    assert which_school(q.lower(), F.SCHOOL, ALIASES, F.SCHOOL_SHORT, PATTERNS) == want


def test_which_school_with_no_patterns_never_says_no():
    assert which_school("are you a student at ohio state university?", F.SCHOOL, ALIASES, F.SCHOOL_SHORT, ()) == "hold"


def test_the_which_school_rule_answers_and_holds_through_resolve():
    assert ask(f"Are you a recent graduate of {F.SCHOOL}?").value == "Yes"
    assert ask("Are you a recent graduate of Ohio State University?").value == "No"
    assert ask("Are you a recent graduate of The Example State College?") is None


def test_the_developer_school_answers_are_unchanged(dev_profile):
    import yaml
    from jobai.answers import build_profile, resolve as res
    from jobai.config import load_config
    p = build_profile(load_config())
    school = yaml.safe_load((dev_profile.fixture / "profile.yml").read_text(encoding="utf-8"))["education"][0]["school"]    # "<System> at <Campus>"
    system, campus = school.rsplit(" ", 1)
    sibling = f"The {system} Riverton"                                     # the same system, another campus

    def v(label, ftype="radio", options=YN):
        a = res({"label": label, "type": ftype, "options": options, "required": True}, p)
        return a and a.value
    assert v(f"Are you currently attending or a recent graduate of the {school}?") == "Yes"
    assert v("Are you currently attending or a recent graduate of The University of Miami?") == "No"
    assert v("School", "select", [sibling, f"The {school}"]) == f"The {school}"
    assert v("School", "select", [school.replace(" at ", " - "), "Northfield A&M University"]) == school.replace(" at ", " - ")
    assert v("School", "select", [f"{campus} Baptist University", sibling]) is None     # a look-alike is held
