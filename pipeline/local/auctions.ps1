# Collect property auctions on this machine and publish data/bds/auctions.json.
#
# The national auction portal (dgts.moj.gov.vn) does not answer GitHub's
# runners, so this one source runs from a home connection. See README.md here.
#
# Run it from a checkout that exists only for this job: it moves that checkout
# to origin/master (detached) before each run, and refuses to start if the
# checkout has uncommitted changes.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File pipeline\local\auctions.ps1
#   powershell ... -File pipeline\local\auctions.ps1 -Since 01/01/2026   # backfill

param(
    [string]$Since = ""
)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $repo
$env:PYTHONIOENCODING = "utf-8"
New-Item -ItemType Directory -Force -Path (Join-Path $repo "warehouse") | Out-Null
$log = Join-Path $repo "warehouse\local-auctions.log"

function Write-Log([string]$text) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $text
    Add-Content -Path $log -Value $line -Encoding utf8
    # Write-Host, not Write-Output: anything output here would become part of
    # Invoke-Step's return value and break its exit-code checks.
    Write-Host $line
}

# Native commands write progress to stderr; judge them by exit code only.
function Invoke-Step([string]$name, [scriptblock]$block) {
    $ErrorActionPreference = "Continue"
    & $block 2>&1 | ForEach-Object { "$_" } | Add-Content -Path $log -Encoding utf8
    $code = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    Write-Log ("{0}: exit {1}" -f $name, $code)
    return $code
}

Write-Log "start"
if ((git status --porcelain --untracked-files=no) -ne $null) {
    Write-Log "checkout has uncommitted changes; refusing to move it"
    exit 2
}
if ((Invoke-Step "fetch" { git fetch -q origin }) -ne 0) { exit 1 }
if ((Invoke-Step "checkout" { git checkout -q --detach origin/master }) -ne 0) { exit 1 }

$collect = if ($Since) { { python -X utf8 -m pipeline.sources.dgts_auction --since $Since --delay 1.0 } }
           else { { python -X utf8 -m pipeline.sources.dgts_auction --delay 1.0 } }
if ((Invoke-Step "collect" $collect) -ne 0) {
    Write-Log "collect failed; nothing published"
    exit 1
}
if ((Invoke-Step "build" { python -X utf8 -m pipeline.transform.bds_auction_build }) -ne 0) { exit 1 }
if ((Invoke-Step "validate" { python -X utf8 -m pipeline.core.validate bds/auctions.json }) -ne 0) {
    git checkout -q -- data/bds/auctions.json
    Write-Log "validation failed; published copy kept"
    exit 1
}

git add data/bds/auctions.json
git diff --staged --quiet
if ($LASTEXITCODE -eq 0) {
    Write-Log "no change"
    exit 0
}
$stamp = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd")
if ((Invoke-Step "commit" { git commit -q -m "data: property auctions $stamp (local run)" }) -ne 0) { exit 1 }
# A scheduled job may have pushed meanwhile; each writes different files.
for ($i = 1; $i -le 3; $i++) {
    if ((Invoke-Step "push $i" { git push -q origin HEAD:master }) -eq 0) {
        Write-Log "published"
        exit 0
    }
    Invoke-Step "rebase" { git pull -q --rebase origin master } | Out-Null
}
Write-Log "push failed three times"
exit 1
