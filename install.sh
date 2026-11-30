#!/usr/bin/env bash
# JobAI installer for macOS and Linux. Safe to rerun.
#   ./install.sh            interactive (asks before installing any system package)
#   ./install.sh --yes      also answer "yes" to installing missing system tools with your package manager
#   ./install.sh --no       never offer to install system tools (just print the commands)
# Network use: only pip (Python packages) and Playwright (the Chromium browser), plus a package manager if you say yes. No telemetry.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(pwd)"
ANSWER=""
for a in "$@"; do
  case "$a" in
    --yes|-y) ANSWER="yes" ;;
    --no|-n) ANSWER="no" ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done

say() { printf '\n==> %s\n' "$*"; }

# 1. Python >= 3.11
PY=""
for c in python3.13 python3.12 python3.11 python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "JobAI needs Python 3.11 or newer."
  case "$(uname -s)" in
    Darwin) echo "  install it with: brew install python@3.12   (or from https://www.python.org/downloads/)" ;;
    *) echo "  install it with your package manager, for example: sudo apt-get install python3.12 python3.12-venv   (Ubuntu 24.04)"
       echo "  Ubuntu 22.04 and Debian 11 do not package 3.12: use the deadsnakes PPA or pyenv. Debian 12: sudo apt-get install python3 python3-venv" ;;
  esac
  exit 1
fi
say "Using $("$PY" --version) at $(command -v "$PY")"

# 2. Virtual environment (reused when it exists)
if [ ! -x .venv/bin/python ]; then
  say "Creating .venv"
  "$PY" -m venv .venv
else
  say "Reusing .venv"
fi
VPY="$ROOT/.venv/bin/python"
"$VPY" -m pip install --quiet --upgrade pip

# 3. JobAI and its Python dependencies
if [ -f pyproject.toml ]; then
  say "Installing JobAI (pip install -e .)"
  "$VPY" -m pip install --quiet -e .
else
  say "Installing dependencies from requirements.txt (no pyproject.toml in this version)"
  "$VPY" -m pip install --quiet -r requirements.txt cryptography
fi

# 4. The Chromium browser Playwright drives (downloads once, into Playwright's own cache)
say "Installing Playwright Chromium"
"$VPY" -m playwright install chromium

# 5. System tools: tectonic (compiles resumes) and pdftotext (reads PDFs). Never installed without your yes.
OS="$(uname -s)"
missing=()
command -v tectonic >/dev/null 2>&1 || missing+=("tectonic")
command -v pdftotext >/dev/null 2>&1 || missing+=("pdftotext")
if [ "${#missing[@]}" -gt 0 ]; then
  say "Missing system tools: ${missing[*]}"
  cmd=""
  need_tectonic="no"; need_pdftotext="no"
  for m in "${missing[@]}"; do
    if [ "$m" = "tectonic" ]; then need_tectonic="yes"; else need_pdftotext="yes"; fi
  done
  TECTONIC_HINT="  tectonic: conda install -c conda-forge tectonic, or see https://tectonic-typesetting.github.io/en-US/install.html"
  if [ "$OS" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    pk=""
    if [ "$need_tectonic" = "yes" ]; then pk="tectonic"; fi
    if [ "$need_pdftotext" = "yes" ]; then pk="$pk poppler"; fi
    cmd="brew install $pk"
  elif [ "$OS" = "Darwin" ]; then
    # macOS without Homebrew: nothing to run for you, so print each missing tool's own route
    if [ "$need_tectonic" = "yes" ]; then
      echo "  tectonic: curl --proto '=https' --tlsv1.2 -fsSL https://drop-sh.fullyjustified.net | sh   (then move ./tectonic into a folder on your PATH)"
    fi
    if [ "$need_pdftotext" = "yes" ]; then
      echo "  pdftotext: comes with poppler, which has no official macOS download. Install Homebrew (https://brew.sh), then: brew install poppler"
      echo "             (or MacPorts: sudo port install poppler, or conda: conda install -c conda-forge poppler)"
    fi
    echo "  JobAI runs without them, but resume tailoring needs both tectonic and poppler, and PDF resume import needs pdftotext."
  elif command -v apt-get >/dev/null 2>&1; then
    if [ "$need_pdftotext" = "yes" ]; then cmd="sudo apt-get install -y poppler-utils"; fi
    if [ "$need_tectonic" = "yes" ]; then echo "$TECTONIC_HINT"; fi
  elif command -v dnf >/dev/null 2>&1; then
    if [ "$need_pdftotext" = "yes" ]; then cmd="sudo dnf install -y poppler-utils"; fi
    if [ "$need_tectonic" = "yes" ]; then echo "$TECTONIC_HINT"; fi
  elif command -v pacman >/dev/null 2>&1; then
    pk=""
    if [ "$need_tectonic" = "yes" ]; then pk="tectonic"; fi
    if [ "$need_pdftotext" = "yes" ]; then pk="$pk poppler"; fi
    cmd="sudo pacman -S --needed $pk"
  else
    echo "  install tectonic (https://tectonic-typesetting.github.io) and poppler (pdftotext) with your package manager"
  fi
  if [ -n "$cmd" ]; then
    echo "  command: $cmd"
    reply="$ANSWER"
    if [ -z "$reply" ] && [ -t 0 ]; then
      read -r -p "  Run it now? [y/N] " r || r=""
      case "$r" in y|Y|yes|YES) reply="yes" ;; *) reply="no" ;; esac
    fi
    if [ "$reply" = "yes" ]; then
      $cmd || echo "  the install command failed; run it yourself later"
    else
      echo "  skipped. JobAI runs without them, but resume tailoring (tectonic) and PDF checks (pdftotext) stay off until you install them."
    fi
  fi
fi

# 5b. Linux: the system libraries Chromium needs. `playwright install chromium` downloads the browser but not these, so on a fresh
#     Ubuntu/Debian Chromium cannot start until `playwright install-deps chromium` (apt/dnf through sudo) has run. Never run without your yes.
if [ "$OS" = "Linux" ] && command -v ldd >/dev/null 2>&1; then
  BD="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
  nolibs=""
  for b in "$BD"/chromium_headless_shell-*/chrome-*/headless_shell "$BD"/chromium-*/chrome-*/chrome; do
    [ -x "$b" ] || continue
    nolibs="$nolibs $(ldd "$b" 2>/dev/null | awk '/not found/ {print $1}' | tr '\n' ' ')"
  done
  nolibs="$(printf '%s\n' $nolibs | sort -u | tr '\n' ' ')"
  if [ -n "${nolibs// /}" ]; then
    say "Chromium cannot start yet: missing system libraries ${nolibs}"
    echo "  command: $VPY -m playwright install-deps chromium   (uses sudo)"
    reply="$ANSWER"
    if [ -z "$reply" ] && [ -t 0 ]; then
      read -r -p "  Run it now? [y/N] " r || r=""
      case "$r" in y|Y|yes|YES) reply="yes" ;; *) reply="no" ;; esac
    fi
    if [ "$reply" = "yes" ]; then
      "$VPY" -m playwright install-deps chromium || echo "  the install command failed; run it yourself later"
    else
      echo "  skipped. Until you run it, every browser step fails; jobai doctor reports it."
    fi
  fi
fi

# 6. Check the result
say "Running jobai doctor"
if [ -x .venv/bin/jobai ]; then
  .venv/bin/jobai doctor || true
else
  PYTHONPATH="$ROOT/src" "$VPY" -m jobai.cli doctor || true
fi

cat <<EOF

Installed. Next steps:
  source .venv/bin/activate
  jobai init          # your resume, preferences and authorizations (nothing is submitted)
EOF
if [ ! -x .venv/bin/jobai ]; then echo "  (this version has no 'jobai' command yet: use  PYTHONPATH=src .venv/bin/python -m jobai.cli init)"; fi
