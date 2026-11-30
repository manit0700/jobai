# Troubleshooting

Run `jobai doctor` first. Every `[FAIL]` line prints a fix. `jobai doctor --json` gives the same checks as JSON.

| Symptom | Cause | Fix |
|---|---|---|
| `jobai: command not found` | the virtual environment is not active, or this version has no console script | `source .venv/bin/activate`, or use `PYTHONPATH=src python -m jobai.cli <command>` |
| `JobAI needs Python 3.11 or newer` | an older Python is first on PATH | install 3.11+ ([install.md](install.md)) and rerun the installer |
| doctor: `dependencies missing: ...` | an interrupted install | rerun `./install.sh` |
| doctor: `playwright browser chromium not found` | the browser download failed or went to another cache | `.venv/bin/python -m playwright install chromium`. Check `PLAYWRIGHT_BROWSERS_PATH` |
| Chromium fails to launch on Linux | missing system libraries | `.venv/bin/python -m playwright install-deps chromium` |
| doctor: `tectonic not found` | resume tailoring cannot compile PDFs | install tectonic (doctor prints the command for your OS; on a Mac without Homebrew see [install.md](install.md#macos)) |
| doctor: `pdftotext not found` / `pdfinfo not found` | PDF resumes cannot be imported, and tailored resumes cannot be checked, so tailoring stays off | install poppler (doctor prints the command) |
| a job's events show `tailor_failed ... 'pdfinfo'` or `'pdftotext'` | tectonic is installed but poppler is not | install poppler |
| doctor: `home mode 755` | the data folder is readable by other users | `chmod 700 ~/.jobai` |
| doctor: `secret files readable by others` | a token or key file has loose permissions | the `chmod 600 ...` command doctor prints |
| doctor: `config.toml does not parse` | a hand edit broke the TOML | fix the line the message names, or run `jobai init --restart` |
| doctor: `work-authorization answers not given` | you skipped those questions, or chose "ask me each time" | fine if intended: applications that ask are held for you. Otherwise run `jobai init` |
| doctor: `dashboard bind ... fail` | the dashboard would listen on the network | set `[dashboard] host = "127.0.0.1"` |
| doctor: `this version's serve command binds 0.0.0.0` | an older `serve` ignores the host setting | update JobAI. Until then, use the dashboard only on a trusted network or behind a firewall |
| Resume import found nothing | a scanned (image) PDF, or no pdftotext | type the fields when `jobai init` asks, or import a DOCX or text version |
| An application is **Held** | JobAI needed something it does not have: a fact, an approval, a human check | open it on the dashboard. The reason is shown |
| An application is **uncertain** | Submit was pressed but no confirmation was seen | connect Gmail so the confirmation can be matched. Do not resubmit by hand until you have checked your email and the employer's portal |
| Nothing is ever submitted | `AUTO_SUBMIT` is off (the default), or the run is paused, or a pilot tripped | expected until you turn submission on; see [safety.md](safety.md) |
| `init stopped: ...` | an invalid answer (a cap out of range, an unknown platform) | fix the value and run `jobai init` again; finished sections are kept |
| `init paused` | you pressed Ctrl-C | run `jobai init` to continue |

## Reporting a problem

Include the output of `jobai doctor`. It contains no secrets, but it does show your folder paths. Never attach `credentials.enc`, `cred.key`,
`auth/`, Gmail tokens, or an export made with `--include-secrets`.

## "Another run holds the run lease"

Only one apply run applies at a time. A run that stopped without releasing its lease blocks new runs until the lease expires (90 minutes, renewed after each job). To inspect or clear it, from the command line only (the dashboard cannot clear it):

```bash
jobai lease show
```

```bash
jobai lease clear --by "your name" --reason "the run crashed"
```

An unexpired lease is refused unless you add `--force`, which warns that a live run may still be applying; every clear is recorded in the audit log.
