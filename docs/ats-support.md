# ATS support matrix

What JobAI's form engine does on each applicant tracking system (ATS), and how sure we are of it. Last audited 2026-11-27 on branch `wd/d3-ats`;
LinkedIn Easy Apply and the SmartRecruiters policy updated 2026-11-28; LinkedIn's first confirmed live submission recorded 2026-11-29.

**Only LinkedIn Easy Apply has been exercised on a live site: one owner-approved real submission, confirmed (see below). Nothing else here has
been validated against live sites.** Every test runs a local browser (Playwright) on pages served from memory, with all other network requests blocked. A passing test shows the engine handles that page structure. It does not show that the live site still uses that structure. The production counts below are history recorded in `JOB_AI_ARCHITECTURE.md` (2026-11-18). They are not new measurements.

## What each status means

| Status | Meaning |
|---|---|
| **1 Implemented and tested** | Code handles the ATS's known structure, and local tests on fixture pages pass for both the success path and the hold paths. Fixtures are fictional pages (invented employers, jobs and ids) modeled on the ATS's markup, or synthetic pages that follow its documented structure. |
| **2 Implemented but unverified** | Code exists and should handle the ATS, but no test exercises that ATS's own structure. |
| **3 Partially implemented** | Some of the flow is handled and tested (usually detecting a wall and holding the job cleanly), but the application itself cannot be completed automatically. This is often deliberate. |
| **4 Missing** | No handling beyond the generic engine, and the generic engine gets it wrong (for example, it blames the engine for a page that actually needs a person). |

A hold is never a failure. When the engine meets a login, an account wall, a CAPTCHA, bot protection or an emailed code, it stops before filling anything else, records a hold code (`formdiag.py`), and the owner finishes the application. Nothing is bypassed.

## Matrix

| ATS | Status | Adapter (`src/jobai/ats.py`) | What happens | Recorded production history |
|---|---|---|---|---|
| Greenhouse | **1** | `greenhouse` (line 138) | Fills the form: react-select dropdowns, resume upload, EEO block left blank without the owner's approval. An emailed security code after submit becomes an `EMAIL_CODE_REQUIRED` hold. Company career pages carrying `gh_jid` are switched to the verified Greenhouse form (`apply_url.py`). | 59 attempts, 31 confirmed |
| Ashby | **1** | `ashby` (line 140) | Fills the single-page form. Yes/No questions drawn as button pairs are pressed and read back. Required fields are read from Ashby's CSS asterisk class. A "thank you" counts as a confirmation only once the form is gone. | 27 attempts, 4 confirmed (low rate, not yet investigated) |
| Lever | **1** (synthetic layout only) | `lever` (line 139) | Fills `urls[...]` fields and **`cards[...]` custom questions**. A card counts as required when its answer box has the `required-field` class or its question ends in Lever's ✱ (U+2731), even with no `required` attribute. Unknown required cards hold the job with the question named. An hCaptcha challenge is reported as `CAPTCHA_PRESENT`. | 6 attempts, 1 confirmed |
| Workday | **3** (holds only, by design) | `workday` (`AccountWall`, line 147) | Every employer has its own Workday candidate account. The posting's Apply link is followed. The start dialog (Autofill with Resume / Apply Manually / Use My Last Application), Create Account and Sign In pages all become a clean `AUTH_REQUIRED` hold. No account path is ever chosen. A sign-in that appears between steps also holds. A form that is already open (from the owner's own saved session) is passed to the generic engine, which has never been tested on Workday's logged-in multi-step flow. | 0 (account sites are never auto-applied; they go to the manual queue) |
| iCIMS | **3** (holds only, by design) | `icims` (`AccountWall`, line 151) | The posting is drawn inside `icims_content_iframe`. The "Apply for this job online" link inside that iframe is now found and followed. The email-first candidate login becomes an `AUTH_REQUIRED` hold, and the email box is never typed into. The post-login profile form is not implemented. | 0 (account site, manual queue) |
| LinkedIn Easy Apply | **1**, plus **one confirmed live submission** (2026-11-29) | `linkedin.py` (own engine, not `ats.py`) | Runs in the owner's own signed-in browser profile on the Mac, visible window. Walks every step of the Easy Apply dialog: contact details, resume upload (file hash read back), work experience and education entries (LinkedIn's pre-filled entries are kept only when they match `profile.yml`), screening questions (immigration questions through the immigration engine and the owner's rules), review. Stops before Submit unless one job is approved (see below). Security checks, sign-in walls and unknown required questions hold the job. | One owner-approved real submission (2026-11-29), confirmed by LinkedIn's job-page status and the owner. Live dry runs 2026-11-28/29. |
| SmartRecruiters | **3** (blocked; **manual-only**) | `smartrecruiters` (`BotWalled`, line 144) | **Owner decision 2026-11-28: manual-only.** It is in `sourcing.MANUAL_ATS`, never `AUTO_ATS`: never picked for an automatic application, never a pilot platform, and BLOCKED (`MANUAL_ONLY`) in the local queue, so local-prepare and local-submit refuse it. `pipeline.queue_manual` tailors a resume and lists it for the owner to apply by hand. When a form is opened anyway (preflight), the posting's "I'm interested" link is followed to `oneclick-ui`, which sits behind DataDome bot protection. A visible DataDome challenge, or a blank `oneclick-ui` page that loaded a DataDome or other challenge script, becomes a `BOT_PROTECTION` hold. A blank page with no challenge sign stays an engine-side `FORM_NEVER_RENDERED`, so the site is never blamed without evidence. Filling the form itself is tested only on a synthetic web-component page. | Every attempt met DataDome |
| Workable (reference) | 1 for filling; submit unconfirmed | `workable` (line 141) | The form at `/apply` is filled (ARIA radio groups). No submit has ever been confirmed (blocker B-5; a Turnstile widget is suspected). **Sourcing stays disabled by the owner** (HTTP 429 from the board API; owner decision). This audit did not change it. | 21 attempts, 0 confirmed |

## Evidence by ATS

### Greenhouse: 1
- Code: generic engine (`formnav.open_application`, `applier_form.fill_form`, `applier_fields._fill_combobox`); `applier._settle_uploads` waits for background uploads; `applier.CODE_RX` plus `_wait_for_owner_code` handle the emailed-code step; `apply_url.resolve`/`verify` (exact job id and company match).
- Tests: `tests/test_ats_matrix.py`: `test_a_supported_layout_is_prepared_and_qa_checked_but_never_submitted[greenhouse]`, `test_greenhouse_fills_the_combobox_and_upload_and_leaves_the_eeo_block_blank_without_an_approval`, `test_greenhouse_security_code_after_submit_holds_and_no_code_is_ever_typed`, `test_the_country_dropdown_showing_only_the_dial_code_counts_as_set`, plus the race/Hispanic read-back cases; `tests/test_applier.py` (the fake Greenhouse-style site in `tests/fake_ats.py`); `tests/test_apply_upgrade.py` (resolver); `tests/test_form_recovery.py::test_the_engine_waits_for_a_background_file_upload_before_submitting`.
- Gaps: no Greenhouse multi-step fixture; no captured live Greenhouse page.

### Ashby: 1
- Code: `formjs.EXTRACT_JS` yes/no button pairs (`button[aria-pressed]`, line 138), CSS-asterisk required detection (`markedRequired`), and the "Search schools..." field kept as a real field; `applier_fields._choose` read-back.
- Tests: `tests/fixtures/forms/ashby_application.html` (a fictional page modeled on the platform's markup) in `tests/test_form_recovery.py`: `test_ashby_yes_no_buttons_become_answerable_fields`, `test_ashby_required_is_read_from_the_css_asterisk_class_and_radio_groups_get_their_question`, `test_ashby_school_field_is_not_mistaken_for_a_site_search_box`, `test_yes_no_buttons_are_pressed_and_confirmed`. In `tests/test_ats_matrix.py`: `test_ashby_yes_no_pairs_are_pressed_with_the_owners_answers`, `test_ashby_confirmation_with_the_form_gone_is_submitted_with_evidence`, `test_ashby_thank_you_text_over_a_form_that_is_still_there_is_not_a_confirmation`.
- Gaps: the 4-of-27 confirmation rate has not been diagnosed. That needs captures of the server's answer after submit, which are not available locally.

### Lever: 1 on the synthetic layout (was 2)
- Before this audit, the adapter notes claimed `cards[...]` support, but no test exercised a card. Required detection also missed cards without a `required` attribute, because Lever marks them with a ✱ and a `required-field` box. An unanswered required card was therefore treated as optional, and neither the fill step nor the live required-field check (`validate`) named it.
- Fixed: `formjs.py` line 111 (✱ and `required-field` in `EXTRACT_JS`); line 248 (✱ in `EMPTY_REQUIRED_JS` labels); line 280 (a `required-field` box pass in `EMPTY_REQUIRED_JS`).
- Tests: `tests/test_ats_walls.py`: `test_lever_cards_without_required_attributes_are_read_as_required_and_optional_ones_stay_optional`, `test_lever_cards_are_answered_from_the_verified_profile_and_nothing_is_sent`, `test_lever_unknown_required_card_holds_the_form_and_is_named_by_the_live_check`, `test_live_check_clears_a_lever_card_once_it_is_answered`. Also `tests/test_ats_matrix.py::test_lever_urls_and_company_fields_get_the_owners_verified_values` and the 4 Lever cases in `tests/test_ats_adapters.py`.
- Gaps: no captured live Lever page. The location typeahead and the multi-checkbox cards are not covered.

### Workday: 3 (was 4)
- Before: no adapter. Following "Apply" led to the start dialog, which has no password box, so the generic classifier reported `FORM_NEVER_RENDERED`. That is an engine-side code, retried and counted against the engine instead of handed to the owner.
- Now: `ats.AccountWall` (`ats.py` line 101) with `WORKDAY_WALL` (line 94). `applier._apply_to_page` uses the adapter's restriction and reason for the first page and between steps (`applier.py` line 198). `preflight.check_page` uses the adapter too.
- Tests: `tests/test_ats_walls.py`: `test_workday_apply_reaches_the_start_dialog_and_holds_as_an_account_wall_without_choosing_a_path`, `test_workday_create_account_page_is_an_auth_hold_and_no_box_is_typed_into`, `test_workday_preflight_says_auth_required_not_an_engine_fault`, `test_a_workday_sign_in_that_appears_between_steps_holds_as_auth_even_without_a_password_box`, `test_an_open_form_on_a_workday_host_is_not_called_a_wall`, `test_account_wall_adapters_never_hide_a_bot_check_or_block_an_open_form`.
- Constraints: Workday is in `sourcing.ACCOUNT_ATS`, so it is never auto-applied (`pipeline.queue_manual`). JobAI never creates accounts or logs in (`docs/safety.md`). The logged-in multi-step flow (My Information, My Experience, Voluntary Disclosures, Review) is not implemented.

### iCIMS: 3 (was 4)
- Before: no adapter. The apply link lives inside `icims_content_iframe`, but `formnav.find_apply_entry` only searched the top page. "Apply for this job online" also did not match `formdiag.APPLY_ENTRY`. The result was a `NO_APPLY_ENTRY` hold (engine side).
- Now: `formnav.find_apply_entry` (line 53) also searches embedded frames (trackers, chat and captcha frames are skipped) and clicks in the frame it found. `formdiag.APPLY_ENTRY` accepts "apply online" and "apply for this job online". `ats.AccountWall` with `ICIMS_WALL` (line 96). `formdiag.LOGIN_TEXT` adds "enter your email address to begin/continue/...".
- Tests: `tests/test_ats_walls.py`: `test_icims_apply_link_inside_the_content_iframe_is_followed_to_the_login_and_held_as_auth[generic-wording]` and `[terse]`, and `test_apply_for_this_job_online_is_an_apply_entry_and_look_alikes_are_not`.
- Constraints: same as Workday (`ACCOUNT_ATS`, manual queue, never logged in).

### LinkedIn Easy Apply: 1, one confirmed live submission
- Code: `linkedin.py` (dialog detection including LinkedIn's native `<dialog>`, step loading, `fill_step`, work and education entries,
  `_upload_via_button`), `linkedin_guard.py` (saved resumes, work-entry matching, confirmation scoped to the dialog), `linkedin_run.py` (pick,
  caps, pilot, run lease, claim right before Submit, `record`), `localsubmit_linkedin.py` (one owner-approved submission).
- Tests: `tests/test_linkedin_easy_apply.py`, `tests/test_linkedin.py`, `tests/test_linkedin_safety.py`, `tests/test_linkedin_safety_handoff.py`
  and `tests/test_localsubmit_linkedin.py`, against the offline fake site `tests/fake_linkedin.py` (synthetic pages that follow the markup seen
  live; fictional applicant).
- Live evidence (2026-11-28, owner present, visible window, `submit=False`): one real posting went through all six steps and stopped on
  "Review your application" (6/6): contact info, resume upload (hash verified, new entry selected), work experience, education (two schools),
  additional questions (work authorization and sponsorship answered by the immigration engine from the owner's approved rules), review.
  Bugs found on the way were fixed with tests first.
- First live submission (2026-11-29, owner-approved for one job and one attempt, visible window, resume pinned by SHA-256):
  - Attempt 1 stopped at the review page before Submit: the QA checkpoint compared every "School" answer with the primary school only and held
    the second education entry. Nothing was sent; the approval was spent. Fixed (`qa.py`: any school in the education list counts), and dry runs
    now run the same QA checkpoint, so a dry run predicts the real attempt (`linkedin.py`).
  - Attempt 2 (a new approval) passed QA (score 100), took the claim, and pressed Submit once. LinkedIn closed the dialog and showed the job
    page's status card, "Application status / Application submitted / now", instead of an "Application sent" dialog. JobAI recorded it as an
    uncertain submission (never retried); the owner confirmed it from the screenshot and it was recorded as Applied with that evidence.
  - Fixed after it: a fresh job-page status card (no dialog or form left, nothing negating it, timed now or at most 5 minutes ago) now counts
    as a confirmation (`linkedin_guard.page_status_fresh`, scope `job_page_status`). An older status, a plain banner, or a card while a dialog is
    still open stay uncertain. This rule was written from the live page and is tested on the fake site; it has not yet confirmed a live
    submission by itself.
- Still unverified: more than one live submission, other dialog layouts (cover letters, longer question sets), and LinkedIn's "Application
  sent" dialog path on the live site.
- One-job approval: general automatic submission (`AUTO_SUBMIT`) stays off. `jobai local-submit-approve --id=<job> --by=... [--resume-sha256=...]`
  records an approval for exactly one job that expires after two hours, is used at most once and can pin the exact resume file;
  `jobai local-submit --id=<job>` then makes one attempt in a visible window while the store is paused. The claim right before Submit re-reads
  the approval and the exclusions; no confirmation means an uncertain submission (Held, never retried).
- Side effect: each run that reaches the resume step uploads the tailored PDF to the account's LinkedIn saved resumes.
- LinkedIn's terms restrict automated use. Keep volume tiny, watch the window, and stop on any security check; any account restriction is the
  account owner's risk.

### SmartRecruiters: 3 (blocked by DataDome; manual-only)
- Code: `formdiag.BOT_FRAME` and `BOT_TEXT` (the visible challenge); `formdiag.APPLY_ENTRY` "I'm interested"; new `ats.BotWalled` (`ats.py` line 123) plus `challenge_script` in `formjs.SNAP_JS` and `formnav.snapshot` (the challenge never drew).
- Tests: `tests/test_form_recovery.py`: `test_smartrecruiters_im_interested_link_is_followed_and_bot_protection_is_reported_not_bypassed`, `test_smartrecruiters_block_is_not_misreported_as_unreadable_form`, the SmartRecruiters case of `test_preflight_classifies_each_failed_page_without_filling_or_clicking_submit`, and `test_synthetic_multistep_shadow_dom_aria_dropdown_and_upload` (filling, synthetic page only). `tests/test_ats_walls.py`: `test_a_blank_oneclick_ui_that_loaded_a_datadome_script_is_bot_protection_not_an_engine_fault`, `test_a_blank_oneclick_ui_without_any_challenge_sign_stays_an_engine_side_retry`, `test_new_adapters_route_by_host_and_carry_their_known_risks`.
- Policy (owner, 2026-11-28): manual-only. `sourcing.MANUAL_ATS`; tests in `tests/test_manual_only_ats.py` and
  `tests/test_localsubmit.py::test_a_smartrecruiters_job_is_manual_only_and_never_prepared_or_submitted_locally`.
- Constraints: bot protection is never bypassed. `sr_posting.html` is a fictional posting modeled on the platform's markup. `sr_datadome_block.html` is a minimal reconstruction of the block page. The real form was never captured.

## Engine-wide change: upload integrity
- `applier_fields.upload_ok` and `_upload` (lines 284 and 307). Before attaching, the file must exist, be non-empty and, for a `.pdf`, start with `%PDF`. After attaching, the file box is read back. Exactly that file (same name and size) passes with the rule `exact`. A widget that takes the file and clears its box passes with the rule `consumed`. A box holding a different file never counts.
- `applier_form.fill_form` records `upload` on the question row, and now records `file_sha256` for cover letters too. A resume that could not be attached is recorded as "could not set" and holds the form when the field is required. Before, it was silently retried and left unrecorded.
- Tests: `tests/test_ats_walls.py`: `test_upload_ok_rules`, `test_the_resume_upload_is_read_back_and_recorded`, `test_a_widget_that_takes_the_file_and_clears_its_box_still_counts`, `test_a_box_that_ends_up_holding_a_different_file_holds_the_form`, `test_a_broken_resume_file_is_never_attached`.

## Not covered by this matrix
Recruitee, JazzHR, Breezy and Rippling have adapters and synthetic or modeled fixtures (`tests/test_ats_matrix.py`, `recruitee_*.html`). Jobvite, Pinpoint, BambooHR, Paylocity and Teamtailor have no fixture: they run through the generic engine, unverified. Oracle, Taleo, SuccessFactors and Avature are account sites: Avature's login is tested through `avature_posting.html` and `avature_login.html` (fictional pages modeled on the platform's markup).
