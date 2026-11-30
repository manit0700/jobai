# Building a release (maintainers)

A public JobAI release is a **new repository with fresh history**, built from an allow-list of the files in this one. The working repository
is never published as is: its history and some of its files hold the maintainer's own data. Building, scanning and reviewing an export is
local and changes nothing outside the output folder. **Publishing is a separate, manual step** (see the end).

The tools are in `scripts/release/` and use only the standard library (plus PyYAML for the denylist builder). None of them uses the network,
adds a git remote or pushes.

## 1. Make your private denylist (once, and whenever your profile changes)

```bash
python scripts/release/make_denylist.py --from <your private profile folder> --gcp-project-from <file naming your cloud project>
```

It reads `profile.yml`, `bank.yml` and `test_env.json` from that folder at run time and writes one term per line (name parts, emails,
phone formats, ZIP, county, schools, employers, handles, site domains, project names, your Google Cloud project id) to
`$JOBAI_HOME/release_denylist.txt` (else `~/.jobai/release_denylist.txt`), mode 0600. Add anything else with `--extra TERM`, or edit the
file by hand. The denylist must never be committed or shipped: `.gitignore` lists it, the export refuses one that git tracks, and the scan
refuses one inside the tree it scans. The tool prints terms only masked (first two characters).

## 2. Export

```bash
python scripts/release/export.py --out ../jobai-public
```

- Source: the files committed at `HEAD` (commit first; `--worktree` exports the files on disk instead, for trying rule changes).
- `ALLOW` / `DENY` / `RENAME` at the top of `scripts/release/export.py` decide what ships. `DENY` always wins. Anything not allowed stays out.
- `release/overlay/` is copied on top: generic stand-ins for the developer's data files (an empty immigration rules file, an empty
  unresolved list, an empty evidence manifest, the fictional resume template) and generic copies of files whose wording was personal.
  The tests need no overlay: the default test session already runs on the fictional applicant's own populated copies of those data files
  (`tests/fixtures/profile_fictional/`, shipped as is), and only the developer-golden tests read `tests/fixtures/profile_dev/`, which the
  export leaves out.
- `--out` must be outside this repository and new or empty.
- The scan (step 3) runs automatically. On any finding the output is deleted; with `--keep-failed` it is kept for inspection, marked with
  `RELEASE_SCAN_FAILED.txt`, and must not be published.
- The output gets `git init` and exactly one commit, `JobAI 0.1.0`, by `JobAI contributors <noreply@example.com>`. Your git identity,
  signing key and hooks are not used.

## 3. Scan (also run by the export)

```bash
python scripts/release/scan.py ../jobai-public
```

Exit 1 on any finding, printed as `file:line:kind:masked`. Kinds: `deny` (a denylist term), `email` (not a placeholder such as
example.com), `phone` (a US number outside 555-0100..0199), `gcp` (a literal `project-<8 hex>-` id), `secret` (private keys and token
shapes), `path` (an absolute `/Users/<name>` path). Binary files are scanned too, including PNG text chunks and PDF streams.

For each finding decide:

1. the whole file is developer-only: add it to `DENY`;
2. the file is needed but its wording is personal: add a generic copy under `release/overlay/`;
3. the file is product code or a test with personal data in it: fix it in the source repository, commit, and export again.

Re-export until the scan is clean.

## 4. Review

- Run the test suite in the export as a stranger would: an empty `HOME`, no `JOBAI_REF_DIR`, `JOBAI_TEST_NO_DEV_PROFILE=1`.
- Read the file list (`git -C ../jobai-public ls-files`) and skim the diff of every overlay file against its source.
- Check `CHANGELOG.md` and the version in `pyproject.toml`.

## 5. Publishing (manual, needs the maintainer's decision)

Nothing in this repository publishes anything. Before a release can be published the maintainer must:

- check that `LICENSE` (MIT) is present in the export;
- decide to publish, create the public repository by hand, and add the remote and push from the export folder themselves;
- tag the release (`v0.1.0`) in the export, not in this repository.
