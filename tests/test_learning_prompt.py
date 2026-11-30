"""The study-plan prompt names the applicant's own projects from bank.yml and nothing typed into the code."""
from jobai import bank, learning


def test_the_prompt_names_the_bank_projects_and_no_one_elses():
    s = learning.plan_system()
    first = next(iter(bank.PROJECTS.values()))["title"].split(" -- ")[0]
    assert first in s and "Reply as JSON" in s
    src = open(learning.__file__, encoding="utf-8").read()
    assert not any(p["title"].split(" -- ")[0] in src for p in bank.PROJECTS.values())


def test_an_empty_bank_omits_the_project_line():
    s = learning.plan_system({})
    assert "Their real projects" not in s and s.startswith("You write short, honest study plans") and "Reply as JSON" in s
    assert learning.plan_system({"a": {"title": "Solo -- A thing"}, "b": {"title": ""}}).count("Solo (A thing)") == 1


def test_the_developer_prompt_comes_from_the_developer_bank(dev_profile):
    import yaml
    from jobai import learning as L
    titles = [p["title"].split(" -- ")[0] for p in yaml.safe_load((dev_profile.fixture / "bank.yml").read_text(encoding="utf-8"))["projects"].values()]
    assert all(t in L.PLAN_SYSTEM for t in titles)
