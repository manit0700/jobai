"""Which email-verification steps JobAI may complete by itself (owner's email-verification plan, 2026-11-25, Phase 2).

classify() answers one question for one verification step: AUTOMATABLE, OWNER_STEP or NEVER. It decides nothing else and acts on nothing.

  AUTOMATABLE  only an account e-mail-ownership LINK (Workday, iCIMS, Taleo, ...) for an account the owner approved, and reading a receipt.
  OWNER_STEP   a one-time code of any kind (Greenhouse uses its application code to check that a person is applying; login/MFA codes
               are security steps on the owner's account), and anything not recognised. The default.
  NEVER        CAPTCHA and bot-check widgets, and any step whose own wording says it needs a person (it is not passed even by the owner's
               agent; the owner completes it, or it is not done).

The rules read the step's own words first: a page or message that asks for a human beats every other rule."""
from __future__ import annotations

import re

AUTOMATABLE, OWNER_STEP, NEVER = "AUTOMATABLE", "OWNER_STEP", "NEVER"
KINDS = ("account_link", "application_code", "login_code", "sms_code", "receipt", "challenge", "unknown")

HUMAN_WORDS = re.compile(r"not a (ro)?bot|are you (a )?human|confirm (that )?you('| a)re (a )?(human|person|real)|human verification|verify (that )?you('| a)re human|"
                         r"captcha|recaptcha|hcaptcha|turnstile|cloudflare challenge|datadome|press (and|&) hold|security check to continue|"
                         r"unusual (traffic|activity)", re.I)
CODE_WORDS = re.compile(r"security code|verification code|one[- ]time (pass)?code|passcode|\bOTP\b|enter the code|code (we )?(sent|emailed)", re.I)
CHALLENGE_DOMAINS = ("captcha-delivery.com", "datadome.co", "hcaptcha.com", "recaptcha.net", "challenges.cloudflare.com", "arkoselabs.com", "funcaptcha.com")
ACCOUNT_LINK_ATS = {"workday", "icims", "taleo", "oracle", "successfactors", "avature", "jazzhr", "smartrecruiters", "lever", "ashby"}


def classify(kind: str, ats: str = "", text: str = "", links: list[str] | None = None, account_approved: bool = False) -> dict:
    """{verdict, kind, reasons}. `text` is the step's own wording (page text or e-mail subject + body); `links` the e-mail's links."""
    k = kind if kind in KINDS else "unknown"
    blob = str(text or "")
    if HUMAN_WORDS.search(blob) or any(any(d in str(u).lower() for d in CHALLENGE_DOMAINS) for u in (links or [])):
        return {"verdict": NEVER, "kind": "challenge", "reasons": ["the step itself asks for a person (CAPTCHA, bot check or human verification)"]}
    if k == "challenge":
        return {"verdict": NEVER, "kind": k, "reasons": ["a bot check is never passed by JobAI"]}
    if k == "receipt":
        return {"verdict": AUTOMATABLE, "kind": k, "reasons": ["reading a receipt changes nothing at the employer"]}
    if k in ("application_code", "login_code", "sms_code") or (k == "account_link" and CODE_WORDS.search(blob) and not links):
        why = {"application_code": "an emailed application code is a human step (Greenhouse uses it to check that a person is applying)",
               "login_code": "a sign-in code is a security step on the owner's account",
               "sms_code": "a text-message code is a security step on the owner's phone"}.get(k, "the message carries a code, not a link")
        return {"verdict": OWNER_STEP, "kind": k if k != "account_link" else "login_code", "reasons": [why]}
    if k == "account_link":
        reasons = []
        if not account_approved:
            reasons.append("the owner has not approved an account with this employer")
        if str(ats or "").lower() not in ACCOUNT_LINK_ATS:
            reasons.append(f"account links from '{ats or 'unknown'}' are not on the approved list")
        if not links:
            reasons.append("the message has no link")
        if reasons:
            return {"verdict": OWNER_STEP, "kind": k, "reasons": reasons}
        return {"verdict": AUTOMATABLE, "kind": k, "reasons": ["an e-mail-ownership link for an account the owner approved"]}
    return {"verdict": OWNER_STEP, "kind": k, "reasons": ["not a recognised automatable step: left for the owner"]}


def kind_of_page(text: str) -> str:
    """What a page shown after Submit is asking for, from its own words."""
    if HUMAN_WORDS.search(text or ""):
        return "challenge"
    if CODE_WORDS.search(text or ""):
        return "application_code"
    return "unknown"
