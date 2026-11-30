"""The own-cloud kit (deploy/gcp/setup.sh) and the CI workflow file.

The kit runs against a stub gcloud in a throwaway copy of the repository layout: no test can reach a real Google Cloud project, and no test
reads the real ~/.jobai (HOME and JOBAI_HOME point into the test's temp folder)."""
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "deploy" / "gcp" / "setup.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "test.yml"
P = "my-jobai-test"
REQUIRED = {"PROJECT": P, "REGION": "us-central1", "APPLICANT_EMAIL": "pat@example.com", "JOBAI_BUDGET_LIMIT_USD": "20"}

pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"),
                                reason="the kit is a bash script; on Windows CI only parses it (bash -n)")

# Records every call (one tab-separated line), answers reads, and says "not found" to every other describe so the create path runs.
# A secret's value is read from stdin and only its length is logged.
STUB = r"""#!/usr/bin/env bash
line=""; for a in "$@"; do line="$line$a	"; done
case " $* " in
  *" secrets create "*) v="$(cat)"; echo "${line}<stdin:${#v} chars>" >> "$CALLS"; exit 0 ;;
esac
echo "$line" >> "$CALLS"
case " $* " in
  *"value(projectNumber)"*) echo 123456789; exit 0 ;;
  *"value(status.url)"*) echo https://dash.example.run.app; exit 0 ;;
  *" describe "*) exit 1 ;;
esac
exit 0
"""


@pytest.fixture
def kit(tmp_path):
    repo = tmp_path / "repo"
    (repo / "deploy" / "gcp").mkdir(parents=True)
    shutil.copy(KIT, repo / "deploy" / "gcp" / "setup.sh")
    shutil.copy(ROOT / ".gcloudignore", repo / ".gcloudignore")
    prof = tmp_path / "profile"
    prof.mkdir()
    (prof / "profile.yml").write_text("schema_version: 1\n", encoding="utf-8")
    (prof / "bank.yml").write_text("schema_version: 1\n", encoding="utf-8")
    stub = tmp_path / "gcloud"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / "home").mkdir()
    return {"repo": repo, "tmp": tmp_path, "profile": prof, "calls": tmp_path / "calls.log"}


def run(kit, *args, drop=(), **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("PROJECT", "REGION", "APPLICANT_EMAIL", "JOBAI_BUDGET_LIMIT_USD", "GCP_PROJECT", "PREFIX", "PROFILE_SRC", "EVIDENCE_DIR",
                        "BILLING_ACCOUNT", "CONFIRM_PROJECT", "ALLOW_DEVELOPER_PROJECT", "LLM_PROVIDER")}
    env.update({"HOME": str(kit["tmp"] / "home"), "JOBAI_HOME": str(kit["tmp"] / "home" / ".jobai"), "GCLOUD": str(kit["tmp"] / "gcloud"),
                "CALLS": str(kit["calls"]), "SLEEP": "0", "IMAGE_TAG": "testtag", "PROFILE_SRC": str(kit["profile"])})
    env.update({k: v for k, v in REQUIRED.items() if k not in drop})
    env.update(extra)
    return subprocess.run(["bash", str(kit["repo"] / "deploy" / "gcp" / "setup.sh"), *args], cwd=kit["tmp"], env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, encoding="utf-8", errors="replace")


def calls(kit):
    return [c.rstrip("\t").split("\t") for c in kit["calls"].read_text(encoding="utf-8").splitlines() if c.strip()] if kit["calls"].exists() else []


def joined(kit):
    return [" ".join(c) for c in calls(kit)]


def developer_project():
    """The developer's project id, read from the developer's own deploy script (absent from a public export: the test then skips)."""
    src = ROOT / "deploy" / "deploy.sh"
    m = re.search(r'PROJECT="\$\{GCP_PROJECT:-([a-z0-9-]+)\}"', src.read_text(encoding="utf-8")) if src.exists() else None
    if not m:
        pytest.skip("deploy/deploy.sh with the developer's default project is not in this tree")
    return m.group(1)


# --- dry run is the default ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("args", [(), ("--dry-run",)])
def test_dry_run_is_the_default_and_executes_nothing(kit, args):
    r = run(kit, *args)
    assert r.returncode == 0, r.stderr
    assert calls(kit) == []
    out = r.stdout
    assert "DRY RUN" in out and "Nothing was executed" in out
    assert f"+ gcloud --project {P} run deploy {'jobai-dashboard'}" in out
    assert "AUTO_SUBMIT=false" in out and "AUTO_SUBMIT=true" not in out
    assert out.count("scheduler jobs pause") == 4
    assert f"builds submit --tag us-central1-docker.pkg.dev/{P}/jobai/jobai:testtag" in out


def test_dry_run_prints_the_describe_checks_too(kit):
    out = run(kit).stdout
    assert f"# check: + gcloud --project {P} firestore databases describe" in out
    assert f"# check: + gcloud --project {P} secrets describe jobai-dashboard-password" in out


def test_unknown_arguments_are_refused(kit):
    r = run(kit, "--aply")
    assert r.returncode == 2 and "unknown argument" in r.stderr and calls(kit) == []


# --- required settings ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("var", sorted(REQUIRED))
@pytest.mark.parametrize("mode", [(), ("--apply",)])
def test_each_required_setting_is_refused_when_missing(kit, var, mode):
    r = run(kit, *mode, drop=(var,), CONFIRM_PROJECT=P)
    assert r.returncode == 2 and "refused" in r.stderr and var in r.stderr
    assert calls(kit) == []


def test_gcp_project_from_another_installation_is_not_used_as_project(kit):
    r = run(kit, drop=("PROJECT",), GCP_PROJECT="someone-elses-project")
    assert r.returncode == 2 and "PROJECT" in r.stderr and "someone-elses-project" not in r.stdout


@pytest.mark.parametrize("var,value", [("JOBAI_BUDGET_LIMIT_USD", "0"), ("JOBAI_BUDGET_LIMIT_USD", "abc"), ("JOBAI_BUDGET_LIMIT_USD", "-5"),
                                       ("APPLICANT_EMAIL", "not-an-email"), ("APPLICANT_EMAIL", "a@example.com,AUTO_SUBMIT=true"),
                                       ("PROJECT", "Bad_Project"), ("REGION", "us central"), ("PREFIX", "X"), ("LLM_PROVIDER", "openai"),
                                       ("DAILY_CAP", "lots"), ("BILLING_ACCOUNT", "123")])
def test_bad_values_are_refused(kit, var, value):
    r = run(kit, **{var: value})
    assert r.returncode == 2 and "refused" in r.stderr and calls(kit) == []


# --- never the developer's project ---------------------------------------------------------------------------------------------------
def test_the_kit_holds_only_a_hash_of_the_developers_project():
    dev = developer_project()
    text = KIT.read_text(encoding="utf-8")
    assert dev not in text
    assert hashlib.sha256(dev.encode()).hexdigest() in text


@pytest.mark.parametrize("mode", [(), ("--apply",)])
def test_the_developers_project_is_refused_without_the_override(kit, mode):
    dev = developer_project()
    r = run(kit, *mode, PROJECT=dev, CONFIRM_PROJECT=dev)
    assert r.returncode == 2 and "developer's personal project" in r.stderr
    assert calls(kit) == [] and dev not in r.stdout


def test_the_override_lets_the_developer_dry_run_his_own_project(kit):
    dev = developer_project()
    r = run(kit, PROJECT=dev, ALLOW_DEVELOPER_PROJECT="yes")
    assert r.returncode == 0, r.stderr
    assert calls(kit) == []


def test_the_kit_and_its_guide_name_no_developer_values():
    src = (ROOT / "deploy" / "deploy.sh").read_text(encoding="utf-8") if (ROOT / "deploy" / "deploy.sh").exists() else ""
    values = re.findall(r'"\$\{(?:GCP_PROJECT|APPLICANT_EMAIL):-([^}]+)\}"', src)
    if not values:
        pytest.skip("deploy/deploy.sh with the developer's defaults is not in this tree")
    for f in (KIT, ROOT / "docs" / "own-cloud.md"):
        text = f.read_text(encoding="utf-8")
        for v in values:
            assert v not in text, f"{f.name} names {v}"


# --- --apply against the stub --------------------------------------------------------------------------------------------------------
def test_apply_needs_the_typed_project_confirmation(kit):
    r = run(kit, "--apply")
    assert r.returncode == 2 and "CONFIRM_PROJECT" in r.stderr and calls(kit) == []
    r = run(kit, "--apply", CONFIRM_PROJECT="other-project")
    assert r.returncode == 2 and calls(kit) == []


def test_apply_refuses_without_the_profile_files(kit):
    (kit["profile"] / "bank.yml").unlink()
    r = run(kit, "--apply", CONFIRM_PROJECT=P)
    assert r.returncode == 2 and "bank.yml" in r.stderr and calls(kit) == []


def test_apply_refuses_when_the_upload_is_not_an_allowlist(kit):
    (kit["repo"] / ".gcloudignore").unlink()
    r = run(kit, "--apply", CONFIRM_PROJECT=P)
    assert r.returncode == 2 and ".gcloudignore" in r.stderr and calls(kit) == []


def test_apply_issues_the_expected_commands_paused_with_auto_submit_off(kit):
    r = run(kit, "--apply", CONFIRM_PROJECT=P)
    assert r.returncode == 0, r.stderr
    cs, js = calls(kit), joined(kit)
    assert cs and all(c[:2] == ["--project", P] for c in cs)                 # every call is pinned to the user's project

    def first(pred):
        return next(i for i, c in enumerate(js) if pred(c))

    dash = js[first(lambda c: " run deploy jobai-dashboard " in c)]
    assert "AUTO_SUBMIT=false" in dash and "DASHBOARD_OPEN=false" in dash and "--allow-unauthenticated" in dash
    assert "DASHBOARD_PASSWORD=jobai-dashboard-password:latest" in dash and "SESSION_SECRET=jobai-session-secret:latest" in dash
    assert f"APPLICANT_EMAIL=pat@example.com" in dash and "JOBAI_BUDGET_LIMIT_USD=20" in dash and f"GCP_PROJECT={P}" in dash
    assert "JOBAI_PROFILE_DIR=/jobai-profile" in dash
    assert f"name=profile,type=cloud-storage,bucket={P}-jobai-profile,readonly=true" in dash
    assert "volume=profile,mount-path=/jobai-profile" in dash
    assert not [c for c in js if "AUTO_SUBMIT=true" in c or "DASHBOARD_OPEN=true" in c]

    jobs = [c for c in js if " run jobs deploy " in c]
    assert sorted(c.split(" run jobs deploy ")[1].split()[0] for c in jobs) == \
        ["jobai-apply", "jobai-daily", "jobai-pause", "jobai-reconcile", "jobai-sync"]
    assert all("AUTO_SUBMIT=false" in c and "JOBAI_PROFILE_DIR=/jobai-profile" in c and "readonly=true" in c for c in jobs)

    # Pause is recorded in the store before any schedule exists, and every schedule is paused right after it is created
    pause_run = first(lambda c: "run jobs execute jobai-pause" in c and "--wait" in c)
    pause_job = js[first(lambda c: " run jobs deploy jobai-pause " in c)]
    assert "runstate as r" in pause_job and "r.pause(" in pause_job
    creates = [i for i, c in enumerate(js) if " scheduler jobs create http " in c]
    assert len(creates) == 4 and pause_run < min(creates)
    for i in creates:
        name = cs[i][cs[i].index("http") + 1]
        assert cs[i + 1][2:5] == ["scheduler", "jobs", "describe"] and cs[i + 1][-1] == "--format=value(state)"   # paused only if ENABLED
        assert cs[i + 2][2:] == ["scheduler", "jobs", "pause", name, "--location", "us-central1"]

    # the profile goes to the private bucket; the secrets are random values piped in, never on a command line or in the output
    cp = js[first(lambda c: " storage cp " in c)]
    assert str(kit["profile"] / "profile.yml") in cp and str(kit["profile"] / "bank.yml") in cp and cp.endswith(f"gs://{P}-jobai-profile/")
    secrets = [c for c in js if " secrets create " in c]
    assert len(secrets) == 3 and all("<stdin:48 chars>" in c for c in secrets)
    assert "--public-access-prevention" in js[first(lambda c: f"buckets create gs://{P}-jobai-profile" in c)]
    assert js[first(lambda c: f"gs://{P}-jobai-profile --member" in c)].endswith("--role=roles/storage.objectViewer")
    assert f"builds submit --tag us-central1-docker.pkg.dev/{P}/jobai/jobai:testtag" in js[first(lambda c: "builds submit" in c)]
    assert not [c for c in js if "aiplatform" in c]                          # LLM_PROVIDER defaults to none
    assert not [c for c in js if "billing budgets" in c]                     # no BILLING_ACCOUNT, no budget calls
    assert "No BILLING_ACCOUNT set" in r.stdout


def test_apply_names_every_resource_from_the_prefix(kit):
    r = run(kit, "--apply", CONFIRM_PROJECT=P, PREFIX="pat-jobs")
    assert r.returncode == 0, r.stderr
    js = joined(kit)
    assert any(" run deploy pat-jobs-dashboard " in c for c in js)
    assert any("service-accounts create pat-jobs-runner" in c for c in js)
    assert any("secrets create pat-jobs-dashboard-password" in c for c in js)
    assert not [c for c in js if re.search(r"\bjobai-(dashboard|runner|scheduler|daily|apply|sync|reconcile|pause)\b", c)]


def test_apply_with_a_billing_account_creates_a_budget_at_the_users_limit(kit):
    r = run(kit, "--apply", CONFIRM_PROJECT=P, BILLING_ACCOUNT="0A0A0A-1B1B1B-2C2C2C", JOBAI_BUDGET_LIMIT_USD="12.50")
    assert r.returncode == 0, r.stderr
    b = next(c for c in joined(kit) if " billing budgets create " in c)
    assert "--billing-account=0A0A0A-1B1B1B-2C2C2C" in b and "--budget-amount=12.50USD" in b and f"--filter-projects=projects/{P}" in b
    sub = next(c for c in joined(kit) if " pubsub subscriptions create " in c)
    assert "https://dash.example.run.app/internal/budget-alert" in sub


# A second run, as docs/own-cloud.md ("Updating") tells the user to do: every resource now exists and every schedule is PAUSED.
RERUN_STUB = r"""#!/usr/bin/env bash
line=""; for a in "$@"; do line="$line$a	"; done
echo "$line" >> "$CALLS"
case " $* " in
  *" secrets create "*) cat >/dev/null; exit 0 ;;
  *"value(projectNumber)"*) echo 123456789; exit 0 ;;
  *"value(status.url)"*) echo https://dash.example.run.app; exit 0 ;;
  *"value(state)"*) echo PAUSED; exit 0 ;;
  *" budgets list "*) echo billingAccounts/0A0A0A-1B1B1B-2C2C2C/budgets/b-1; exit 0 ;;
  *" scheduler jobs pause "*) echo "FAILED_PRECONDITION: job is not ENABLED" >&2; exit 1 ;;
  *" describe "*) exit 0 ;;
esac
exit 0
"""


def test_a_rerun_creates_nothing_twice_and_leaves_paused_schedules_alone(kit):
    (kit["tmp"] / "gcloud").write_text(RERUN_STUB)
    r = run(kit, "--apply", CONFIRM_PROJECT=P, BILLING_ACCOUNT="0A0A0A-1B1B1B-2C2C2C")
    assert r.returncode == 0, r.stderr
    js = joined(kit)
    creates = [c for c in js if re.search(r" (create|create http) ", c)]
    assert not creates, creates                                               # no second bucket, secret, schedule, topic or budget
    assert not [c for c in js if " scheduler jobs pause " in c]                # already PAUSED: pausing again is refused by the API
    assert [c for c in js if " billing budgets update billingAccounts/0A0A0A-1B1B1B-2C2C2C/budgets/b-1 " in c]
    assert all("--billing-project" in c for c in js if " billing budgets " in c)


def test_dry_run_never_calls_gcloud_even_with_every_option(kit):
    ev = kit["tmp"] / "evidence"
    ev.mkdir()
    r = run(kit, BILLING_ACCOUNT="0A0A0A-1B1B1B-2C2C2C", LLM_PROVIDER="vertex", EVIDENCE_DIR=str(ev))
    assert r.returncode == 0, r.stderr
    assert calls(kit) == []                                                    # not even a read: a dry run needs no gcloud and no login
    assert "billing budgets create" in r.stdout and "--billing-project" in r.stdout


def _shipped(rel: str) -> bool:
    """True when the release export (scripts/release/export.py) would copy this path into the public release."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("jobai_release_export", ROOT / "scripts" / "release" / "export.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.allowed(rel)


def test_no_owner_values_in_the_shipped_kit_docs_or_code():
    """A literal project-<hex> id, a *.run.app host or a real-looking billing account must never ship. Developer-only files that the
    release export leaves out (deploy/deploy.sh, deploy/release.sh) are not checked here; the export's own scan covers the copy."""
    bad = re.compile(r"project-[0-9a-f]{8}\b|\b[a-z0-9-]+-[a-z0-9]{10}-[a-z]{2}\.a\.run\.app|[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}")
    hits = []
    for top in ("deploy", "docs", "src", "config"):
        for f in (ROOT / top).rglob("*"):
            if f.is_file() and f.suffix in {".sh", ".md", ".py", ".toml", ".yml", ".yaml", ".json", ".html", ""} and _shipped(f.relative_to(ROOT).as_posix()):
                for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                    if bad.search(line) and "0X0X0X" not in line and "XXXXXX" not in line:
                        hits.append(f"{f.relative_to(ROOT)}:{n}")
    assert not hits, hits


def test_apply_with_evidence_uploads_it_and_points_the_runtime_at_it(kit):
    ev = kit["tmp"] / "evidence"
    ev.mkdir()
    (ev / "facts.json").write_text("{}", encoding="utf-8")
    r = run(kit, "--apply", CONFIRM_PROJECT=P, EVIDENCE_DIR=str(ev))
    assert r.returncode == 0, r.stderr
    js = joined(kit)
    assert any(f"storage rsync {ev} gs://{P}-jobai-profile/evidence --recursive" in c for c in js)
    dash = next(c for c in js if " run deploy " in c)
    assert f"JOBAI_EVIDENCE_BUCKET={P}-jobai-profile" in dash and "JOBAI_EVIDENCE_PREFIX=evidence" in dash


def test_vertex_adds_only_its_api_and_role(kit):
    r = run(kit, "--apply", CONFIRM_PROJECT=P, LLM_PROVIDER="vertex")
    assert r.returncode == 0, r.stderr
    js = joined(kit)
    assert any("aiplatform.googleapis.com" in c for c in js if " services enable " in c)
    assert any("--role=roles/aiplatform.user" in c for c in js)


def test_the_kit_calls_gcloud_only_through_the_stub_hook():
    """Every gcloud call goes through $GCLOUD, so a test run can never reach a real project."""
    bare = []
    for n, line in enumerate(KIT.read_text(encoding="utf-8").splitlines(), 1):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        code = re.sub(r"'[^']*'|\"[^\"]*\"", "''", code)              # text inside quotes is printed, not run
        if re.search(r"(^|[|;&(]|\$\()\s*gcloud\b", code):
            bare.append(f"{n}: {line.strip()}")
    assert not bare, bare


# --- the CI workflow -----------------------------------------------------------------------------------------------------------------
def test_the_ci_workflow_parses_and_runs_the_matrix():
    yaml = pytest.importorskip("yaml", reason="PyYAML is not installed")
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = wf.get("on", wf.get(True))                                        # PyYAML reads a bare `on:` key as True
    assert "push" in on and "pull_request" in on
    assert wf["permissions"] == {"contents": "read"}
    tests = wf["jobs"]["tests"]
    assert all(o in str(tests["strategy"]["matrix"]["os"]) for o in ("macos-latest", "ubuntu-latest", "windows-latest"))
    assert [str(v) for v in tests["strategy"]["matrix"]["python-version"]] == ["3.12"]
    steps = " ".join(str(s.get("run", "")) for s in tests["steps"])
    assert "pip install -e .[dev]" in steps.replace('"', "").replace("'", "")
    assert "playwright install" in steps and "--with-deps" in steps
    assert "local_only.txt" in steps and "cloud_deselect.txt" in steps
    scripts = " ".join(str(s.get("run", "")) for j in wf["jobs"].values() for s in j["steps"])
    assert "bash -n install.sh" in scripts and "ParseFile" in scripts and "install.ps1" in scripts
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in text and "gcloud" not in text and "deploy/" not in text      # CI never deploys and holds no credentials


def test_ci_in_a_private_repository_runs_only_by_hand_with_the_reduced_matrix_and_hard_time_limits():
    """Private repositories pay for runner minutes (macOS about 10x Linux): there, no job runs on push or pull_request, only the three
    Python 3.12 rows run, and every job has a time limit. A public repository keeps every trigger and the 3.11 / 3.13 rows."""
    yaml = pytest.importorskip("yaml", reason="PyYAML is not installed")
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = wf.get("on", wf.get(True))
    assert "workflow_dispatch" in on
    gate = "!github.event.repository.private || github.event_name == 'workflow_dispatch'"
    for name, job in wf["jobs"].items():
        assert gate in str(job.get("if", "")), name
        assert job.get("timeout-minutes"), name
    m = wf["jobs"]["tests"]["strategy"]["matrix"]
    oses = str(m["os"])
    assert '["ubuntu-latest","macos-latest","windows-latest"]' in oses                 # the default (push, pull request, manual "all")
    for one in ("ubuntu", "macos", "windows"):                                          # a manual run may pick one OS
        assert f"inputs.os == '{one}' && '[\"{one}-latest\"]'" in oses, one
    assert on["workflow_dispatch"]["inputs"]["os"]["options"] == ["all", "ubuntu", "macos", "windows"]
    assert on["workflow_dispatch"]["inputs"]["os"]["default"] == "all"
    assert [str(v) for v in m["python-version"]] == ["3.12"]
    inc = str(m["include"])
    assert "github.event.repository.private || (inputs.os != '' && inputs.os != 'all')" in inc and '"3.11"' in inc and '"3.13"' in inc
    assert "macos" in str(wf["jobs"]["tests"]["timeout-minutes"])            # macOS gets the shortest limit: its minutes cost the most
