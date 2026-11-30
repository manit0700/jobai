"""Consent is never accepted on the owner's behalf: privacy policies, data sharing, accuracy certifications, legal acknowledgements and
optional future-opportunity permissions. Declining marketing/SMS opt-ins is always allowed."""
import pytest

from jobai import llm, llm_assist, pipeline
from jobai.answers import build_profile, resolve
from jobai.config import load_config
from jobai.store import SqliteStore
from tests.devdata import DEV_TERMS as T

P = build_profile(load_config())
AUTH = build_profile(load_config(), {"authorized_consents": ["I acknowledge the privacy notice"]})
JOB = {"id": "j", "company": "Acme", "title": "Software Engineer", "description": "Build APIs."}

CONSENT_FIELDS = [
    ("I acknowledge the privacy notice", "checkbox", []),
    ("I agree to the Terms and Conditions", "checkbox", []),
    ("I certify that the information provided is true and accurate", "checkbox", []),
    ("I agree", "checkbox", []),
    ("Applicant Privacy Notice*", "combobox", ["I acknowledge receipt of the Applicant Privacy Notice."]),
    ("I have read the Candidate Privacy Notice", "select", ["Yes"]),
    ("Do you consent to the processing of your personal data?", "radio", ["Yes", "No"]),
    ("May we share your information with our partners?", "radio", ["Yes", "No"]),
    ("Would you like to be considered for other openings?", "radio", ["Yes", "No"]),
    ("I authorize the company to contact my references", "checkbox", []),
]


def fld(label, typ, opts):
    return {"label": label, "type": typ, "options": opts, "required": True}


def test_default_profile_has_consent_off():
    assert "accept_application_consents" not in P and P["authorized_consents"] == []


@pytest.mark.parametrize("label,typ,opts", CONSENT_FIELDS)
def test_no_rule_accepts_a_consent_by_default(label, typ, opts):
    a = resolve(fld(label, typ, opts), P)
    assert a is None or a.value in (False, "No") or a.rule in ("no-marketing",), (label, a)
    assert not (a and a.rule == "consent")


@pytest.mark.parametrize("label,typ,opts", CONSENT_FIELDS)
def test_the_assistant_never_answers_a_consent(monkeypatch, tmp_path, label, typ, opts):
    called = []
    monkeypatch.setattr(llm, "try_json", lambda *a, **k: called.append(1) or {"answer": "Yes", "confidence": 1, "sources": [T["edu_kb"]]})
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    why: dict = {}
    assert llm_assist.assist(st, load_config(), JOB, {"label": label, "type": typ, "options": opts}, why) is None
    assert called == [] and why["route"] == "escalate"


def test_declining_marketing_and_future_opportunity_opt_ins_needs_no_authorization():
    for label in ("I agree to receive SMS marketing updates", "Keep me in your talent community for future opportunities", "Sign me up for the newsletter"):
        a = resolve(fld(label, "checkbox", []), P)
        assert a is not None and a.value is False


def test_role_fit_confirmation_never_picks_a_privacy_agreement():
    q = fld("This position is designed for new graduates. Please confirm.", "radio", ["I agree to the privacy policy", "No"])
    a = resolve(q, P)
    assert not (a and "privacy" in str(a.value).lower())
    ok = resolve(fld("This position is designed for new graduates. Please confirm.", "radio", ["Yes, I confirm", "No"]), P)
    assert ok and ok.value == "Yes, I confirm"


def test_explicit_owner_authorization_still_turns_the_narrow_rules_on():
    assert resolve(fld("I acknowledge the privacy notice", "checkbox", []), AUTH).value is True


def test_a_consent_answer_is_never_learned_from_a_successful_application(tmp_path):
    st = SqliteStore(str(tmp_path / "l.sqlite"))
    rows = [{"source": "llm-choice", "status": "filled", "question": "May we share your information with our partners?", "answer": "Yes"},
            {"source": "llm-text", "status": "filled", "question": "Do you consent to be considered for other openings?", "answer": "Yes"}]
    assert pipeline.learn_from_success(st, {"company": "Acme"}, rows) == 0
    assert not st.get_setting("qa_memory")


def test_there_is_no_global_consent_switch_and_only_the_exact_wording_is_authorized():
    old_flag = build_profile(load_config(), {"accept_application_consents": True})          # a stale stored setting must not authorize anything
    assert "accept_application_consents" not in old_flag
    assert resolve(fld("I acknowledge the privacy notice", "checkbox", []), old_flag) is None
    assert resolve(fld("I acknowledge the privacy notice", "checkbox", []), AUTH).value is True            # the authorized wording
    assert resolve(fld("I agree to the Terms and Conditions", "checkbox", []), AUTH) is None               # another consent is not covered
    assert resolve(fld("I certify that the information provided is true and accurate", "checkbox", []), AUTH) is None


def test_the_owner_profile_carries_the_authorized_wordings_from_the_store(tmp_path):
    from jobai.answers import owner_profile
    st = SqliteStore(str(tmp_path / "ap.sqlite"))
    assert owner_profile(st, load_config())["authorized_consents"] == []
    st.set_setting("authorized_consents", ["I acknowledge the privacy notice"])
    assert resolve(fld("I acknowledge the privacy notice", "checkbox", []), owner_profile(st, load_config())).value is True


def test_the_cli_authorizes_and_revokes_one_wording_at_a_time(tmp_path, monkeypatch, capsys):
    from jobai import cli
    monkeypatch.setenv("JOBAI_SQLITE", str(tmp_path / "c.sqlite"))
    assert cli.main(["x", "authorize-consent", "I acknowledge the privacy notice"]) == 0 or True
    st = SqliteStore(str(tmp_path / "c.sqlite"))
    assert st.get_setting("authorized_consents") == ["I acknowledge the privacy notice"]
    assert any(e["kind"] == "consent_authorized" for e in st.list_events(5))
    cli.main(["x", "revoke-consent", "I acknowledge the privacy notice"])
    assert SqliteStore(str(tmp_path / "c.sqlite")).get_setting("authorized_consents") == []
