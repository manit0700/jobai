# JobAI installer for Windows (PowerShell 5.1 or 7). Safe to rerun.
#   powershell -ExecutionPolicy Bypass -File .\install.ps1          interactive (asks before installing any system tool)
#   .\install.ps1 -Yes     also answer "yes" to installing missing system tools with scoop (or choco for poppler)
#   .\install.ps1 -No      never offer to install system tools (just print the commands)
# Network use: only pip (Python packages) and Playwright (the Chromium browser), plus a package manager if you say yes. No telemetry.
param([switch]$Yes, [switch]$No)
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot
$Root = (Get-Location).Path

function Say($m) { Write-Host "`n==> $m" }
# Native commands do not stop the script on failure ($ErrorActionPreference covers cmdlets only), so each one is checked here.
function Need($what) { if ($LASTEXITCODE -ne 0) { Write-Host "$what failed (exit code $LASTEXITCODE). Fix the message above and rerun install.ps1."; exit 1 } }

# 1. Python >= 3.11. "py -3" is the launcher's newest 3.x (3.14 and later included). python/python3 may be the Microsoft Store
#    alias stub, which prints "Python was not found" and exits 9009: the version check below rejects it.
$Py = $null
foreach ($c in @("py -3.13", "py -3.12", "py -3.11", "py -3", "python", "python3")) {
    $parts = $c.Split(" ")
    $exe = $parts[0]; $args0 = @($parts | Select-Object -Skip 1)
    if (Get-Command $exe -ErrorAction SilentlyContinue) {
        $ok = $false
        try {
            & $exe @args0 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            $ok = ($LASTEXITCODE -eq 0)
        } catch { $ok = $false }
        if ($ok) { $Py = @($exe) + $args0; break }
    }
}
if (-not $Py) {
    Write-Host "JobAI needs Python 3.11 or newer. Install it with:  winget install Python.Python.3.12   (or from https://www.python.org/downloads/)"
    exit 1
}
$PyExe = $Py[0]; $PyArgs = @($Py | Select-Object -Skip 1)
Say ("Using " + (& $PyExe @PyArgs --version))

# 2. Virtual environment (reused when it exists)
$VPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $VPy)) { Say "Creating .venv"; & $PyExe @PyArgs -m venv .venv; Need "python -m venv" } else { Say "Reusing .venv" }
if (-not (Test-Path $VPy)) { Write-Host "no $VPy after creating .venv; delete the .venv folder and rerun install.ps1"; exit 1 }
& $VPy -m pip install --quiet --upgrade pip
Need "pip install --upgrade pip"

# 3. JobAI and its Python dependencies
if (Test-Path "pyproject.toml") {
    Say "Installing JobAI (pip install -e .)"
    & $VPy -m pip install --quiet -e .
} else {
    Say "Installing dependencies from requirements.txt (no pyproject.toml in this version)"
    & $VPy -m pip install --quiet -r requirements.txt cryptography
}
Need "pip install"

# 4. The Chromium browser Playwright drives
Say "Installing Playwright Chromium"
& $VPy -m playwright install chromium
Need "playwright install chromium"

# 5. System tools: tectonic (compiles resumes) and pdftotext (reads PDFs). Never installed without your yes.
$missing = @()
if (-not (Get-Command tectonic -ErrorAction SilentlyContinue)) { $missing += "tectonic" }
if (-not (Get-Command pdftotext -ErrorAction SilentlyContinue)) { $missing += "pdftotext" }
if ($missing.Count -gt 0) {
    Say ("Missing system tools: " + ($missing -join ", "))
    $mgr = $null; $pkgs = @()
    $tectonicHint = "  tectonic: scoop install tectonic, or conda install -c conda-forge tectonic (the choco package is years out of date)"
    if (Get-Command scoop -ErrorAction SilentlyContinue) {
        $mgr = "scoop"; $pkgs = @($missing | ForEach-Object { if ($_ -eq "pdftotext") { "poppler" } else { $_ } }); $mgrArgs = @("install") + $pkgs
    } elseif ((Get-Command choco -ErrorAction SilentlyContinue) -and ($missing -contains "pdftotext")) {
        $mgr = "choco"; $pkgs = @("poppler"); $mgrArgs = @("install", "-y", "poppler")      # choco needs an elevated (Administrator) shell
        if ($missing -contains "tectonic") { Write-Host $tectonicHint }
    } else {
        $pk = @($missing | ForEach-Object { if ($_ -eq "pdftotext") { "poppler" } else { $_ } }) -join " "
        Write-Host "  install scoop (https://scoop.sh) and run: scoop install $pk   or: conda install -c conda-forge $pk"
    }
    if ($mgr) {
        Write-Host "  command: $mgr $($mgrArgs -join ' ')"
        if ($Yes) { $reply = "y" } elseif ($No) { $reply = "n" } else {
            try { $reply = Read-Host "  Run it now? [y/N]" } catch { $reply = "n" }      # no console (CI, -NonInteractive): treat as no
        }
        if ($reply -match "^(y|yes)$") {
            & $mgr @mgrArgs
            if ($LASTEXITCODE -ne 0) { Write-Host "  the install command failed (exit code $LASTEXITCODE); run it yourself later" }
        } else {
            Write-Host "  skipped. JobAI runs without them, but resume tailoring (tectonic) and PDF checks (pdftotext) stay off until you install them."
        }
    }
}

# 6. Check the result
Say "Running jobai doctor"
$JobaiExe = Join-Path $Root ".venv\Scripts\jobai.exe"
if (Test-Path $JobaiExe) { & $JobaiExe doctor } else { $env:PYTHONPATH = Join-Path $Root "src"; & $VPy -m jobai.cli doctor }

Write-Host @"

Installed. Next steps:
  .\.venv\Scripts\jobai.exe init      # your resume, preferences and authorizations (nothing is submitted)
or activate the environment first (needs scripts allowed once: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned):
  .\.venv\Scripts\Activate.ps1
  jobai init
"@
if (-not (Test-Path $JobaiExe)) { Write-Host "  (this version has no 'jobai' command yet: use  `$env:PYTHONPATH='src'; .\.venv\Scripts\python.exe -m jobai.cli init)" }
