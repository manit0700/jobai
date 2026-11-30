# Installing JobAI

## What the installer does

`install.sh` (macOS, Linux) and `install.ps1` (Windows) do the same steps. You can rerun either one safely: an existing `.venv` is reused, and
nothing is deleted.

1. Finds Python 3.11 or newer, or stops and prints how to install it.
2. Creates `.venv` in the repository.
3. Installs JobAI: `pip install -e .`, or `pip install -r requirements.txt` in versions without a `pyproject.toml`.
4. Runs `python -m playwright install chromium` to download the browser JobAI drives (into Playwright's cache, shared with other projects).
5. Looks for `tectonic` and `pdftotext`. If one is missing, it prints the install command for your system and asks before running it.
   `--yes` / `-Yes` answers yes, and `--no` / `-No` never runs it. On Linux it also checks that Chromium's system libraries are
   installed and, the same way, offers `playwright install-deps chromium`.
6. Runs `jobai doctor` and prints the next step, `jobai init`.

Network access comes only from pip, Playwright and, if you say yes, your package manager. JobAI sends no telemetry.

## macOS

```bash
brew install python@3.12 tectonic poppler     # optional: the installer asks about tectonic and poppler itself
./install.sh
```

Without Homebrew:

- Python: the installer from <https://www.python.org/downloads/> (3.11 or newer).
- tectonic: the official installer puts a single `tectonic` binary in the current folder. Move it into a folder on your `PATH`:

  ```bash
  mkdir -p ~/.local/bin && cd ~/.local/bin && curl --proto '=https' --tlsv1.2 -fsSL https://drop-sh.fullyjustified.net | sh
  export PATH="$HOME/.local/bin:$PATH"          # add this line to ~/.zshrc as well
  ```

  The first resume build downloads tectonic's TeX bundle (about 40 MB) into `~/Library/Caches/TectonicProject.Tectonic`.
- pdftotext and pdfinfo (poppler): there is no official macOS download. Use Homebrew (`brew install poppler`, <https://brew.sh>), MacPorts
  (`sudo port install poppler`) or conda (`conda install -c conda-forge poppler`). Without poppler JobAI still runs, but PDF resumes cannot be
  imported (use a DOCX, TeX or text resume, or type the fields) and resume tailoring stays off.

## Linux

```bash
sudo apt-get update
sudo apt-get install git python3.12 python3.12-venv poppler-utils    # Ubuntu 24.04; Fedora: sudo dnf install git python3.12 poppler-utils
./install.sh
```

Ubuntu 22.04 ships Python 3.10 and has no `python3.12` package: add the deadsnakes PPA (`sudo add-apt-repository ppa:deadsnakes/ppa`)
or use pyenv. Debian 12 ships 3.11: `sudo apt-get install git python3 python3-venv poppler-utils`. On Ubuntu the command is `python3.12`;
there is no `python3` until you install the `python3` package, and the installer finds either.

On a fresh system Chromium also needs system libraries (libnss3, libgbm and others) that `playwright install chromium` does not install.
The installer checks for them and offers `.venv/bin/python -m playwright install-deps chromium` (it uses sudo); `jobai doctor` reports
them as missing until it has run.

Most distributions do not package tectonic. Install it with `conda install -c conda-forge tectonic`, or download the release binary for
your machine from <https://github.com/tectonic-typesetting/tectonic/releases> into `~/.local/bin` (open a new login shell so it is on
`PATH`; `curl` may need installing first). The one-line `drop-sh` installer on
<https://tectonic-typesetting.github.io/en-US/install.html> works on x86_64 Linux; on ARM64 Linux it asks for an `aarch64-unknown-linux-gnu`
archive that is not published, so use the `aarch64-unknown-linux-musl` archive instead. The first compile downloads the TeX bundle (about a
minute).

## Windows

```powershell
winget install Python.Python.3.12
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Windows support is **experimental**. The test suite and `install.ps1 -No` pass on GitHub's Windows runners (Windows Server, Python
3.12), but JobAI has not been used day to day on a Windows PC yet. Known points:

- `install.ps1` looks for Python 3.13 first, then 3.12, then 3.11 (through the `py` launcher), then any `python` on PATH.
- Windows has no system time-zone database; JobAI installs the `tzdata` package for that.

- For tectonic and pdftotext, the installer offers `scoop install tectonic poppler` when scoop is installed. With only choco it offers
  `choco install poppler` (from an Administrator shell); the choco tectonic package is years out of date, so install tectonic with
  scoop or `conda install -c conda-forge tectonic`.
- You do not need to activate the environment: run `.\.venv\Scripts\jobai.exe init`. `.\.venv\Scripts\Activate.ps1` is blocked by the
  default execution policy until you allow local scripts once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
- File permissions are not restricted on Windows: your JobAI folder, including `secrets\cred.key` next to `secrets\credentials.enc`,
  is protected only by your user profile's access control.

## Without the installer

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e .                 # or: pip install -r requirements.txt cryptography
python -m playwright install chromium
jobai doctor
```

## Where things live

| Path | Contents |
|---|---|
| the repository | the program and `.venv` |
| `~/.jobai` (or `$JOBAI_HOME`) | your data: `config.toml`, `profile.yml`, `resumes/`, the database, encrypted credentials, saved sessions |
| Playwright's cache | the Chromium browser |

To remove JobAI, see `jobai uninstall` in the [README](../README.md#export-and-uninstall).
