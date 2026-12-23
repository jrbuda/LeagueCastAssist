param(
    [switch]$DebugBuild
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

# Prefer the repo virtualenv (what the docs instruct) and fall back to a
# python on PATH for machines that use a global interpreter.
$Python = "python"
if (Test-Path -LiteralPath ".venv\Scripts\python.exe") {
    $Python = ".venv\Scripts\python.exe"
}

& $Python -m pip install -e ".[packaging]"

# ── Step 0: Windows version resources ────────────────────────────────────────
Write-Host "Writing Windows version resources..."
& $Python "scripts/write_version_info.py"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Version resource generation failed; aborting."
    exit 1
}

# ── Step 1: Build updater.exe ────────────────────────────────────────────────
Write-Host "Building updater.exe..."
$updaterArgs = @(
    "--name", "updater",
    "--onefile",
    "--clean",
    "--noconfirm",
    "--windowed",
    "--noupx",
    "--version-file", "build/version_info_updater.txt",
    "--distpath", "dist",
    "src/leaguecastassist_updater/updater.py"
)
& $Python -m PyInstaller @updaterArgs

if (-not (Test-Path -LiteralPath "dist/updater.exe")) {
    Write-Error "updater.exe was not produced; aborting."
    exit 1
}

# ── Step 2: Build LeagueCastAssist.exe (bundling updater.exe) ────────────────
Write-Host "Building LeagueCastAssist.exe..."
$mainArgs = @(
    "--name", "LeagueCastAssist",
    "--onefile",
    "--clean",
    "--noconfirm",
    "--noupx",
    "--version-file", "build/version_info_main.txt",
    "--icon", "megaphone-icon.ico",
    "--add-data", "megaphone-icon.png;.",
    "--add-data", "dist/updater.exe;.",
    "--add-data", "src/league_cast_assist/music/seed/music.db;.",
    "--add-data", "src/league_cast_assist/telestrator/pages;league_cast_assist/telestrator/pages",
    "--add-data", "src/league_cast_assist/threeview/pages;league_cast_assist/threeview/pages",
    "--hidden-import", "keyring.backends.Windows"
)

if (-not $DebugBuild) {
    $mainArgs += "--windowed"
}

$mainArgs += "src/league_cast_assist/app.py"

& $Python -m PyInstaller @mainArgs
