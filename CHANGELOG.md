# Changelog

## 0.1.0 (unreleased)

First public release of JobAI as free, open-source, self-hosted software: one installation per person, local first, with an optional
deployment to a Google Cloud project you own. There is no hosted service, account, billing or telemetry.
Released under the MIT License (see `LICENSE`).

### What it does

- **Sourcing:** public Greenhouse, Lever and Ashby job-board APIs for the companies in `config/targets.yml` (start from
  `config/targets.example.yml`), plus LinkedIn guest search.
- **Screening:** title, seniority, location, skills and work-authorization filters read from your `profile.yml`; duplicate and repost
  detection across URLs.
- **Resume tailoring:** a one-page LaTeX resume per job from your `bank.yml` (compiled with tectonic when installed), with a parse check of
  the PDF.
- **Form filling:** a real Playwright browser fills Greenhouse forms (other platforms are prepared and held for you), answering only from
  your confirmed profile.
- **LinkedIn Easy Apply:** fills every step of the Easy Apply dialog in your own signed-in browser on your computer (contact, resume upload,
  work and education entries, screening questions, review) and stops before Submit unless you approve one job. **First confirmed live
  submission 2026-11-29** (owner-approved, one job, one attempt), after live dry runs through all six steps. See `docs/ats-support.md`.
- **Confirmation reading (LinkedIn):** a fresh "Application submitted" status on the job page now confirms a send when LinkedIn closes the
  dialog instead of showing "Application sent"; an older status or a plain banner stays uncertain and is never retried.
- **QA checkpoint:** any school in your education list is consistent (forms with several education entries); LinkedIn dry runs now run the
  same QA checkpoint, so a dry run predicts the real attempt.
- **Tracking:** local SQLite store, local dashboard (`jobai serve`, bound to 127.0.0.1), optional Gmail sync that matches confirmation
  emails and employer replies, follow-up and interview-prep drafts.
- **Gmail is read-only by default** (`gmail.readonly`). Filing job mail into a `Jobs` label needs an explicit opt-in at sign-in
  (`scripts/gmail_auth.py --allow-filing`, which asks for `gmail.modify`).
- **Only the employer's mail changes an application.** Mail from a recruiting agency or a job-board message that names an employer is
  recorded as a suggested match (`email_match_suggested`) and changes nothing.
- **Position Closed** is an outcome of its own: an employer closing, filling or cancelling a position is never recorded as a rejection. The
  closing email's subject, sender, date and hash are kept with the application, and analytics count closures apart from rejections.
- `config/targets.example.yml` is a short example list of seven public job boards across Greenhouse, Lever and Ashby.
- **Setup and maintenance:** `install.sh` / `install.ps1`, `jobai init` (resume import proposes each fact for you to confirm), `jobai doctor`,
  `jobai export`, `jobai uninstall` (keeps data unless asked), `jobai update --check`.
- **Language models (optional):** provider `none` by default; Anthropic, OpenAI, Ollama or Vertex when configured, with budget caps. Every
  call has a deterministic fallback.
- **Own cloud (optional):** `deploy/gcp/setup.sh` is a dry run unless `--apply`, needs your own project, region, email and budget (no
  defaults), and deploys paused with submission off.

### Not yet verified

This release was validated on macOS and Linux, and on GitHub Actions on Ubuntu, macOS and Windows (see the README's status note). It has
not been verified:
- in day-to-day use on a Windows PC (only on GitHub's Windows runners: the test suite and `install.ps1`);
- against a live Gmail account;
- by a deployment into a fresh Google Cloud project;
- with form filling on live sites beyond one applicant's use (Greenhouse, Ashby, Lever and LinkedIn Easy Apply), or on any other platform's
  live site.

### Safety model

- Real submissions are off by default (`AUTO_SUBMIT` off; runs stop before Submit). Turning them on needs your explicit authorization, a
  per-job approval for local submits, and daily and total caps enforced by a pilot that pauses itself.
- A local submit (ATS form or LinkedIn) needs an approval for exactly one job (`jobai local-submit-approve`): it expires after two hours, is
  used at most once, can pin the exact resume file by SHA-256, and can be revoked until the moment before Submit.
- Your company and site exclusions apply everywhere, including approved local submits: an excluded job cannot be approved, and an exclusion
  added later stops the attempt before any page opens or, at the latest, right before Submit.
- SmartRecruiters is manual-only: its form sits behind bot protection, so JobAI prepares the resume and leaves the application to you.
- Nothing is invented: answers come from your confirmed profile. Work-authorization, sponsorship, visa and self-identification answers are
  never defaulted or guessed; a missing fact holds the application. The bundled immigration rules are empty, so every such question is held
  until you add your own rules.
- No CAPTCHA or human-verification bypass, no typing of one-time codes.
- A submission whose outcome is uncertain is never retried; it is reconciled against your email instead. An atomic claim and run lease stop
  two runs from submitting the same job.
- Generated long text (cover letters, essays) is held for approval unless you approve a writing policy for that category.
- Secrets live in an encrypted owner-only file, are redacted in logs, and are left out of `jobai export` by default.

### Known limitations

- **Windows is experimental:** the test suite and `install.ps1` pass on GitHub's Windows runners, but nobody has used JobAI day to day on
  a Windows PC yet.
- **One time zone for daily counts:** the daily cap and the date on cover letters use US Central time (`America/Chicago`) for every user.
- **Gmail sign-in is read-only by default:** the `--allow-filing` opt-in asks for a broader Google permission (`gmail.modify`).
- `config/targets.yml` is not shipped; copy `config/targets.example.yml` to `config/targets.yml` and edit it before sourcing.
- Form filling is mature only for Greenhouse; other applicant-tracking systems are held for you to finish by hand.
- LinkedIn Easy Apply has made one confirmed live submission; other dialog layouts and the "Application sent" dialog path are unverified on
  the live site. Each run that reaches the resume step adds the PDF to your LinkedIn saved resumes. LinkedIn's terms restrict automated use,
  so keep volume tiny and watch the window.
