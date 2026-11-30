# JobAI

JobAI is a self-hosted job-application assistant. It runs on your own computer, finds postings on public job boards, screens them against your
profile and preferences, tailors your resume, fills application forms in a real browser, and tracks what happened on a local dashboard. It
submits an application only inside the limits you approved.

It is free and open source. There is no hosted service, no account to create with the project, no billing and no telemetry. Your data stays in
one folder on your machine (`~/.jobai` by default). Running it in your own cloud project is optional (see [docs/own-cloud.md](docs/own-cloud.md)).

> **Status: 0.1.0, an early release.** The engine (sourcing, screening, form filling, duplicate protection, confirmation tracking) is the same
> code that has been running for one person. The parts that make it work for anyone (`config.toml`, a profile file read by every module,
> pluggable language-model providers) are being finished now. Items marked *planned* below do not exist yet.
>
> **Verified for this release:**
> - the test suite and a clean install on macOS (Python 3.11, 3.12 and 3.13) and on Linux (Ubuntu 24.04 and Debian 12, arm64, in fresh
>   containers);
> - on GitHub Actions (Python 3.12), the test suite on Ubuntu (x64), macOS and Windows, and both installers end to end on Ubuntu and
>   Windows;
> - the local dashboard on 127.0.0.1.
>
> **Not yet verified:**
> - Windows beyond CI: the tests and `install.ps1` pass on GitHub's Windows runners, but JobAI has not been used day to day on a Windows PC
>   (browser windows, resume tools, Task Scheduler).
> - Gmail sync: tested against a simulated mailbox only, never a live account.
> - The own-cloud deployment: dry runs and a stubbed `gcloud` only, never deployed into a fresh project.
> - Form filling on live sites beyond one person's use: the live record covers Greenhouse, Ashby, Lever and LinkedIn Easy Apply for
>   one applicant, with uneven confirmation rates. Other platforms are tested on fixture pages only (see [docs/ats-support.md](docs/ats-support.md)).
>
> Treat these parts as experimental.

## Safety model

These rules are enforced in code, not just written down:

- **It never invents qualifications.** Answers come from your confirmed profile and your evidence. If a form asks something your profile does
  not answer, the application is held for you.
- **Work authorization, sponsorship, visa and self-identification answers are never guessed** (and never read from your resume). Missing
  answers hold the application. Self-identification answers are given only for a job where you approved them.
- **It never bypasses CAPTCHAs or human-verification checks**, and never types one-time codes. Those steps are left to you, or the application
  is held.
- **It never retries a submission whose outcome is uncertain.** If Submit was pressed but no confirmation was seen, the job is marked
  uncertain and checked against your email. It is not sent again.
- **Duplicate and concurrency protection.** The same position under different URLs is detected. A possible repost waits for your decision.
  An atomic claim is taken before every Submit click, so two runs cannot submit the same job.
- **Real submissions need your explicit authorization.** Out of the box `AUTO_SUBMIT` is off. Runs fill forms and stop before Submit
  (dry runs). See [docs/safety.md](docs/safety.md) for the exact commands that turn submission on.
- **Daily and total caps.** `jobai init` sets a daily cap (default 3) and a total limit (default 10). A pilot enforces them and pauses itself
  when something looks wrong.
- **Writing-policy approvals.** Generated long text (cover letters, "why this company", career goals) is held for your approval unless you
  approve a writing policy for that category.
- **Secrets are never logged.** Passwords and sessions live in an encrypted, owner-only file. Values are wrapped so that printing them shows
  `<redacted>`. `jobai export` leaves them out by default.

## Requirements

- macOS or Linux. **Windows: experimental.** The test suite and `install.ps1` pass on GitHub's Windows runners, but JobAI has not been
  used day to day on a Windows PC yet (see [docs/install.md](docs/install.md#windows))
- Python 3.11 or newer, with `venv` (on Debian and Ubuntu, the `python3.12-venv` or `python3-venv` package), and `git`
- On Linux, Chromium's system libraries: the installer offers to install them (`playwright install-deps chromium`, uses sudo)
- About 500 MB of disk space for the Playwright Chromium browser
- Optional but recommended: [tectonic](https://tectonic-typesetting.github.io) (compiles tailored LaTeX resumes) and poppler's `pdftotext`
  and `pdfinfo` (read PDF resumes and check every generated PDF). Resume tailoring needs both tectonic and poppler. The installer detects them
  and asks before installing anything; on a Mac without Homebrew see [docs/install.md](docs/install.md#macos).

## Install

```bash
git clone <this repository> jobai && cd jobai
./install.sh                      # macOS / Linux
# Windows (PowerShell): powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The installer checks Python, creates `.venv`, installs JobAI and its dependencies, downloads Chromium for Playwright, checks for
tectonic and pdftotext, and runs `jobai doctor`. You can run it again safely. Details: [docs/install.md](docs/install.md).

If you use an AI coding assistant, point it at [AGENTS.md](AGENTS.md). It tells the assistant exactly what to do and what never to do.

## Set up

```bash
source .venv/bin/activate         # Windows: .\.venv\Scripts\Activate.ps1
jobai init
```

`jobai init` asks for:

1. **Basics:** the email to use on applications, a daily cap, a total limit, and the allowed application platforms (default: Greenhouse).
2. **Your resume** (PDF, DOCX, TeX or plain text). JobAI reads it and proposes fields one at a time. You confirm, edit or reject each one.
   Anything you do not confirm stays empty.
3. **Work authorization:** asked directly. You can answer, choose "I'd rather not say", or choose "ask me each time".
4. **Voluntary self-identification** (optional), with the same options.
5. **Job preferences:** titles, locations, remote, seniority, an optional salary floor, and companies or job sites to exclude.
6. **Writing policy:** the default holds every generated essay or cover letter for your approval.
7. **Gmail** (optional) and a **language model provider** (default: none).

You can stop at any point. Run `jobai init` again to continue where you left off. For scripted setups, use `jobai init --answers answers.yml`
(see [docs/configuration.md](docs/configuration.md)). Onboarding never sends anything anywhere and never turns submission on.

> If your checkout has no `jobai` command yet, use `PYTHONPATH=src python -m jobai.cli <command>`. It takes the same arguments.

## Run

```bash
jobai doctor                      # check the install; prints a fix for every problem
jobai serve                       # dashboard; open http://127.0.0.1:8080
jobai daily                       # one full pass: sync mail, source, dedupe, screen, prepare, (dry-run) apply, follow-ups
```

`jobai daily` goes online: it reads public job boards and opens employer application forms in a browser to fill them (it stops before Submit
while `AUTO_SUBMIT` is off). `jobai --help` lists every command.

Use the dashboard to review jobs, approve or exclude them, pause and resume, and start or stop a pilot. In local mode the dashboard has no
password, so keep it on `127.0.0.1`. `jobai doctor` warns you if it is not.

Useful commands (all of them exist today):

| Command | What it does |
|---|---|
| `jobai local-queue` | Ranks the jobs that need your hands, read-only |
| `jobai local-prepare --ids=<id>` | Fills one form in a browser and stops before Submit |
| `jobai local-submit-approve --id=<id> --by='<you, where>'` | Records your approval to submit one job (expires after 2 hours) |
| `jobai local-submit --id=<id> --headed` | Submits that one approved job, in a window you can watch |
| `jobai writing-policy show` | Shows your writing policy |
| `jobai optimize` | Read-only report on verified outcomes. It changes nothing |

Running `jobai daily` on a schedule (cron, launchd, Task Scheduler) is up to you. The installer creates no scheduled tasks.

## Gmail

Optional, and not yet verified against a live account. With Gmail connected, JobAI matches confirmation emails to applications and notices
employer replies. Access is **read-only by default**: filing mail into a label is a separate opt-in. Mail from recruiting agencies or job
boards is only ever a suggested match; it never changes an application. A closed position is recorded as **Position Closed**, never as a
rejection. You create your own Google OAuth client, so no developer project is involved. See [docs/gmail.md](docs/gmail.md).

## Troubleshooting

Start with `jobai doctor`. Common problems and fixes are in [docs/troubleshooting.md](docs/troubleshooting.md).

## Updating

```bash
jobai update --check              # compares your version with the newest upstream tag; changes nothing
jobai update --apply              # git pull --ff-only and reinstall, after you confirm
```

JobAI never updates itself and never checks for updates in the background. `update_check = true` in `config.toml` makes `jobai doctor` run
the same check.

## Export and uninstall

```bash
jobai export --out ~/jobai-backup.zip       # profile, config (secrets removed), database, resumes, audit events
jobai uninstall                             # prints how to remove the program; keeps your data
jobai uninstall --delete-data               # deletes your JobAI folder after you type a confirmation phrase
```

Secrets go into an export only with `--include-secrets`, and the command warns you when you use it.

## Own cloud (optional)

Local mode needs no cloud account. If you want scheduled runs while your computer is off, `deploy/gcp/setup.sh` sets JobAI up in a Google
Cloud project that you create and pay for. It needs your `PROJECT`, `REGION`, `APPLICANT_EMAIL` and `JOBAI_BUDGET_LIMIT_USD` (no defaults),
is a dry run unless you pass `--apply`, and deploys paused with `AUTO_SUBMIT` off and a password on the dashboard. No part of JobAI depends
on the developer's cloud. The kit is **not yet verified end to end**: it has been checked with dry runs and a stubbed `gcloud`, but never
deployed into a fresh project. See [docs/own-cloud.md](docs/own-cloud.md).

## Continuous integration

`.github/workflows/test.yml` runs the test suite on Ubuntu, macOS and Windows (Python 3.12, plus 3.11 and 3.13 on Ubuntu and macOS) and
parse-checks and runs `install.sh` and `install.ps1`. In a public repository it runs on every push and pull request. In a private copy,
where runner minutes are billed, it runs only when started by hand, on Python 3.12 only, and a manual run can pick one OS. Tests that need the developer's private evidence (listed in `scripts/cloud_test/local_only.txt`) are left out. CI uses no
credentials and deploys nothing.

## Documentation

- [docs/install.md](docs/install.md): installing on each OS
- [docs/configuration.md](docs/configuration.md): `config.toml`, `profile.yml`, the answers file, environment variables
- [docs/safety.md](docs/safety.md): what JobAI will and will not do, and how to turn real submissions on and off
- [docs/gmail.md](docs/gmail.md): connecting Gmail with your own OAuth client
- [docs/troubleshooting.md](docs/troubleshooting.md)
- [docs/own-cloud.md](docs/own-cloud.md)
- [AGENTS.md](AGENTS.md): instructions for AI coding assistants

## License

MIT. See [LICENSE](LICENSE).
