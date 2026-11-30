"""The browser side of employer accounts: read an account page, register, log in, follow a VERIFIED verification link, and tie the result to the durable state in accounts.py.

It fills only what an account form needs from the approved profile (the approved application e-mail, the generated password, the applicant's name). It never accepts a site's
terms unless the owner has authorized that exact wording, never solves a CAPTCHA, never enters a one-time code, never starts a password reset, and never tries a failed login again.
The password goes from the credential store to the page and nowhere else: it is not returned, logged, stored in the registry or put in an event."""
from __future__ import annotations

import re

from . import accounts as A
from .credstore import CredentialStore, generate_password

ACCOUNT_FORM_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const labelOf = el => { let t = ''; if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = l.innerText; }
    if (!t) { const l = el.closest('label'); if (l) t = l.innerText; } if (!t) t = el.getAttribute('aria-label') || el.placeholder || el.name || ''; return t.replace(/\s+/g, ' ').trim(); };
  const out = []; let i = 0;
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type) || !vis(el)) continue;
    el.setAttribute('data-jobai-acct', String(i));
    out.push({i, type, label: labelOf(el), name: el.name || '', required: el.required || el.getAttribute('aria-required') === 'true' || /\*/.test(labelOf(el)), checked: !!el.checked});
    i++;
  }
  const buttons = [...document.querySelectorAll('button, input[type=submit], a[role=button]')].filter(vis).map(b => (b.innerText || b.value || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  return {fields: out, buttons, text: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 3000)};
}
"""
SIGNED_IN = re.compile(r"sign out|log out|my applications|my account|welcome back|you are signed in|application (form|questions)", re.I)
BAD_LOGIN = re.compile(r"invalid (e-?mail|credentials|password|username)|incorrect (e-?mail|password|credentials)|wrong (e-?mail|password)|(e-?mail|password) (is )?(incorrect|invalid)|couldn'?t sign you in|authentication failed", re.I)
VERIFIED = re.compile(r"(e-?mail|account) (has been |is |was )?(successfully )?(verified|confirmed|activated)|verification (is )?complete|thank you for (verifying|confirming)", re.I)
TERMS = re.compile(r"terms|privacy|agree|accept|acknowledge|consent|policy", re.I)
MARKETING = re.compile(r"newsletter|marketing|promotion|offers|updates? (about|from)|job alerts?|sms|text messages?|talent community|contact me", re.I)
SUBMIT = re.compile(r"create (an? )?account|sign[- ]?up|register|continue|submit|next", re.I)


def read(page) -> dict:
    d = page.evaluate(ACCOUNT_FORM_JS)
    return {**d, "url": page.url}


def classify(page) -> dict:
    d = read(page)
    return {**A.detect(d["text"], d["fields"], d["url"]), "_form": d}


def _fill(page, f: dict, value: str) -> bool:
    loc = page.locator(f'[data-jobai-acct="{f["i"]}"]')
    try:
        loc.fill(value, timeout=4000)
        return bool(loc.input_value())
    except Exception:  # noqa: BLE001
        return False


def _click_submit(page, d: dict, words: re.Pattern = SUBMIT) -> bool:
    for b in d["buttons"]:
        if words.search(b):
            try:
                page.get_by_role("button", name=b).first.click(timeout=4000)
                return True
            except Exception:  # noqa: BLE001
                try:
                    page.locator(f'input[type=submit][value="{b}"]').first.click(timeout=4000)
                    return True
                except Exception:  # noqa: BLE001
                    continue
    return False


def _after(page, wait_ms: int = 900) -> dict:
    page.wait_for_timeout(wait_ms)
    return classify(page)


def register(page, entry: dict, creds: CredentialStore, profile: dict, consent_ok=lambda label: False, accept_terms: bool = False) -> dict:
    """Fill and submit ONE registration form. Returns {'outcome': ..., ...} with no secret in it. Outcomes: verification_pending, ready, account_exists, captcha, mfa, consent_needed,
    unanswered_required, not_registration_page, submit_not_found, unknown."""
    c = classify(page)
    d = c["_form"]
    if c["page"] == "captcha" or c["signals"]["captcha"]:
        return {"outcome": "captcha", "needs_human": True}
    if c["page"] != "registration":
        return {"outcome": "not_registration_page", "page": c["page"]}
    pw = creds.get(entry["secret_ref"])
    fresh = pw is None
    if fresh:
        pw = generate_password()
        creds.put(entry["secret_ref"], pw)                           # stored BEFORE the form is submitted: a crash after the click still leaves the password
    names = {"first": profile.get("first_name", ""), "last": profile.get("last_name", ""), "full": profile.get("full_name", "")}
    missing, consent_labels, plan = [], [], []
    for f in d["fields"]:
        lab = f"{f['label']} {f['name']}".lower()
        if f["type"] == "password":
            plan.append((f, pw.reveal()))
        elif f["type"] == "email" or re.search(r"e-?mail|username", lab):
            plan.append((f, entry["email"]))                          # the approved application address, exactly
        elif f["type"] == "checkbox":
            if MARKETING.search(lab):
                continue                                              # marketing and alerts stay unchecked
            if TERMS.search(lab):
                if accept_terms and consent_ok(f["label"]):
                    plan.append((f, True))
                else:
                    consent_labels.append(f["label"])
        elif re.search(r"first|given", lab):
            plan.append((f, names["first"]))
        elif re.search(r"last|sur|family", lab):
            plan.append((f, names["last"]))
        elif re.search(r"full name|^name\b|your name", lab):
            plan.append((f, names["full"]))
        elif f["required"]:
            missing.append(f["label"])
    if consent_labels:
        return {"outcome": "consent_needed", "labels": consent_labels, "needs_human": True}
    if missing:
        return {"outcome": "unanswered_required", "labels": missing, "needs_human": True}
    for f, v in plan:
        if v is True:
            page.locator(f'[data-jobai-acct="{f["i"]}"]').check()
        elif not _fill(page, f, v):
            return {"outcome": "unknown", "why": f"the field {f['label'][:40]!r} did not take its value"}
    if not _click_submit(page, d):
        return {"outcome": "submit_not_found"}
    r = _after(page)
    t = r["_form"]["text"]
    if r["page"] == "captcha":
        return {"outcome": "captcha", "needs_human": True, "after_submit": True}
    if r["page"] == "account_exists":
        return {"outcome": "account_exists"}
    if r["page"] == "mfa":
        return {"outcome": "mfa", "needs_human": True}
    if r["page"] == "verification_pending":
        return {"outcome": "verification_pending"}
    if SIGNED_IN.search(t):
        return {"outcome": "ready"}
    return {"outcome": "unknown", "why": "the page after the registration was not recognised"}


def login(page, entry: dict, creds: CredentialStore) -> dict:
    """One login attempt. Outcomes: ok, failed, no_credential, mfa, captcha, not_login_page, submit_not_found."""
    c = classify(page)
    d = c["_form"]
    if c["page"] == "captcha":
        return {"outcome": "captcha", "needs_human": True}
    if c["page"] != "login":
        return {"outcome": "not_login_page", "page": c["page"]}
    pw = creds.get(entry["secret_ref"])
    if pw is None:
        return {"outcome": "no_credential", "needs_human": True}
    for f in d["fields"]:
        lab = f"{f['label']} {f['name']}".lower()
        if f["type"] == "password":
            _fill(page, f, pw.reveal())
        elif f["type"] == "email" or re.search(r"e-?mail|username", lab):
            _fill(page, f, entry["email"])
    if not _click_submit(page, d, re.compile(r"sign[- ]?in|log[- ]?in|continue|submit|next", re.I)):
        return {"outcome": "submit_not_found"}
    r = _after(page)
    t = r["_form"]["text"]
    if r["page"] == "captcha":
        return {"outcome": "captcha", "needs_human": True}
    if r["page"] == "mfa":
        return {"outcome": "mfa", "needs_human": True}
    if BAD_LOGIN.search(t):
        return {"outcome": "failed"}
    if SIGNED_IN.search(t) or r["page"] == "none":
        return {"outcome": "ok"}
    return {"outcome": "failed" if r["page"] == "login" else "ok"}


def follow_verification(page, link: str) -> dict:
    """Open a link that accounts.match_verification_email already approved, once. Never called with anything else."""
    page.goto(link, wait_until="domcontentloaded", timeout=20000)
    t = read(page)["text"]
    c = A.detect(t, [], page.url)
    if c["page"] == "captcha" or c["page"] == "mfa":
        return {"outcome": c["page"], "needs_human": True}
    return {"outcome": "verified" if VERIFIED.search(t) else "unconfirmed"}


# --- the durable workflow ---------------------------------------------------------------------------------------------------------------------------------
def step(store, cfg, creds: CredentialStore, page, *, job_id: str, employer: str, profile: dict, consent_ok=lambda label: False, now=None) -> dict:
    """One pass over whatever account page the application reached. Safe to call again after a crash or on the next run: state is in the registry, so it never creates a second
    account and never repeats a failed login."""
    c = classify(page)
    if c["page"] == "none":
        return {"handled": False, "page": "none"}
    e = A.ensure(store, cfg, employer, c["ats"], c["host"], job_id)
    key = e["key"]
    e = A.registry(store)[key]
    if c["page"] == "captcha":
        A.mark_needs(store, key, "a CAPTCHA is on the account page: it needs you; nothing was attempted")
        return {"handled": True, "key": key, "outcome": "captcha", "needs_human": True}
    if c["page"] == "mfa" or c["signals"]["mfa"] and c["page"] != "registration":
        A.mark_needs(store, key, "the site wants a one-time code or other security step: it needs you", A.MFA_REQUIRED if A.MFA_REQUIRED in A.NEXT[e["state"]] else None)
        return {"handled": True, "key": key, "outcome": "mfa", "needs_human": True}
    if c["page"] == "verification_pending":
        if e["state"] == A.CREATION_STARTED:
            A.transition(store, key, A.VERIFICATION_PENDING, "system", "the site says a verification email was sent", verification_status="pending")
        return {"handled": True, "key": key, "outcome": "verification_pending"}
    if c["page"] == "account_exists":
        A.mark_needs(store, key, "an account with the application email already exists here: save its password with `python -m jobai.cli account-credential`; no reset is started without your approval")
        A._save(store, key, {**A.registry(store)[key], "registration_status": "existing"})
        return {"handled": True, "key": key, "outcome": "account_exists", "needs_human": True}
    if c["page"] == "login":
        if not A.login_allowed(e):
            reason = ("no credential is saved for this employer: save it with `python -m jobai.cli account-credential`" if not e.get("credential_saved") else
                      f"{e['failed_logins']} login(s) already failed; no further attempt until you update the credential, and no password reset is started without your approval")
            A.mark_needs(store, key, reason)
            return {"handled": True, "key": key, "outcome": "login_not_attempted", "needs_human": True, "why": reason}
        r = login(page, e, creds)
        if r["outcome"] == "ok":
            A.login_result(store, key, True)
        elif r["outcome"] == "failed":
            A.login_result(store, key, False)
        elif r.get("needs_human"):
            A.mark_needs(store, key, f"login needs you ({r['outcome']})")
        return {"handled": True, "key": key, **r}
    # registration page
    if e["registration_status"] != "not_started" or e["state"] != A.ACCOUNT_REQUIRED:
        return {"handled": True, "key": key, "outcome": "account_already_started", "state": e["state"], "needs_human": e["state"] in (A.LOGIN_FAILED, A.MFA_REQUIRED)}
    ok, why = A.may_create(store, employer, c["ats"], now)
    if not ok:
        A.mark_needs(store, key, why)
        return {"handled": True, "key": key, "outcome": "creation_not_permitted", "needs_human": True, "why": why}
    A.begin_creation(store, key)
    e = A.registry(store)[key]
    r = register(page, e, creds, profile, consent_ok, accept_terms=A.policy(store)["accept_terms"])
    out = r["outcome"]
    if out in ("captcha", "consent_needed", "unanswered_required", "not_registration_page", "submit_not_found", "unknown", "mfa") and not r.get("after_submit") or out == "mfa":
        pending = out in ("mfa",)
        A.transition(store, key, A.MFA_REQUIRED if pending else A.ACCOUNT_REQUIRED, "system", f"registration not submitted: {out}", needs_owner_action=f"registration needs you ({out})",
                     **({} if pending else {"registration_status": "not_started"}))
    elif out == "verification_pending":
        A.transition(store, key, A.VERIFICATION_PENDING, "system", "registration submitted; verification email expected", registration_status="complete", verification_status="pending",
                     credential_saved=True)
    elif out == "ready":
        A.transition(store, key, A.ACCOUNT_READY, "system", "registered and signed in", registration_status="complete", verification_status="not_required", credential_saved=True,
                     last_login_at=A.now_iso())
    elif out == "account_exists":
        A.transition(store, key, A.ACCOUNT_REQUIRED, "system", "an account already exists", registration_status="existing", credential_saved=False,
                     needs_owner_action="an account with the application email already exists: save its password, or reset it with your approval")
        creds.delete(e["secret_ref"])                                 # the generated password belongs to no account: discard it
    else:                                                             # the click may have created the account: never try again, wait for the mailbox or the owner
        A.transition(store, key, A.VERIFICATION_PENDING, "system", f"registration submitted, outcome unclear ({out})", registration_status="complete", verification_status="pending",
                     credential_saved=True, creation_outcome_unknown=True, needs_owner_action="check the application mailbox; no second account will be created")
    return {"handled": True, "key": key, **{k: v for k, v in r.items() if k != "labels"}, "labels": r.get("labels")}


def process_verification(store, creds: CredentialStore, page, key: str, messages: list[dict], now=None) -> dict:
    """Act on the first message that matches THIS registration. Everything else is ignored. A one-time code message escalates to the owner."""
    e = A.registry(store)[key]
    if e["state"] != A.VERIFICATION_PENDING:
        return {"acted": False, "why": f"the account is {e['state']}"}
    rejected = []
    for m in messages:
        r = A.match_verification_email(m, e, now)
        if r["kind"] == "mfa_code":
            A.mark_needs(store, key, "a one-time code was emailed: it needs you", A.MFA_REQUIRED)
            return {"acted": True, "outcome": "mfa", "needs_human": True}
        if r["ok"]:
            res = follow_verification(page, r["link"])
            if res["outcome"] == "verified":
                A.transition(store, key, A.ACCOUNT_READY, "system", "verification link followed", verification_status="complete", needs_owner_action=None, creation_outcome_unknown=False)
            elif res.get("needs_human"):
                A.mark_needs(store, key, f"verification needs you ({res['outcome']})", A.MFA_REQUIRED)
            return {"acted": True, **res}
        rejected.append(r["reasons"][:2])
    return {"acted": False, "why": "no message matched this registration", "rejected": len(rejected)}
