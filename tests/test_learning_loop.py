import pytest
from jobai import improve, sponsors
from jobai.applier import Result
from jobai.sourcing import derive_board_targets, parse_speedy
from jobai.store import SqliteStore


def test_sponsor_parse_and_match():
    csv_text = ('"Fiscal Year","Employer","Initial Approval","Initial Denial","Continuing Approval","Continuing Denial","NAICS","Tax ID","State","City","ZIP"\n'
                '2023,"PELLUCID INC","1,080",0,"40",0,52,1234,CA,SAN FRANCISCO,94104\n2023,"ACME ROBOTICS LLC",3,0,0,0,54,5678,TX,AUSTIN,78701\n')
    t = sponsors.parse(csv_text.encode("utf-16"))
    assert t["pellucid"] == 1090
    assert sponsors.approvals(t, "Pellucid") == 1090
    assert sponsors.approvals(t, "Acme Robotics") == 3
    assert sponsors.approvals(t, "Nobody Corp") == 0


def test_every_application_updates_site_score_and_blocks_walled_hosts(tmp_path):
    st = SqliteStore(str(tmp_path / "s.db"))
    job = {"id": "j1", "company": "Foo", "title": "SWE", "ats": "other", "url": "https://careers.foo.com/jobs/1", "apply_url": "https://careers.foo.com/jobs/1", "source": "speedyapply"}
    assert improve.site_score(st, "other") == 0.5
    for i in range(2):                       # two login walls on one company site are not enough to block it
        improve.record_application(st, {**job, "id": f"w{i}"}, Result("held", "login or account creation required", code="AUTH_REQUIRED"))
    assert "careers.foo.com" not in improve.blocked_hosts(st)
    assert improve.site_score(st, "other") == 0.5                 # and 2 attempts never re-rank a whole platform
    improve.record_application(st, {**job, "id": "w3"}, Result("held", "login or account creation required", code="AUTH_REQUIRED"))
    assert "careers.foo.com" in improve.blocked_hosts(st)         # the third wall blocks the host
    g = {**job, "id": "j2", "ats": "greenhouse", "url": "https://job-boards.greenhouse.io/foo/jobs/1", "apply_url": "https://job-boards.greenhouse.io/foo/jobs/1"}
    improve.record_application(st, g, Result("submitted", "confirmation page detected"))
    assert improve.site_score(st, "greenhouse") == 0.5            # one success is also a small sample
    assert "greenhouse.io" not in " ".join(improve.blocked_hosts(st))          # known ATS hosts are never blocked
    improve.record_application(st, {**g, "id": "j3"}, Result("held", "required fields with no safe answer", unanswered=["How did you hear? (could not set)"]))
    assert st.get_setting("field_gaps")


def test_engine_side_failures_never_count_against_a_platform(tmp_path):
    """Regression: 0 of 22 Workable attempts 'ranked Workable lower' when the engine, not the site, was the problem."""
    st = SqliteStore(str(tmp_path / "s.db"))
    sr = {"id": "s", "company": "NorthwindLabs", "title": "SWE", "ats": "smartrecruiters", "url": "https://jobs.smartrecruiters.com/X/1", "apply_url": "https://jobs.smartrecruiters.com/X/1", "source": "t"}
    for i in range(30):
        improve.record_application(st, {**sr, "id": f"s{i}"}, Result("held", "form not recognised (almost nothing could be filled)", code="FORM_UNRECOGNISED"))
    assert improve.site_score(st, "smartrecruiters") == 0.5
    assert st.get_setting("site_stats")["smartrecruiters"]["engine"] == 30
    for i in range(25):                      # 25 genuine site-side holds ARE enough to move the ranking
        improve.record_application(st, {**sr, "id": f"h{i}"}, Result("held", "login or account creation required", code="AUTH_REQUIRED"))
    assert improve.site_score(st, "smartrecruiters") < 0.5


def test_replies_teach_track_and_site(tmp_path):
    st = SqliteStore(str(tmp_path / "s.db"))
    improve.record_response(st, {"id": "x", "company": "Foo", "track": "AI", "ats": "lever", "source": "SimplifyJobs"}, "Phone Screen")
    improve.record_response(st, {"id": "y", "company": "Bar", "track": "AI", "ats": "lever", "source": "SimplifyJobs"}, "Rejected")
    rs = st.get_setting("response_stats")
    assert rs["track:AI"] == {"replies": 2, "positive": 1}


def test_boards_derived_for_workable_and_smartrecruiters():
    rows = [{"url": "https://apply.workable.com/acme-co/j/ABC123/", "company_name": "Acme"},
            {"url": "https://jobs.smartrecruiters.com/BigCo/743999-engineer", "company_name": "BigCo"},
            {"url": "https://apply.workable.com/j/XYZ", "company_name": "NoToken"}]
    got = {(t["ats"], t["token"]) for t in derive_board_targets(rows)}
    assert ("workable", "acme-co") in got and ("smartrecruiters", "BigCo") in got
    assert not any(t == "j" for _, t in got)


def test_discover_slugs_and_probe_verifies_greenhouse_name(monkeypatch):
    from jobai import discover
    assert discover.slugs("open ai") == ["openai", "open-ai"]
    assert discover.slugs("x") == []

    class R:
        def __init__(self, code, body):
            self.status_code, self._b = code, body
        def json(self):
            return self._b

    class C:
        def get(self, url):
            if "greenhouse" in url and url.endswith("/pellucid"):
                return R(200, {"name": "Pellucid"})
            if "greenhouse" in url and url.endswith("/apex"):
                return R(200, {"name": "Apex Fintech Solutions"})          # slug collision: different company
            return R(404, {})
    assert discover.probe(C(), "pellucid") == [{"name": "Pellucid", "ats": "greenhouse", "token": "pellucid"}]
    assert discover.probe(C(), "apex") == []


def test_diverse_pick_takes_one_job_per_website(tmp_path):
    from jobai.config import load_config
    from jobai.pipeline import pick_candidates, site_key
    st = SqliteStore(str(tmp_path / "s.db"))
    cfg = load_config()
    def job(i, ats, url, company):
        st.put_job({"id": f"{i:08x}" + "0" * 32, "company": company, "title": "SWE", "url": url, "apply_url": url, "ats": ats, "status": "Not applied",
                    "has_jd": True, "match": 80, "posted": __import__("datetime").date.today().isoformat(), "sponsorship": "silent", "attempts": 0})
    job(1, "workable", "https://apply.workable.com/a/j/1", "A"); job(2, "workable", "https://apply.workable.com/b/j/2", "B")
    job(3, "other", "https://careers.x.com/1", "C"); job(4, "other", "https://careers.x.com/2", "D"); job(5, "other", "https://jobs.y.com/1", "E")
    job(6, "greenhouse", "https://job-boards.greenhouse.io/f/jobs/1", "F")
    got = pick_candidates(st, cfg, 10, per_site=1)
    keys = [site_key(j) for j in got]
    assert len(keys) == len(set(keys)) == 4 and set(keys) == {"workable", "careers.x.com", "jobs.y.com", "greenhouse"}


def test_how_did_you_hear_tickbox_list_ticks_linkedin_only():
    from jobai.applier import source_group
    labels = ["Conference", "News Article", "BuiltIn", "YouTube", "LinkedIn", "Indeed", "Other"]
    fields = [{"h": i, "type": "checkbox", "label": l, "required": True} for i, l in enumerate(labels)]
    fields.append({"h": 99, "type": "checkbox", "label": "I agree to the privacy policy", "required": True})
    pick, group = source_group(fields)
    assert pick == 4 and sorted(group) == list(range(7))                  # LinkedIn ticked, the privacy box is not part of the list
    assert source_group(fields[:2]) == (None, [])                           # two boxes are not a source list


def test_marketing_yes_no_questions_are_declined():
    from jobai.answers import build_profile, resolve
    from jobai.config import load_config
    f = {"type": "radio", "label": "I would like to receive updates from a recruiter about this job via SMS.*", "name": "", "options": ["Yes", "No"], "required": True}
    a = resolve(f, build_profile(load_config()))
    assert a and a.value == "No"


def test_fixed_answers_for_relocation_start_and_preference_radios():
    from jobai.answers import build_profile, resolve
    from jobai.config import load_config
    p = build_profile(load_config())
    f = lambda label, opts, t="radio": {"type": t, "label": label, "name": "", "options": opts, "required": True}   # noqa: E731
    assert resolve(f("Do you require relocation for this role?*", ["Yes", "No"]), p).value == "No"
    assert resolve(f("", ["Yes, I consent.", "No, I've updated my preference in the link below."]), p).value.startswith("No")
    assert resolve(f("This role is designed for new graduates or engineers with up to 2 years of experience. Please confirm.", ["Yes", "No"]), p).value == "Yes"
    assert resolve({"type": "text", "label": "If you receive and accept an offer, when would you be able to start?", "name": "", "options": [], "required": True}, p).value == "May 2027"


def test_job_mail_is_filed_into_jobs_folder_and_leaves_inbox(tmp_path):
    from jobai import gmail_sync

    calls = {"create": 0, "batch": []}

    class Exec:
        def __init__(self, v): self.v = v
        def execute(self): return self.v

    class Labels:
        def list(self, userId): return Exec({"labels": [{"id": "INBOX", "name": "INBOX"}]})
        def create(self, userId, body): calls["create"] += 1; return Exec({"id": "Label_J"})

    class Messages:
        def list(self, userId, q, pageToken=None, maxResults=100):
            assert "in:inbox" in q and "-label:Jobs" in q and "greenhouse.io" in q
            return Exec({"messages": [{"id": "m1"}, {"id": "m2"}]})
        def batchModify(self, userId, body): calls["batch"].append(body); return Exec({})

    class Users:
        def labels(self): return Labels()
        def messages(self): return Messages()

    class Svc:
        _jobai_can_modify = True
        def users(self): return Users()

    st = SqliteStore(str(tmp_path / "s.db"))
    out = gmail_sync.file_job_mail(Svc(), st)
    assert out == {"filed": 2} and calls["create"] == 1
    assert calls["batch"][0] == {"ids": ["m1", "m2"], "addLabelIds": ["Label_J"], "removeLabelIds": ["INBOX"]}


def test_read_only_access_is_the_default_and_filing_stays_off_without_an_explicit_opt_in(tmp_path):
    from jobai import gmail_sync

    class Svc:
        _jobai_can_modify = False
        def users(self): raise AssertionError("must not touch Gmail without the modify permission")

    st = SqliteStore(str(tmp_path / "s.db"))
    out = gmail_sync.file_job_mail(Svc(), st)
    assert out["filed"] == 0 and out["disabled"] is True
    assert not [e for e in st.list_events(limit=50) if "filing" in str(e.get("kind", ""))]   # read-only is normal: no nag event


def test_gmail_auth_asks_for_read_only_unless_filing_is_explicitly_allowed():
    import importlib.util
    from pathlib import Path as _P
    spec = importlib.util.spec_from_file_location("gmail_auth_t", _P(__file__).resolve().parents[1] / "scripts" / "gmail_auth.py")
    ga = importlib.util.module_from_spec(spec); spec.loader.exec_module(ga)
    assert ga.scopes_for(["gmail_auth.py", "c.json"]) == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert ga.scopes_for(["gmail_auth.py", "c.json", "--cloud"]) == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert ga.scopes_for(["gmail_auth.py", "c.json", "--allow-filing"]) == ["https://www.googleapis.com/auth/gmail.modify"]
    assert ga.main(["gmail_auth.py", __file__, "--allow-filling"]) == 2          # a mistyped flag never silently falls back to some permission


@pytest.mark.parametrize("scopes,can_modify", [
    (["https://www.googleapis.com/auth/gmail.readonly"], False),
    (None, False),                                                    # a token that names no scope is read-only
    (["https://www.googleapis.com/auth/gmail.modify"], True),         # only a token the user explicitly granted the extra permission
])
def test_only_a_token_granted_the_modify_scope_enables_filing(monkeypatch, scopes, can_modify):
    import json as _json
    from jobai import gmail_sync
    from jobai.config import load_config
    info = {"token": "fake-access", "refresh_token": "fake-refresh", "client_id": "fake.apps.example", "client_secret": "fake-secret"}
    if scopes:
        info["scopes"] = scopes
    monkeypatch.setenv("GMAIL_TOKEN_JSON", _json.dumps(info))
    svc, st = gmail_sync.load_service(load_config())
    assert st["code"] == gmail_sync.GMAIL_OK and svc is not None
    assert svc._jobai_can_modify is can_modify



def test_short_company_names_match_whole_words_only():
    from jobai.confirmation import pick_job
    jobs = [{"id": "1", "company": "Mai", "applied_at": "2026-11-14"}, {"id": "2", "company": "Bolt Example Technologies", "applied_at": "2026-11-14"}]
    m, _ = pick_job(jobs, "no-reply@greenhouse.io", "Security code for your application to Bolt Example Technologies", "Check your email for the code")
    assert m and m["id"] == "2"                                   # "Mai" is not found inside "email"
    assert pick_job(jobs, "hr@mai.test", "Your application", "Thanks from Mai")[0]["id"] == "1"


def test_non_software_engineering_titles_are_excluded_and_repeat_blockers_stop_retrying(tmp_path):
    from jobai.sourcing import title_relevant
    for t in ("Thermal Engineer I", "GNC Performance Engineer I", "Firmware Engineer I", "Propulsion Engineer", "Structural Engineer"):
        assert not title_relevant(t), t
    for t in ("Software Engineer I", "Software Development Engineer in Test", "Machine Learning Engineer, New Grad", "Backend Engineer"):
        assert title_relevant(t), t
    st = SqliteStore(str(tmp_path / "s.db"))
    job = {"id": "b1", "company": "Mossbank Health", "title": "SWE", "ats": "workable", "url": "https://apply.workable.com/mossbank/j/1", "source": "x"}
    for i in range(2):
        improve.record_application(st, {**job, "id": f"b{i}"}, Result("held", "required fields with no safe answer", unanswered=["Upload 3 references"]))
    assert "Mossbank Health" in improve.blocked_companies(st)


def test_capability_agent_separates_can_stretch_cannot():
    from jobai.capability import assess
    sw = {"title": "Software Engineer I", "company": "Acme", "description": "Build Python and SQL APIs with FastAPI and Docker. Requirements: Python, SQL, REST APIs. Bachelor's in Computer Science."}
    assert assess(sw)["verdict"] == "can"
    thermal = {"title": "Thermal Engineer I", "company": "Space Co", "description": "Design thermal systems for rockets. Bachelor's degree in mechanical or aerospace engineering."}
    a = assess(thermal)
    assert a["verdict"] == "cannot" and any("not a software role" in r or "non-computer-science" in r for r in a["cannot"])
    mech_degree = {"title": "Engineer I", "company": "X", "description": "Write Python tooling for lab data. Requires a Bachelor's degree in mechanical engineering."}
    assert assess(mech_degree)["verdict"] == "cannot"
    cs_or_me = {"title": "Software Engineer", "company": "X", "description": "Python APIs and backend services. Bachelor's degree in computer science, mechanical engineering, or a related field."}
    assert assess(cs_or_me)["verdict"] == "can"
    fw = {"title": "Software Engineer", "company": "X", "description": "Write firmware in C for embedded devices and RTOS. Python tooling."}
    assert assess(fw)["verdict"] == "cannot"
    itar = {"title": "Software Engineer I", "company": "X", "description": "Python backend. Must be a U.S. person (ITAR)."}
    assert assess(itar)["verdict"] == "cannot"
    reach = {"title": "Backend Engineer", "company": "X", "description": "Requirements:\n- Strong experience with Go\n- Experience with Kafka\n- Python and SQL\n- Backend APIs and microservices in the cloud"}
    assert assess(reach)["verdict"] == "stretch"


def test_pick_order_is_24h_then_7d_then_older_and_spreads_websites(tmp_path):
    from datetime import date, timedelta
    from jobai.config import load_config
    from jobai.pipeline import pick_candidates, site_key
    st = SqliteStore(str(tmp_path / "s.db"))
    cfg = load_config()
    st.set_setting("strategy", {"max_age_days": 30, "min_match": 0, "company_limit": 9})
    def job(i, ats, host, company, days):
        url = f"https://{host}/j/{i}"
        st.put_job({"id": f"{i:08x}" + "0" * 32, "company": company, "title": "Software Engineer I", "url": url, "apply_url": url, "ats": ats, "status": "Not applied",
                    "has_jd": True, "match": 80, "posted": (date.today() - timedelta(days=days)).isoformat(), "sponsorship": "silent", "attempts": 0,
                    "description": "Python backend APIs and SQL. Bachelor's in Computer Science."})
    job(1, "greenhouse", "boards.greenhouse.io", "A", 0); job(2, "greenhouse", "boards.greenhouse.io", "B", 1)
    job(3, "lever", "jobs.lever.co", "C", 1); job(4, "workable", "apply.workable.com", "D", 5)
    job(5, "greenhouse", "boards.greenhouse.io", "E", 12)
    got = pick_candidates(st, cfg, 10)
    ages = [(date.today() - date.fromisoformat(j["posted"])).days for j in got]
    assert ages == sorted(ages, key=lambda a: 0 if a <= 1 else 1 if a <= 7 else 2)          # tiers never interleave
    assert site_key(got[0]) != site_key(got[1])                                             # first two picks are different websites
