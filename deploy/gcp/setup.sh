#!/usr/bin/env bash
# JobAI own-cloud kit: first-time setup of JobAI in a Google Cloud project that YOU own and pay for.
# Optional. JobAI runs on your own computer with no cloud at all; this is only for scheduled runs while your laptop is closed.
# Guide: docs/own-cloud.md
#
#   PROJECT=my-jobai-123 REGION=us-central1 APPLICANT_EMAIL=me@example.com JOBAI_BUDGET_LIMIT_USD=20 deploy/gcp/setup.sh            # dry run (default)
#   PROJECT=my-jobai-123 REGION=us-central1 APPLICANT_EMAIL=me@example.com JOBAI_BUDGET_LIMIT_USD=20 deploy/gcp/setup.sh --apply    # really run it
#
# The default is a DRY RUN: every gcloud command is printed and none is executed. Only --apply executes anything.
# What it always does: AUTO_SUBMIT=false (forms are filled, Submit is never clicked), the system is PAUSED in its store and every
# Cloud Scheduler job is created PAUSED, the dashboard requires a password, and your profile files are mounted read-only.
# Turning any of that on is a separate, deliberate step you take later (see docs/own-cloud.md and docs/safety.md).
#
# Required (no defaults, the script refuses without them):
#   PROJECT                  your Google Cloud project id
#   REGION                   e.g. us-central1
#   APPLICANT_EMAIL          the email used on your applications
#   JOBAI_BUDGET_LIMIT_USD   JobAI's own spend limit in USD (the in-app guard pauses everything when its estimate reaches it)
# Optional:
#   PREFIX=jobai             names every resource: <PREFIX>-dashboard, <PREFIX>-runner, <PREFIX>-dashboard-password, ...
#   PROFILE_SRC              folder holding your profile.yml and bank.yml (default: what `jobai init` wrote under $JOBAI_HOME, ~/.jobai)
#   EVIDENCE_DIR             folder of evidence files listed in your evidence_manifest.json (uploaded to the private profile bucket)
#   BILLING_ACCOUNT          XXXXXX-XXXXXX-XXXXXX: also create a Cloud Billing budget at JOBAI_BUDGET_LIMIT_USD that pauses JobAI
#   DAILY_CAP=3  LLM_PROVIDER=none (none|vertex)  TIME_ZONE=Etc/UTC  IMAGE_TAG=<git commit>
#   CONFIRM_PROJECT          with --apply and no terminal: must equal PROJECT (otherwise the script asks you to type it)
#   GCLOUD=gcloud            the gcloud binary (tests point it at a stub)
set -euo pipefail
cd "$(dirname "$0")/../.."

die() { echo "refused: $*" >&2; exit 2; }
usage() { sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'; }

MODE=dry-run
for a in "$@"; do
  case "$a" in
    --dry-run) MODE=dry-run ;;
    --apply) MODE=apply ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument '$a' (use --dry-run or --apply)" ;;
  esac
done

# ---- required settings: no defaults, and nothing is read from GCP_PROJECT or any other installation's variables -------------------
missing=""
for v in PROJECT REGION APPLICANT_EMAIL JOBAI_BUDGET_LIMIT_USD; do
  [ -n "${!v:-}" ] || missing="$missing $v"
done
[ -z "$missing" ] || die "set$missing (there are no defaults; see docs/own-cloud.md)"

PREFIX="${PREFIX:-jobai}"
DAILY_CAP="${DAILY_CAP:-3}"
LLM_PROVIDER="${LLM_PROVIDER:-none}"
TIME_ZONE="${TIME_ZONE:-Etc/UTC}"
BUDGET="$JOBAI_BUDGET_LIMIT_USD"

[[ "$PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "PROJECT '$PROJECT' is not a valid project id"
[[ "$REGION" =~ ^[a-z]+-[a-z]+[0-9]+$ ]] || die "REGION '$REGION' is not a region name like us-central1"
[[ "$APPLICANT_EMAIL" =~ ^[^@[:space:],]+@[^@[:space:],]+\.[^@[:space:],]+$ ]] || die "APPLICANT_EMAIL is not an email address"
[[ "$PREFIX" =~ ^[a-z][a-z0-9-]{1,18}[a-z0-9]$ ]] || die "PREFIX must be 3-20 characters: lowercase letters, digits, hyphens"
[[ "$BUDGET" =~ ^[0-9]+(\.[0-9]{1,2})?$ ]] && [[ ! "$BUDGET" =~ ^0+(\.0+)?$ ]] || die "JOBAI_BUDGET_LIMIT_USD must be a positive amount like 20 or 12.50"
[[ "$DAILY_CAP" =~ ^[0-9]+$ ]] || die "DAILY_CAP must be a whole number"
case "$LLM_PROVIDER" in none|vertex) ;; *) die "LLM_PROVIDER must be none or vertex in this kit (other providers: docs/own-cloud.md)" ;; esac
[[ "$TIME_ZONE" =~ ^[A-Za-z_]+(/[A-Za-z0-9_+-]+)*$ ]] || die "TIME_ZONE must be a tz name like Etc/UTC or America/Chicago"
[ -z "${BILLING_ACCOUNT:-}" ] || [[ "$BILLING_ACCOUNT" =~ ^[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$ ]] || die "BILLING_ACCOUNT must look like 0X0X0X-0X0X0X-0X0X0X"

# ---- never the developer's own project --------------------------------------------------------------------------------------------
# The project id of the developer's personal installation is kept here only as a SHA-256 hash, so the id itself is not part of this kit.
# Nobody should deploy into it by accident (for example with an id copied from old notes or the repository history).
DEVELOPER_PROJECT_SHA256="28d062868c33eaaba1306b9a77679414cc08c1a0bb423e0ca26125fd2b36b5d0"
sha256() {
  if command -v sha256sum >/dev/null 2>&1; then printf %s "$1" | sha256sum | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then printf %s "$1" | shasum -a 256 | cut -d' ' -f1
  else echo "no-sha256-tool"; fi
}
PH="$(sha256 "$PROJECT")"
[ "$PH" != "no-sha256-tool" ] || die "neither sha256sum nor shasum is installed, so the project check cannot run"
if [ "$PH" = "$DEVELOPER_PROJECT_SHA256" ] && [ "${ALLOW_DEVELOPER_PROJECT:-}" != "yes" ]; then
  die "PROJECT is the JobAI developer's personal project. Use a project you created yourself.
(Only the developer, deploying into that project on purpose, sets ALLOW_DEVELOPER_PROJECT=yes.)"
fi

# ---- names (all from PREFIX) -------------------------------------------------------------------------------------------------------
DATA_BUCKET="${PROJECT}-${PREFIX}-data"           # resumes and screenshots
PROFILE_BUCKET="${PROJECT}-${PREFIX}-profile"     # profile.yml, bank.yml (+ evidence/): read-only to the runtime
REPO="$PREFIX"
IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short=10 HEAD 2>/dev/null || date -u +%Y%m%d%H%M%S)}"
[[ "$IMAGE_TAG" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || die "IMAGE_TAG must be letters, digits, dots, hyphens or underscores"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${REPO}/jobai:${IMAGE_TAG}"
RUNNER="${PREFIX}-runner@${PROJECT}.iam.gserviceaccount.com"
SCHED="${PREFIX}-scheduler@${PROJECT}.iam.gserviceaccount.com"
SERVICE="${PREFIX}-dashboard"
SECRET_PW="${PREFIX}-dashboard-password"; SECRET_SESSION="${PREFIX}-session-secret"; SECRET_LINK="${PREFIX}-link-token"
SECRET_GMAIL="${PREFIX}-gmail-token"              # created by you later, only if you connect Gmail (docs/own-cloud.md)
PROFILE_MOUNT="/jobai-profile"
GCLOUD="${GCLOUD:-gcloud}"
SLEEP="${SLEEP:-20}"                              # new service accounts need a moment before roles can be granted

# ---- profile files -----------------------------------------------------------------------------------------------------------------
if [ -z "${PROFILE_SRC:-}" ]; then
  H="${JOBAI_HOME:-$HOME/.jobai}"
  if [ -f "$H/profile/profile.yml" ]; then PROFILE_SRC="$H/profile"; else PROFILE_SRC="$H"; fi
fi
PROFILE_FILES=()
for f in profile.yml bank.yml; do
  if [ -f "$PROFILE_SRC/$f" ]; then PROFILE_FILES+=("$PROFILE_SRC/$f")
  elif [ "$MODE" = apply ]; then die "$PROFILE_SRC/$f not found. Run \`jobai init\` first, or set PROFILE_SRC to the folder with profile.yml and bank.yml"
  else echo "note: $PROFILE_SRC/$f not found (--apply will refuse until it exists)" >&2; PROFILE_FILES+=("$PROFILE_SRC/$f"); fi
done
for f in master_resume.tex immigration_owner_rules.json pilot_unresolved.json evidence_manifest.json; do   # optional per-user data files
  [ ! -f "$PROFILE_SRC/$f" ] || PROFILE_FILES+=("$PROFILE_SRC/$f")
done
if [ -n "${EVIDENCE_DIR:-}" ] && [ ! -d "$EVIDENCE_DIR" ]; then
  [ "$MODE" = apply ] && die "EVIDENCE_DIR '$EVIDENCE_DIR' is not a folder" || echo "note: EVIDENCE_DIR '$EVIDENCE_DIR' is not a folder" >&2
fi

# ---- the upload must stay an allow-list -----------------------------------------------------------------------------------------------
# Cloud Build uploads the working tree minus .gcloudignore. That file is an allow-list (Dockerfile, requirements.txt, src/, config/); without
# it the upload would carry everything in this folder, secrets and data included.
[ -f .gcloudignore ] && [ "$(grep -v '^#' .gcloudignore | grep -v '^[[:space:]]*$' | head -1)" = "/*" ] \
  || die ".gcloudignore is missing or is not an allow-list starting with /*; the image upload could carry private files"

# ---- execution helpers ------------------------------------------------------------------------------------------------------------
show() { printf '+ gcloud'; printf ' %q' "$@"; printf '\n'; }
g() {                         # print, and with --apply run, one gcloud command against PROJECT
  show --project "$PROJECT" "$@"
  [ "$MODE" = apply ] || return 0
  "$GCLOUD" --project "$PROJECT" "$@"
}
g_soft() { g "$@" || echo "WARN: the command above failed; continuing" >&2; }
exists() {                    # describe check: in a dry run it is printed and treated as "not there yet"
  printf '# check: '; show --project "$PROJECT" "$@"
  [ "$MODE" = apply ] || return 1
  "$GCLOUD" --project "$PROJECT" "$@" >/dev/null 2>&1
}
value() {                     # value <placeholder> <args...>: a gcloud read whose output the next steps need
  local ph="$1"; shift
  printf '# read: ' >&2; show --project "$PROJECT" "$@" >&2
  if [ "$MODE" = apply ]; then "$GCLOUD" --project "$PROJECT" "$@"; else echo "$ph"; fi
}
bind() {                      # bind <member> <role> [tries]: retried while a new service account propagates
  local i
  show --project "$PROJECT" projects add-iam-policy-binding "$PROJECT" --member="$1" --role="$2" --condition=None
  [ "$MODE" = apply ] || return 0
  for i in $(seq 1 "${3:-6}"); do
    "$GCLOUD" --project "$PROJECT" projects add-iam-policy-binding "$PROJECT" --member="$1" --role="$2" --condition=None >/dev/null 2>&1 && return 0
    sleep "$SLEEP"
  done
  echo "bind failed: $1 $2" >&2; return 1
}
rand() {                      # 48 hex characters from openssl, else from Python's secrets module
  if command -v openssl >/dev/null 2>&1; then openssl rand -hex 24 | tr -d '\n'
  else python3 -c 'import secrets;print(secrets.token_hex(24),end="")'; fi
}
mk_secret() {                 # a random value generated here and piped straight in; never printed, never written to a file
  if exists secrets describe "$1"; then echo "  $1 exists; kept"; return 0; fi
  printf '+ <random value> | gcloud --project %q secrets create %q --data-file=- --replication-policy=automatic\n' "$PROJECT" "$1"
  [ "$MODE" = apply ] || return 0
  rand | "$GCLOUD" --project "$PROJECT" secrets create "$1" --data-file=- --replication-policy=automatic >/dev/null
}
step() { printf '\n== %s\n' "$*"; }

# ---- confirm -------------------------------------------------------------------------------------------------------------------------
echo "JobAI own-cloud setup ($MODE)"
echo "  project=$PROJECT region=$REGION prefix=$PREFIX applicant=$APPLICANT_EMAIL budget=\$$BUDGET daily_cap=$DAILY_CAP llm=$LLM_PROVIDER"
echo "  profile from $PROFILE_SRC -> gs://$PROFILE_BUCKET (mounted read-only at $PROFILE_MOUNT)"
echo "  starts PAUSED, AUTO_SUBMIT=false, schedules paused, dashboard password-protected"
if [ "$MODE" = apply ]; then
  command -v "$GCLOUD" >/dev/null 2>&1 || die "gcloud not found (install the Google Cloud CLI, then: gcloud auth login)"
  if [ "${CONFIRM_PROJECT:-}" != "$PROJECT" ]; then
    [ -t 0 ] || die "--apply without a terminal needs CONFIRM_PROJECT=$PROJECT"
    read -r -p "This creates billable resources in '$PROJECT'. Type the project id to continue: " ans
    [ "$ans" = "$PROJECT" ] || die "the project id did not match; nothing was changed"
  fi
else
  echo "  DRY RUN: the commands are printed below and none is executed. Re-run with --apply to execute them."
fi

# ---- 1. APIs and storage ------------------------------------------------------------------------------------------------------------
step "Enable APIs"
APIS="run.googleapis.com firestore.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com \
cloudscheduler.googleapis.com storage.googleapis.com iam.googleapis.com cloudresourcemanager.googleapis.com"
[ "$LLM_PROVIDER" != vertex ] || APIS="$APIS aiplatform.googleapis.com"
[ -z "${BILLING_ACCOUNT:-}" ] || APIS="$APIS billingbudgets.googleapis.com pubsub.googleapis.com"
# shellcheck disable=SC2086
g services enable $APIS

step "Firestore (native mode)"
exists firestore databases describe || g firestore databases create --location="$REGION" --type=firestore-native

step "Buckets (private: uniform access, public access prevented)"
for b in "$DATA_BUCKET" "$PROFILE_BUCKET"; do
  exists storage buckets describe "gs://$b" || \
    g storage buckets create "gs://$b" --location="$REGION" --uniform-bucket-level-access --public-access-prevention
done

step "Artifact Registry"
exists artifacts repositories describe "$REPO" --location="$REGION" || \
  g artifacts repositories create "$REPO" --repository-format=docker --location="$REGION"

# ---- 2. identities and least-privilege roles ------------------------------------------------------------------------------------------
step "Service accounts and roles"
for sa in "${PREFIX}-runner" "${PREFIX}-scheduler"; do
  exists iam service-accounts describe "${sa}@${PROJECT}.iam.gserviceaccount.com" || g iam service-accounts create "$sa" --display-name="$sa"
done
[ "$MODE" != apply ] || sleep "$SLEEP"
RUNNER_ROLES="roles/datastore.user roles/secretmanager.secretAccessor roles/logging.logWriter"
[ "$LLM_PROVIDER" != vertex ] || RUNNER_ROLES="$RUNNER_ROLES roles/aiplatform.user"
for role in $RUNNER_ROLES; do bind "serviceAccount:$RUNNER" "$role"; done
g storage buckets add-iam-policy-binding "gs://$DATA_BUCKET" --member="serviceAccount:$RUNNER" --role=roles/storage.objectAdmin
g storage buckets add-iam-policy-binding "gs://$PROFILE_BUCKET" --member="serviceAccount:$RUNNER" --role=roles/storage.objectViewer
bind "serviceAccount:$SCHED" roles/run.invoker
PN="$(value '<PROJECT_NUMBER>' projects describe "$PROJECT" --format='value(projectNumber)')"
for acct in "${PN}-compute@developer.gserviceaccount.com" "${PN}@cloudbuild.gserviceaccount.com"; do   # Cloud Build pushes the image
  for role in roles/artifactregistry.writer roles/logging.logWriter roles/storage.objectViewer; do
    bind "serviceAccount:$acct" "$role" 1 || echo "WARN: could not grant $role to $acct (fine if your builds use another account)" >&2
  done
done

# ---- 3. secrets and your profile ----------------------------------------------------------------------------------------------------
step "Dashboard secrets (random values, never printed)"
mk_secret "$SECRET_PW"; mk_secret "$SECRET_SESSION"; mk_secret "$SECRET_LINK"

step "Your profile (private bucket, mounted read-only into every container at $PROFILE_MOUNT)"
g storage cp "${PROFILE_FILES[@]}" "gs://$PROFILE_BUCKET/"
EVIDENCE_ENV=""
if [ -n "${EVIDENCE_DIR:-}" ]; then
  g storage rsync "$EVIDENCE_DIR" "gs://$PROFILE_BUCKET/evidence" --recursive
  EVIDENCE_ENV=",JOBAI_EVIDENCE_BUCKET=$PROFILE_BUCKET,JOBAI_EVIDENCE_PREFIX=evidence"
fi

# ---- 4. image ---------------------------------------------------------------------------------------------------------------------
step "Build the image (Cloud Build; the upload is the .gcloudignore allow-list)"
g builds submit --tag "$IMAGE" --timeout=1800 .

# ---- 5. services and jobs ---------------------------------------------------------------------------------------------------------
COMMON_ENV="JOBAI_STORE=firestore,GCP_PROJECT=$PROJECT,JOBAI_BUCKET=$DATA_BUCKET,APPLICANT_EMAIL=$APPLICANT_EMAIL,AUTO_SUBMIT=false,DAILY_CAP=$DAILY_CAP"
COMMON_ENV="$COMMON_ENV,JOBAI_LLM_PROVIDER=$LLM_PROVIDER,JOBAI_BUDGET_LIMIT_USD=$BUDGET,JOBAI_PROFILE_DIR=$PROFILE_MOUNT,GMAIL_TOKEN_SECRET=$SECRET_GMAIL$EVIDENCE_ENV"
VOLUME=(--add-volume "name=profile,type=cloud-storage,bucket=$PROFILE_BUCKET,readonly=true" --add-volume-mount "volume=profile,mount-path=$PROFILE_MOUNT")

step "Deploy the dashboard (password required: DASHBOARD_OPEN=false and the password secret bound)"
g run deploy "$SERVICE" --image "$IMAGE" --region "$REGION" --service-account "$RUNNER" --allow-unauthenticated \
  --execution-environment gen2 --memory 1Gi --cpu 1 --min-instances 0 --max-instances 1 --port 8080 \
  --set-env-vars "$COMMON_ENV,DASHBOARD_OPEN=false,BUDGET_PUSH_SA=$SCHED" \
  --set-secrets "DASHBOARD_PASSWORD=$SECRET_PW:latest,SESSION_SECRET=$SECRET_SESSION:latest,DASHBOARD_LINK_TOKEN=$SECRET_LINK:latest" \
  "${VOLUME[@]}"
URL="$(value 'https://<dashboard-url>' run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
g run services update "$SERVICE" --region "$REGION" --update-env-vars "SERVICE_URL=$URL"

step "Deploy jobs"
deploy_job() {  # name, cpu, memory, args   (the browser runs need 2 CPU / 4Gi; mail checks and the pause step need little)
  local name="$1" cpu="$2" mem="$3"; shift 3
  g run jobs deploy "$name" --image "$IMAGE" --region "$REGION" --service-account "$RUNNER" \
    --cpu "$cpu" --memory "$mem" --task-timeout 10800 --max-retries 0 --tasks 1 \
    --command python "--args=$*" \
    --set-env-vars "$COMMON_ENV,DAILY_APPLY=false" "${VOLUME[@]}"
}
deploy_job "${PREFIX}-daily" 2 4Gi "-m,jobai.cli,daily"
deploy_job "${PREFIX}-apply" 2 4Gi "-m,jobai.cli,apply"
deploy_job "${PREFIX}-sync" 1 1Gi "-m,jobai.cli,sync"
deploy_job "${PREFIX}-reconcile" 1 1Gi "-m,jobai.cli,reconcile"

step "Start PAUSED: record Pause in the store before any schedule exists"
# runstate.pause() is what the dashboard's Pause button calls. The code has no commas because gcloud splits --args on commas.
deploy_job "${PREFIX}-pause" 1 1Gi "-c,import jobai.config as c;import jobai.store as s;import jobai.runstate as r;print(r.pause(s.open_store(c.load_config()))['mode'])"
g run jobs execute "${PREFIX}-pause" --region "$REGION" --wait

step "Schedules (created, then paused at once; you resume them yourself)"
sched() {  # name, cron, job
  local uri="https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/$3:run"
  local verb state
  if exists scheduler jobs describe "$1" --location "$REGION"; then verb=update; else verb=create; fi
  g scheduler jobs $verb http "$1" --location "$REGION" --schedule "$2" --time-zone "$TIME_ZONE" \
    --uri "$uri" --http-method POST --oauth-service-account-email "$SCHED"
  # Cloud Scheduler pauses only an ENABLED job (a PAUSED one is refused), and a re-run finds the schedules already paused.
  state="$(value ENABLED scheduler jobs describe "$1" --location "$REGION" --format='value(state)')" || state=ENABLED
  if [ "$state" = PAUSED ]; then echo "  $1 already paused"; else g scheduler jobs pause "$1" --location "$REGION"; fi
}
sched "${PREFIX}-daily"     "0 8 * * *"    "${PREFIX}-daily"
sched "${PREFIX}-apply"     "0 13 * * *"   "${PREFIX}-apply"
sched "${PREFIX}-sync"      "0 */3 * * *"  "${PREFIX}-sync"
sched "${PREFIX}-reconcile" "*/30 * * * *" "${PREFIX}-reconcile"

# ---- 6. billing budget (optional, needs Billing Account Administrator) ----------------------------------------------------------------
step "Billing budget"
if [ -n "${BILLING_ACCOUNT:-}" ]; then
  exists pubsub topics describe "${PREFIX}-budget" || g pubsub topics create "${PREFIX}-budget"
  exists pubsub subscriptions describe "${PREFIX}-budget-push" || \
    g pubsub subscriptions create "${PREFIX}-budget-push" --topic "${PREFIX}-budget" \
      --push-endpoint "$URL/internal/budget-alert" --push-auth-service-account "$SCHED" --push-auth-token-audience "$URL"
  # A budget lives on the billing account, not in the project, and `budgets create` has no "already exists": look it up by name first so a
  # re-run never adds a second budget. --billing-project bills the Budget API call to YOUR project (gcloud's own client project otherwise).
  BUDGET_NAME="$(value '' billing budgets list --billing-account="$BILLING_ACCOUNT" --billing-project="$PROJECT" \
    --filter="displayName=${PREFIX}-budget" --format='value(name)' | head -1)" || BUDGET_NAME=""
  if [ -n "$BUDGET_NAME" ]; then
    g_soft billing budgets update "$BUDGET_NAME" --billing-account="$BILLING_ACCOUNT" --billing-project="$PROJECT" \
      --budget-amount="${BUDGET}USD"
  else
    g_soft billing budgets create --billing-account="$BILLING_ACCOUNT" --billing-project="$PROJECT" --display-name="${PREFIX}-budget" \
      --budget-amount="${BUDGET}USD" --filter-projects="projects/$PROJECT" \
      --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
      --notifications-rule-pubsub-topic="projects/$PROJECT/topics/${PREFIX}-budget"
  fi
else
  echo "No BILLING_ACCOUNT set: no Cloud Billing budget was created. JobAI's own limit (\$$BUDGET) is an estimate, not your bill."
  echo "Create a budget with an alert yourself: Cloud Console > Billing > Budgets & alerts (docs/own-cloud.md)."
fi

step "Done ($MODE)"
echo "Dashboard: $URL   (paused; AUTO_SUBMIT=false; every schedule paused)"
echo "Sign-in password: gcloud secrets versions access latest --secret=$SECRET_PW --project $PROJECT"
[ "$MODE" = apply ] || echo "Nothing was executed. Re-run with --apply to create these resources."
