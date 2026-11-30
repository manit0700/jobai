# Configuration

Everything about you and your settings lives in one folder: `$JOBAI_HOME`, or `~/.jobai` by default (on Windows
`%USERPROFILE%\.jobai`). Folders are created owner-only (700) and secret files owner-only (600) on macOS and Linux. Windows has no POSIX
modes, so there the folder relies on your user profile's own access control: JobAI does not restrict it, and the credential key file
(`secrets\cred.key`) sits next to the encrypted file it unlocks.

| Path | Written by | Contents |
|---|---|---|
| `config.toml` | `jobai init` | settings (below). Never secrets |
| `profile.yml`, `bank.yml` | `jobai init`, then you | who you are, and what your resume and messages may say (below) |
| `resumes/` | `jobai init` | a copy of the resume you imported and its extracted text |
| `onboarding.json` | `jobai init` | which onboarding sections are done, so `jobai init` can resume |
| `jobai.sqlite` (or `data/jobai.sqlite`) | JobAI runs | jobs, events (the audit log) and settings such as pause, pilot and writing policy. `jobai init` writes `sqlite_path = "$JOBAI_HOME/jobai.sqlite"` into `config.toml`; without one the engine uses `data/jobai.sqlite` |
| `data/` | JobAI runs | tailored resumes and screenshots |
| `secrets/` | JobAI | `gmail_token.json`, `credentials.enc` and `cred.key` (encrypted employer-account passwords and their key), `session_secret` (the local dashboard's session key). All 600 |
| `auth/` | `scripts/auth_login.py` | saved browser sessions for sites where you signed in yourself |
| `logs/`, `backups/` | JobAI | run logs and backups |

`credentials.enc` and `cred.key` from an older version, kept directly in `~/.jobai/`, are still read until a copy exists in `secrets/`.

## config.toml

Precedence for every setting: environment variable, then `config.toml`, then a safe default. The defaults hold no personal values: no
applicant email, no cloud project, no sprint. An empty or invalid applicant email fails closed: no mail and no document is ever accepted as
yours.

Keys the engine reads (`src/jobai/config.py`), each with the environment variable that overrides it:

| Key | Environment | Default | Meaning |
|---|---|---|---|
| `applicant_email` | `APPLICANT_EMAIL` | empty (fails closed) | the email used on applications and for Gmail matching |
| `store` | `JOBAI_STORE` | `sqlite` | `sqlite`, or `firestore` (own cloud only) |
| `sqlite_path` | `JOBAI_SQLITE` | `$JOBAI_HOME/data/jobai.sqlite` | the database file (an existing `data/jobai.sqlite` in the working directory is kept) |
| `data_dir` | `JOBAI_DATA_DIR` | `$JOBAI_HOME/data` | working folder for resumes and screenshots |
| `auto_submit` | `AUTO_SUBMIT` | `false` | `true` lets scheduled apply runs press Submit. Only you set this |
| `daily_cap` | `DAILY_CAP` | `25` (`jobai init` writes 3) | applications per day |
| `min_match` | `MIN_MATCH` | `70` | lowest match score an apply run takes |
| `max_age_days` | `MAX_AGE_DAYS` | `14` | oldest posting an apply run takes |
| `company_cooldown_days` | `COMPANY_COOLDOWN_DAYS` | `30` | days between applications to one company |
| `sprint_start`, `sprint_deadline` | `SPRINT_START`, `SPRINT_DEADLINE` | none | an optional goal window (`2027-01-31`). Both or neither |
| `target_interviews` | `TARGET_INTERVIEWS` | `0` | the interview goal for that window |
| `host`, `port` (or `[dashboard] host`, `port`) | `JOBAI_HOST` / `JOBAI_DASHBOARD_HOST`, `PORT` | `127.0.0.1`, `8080` | where `jobai serve` listens |
| `dashboard_open` | `DASHBOARD_OPEN` | `false` | own-cloud only |
| `legacy_link` | `DASHBOARD_LEGACY_LINK` | `true` | the old `/open/<token>` bookmark address still works |
| `gcp_project`, `bucket` | `GCP_PROJECT`, `JOBAI_BUCKET` | empty | own-cloud only |
| `[llm] provider`, `model`, `base_url`, `budget_limit_usd` | `JOBAI_LLM_PROVIDER`, `JOBAI_LLM_MODEL`, `JOBAI_LLM_BASE_URL`, `JOBAI_BUDGET_LIMIT_USD` | not configured | the language model (below) |

Keys only `jobai init` and `jobai doctor` use today: `total_limit` (the pilot total), `allowed_ats`, `update_check` (`true` = `jobai doctor`
also compares your version with the newest upstream tag), `[writing_policy]` (what you asked for during init; apply it with
`jobai writing-policy approve ...`) and `[gmail] enabled`.

```toml
applicant_email = "you@example.com"
store = "sqlite"
auto_submit = false
daily_cap = 3
total_limit = 10
allowed_ats = ["greenhouse"]
update_check = false

[dashboard]
host = "127.0.0.1"           # keep it on loopback (below)
port = 8080

[writing_policy]
requested_auto = []
max_words = 200
applied = false

[gmail]
enabled = false

[llm]
provider = "none"            # none | anthropic | openai | ollama | vertex
```

Secrets never belong in this file, and the engine never reads `DASHBOARD_PASSWORD`, `DASHBOARD_LINK_TOKEN` or `SESSION_SECRET` from it.
`jobai doctor` flags a key that looks like a password, token or API key, and `jobai export` strips it.

### Other environment variables

| Variable | Meaning |
|---|---|
| `JOBAI_HOME` | the home folder (default `~/.jobai`) |
| `JOBAI_PROFILE_DIR` | read `profile.yml` / `bank.yml` from this folder instead (below) |
| `DASHBOARD_PASSWORD`, `SESSION_SECRET` | needed before the dashboard listens anywhere but loopback. Locally the session secret is generated once into `secrets/session_secret` |
| `DAILY_APPLY` | `false` skips the apply step in `jobai daily` |
| `JOBAI_AUTH_DIR` | folder for saved browser sessions (for example `~/.jobai/auth`) |
| `GMAIL_TOKEN_JSON` | the Gmail token itself, instead of `secrets/gmail_token.json` (see [gmail.md](gmail.md)) |
| `JOBAI_CRED_KEY` | the key for `credentials.enc`. Otherwise JobAI uses the macOS Keychain, then `secrets/cred.key` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | model API keys (or the credential-store entries `llm/anthropic`, `llm/openai`) |

## profile.yml and bank.yml

Where they are read from, first match wins:

1. `$JOBAI_PROFILE_DIR`, when it is set;
2. `$JOBAI_HOME/profile/`, when it holds a `profile.yml`;
3. `$JOBAI_HOME` itself, where `jobai init` writes `profile.yml`.

The same folder may hold your own copies of the per-user data files (`master_resume.tex`, `immigration_owner_rules.json`,
`pilot_unresolved.json`, `evidence_manifest.json`); a file that is not there falls back to the bundled copy.

`profile.yml` says who you are; `bank.yml` says what your resume, interview prep and messages may say. Full, commented, fictional
versions are `examples/profile.example.yml` and `examples/bank.example.yml`. `jobai init` writes this draft:

```yaml
status: draft
identity: {name: "", email: "", phone: "", location: "", linkedin: "", github: "", website: ""}
skills: []                    # also the skills match scoring counts as yours (any case). Empty = no skill-based boost
education: []
confirmed_fields: []          # the fields you confirmed during init
work_authorization:           # null = not answered: applications that ask are held for you
  work_country: null
  authorized_to_work: null
  requires_sponsorship_now: null
  requires_sponsorship_future: null
  visa_status: null
self_id: {gender: null, race_ethnicity: null, hispanic_latino: null, veteran: null, disability: null}
ask_each_time: []             # e.g. ["work_authorization.requires_sponsorship_now"]
preferences:
  titles: []
  locations: []
  remote: any                 # any | remote | hybrid | onsite
  seniority: []
  salary_floor: null
  excluded_companies: []
  excluded_hosts: []
```

Optional fields you can add by hand (all shown in `examples/profile.example.yml`):

| Field | Effect | When it is missing |
|---|---|---|
| `preferences.graduating_class: 2028` | postings aimed at an earlier graduating class ("Class of 2026", "2025 new grads") are skipped, unless they also name that year or the next | no graduating-class filter |
| `employment_history.patterns` | regex fragments naming your employers and roles; a "Have you worked at X?" question naming one is held for you. `current_role` company and title are added automatically | every "have you worked at X" question is held for you |
| `reply_drafts.time_zone`, `reply_drafts.interview_context` | the time zone and the context sentence in recruiter-reply drafts (the name comes from `signature`, the phone from `identity.phone`) | the draft leaves that line out |
| `signature`, `intro`, `address`, `current_role`, `standing_answers`, `kb_sources` | names and sentences used in drafts and form answers | the draft leaves the sentence out; the form question is held |

In `bank.yml`, `prep.design` (system-design questions per track) and `prep.gap_close_default` (`[closest experience, how you would ramp
up]` for a skill you lack) are optional. Without them the prep sheet uses generic questions and claims no experience for a gap.

Rules: a value that is missing, empty, `decline_to_answer` ("I'd rather not say") or `ask_each_time`, or listed under `ask_each_time`,
reads as unknown, and any application question that needs it is held for you. Work authorization, sponsorship, citizenship, visa and
self-identification values never get a default and are never read from your resume. Edit the files freely, or run `jobai init` again.

The same answers decide which jobs are filtered out. A posting that rules out sponsorship is skipped only if you need sponsorship (now or
later); one that requires U.S. citizenship (or permanent residence), U.S.-person status (ITAR, export control) or a security clearance is
skipped only if your profile does not say `"Yes"` to `us_citizen`, `us_person` or `clearance`. When you meet a requirement the job stays in,
with a caution. Unknown counts as not meeting it, so a blank profile skips all of these jobs; answer the questions to see them.

## Answers file

`jobai init --answers answers.yml` runs onboarding with no prompts, for AI assistants and tests. Every key is optional. Anything left out
stays empty or takes the default shown.

```yaml
applicant_email: you@example.com
limits: {daily_cap: 3, total_limit: 10, allowed_ats: [greenhouse]}
resume: ~/Documents/resume.pdf
confirm_resume_fields: [name, email, phone, skills]   # proposed values you confirmed as they are
profile: {linkedin: "linkedin.com/in/you"}            # values you typed or corrected (these win)
work_authorization:            # an answer, "decline" (I'd rather not say) or "ask" (ask me each time)
  work_country: United States
  authorized_to_work: yes
  requires_sponsorship_now: ask
self_id: {gender: decline}
preferences: {titles: [Data Analyst], locations: [Remote], remote: remote, excluded_companies: [Example Corp]}
writing_policy: hold           # or {auto: [routine_textarea], max_words: 150}: recorded, applied only by your own command
gmail: {enabled: false}
llm: {provider: none}
```

An invalid value (a cap out of range, an unknown platform, a bad email) stops `init` with a message, and nothing more is written.
`auto_submit` in an answers file is ignored: `init` never turns submission on.

## Dashboard address

`jobai serve` listens on `127.0.0.1` by default. On any other address it refuses to start until `DASHBOARD_PASSWORD` is set in the
environment.

## Language model providers

The default, `none`, uses deterministic rules only. Every model call in JobAI is optional and has a rule-based fallback. Set `[llm]
provider` to `anthropic`, `openai`, `ollama` or `vertex`. API keys come from the environment or the credential store and are never written
to `config.toml` or logs. `budget_limit_usd` caps paid calls; an unreadable limit turns paid calls off.
