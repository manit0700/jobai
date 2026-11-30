"""Owner approvals for one job (2026-11-24): exact essays and self-identification choices; never reused, never for immigration questions."""
import pytest

from jobai import approvals
from jobai.answers import build_profile, norm_q, resolve
from jobai.config import load_config

Q = "How does this position fit with your goals and what experience should we be aware of?"
TEXT = ("This Junior AI Engineer position aligns with my goal of building practical AI systems that solve real-world problems.\n"
        "One project I’d highlight is TripWeaver.\nI’m excited about the opportunity.")


class Store:
    def __init__(self):
        self.s = {}

    def get_setting(self, k, d=None):
        return self.s.get(k, d)

    def set_setting(self, k, v):
        self.s[k] = v


def prof(store, job_id):
    return build_profile(load_config(), {"_job_id": job_id, "_approved_answers": store.get_setting(approvals.SETTING, {})})


def f(label, type="textarea", options=None):
    return {"label": label, "type": type, "options": options or [], "name": "", "required": True}


def test_an_approved_essay_is_returned_exactly_and_only_for_its_job_and_question():
    st = Store()
    approvals.approve_essay(st, "vx", Q, TEXT, "owner, in chat", "2026-11-24T06:00:00Z")
    a = resolve(f(Q + " *"), prof(st, "vx"))
    assert a.value == TEXT and a.rule == "owner-approved-essay"                       # byte for byte, curly apostrophes and line breaks
    assert resolve(f(Q), prof(st, "another-job")) is None                             # held: never reused for another employer
    assert resolve(f("Why do you want to work here?"), prof(st, "vx")) is None        # a different question on the same job: held
    assert resolve(f(Q), build_profile(load_config())) is None                        # no job id at all: held
    assert st.s[approvals.SETTING]["vx"]["essays"][norm_q(Q)]["text"] == TEXT


def test_an_unapproved_career_goal_essay_stays_held():
    assert resolve(f(Q), prof(Store(), "vx")) is None


def test_immigration_and_self_identification_questions_can_never_be_approved_as_essays():
    st = Store()
    for q in ("Will you now or in the future require sponsorship for employment visa status?", "Are you authorized to work in the U.S.?",
              "Please describe your visa status", "What is your gender?", "Please identify your race"):
        with pytest.raises(ValueError):
            approvals.approve_essay(st, "vx", q, "anything", "owner", "now")
    # even if such an entry were written by hand, it is never used, and the immigration engine still decides
    st.s[approvals.SETTING] = {"vx": {"essays": {norm_q("Will you now or in the future require sponsorship for employment visa status?"): {"text": "No"}}}}
    a = resolve(f("Will you now or in the future require sponsorship for employment visa status?", "radio", ["Yes", "No"]), prof(st, "vx"))
    assert a is not None and a.value == "Yes" and a.rule != "owner-approved-essay"


def test_empty_text_and_unknown_self_id_categories_are_refused():
    st = Store()
    with pytest.raises(ValueError):
        approvals.approve_essay(st, "vx", Q, "   ", "owner", "now")
    with pytest.raises(ValueError):
        approvals.approve_self_id(st, "vx", {"sexual_orientation": "Decline"}, "owner", "now")
    with pytest.raises(ValueError):
        approvals.approve_self_id(st, "", {"gender": "Male"}, "owner", "now")
    assert st.s == {}


def test_self_id_approval_is_stored_for_one_job_and_kept_exactly():
    st = Store()
    answers = {"gender": "Male", "hispanic": "No", "race": "Decline To Self Identify", "veteran": "I am not a protected veteran",
               "disability": "No, I do not have a disability and have not had one in the past"}
    approvals.approve_self_id(st, "vx", answers, "owner, in chat", "2026-11-24T06:00:00Z")
    p = prof(st, "vx")
    assert {c: approvals.self_id_for(p, c) for c in approvals.SELF_ID_CATEGORIES} == answers
    assert all(approvals.self_id_for(prof(st, "other"), c) is None for c in approvals.SELF_ID_CATEGORIES)
    approvals.approve_essay(st, "vx", Q, TEXT, "owner", "now")                       # adding an essay keeps the self-id approval
    assert approvals.self_id_for(prof(st, "vx"), "race") == "Decline To Self Identify"
