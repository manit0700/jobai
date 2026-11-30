# Safety

JobAI applies to real jobs in your name, so it is built to stop and ask rather than guess. This page describes what it does today.

## Submission is off until you turn it on

A fresh install never presses Submit:

- `AUTO_SUBMIT` is off, so apply runs (`jobai daily`, `jobai apply`) fill each form, run the QA check and stop before Submit.
- `jobai init` never turns it on, even if an answers file asks it to.

There are two ways to submit, and you choose either one explicitly:

**One application at a time** (recommended to start):

1. Pause production (dashboard → Pause). The local submit refuses to run while scheduled runs could race it.
2. `jobai local-prepare --ids=<job id> --headless`: fills the form and stops before Submit. It must end as a clean dry run with QA PASS.
3. `jobai local-submit-approve --id=<job id> --by='<your name>, <where you approved>'`: records your approval for that ONE job. The approval
   expires after 2 hours and can be used once.
4. `jobai local-submit --id=<job id> --headed`: submits it in a visible window. If the form asks for an emailed code, the window waits for you
   to type it.

**Scheduled runs:** set `AUTO_SUBMIT=true` yourself, then start a **pilot** from the dashboard. While a pilot is active:

- only the platforms on its list are tried (default: Greenhouse);
- its daily cap (default 3, at most 10) and total limit (default 10, at most 50) apply;
- it pauses itself, with the reason recorded, after an uncertain submission, a duplicate, an application without evidence, an immigration
  answer the engine did not approve, too many failed attempts, or when it reaches its total.

## Stopping

- **Pause** (dashboard): no new submission starts. An attempt already past its claim finishes and records its outcome. Discovery, mail sync
  and learning continue.
- **Stop pilot** (dashboard).
- Unset `AUTO_SUBMIT`.

## What JobAI never does

- **Invent facts.** Answers come from your confirmed profile and evidence. A question without a supported answer holds the application.
- **Guess immigration or identity answers.** Work authorization, sponsorship and visa questions are answered only from facts you gave. Self-
  identification is answered only for a job where you approved the exact choices. None of these is ever read from your resume, and none can be
  approved as free text.
- **Pass human checks.** CAPTCHAs and bot checks hold the application. One-time codes are never read or typed by the engine.
- **Retry an uncertain submission.** If Submit was pressed and no confirmation appeared, the job is marked uncertain and checked against your
  email (when Gmail is connected). It is never resubmitted automatically.
- **Apply twice.** Postings that are the same position (same requisition id, same canonical URL, or same company with a near-identical title
  and location) are merged. A possible repost under a new requisition id waits for your decision (`jobai repost-approve`). An atomic claim is
  written before every Submit click, so two runs cannot both submit.
- **Submit generated essays without approval.** Cover letters, "why this company", career-goal answers and other long text are held unless
  you approved a writing policy for that category (`jobai writing-policy approve --auto=<categories> --max-words=<n> --by='...'`) or approved
  the exact text for that job (`jobai approve-draft`). `jobai writing-policy revoke --by='...'` goes back to holding everything.
- **Accept terms on its own.** Consent checkboxes are ticked only for wording you authorized exactly (`jobai authorize-consent "<text>"`).
- **Log secrets.** Employer passwords are generated, stored encrypted (`credentials.enc`, owner-only), and wrapped so that printing them
  shows `<redacted>`. Saved sessions and tokens are owner-only files, and `jobai export` leaves them out unless you pass `--include-secrets`.
- **Send mail or notifications outside your machine** unless you approved external delivery. Notifications stay in the dashboard inbox by default.

Every approval, pause, pilot start and stop, and submission writes an event to the audit log in the database. `jobai export` includes it as
`audit_events.jsonl`.

## Your responsibilities

- Keep the dashboard on `127.0.0.1`. In local mode it has no password.
- Review what JobAI prepared before you approve a submission.
- Keep your profile truthful and current. JobAI repeats what you told it.
