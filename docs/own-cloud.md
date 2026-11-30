# Running in your own cloud (optional)

> **Not yet verified end to end.** The kit has been checked with dry runs, a stubbed `gcloud` and a locally built container image. It has not
> been deployed into a fresh Google Cloud project as part of this release. Expect to fix things on a first deploy, and keep the budget alert
> it creates.

**You do not need a cloud account to use JobAI.** Local mode (`jobai init`, `jobai serve`, `jobai daily` on your own computer) is the
normal way to run it, and nothing in it talks to any cloud.

Some people want scheduled runs while their laptop is closed. For that, JobAI also runs on Google Cloud Run with Firestore, Cloud Storage
and Secret Manager, **in a Google Cloud project that you create, own and pay for**. The kit in `deploy/gcp/` sets that up. It has no
built-in project, bucket, account or email: you give it yours, and it refuses to run without them.

Use only a project you created yourself. Never use a project id, bucket, OAuth client or service account copied from someone else's
configuration, notes or this repository's history. The kit refuses the JobAI developer's own project.

## What the kit sets up

Everything is named from `PREFIX` (default `jobai`):

| Resource | Name | Notes |
|---|---|---|
| Dashboard (Cloud Run service) | `<PREFIX>-dashboard` | password required; at most 1 instance; scales to zero |
| Jobs (Cloud Run jobs) | `<PREFIX>-daily`, `-apply`, `-sync`, `-reconcile` | one task each, no automatic retries |
| Schedules (Cloud Scheduler) | same names as the jobs | **created paused** |
| Store | Firestore (native mode) in `REGION` | jobs, events, settings |
| Buckets | `<PROJECT>-<PREFIX>-data`, `<PROJECT>-<PREFIX>-profile` | private: uniform access, public access prevented |
| Secrets | `<PREFIX>-dashboard-password`, `-session-secret`, `-link-token` | random values generated during setup, never printed |
| Service accounts | `<PREFIX>-runner`, `<PREFIX>-scheduler` | the runner can only read the profile bucket |
| Image | `REGION-docker.pkg.dev/PROJECT/PREFIX/jobai:<git commit>` | built by Cloud Build from the `.gcloudignore` allow-list |

## Safe by default

- **Dry run first.** `deploy/gcp/setup.sh` with no flag prints every `gcloud` command it would run and executes none. Only `--apply`
  executes, and it asks you to type the project id (or set `CONFIRM_PROJECT` to it when there is no terminal).
- **Paused.** Setup records Pause in the store (the same Pause as the dashboard button) before any schedule exists, then creates every
  schedule and pauses it at once.
- **`AUTO_SUBMIT=false`.** Runs fill forms and stop before Submit. Re-running setup puts both of these back.
- **Password-protected dashboard.** `DASHBOARD_OPEN=false` and the password secret are always bound. The dashboard refuses to start
  without its password.
- **Your profile stays private.** `profile.yml` and `bank.yml` go to the private profile bucket and are mounted read-only at
  `/jobai-profile` (`JOBAI_PROFILE_DIR`). They are never baked into the image. Work-authorization and self-identification answers that
  are missing from your profile still hold the application, as they do locally.
- **The upload is an allow-list.** Cloud Build receives only what `.gcloudignore` allows (Dockerfile, requirements.txt, `src/`, `config/`).
  The kit refuses to build if that file is missing or is not an allow-list.

## Before you start

1. Run JobAI locally first: `jobai init`, then a few dry runs with `jobai daily`. The kit uploads the `profile.yml` and `bank.yml` that
   `jobai init` wrote (in `~/.jobai/profile/` or `~/.jobai/`). Set `PROFILE_SRC` if yours are somewhere else.
2. Create a **new, dedicated** Google Cloud project of your own with billing enabled (the runtime account can read every secret and every
   Firestore document in the project, so do not share the project with anything else), and install the
   [Google Cloud CLI](https://cloud.google.com/sdk/docs/install). Sign in with `gcloud auth login`. You need the Owner role on the project,
   or roles that let you enable APIs, create the resources above and grant roles.
   - If the project is inside a Google Workspace or Cloud organization, its policies can block parts of the kit: "Domain restricted
     sharing" (`iam.allowedPolicyMemberDomains`) refuses the public dashboard address (`--allow-unauthenticated`), and some organizations
     restrict regions or default service accounts. A project under a personal account has no such policies.
   - Pick `REGION` once: the Firestore database location cannot be changed later.
3. Decide your spend limit (`JOBAI_BUDGET_LIMIT_USD`, see below).

## Run it

```bash
export PROJECT=your-project-id          # required: YOUR project
export REGION=us-central1               # required
export APPLICANT_EMAIL=you@example.com  # required: the email used on your applications
export JOBAI_BUDGET_LIMIT_USD=20        # required: JobAI pauses itself when its spend estimate reaches this

deploy/gcp/setup.sh                     # dry run: read the commands
deploy/gcp/setup.sh --apply             # create the resources (asks you to type the project id)
```

Optional settings:

| Variable | Default | Meaning |
|---|---|---|
| `PREFIX` | `jobai` | names every resource (3 to 20 lowercase letters, digits, hyphens) |
| `PROFILE_SRC` | what `jobai init` wrote | folder with `profile.yml`, `bank.yml` and any of your own `master_resume.tex`, `evidence_manifest.json` |
| `EVIDENCE_DIR` | unset | your evidence files (listed in your `evidence_manifest.json`), uploaded to `profile-bucket/evidence/` |
| `BILLING_ACCOUNT` | unset | also create a Cloud Billing budget that pauses JobAI (needs Billing Account Administrator) |
| `DAILY_CAP` | `3` | most applications per day |
| `LLM_PROVIDER` | `none` | `none` or `vertex` (Vertex AI in your project; adds its API and role) |
| `TIME_ZONE` | `Etc/UTC` | time zone of the schedules, e.g. `America/Chicago` |
| `IMAGE_TAG` | current git commit | tag of the built image |

When it finishes, it prints the dashboard address. Read the sign-in password with:

```bash
gcloud secrets versions access latest --secret="${PREFIX:-jobai}-dashboard-password" --project "$PROJECT"
```

### Gmail (optional)

Connect Gmail locally first (`python scripts/gmail_auth.py --local <client_secret.json>`, see [gmail.md](gmail.md)), then store that token
in your project under the name the kit configured:

```bash
gcloud secrets create "${PREFIX:-jobai}-gmail-token" --project "$PROJECT" --replication-policy=automatic \
  --data-file="$HOME/.jobai/secrets/gmail_token.json"
```

Without it, Gmail sync reports `GMAIL_NOT_CONFIGURED` and everything else works.

### Evidence

In the cloud, apply runs check your evidence files against your `evidence_manifest.json` and stop if they do not match (they fail closed).
Without `EVIDENCE_DIR`, apply runs report "applicant evidence unavailable" and do nothing. That is safe, but it means the cloud cannot apply.

## Cost and budget

You pay Google for what runs in your project. JobAI's developer receives nothing and sees nothing.

What costs money: Cloud Run job time (the daily and apply runs use 2 vCPU and 4 GiB while a browser fills forms; sync and reconcile use
1 vCPU and 1 GiB), the dashboard while someone uses it (it scales to zero), image storage in Artifact Registry (the image is a few GB
because it includes Chromium and LaTeX), Cloud Build time for each image, more than three Cloud Scheduler jobs per billing account,
Firestore and Cloud Storage beyond their free tiers, and Vertex AI calls if you chose `LLM_PROVIDER=vertex`. Light use usually fits within
a few dollars a month, but that is an estimate, not a quote. Check [Google Cloud pricing](https://cloud.google.com/pricing) for current
prices. Two things grow with use: every `--apply` pushes a new multi-GB image tag (old tags are kept; delete them in Artifact Registry
or add a cleanup policy), and a daily or apply run that hangs is stopped only by its 3-hour task timeout (2 vCPU / 4 GiB for 3 hours each).

Employer accounts: in the cloud the runtime account may read secrets but not create them, so a run that would register a new employer
account stops before the form is submitted. Create those accounts in a local run.

Two limits, and you should use both:

- **`JOBAI_BUDGET_LIMIT_USD`** is JobAI's own guard. It estimates its spend (model calls and job time, with a 1.5x safety margin) and
  pauses everything when the estimate reaches your limit. It is an estimate, not your bill.
- **A Cloud Billing budget** on the project is the real backstop. With `BILLING_ACCOUNT` set, the kit creates one at the same amount,
  limited to this project, with alerts at 50%, 90% and 100%. At 100% it notifies the dashboard, which pauses JobAI. Without
  `BILLING_ACCOUNT`, create one yourself: Cloud Console > Billing > Budgets & alerts. A budget alerts and pauses JobAI; it does not stop
  Google from billing other resources in the project.

## Turning it on (later, deliberately)

Nothing runs on a schedule and nothing is submitted until you do these yourself, in this order:

1. Sign in to the dashboard and check your jobs, profile answers and dry runs.
2. Resume the schedules you want:
   `gcloud scheduler jobs resume jobai-daily --location "$REGION" --project "$PROJECT"` (and `-sync`, `-reconcile`, `-apply`).
3. Press Resume on the dashboard. Runs still stop before Submit.
4. Real submissions: only after a local pilot, follow [safety.md](safety.md). Setting `AUTO_SUBMIT=true` on a job is your decision; the
   daily cap, pilot limits and all holds still apply.

To pause again: press Pause on the dashboard, or `gcloud scheduler jobs pause <name> --location "$REGION" --project "$PROJECT"`.

## Updating

Run `deploy/gcp/setup.sh --apply` again from a newer checkout. It keeps your data, secrets and buckets, builds and deploys the new image,
uploads your current profile files, and **puts everything back to paused with `AUTO_SUBMIT=false`**. Resume afterwards as above.

## Removing it

The kit does not delete anything. To remove everything, delete the project (Cloud Console > IAM & Admin > Settings > Shut down), or
delete the resources listed above one by one. Download anything you want to keep first (`gcloud storage cp -r gs://<bucket> .`).
A Cloud Billing budget belongs to the billing account, not the project: if the kit created one, delete `<PREFIX>-budget` under
Billing > Budgets & alerts as well.
