from jobai import sponsorship as sp
from jobai.store import SqliteStore, job_id_for


def J(desc="", **kw):
    return {"title": "Software Engineer I", "company": "Acme", "description": desc, **kw}


def test_unknown_baseline():
    a = sp.assess(J("Build things."))
    assert (a["status"], a["score"], a["opt_ok"], a["h1b"]) == ("unknown", 40, "unknown", "unknown")


def test_confirmed_phrases():
    for t in ["We will sponsor H-1B visas.", "Visa sponsorship available for this role.", "STEM OPT candidates welcome.",
              "CPT and OPT accepted.", "F-1 students are encouraged to apply.", "International students are welcome.",
              "We sponsor qualified candidates."]:
        a = sp.assess(J(t))
        assert a["status"] == "confirmed", t
        assert a["score"] >= 80 and a["evidence"]


def test_opt_phrase_gives_opt_yes_and_lowercase_opt_ignored():
    assert sp.assess(J("Open to STEM OPT students."))["opt_ok"] == "yes"
    assert sp.assess(J("You may opt in to our plan."))["status"] == "unknown"


def test_denied_phrases():
    for t in ["We will not sponsor visas.", "No sponsorship available.", "Must be authorized to work in the US without sponsorship.",
              "We are unable to sponsor.", "Does not provide visa sponsorship."]:
        a = sp.assess(J(t))
        assert a["status"] == "denied", t
        assert a["h1b"] == "no" and a["score"] <= 5


def test_authorized_to_work_alone_is_not_denial():
    a = sp.assess(J("Candidates must be authorized to work in the United States."))
    assert a["status"] == "unknown"
    assert any("OPT counts as work authorization" in c for c in a["cautions"])


def test_history_only_caps_at_likely_75():
    a = sp.assess(J("Build things.", h1b_approvals=5000))
    assert a["status"] == "likely" and a["score"] == 70 <= sp.HISTORY_CAP
    assert any("not a guarantee" in c for c in a["cautions"])
    tiers = [sp.assess(J(h1b_approvals=n))["score"] for n in (0, 1, 10, 100, 500)]
    assert tiers == [40, 45, 52, 62, 70]
    assert sp.assess(J(h1b_approvals=3))["status"] == "unknown"


def test_denied_beats_history_and_confirmed_text():
    a = sp.assess(J("We do not sponsor visas.", h1b_approvals=900))
    assert a["status"] == "denied" and any("denial beats history" in c for c in a["cautions"])
    b = sp.assess(J("We sponsor H-1B for some roles but this role will not sponsor.", h1b_approvals=900))
    assert b["status"] == "denied"


def test_no_opt_is_stronger_denial():
    a = sp.assess(J("We cannot accept CPT or OPT. No OPT."))
    assert a["status"] == "denied" and a["opt_ok"] == "no"


def test_restricted():
    for t in ["U.S. citizenship required.", "Active security clearance needed.", "Subject to ITAR."]:
        a = sp.assess(J(t, h1b_approvals=800))
        assert a["status"] == "restricted" and a["score"] == 0 and a["opt_ok"] == "no"
    assert sp.assess(J("No security clearance required."))["status"] == "unknown"
    assert sp.assess(J("Hi", company="Lockheed Martin"))["status"] == "restricted"


def test_hints():
    assert sp.assess(J(sponsorship_hint="Offers Sponsorship"))["status"] == "confirmed"
    assert sp.assess(J(sponsorship_hint="Does Not Offer Sponsorship"))["status"] == "denied"
    assert sp.assess(J(sponsorship_hint="U.S. Citizenship is Required"))["status"] == "restricted"
    assert sp.assess(J(sponsorship="explicit"))["status"] == "confirmed"
    assert sp.assess(J(sponsorship="denied"))["status"] == "denied"
    assert sp.assess(J(sponsorship="silent"))["status"] == "unknown"


def test_staffing_flagged():
    a = sp.assess(J(company="Infosys Limited"))
    assert a["status"] == "likely" and a["score"] == 55
    assert any("contract roles" in c for c in a["cautions"])


def test_explain_wording():
    c = sp.explain(sp.assess(J("We support OPT and H-1B sponsorship.")))
    assert c.startswith("Confirmed: posting says it supports") and "Evidence:" in c
    l = sp.explain(sp.assess(J(h1b_approvals=412)))
    assert "412 H-1B approvals" in l and "history is not a guarantee" in l
    assert sp.explain(sp.assess(J("no sponsorship"))).startswith("Denied")
    assert sp.explain(sp.assess(J())).startswith("Unknown")


def test_rank_key_orders():
    jobs = [J(h1b_approvals=0), J("We sponsor H-1B."), J(h1b_approvals=300), J("No sponsorship."), J("We sponsor H-1B.", h1b_approvals=900)]
    order = [sp.assess(j)["status"] for j in sorted(jobs, key=sp.rank_key)]
    assert order == ["confirmed", "confirmed", "likely", "unknown", "denied"]
    assert sorted(jobs, key=sp.rank_key)[0]["h1b_approvals"] == 900


def _seed(store, name, status, desc, **kw):
    j = {"id": job_id_for(f"https://x.test/{name}"), "status": status, "title": name, "company": "Acme", "description": desc, **kw}
    store.put_job(j)
    return j["id"]


def test_annotate(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    ok = _seed(s, "ok", "Not applied", "We sponsor H-1B.")
    bad = _seed(s, "bad", "Not applied", "We will not sponsor.")
    cit = _seed(s, "cit", "Not applied", "U.S. citizens only. U.S. citizenship required.")
    held = _seed(s, "held", "Held", "No sponsorship.")
    applied = _seed(s, "applied", "Applied", "No sponsorship.")
    r = sp.annotate(s)
    assert r["updated"] == 4 and r["skipped"] == 2 and r["denied"] == 2 and r["restricted"] == 1 and r["confirmed"] == 1
    assert s.get_job(ok)["status"] == "Not applied" and s.get_job(ok)["sponsorship_intel"]["status"] == "confirmed"
    assert s.get_job(bad)["status"] == "Skipped" and s.get_job(bad)["skip_reasons"]
    assert s.get_job(cit)["status"] == "Skipped"
    assert s.get_job(held)["status"] == "Held" and s.get_job(held)["sponsorship_intel"]["status"] == "denied"
    assert "sponsorship_intel" not in s.get_job(applied) and s.get_job(applied)["status"] == "Applied"
    assert any(e.get("agent") == "Sponsorship agent" for e in s.list_events())
    assert sp.annotate(s)["updated"] == 0                      # idempotent
    sm = sp.summary(s)
    assert sm["total"] == 4 and sm["status"]["denied"] == 2 and sm["h1b"]["yes"] == 1


def test_annotate_refreshes_when_description_changes_and_respects_max(tmp_path):
    s = SqliteStore(str(tmp_path / "s.db"))
    a = _seed(s, "a", "Resume Ready", "Build things.")
    _seed(s, "b", "Resume Ready", "More things.")
    assert sp.annotate(s, max_updates=1)["updated"] == 1
    assert sp.annotate(s)["updated"] == 1
    from jobai.store import update_job
    update_job(s, a, description="We sponsor H-1B.")
    assert sp.annotate(s)["updated"] == 1
    assert s.get_job(a)["sponsorship_intel"]["status"] == "confirmed"
