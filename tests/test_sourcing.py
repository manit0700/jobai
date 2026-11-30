from jobai.config import load_config
from jobai.sourcing import detect_ats, is_us, strip_html, ingest, fetch_board
from jobai.store import SqliteStore


def test_detect_ats():
    assert detect_ats("https://job-boards.greenhouse.io/acme/jobs/123") == "greenhouse"
    assert detect_ats("https://jobs.lever.co/acme/abc/apply") == "lever"
    assert detect_ats("https://jobs.ashbyhq.com/acme/uuid") == "ashby"
    assert detect_ats("https://acme.wd1.myworkdayjobs.com/x") == "workday"


def test_is_us():
    assert is_us(["Austin, TX"]) and is_us(["Remote in USA"]) and is_us([])
    assert not is_us(["Toronto, ON, Canada"]) and not is_us(["London, UK"])


def test_strip_html():
    assert "Hello" in strip_html("&lt;p&gt;Hello&lt;/p&gt;&lt;ul&gt;&lt;li&gt;x&lt;/li&gt;&lt;/ul&gt;")


def test_ingest_dedupes_filters_and_scores(tmp_path):
    st, cfg = SqliteStore(str(tmp_path / "t.sqlite")), load_config()
    base = {"company": "Acme", "location": "Austin, TX", "posted": "2026-11-13", "source": "t", "apply_url": "",
            "category": "Software", "sponsorship_hint": "", "ats": "other"}
    posts = [
        {**base, "title": "Software Engineer, New Grad", "url": "https://x.com/a", "description": "Python FastAPI Docker. Visa sponsorship available."},
        {**base, "title": "Senior Software Engineer", "url": "https://x.com/b", "description": "Python"},
        {**base, "title": "Software Engineer Intern", "url": "https://x.com/c", "description": "Python"},
        {**base, "title": "Backend Engineer", "url": "https://x.com/d", "description": "We cannot sponsor visas."},
    ]
    s = ingest(st, cfg, posts, client=None)
    assert s["eligible"] == 1                                         # only the clean one is eligible
    assert len(st.list_jobs("Not applied")) == 1 and len(st.list_jobs("Skipped")) == 1
    job = st.list_jobs("Not applied")[0]
    assert job["sponsorship"] == "explicit" and job["match"] >= 80
    assert ingest(st, cfg, posts, client=None)["duplicate"] == 2     # stored jobs dedupe on rerun


def test_title_relevance():
    from jobai.sourcing import title_relevant
    assert title_relevant("Software Engineer, New Grad") and title_relevant("Machine Learning Engineer I")
    assert not title_relevant("Data Collection Operator") and not title_relevant("Software Engineer Intern")
    assert not title_relevant("Machine Learning Postdoctoral Researcher")


def test_derive_board_targets():
    from jobai.sourcing import derive_board_targets
    rows = [{"url": "https://job-boards.greenhouse.io/acme/jobs/1", "company_name": "Acme"},
            {"url": "https://jobs.lever.co/beta/abc/apply", "company_name": "Beta"},
            {"url": "https://jobs.ashbyhq.com/gamma/uuid", "company_name": "Gamma"},
            {"url": "https://x.myworkdayjobs.com/y", "company_name": "NoBoard"}]
    got = {(t["ats"], t["token"]) for t in derive_board_targets(rows)}
    assert got == {("greenhouse", "acme"), ("lever", "beta"), ("ashby", "gamma")}


def test_detect_more_boards_and_account_sites():
    from jobai.sourcing import detect_ats, AUTO_ATS, ACCOUNT_ATS, MANUAL_ATS
    cases = {"https://jobs.smartrecruiters.com/Acme/743999-engineer": "smartrecruiters", "https://apply.workable.com/acme/j/ABC123DEF4/": "workable",
             "https://acme.applytojob.com/apply/xyz": "jazzhr", "https://ats.rippling.com/acme/jobs/1": "rippling",
             "https://jobs.jobvite.com/acme/job/oX": "jobvite", "https://acme.pinpointhq.com/en/postings/1": "pinpoint",
             "https://acme.wd5.myworkdayjobs.com/en-US/x": "workday", "https://careers.acme.icims.com/jobs/1": "icims",
             "https://www.lifeattiktok.com/search/1": "tiktok", "https://www.linkedin.com/jobs/view/123": "linkedin",
             "https://amazon.jobs/en/jobs/1": "amazon"}
    for url, want in cases.items():
        assert detect_ats(url) == want, url
    assert {"workable", "jazzhr"} <= AUTO_ATS and not (AUTO_ATS & ACCOUNT_ATS)
    assert "smartrecruiters" in MANUAL_ATS and not (MANUAL_ATS & (AUTO_ATS | ACCOUNT_ATS))      # owner 2026-11-28: manual-only (bot protection)


def test_load_targets_falls_back_to_your_own_list_then_the_shipped_example(tmp_path, monkeypatch):
    from jobai import sourcing
    cfg_dir, home = tmp_path / "config", tmp_path / "home"
    cfg_dir.mkdir(); home.mkdir()
    monkeypatch.setenv("JOBAI_HOME", str(home))
    path = cfg_dir / "targets.yml"
    assert sourcing.load_targets(path) == [] and sourcing.targets_file(path) is None          # nothing anywhere: no targets, no error
    (cfg_dir / "targets.example.yml").write_text("companies:\n  - {name: Example Co, ats: greenhouse, token: exampleco}\n", encoding="utf-8")
    assert [t["name"] for t in sourcing.load_targets(path)] == ["Example Co"]                  # a public checkout: the shipped example
    (home / "targets.yml").write_text("companies:\n  - {name: Mine, ats: lever, token: mine}\n", encoding="utf-8")
    assert [t["name"] for t in sourcing.load_targets(path)] == ["Mine"]                        # your own list wins over the example
    path.write_text("companies:\n  - {name: Repo, ats: ashby, token: repo}\n", encoding="utf-8")
    assert [t["name"] for t in sourcing.load_targets(path)] == ["Repo"]                        # an existing config/targets.yml is used as before
    (home / "targets.yml").write_text("", encoding="utf-8")
    path.unlink(); (cfg_dir / "targets.example.yml").unlink()
    assert sourcing.load_targets(path) == []                                                    # an empty file is an empty list


def test_new_grad_years_follow_the_calendar_not_one_applicants_class():
    from datetime import date
    from jobai import sourcing
    y = date.today().year
    for t in (f"Software Engineer (Class of {y + 1})", f"Software Engineer {y + 3}", f"Software Engineer {y}"):
        assert sourcing.ENTRY_TITLE.search(t), t
    assert not sourcing.ENTRY_TITLE.search(f"Staff Engineer (Class of {y - 7})")
    assert sourcing.ENTRY_JD.search(f"open to the class of {y + 2}") and not sourcing.ENTRY_JD.search(f"class of {y - 7}")
