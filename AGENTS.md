# Instructions for AI coding assistants

You may be asked to "set up JobAI for me and start applying to suitable jobs". This file tells you what to do, what to ask the user, and what you
must never do. JobAI acts on the user's behalf with real employers. Treat every step that could submit something, or state a fact about the
user, as the user's decision.

## Install

Run these from the repository root:

```bash
./install.sh --no                                   # macOS / Linux; --no = print system-package commands instead of running them
# Windows: powershell -ExecutionPolicy Bypass -File .\install.ps1 -No
```

If tectonic or pdftotext is missing, show the user the command the installer printed and ask before you run it. Package managers may use sudo.
Never run sudo without the user's yes.

Then activate the environment:

```bash
source .venv/bin/activate                           # Windows: .\.venv\Scripts\Activate.ps1
```

If there is no `jobai` command in this version, use `PYTHONPATH=src python -m jobai.cli <command>` everywhere below.

## Onboard

Use the interactive `jobai init` when the user can type in a terminal. Otherwise, build an answers file **only from what the user tells you in
this conversation**, show it to them, and run `jobai init --answers answers.yml`. The file format is in
[docs/configuration.md](docs/configuration.md#answers-file).

Ask the user, in their own words:

1. The email address to use on applications.
2. The path to their resume. After the import, show them each proposed field (name, email, phone, links, skills, education). List in
   `confirm_resume_fields` only the fields they confirmed. Put edited values under `profile:`.
3. Work authorization: the country, whether they are authorized to work there, whether they need sponsorship now or later, and their status.
   Offer "I'd rather not say" (`decline`) and "ask me each time" (`ask`). **If they do not answer, leave the field out.**
4. Voluntary self-identification. It is optional, with the same options. Leave it out unless they answer.
5. Job preferences: titles, locations, remote, seniority, an optional salary floor, and companies or sites to exclude.
6. Caps: the daily cap (default 3), the total limit (default 10), and the allowed platforms (default greenhouse).
7. Writing policy: by default every generated essay or cover letter is held for their approval. Change this only if they ask.
8. Gmail (optional): point them to [docs/gmail.md](docs/gmail.md). They create the OAuth client and sign in themselves.
9. Language model provider: default `none`. If they choose one, they set the API key themselves (see docs/configuration.md).

## Verify

```bash
jobai doctor                                        # every [FAIL] line has a fix; [warn] lines are worth reading out to the user
JOBAI_HOME="$(mktemp -d)" python -m pytest -q -p no:cacheprovider tests/test_onboard.py tests/test_maint.py
```

Tests use temporary folders. Never point a test at the user's real `~/.jobai`.

## Run

```bash
jobai serve                                         # dashboard at http://127.0.0.1:8080 (keep it on 127.0.0.1)
jobai daily                                         # one pass; with AUTO_SUBMIT off it fills forms and stops before Submit
```

"Start applying" means preparing applications and showing the user what is ready. Real submission stays off until the **user** turns it on:

- one job at a time: the user approves it with `jobai local-submit-approve --id=<job id> --by='<their name>, <where they approved>'`, then
  runs `jobai local-submit --id=<job id> --headed` (production must be paused, and the job must have a clean `local-prepare`);
- scheduled runs: the user sets `AUTO_SUBMIT=true` (or `auto_submit = true` in config.toml) and starts a pilot from the dashboard.

You may explain these steps. Do not run them for the user. Do not fill in `--by` with your own name or the user's name unless the user typed
that approval to you for that exact job, and then say so plainly in `--by`.

## Stop

- Pause: the **Pause** button on the dashboard (or `POST /api/pause` with `{"paused": true}`). A paused install starts no new submission.
  Discovery and syncing continue.
- Stop a pilot: the dashboard's pilot panel (`POST /api/pilot/stop`).
- Turn scheduled submission off: unset `AUTO_SUBMIT`, or set `auto_submit = false`.

## Never

- Never enter verification codes, one-time passwords or MFA codes, and never read them from the user's email to type them.
- Never solve, bypass or work around a CAPTCHA or any "are you human" check.
- Never submit an application, approve a submission, start a pilot, set `AUTO_SUBMIT=true` or approve a writing policy without the user's
  explicit approval in this conversation.
- Never invent or embellish facts: skills, dates, degrees, employers, titles or numbers. If the profile does not say it, it stays empty.
- Never answer work-authorization, sponsorship, visa, citizenship, or self-identification questions for the user, and never infer them from the
  resume, their name, their school or their location.
- Never retry a submission JobAI marked as uncertain.
- Never commit, print or paste secrets: `credentials.enc`, `cred.key`, `auth/`, Gmail tokens, OAuth client files, `.dashboard_*`, API keys.
- Never deploy to a cloud project the user does not own, and never use the developer's or anyone else's project ids, buckets or OAuth clients.
- Never bind the dashboard to `0.0.0.0` or expose it to a network without a password the user set.
- Never delete the user's data. `jobai uninstall --delete-data` asks the user for a typed confirmation. Let them type it.
