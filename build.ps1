# build.ps1 — InvoiceBook Windows installer (ίδιο μοτίβο με το ExpVault+).
# Χρειάζεται: Python 3, Node.js, internet. Τα Python πακέτα μπαίνουν σε δικό του .venv-build (όχι στο σύστημα).

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$rcloneVersion = "v1.76.1"

Write-Host "[1/5] Python venv + πακέτα..." -ForegroundColor Yellow
$py = "$root\.venv-build\Scripts\python.exe"
if (-not (Test-Path $py)) { python -m venv "$root\.venv-build"; if ($LASTEXITCODE -ne 0) { Write-Error "venv απέτυχε" } }
& $py -m pip install --quiet -r "$root\requirements.txt"
if ($LASTEXITCODE -ne 0) { Write-Error "pip install απέτυχε" }

Write-Host "[2/5] rclone $rcloneVersion..." -ForegroundColor Yellow
$rclone = "$root\assets\rclone\rclone.exe"
if (-not (Test-Path $rclone) -or -not ((& $rclone version)[0] -match [regex]::Escape($rcloneVersion))) {
    $name = "rclone-$rcloneVersion-windows-amd64.zip"
    $tmp = Join-Path $env:TEMP ("rclone-" + [guid]::NewGuid())
    New-Item -ItemType Directory $tmp | Out-Null
    Invoke-WebRequest -UseBasicParsing "https://downloads.rclone.org/$rcloneVersion/$name" -OutFile "$tmp\$name"
    # ως αρχείο: το .Content του 5.1 επιστρέφει bytes για αυτόν τον τύπο περιεχομένου
    Invoke-WebRequest -UseBasicParsing "https://downloads.rclone.org/$rcloneVersion/SHA256SUMS" -OutFile "$tmp\SHA256SUMS"
    $sums = Get-Content -Raw "$tmp\SHA256SUMS"
    $hash = (Get-FileHash "$tmp\$name" -Algorithm SHA256).Hash.ToLower()
    if ($sums -notmatch "$hash\s+$([regex]::Escape($name))") { Write-Error "Λάθος SHA256 στο $name" }
    Expand-Archive "$tmp\$name" $tmp
    New-Item -ItemType Directory -Force "$root\assets\rclone" | Out-Null
    Copy-Item "$tmp\rclone-$rcloneVersion-windows-amd64\rclone.exe" $rclone
    Remove-Item -Recurse -Force $tmp
}

Write-Host "[3/5] bridge.exe (PyInstaller)..." -ForegroundColor Yellow
Push-Location "$root\backend"
try {
    & $py -m PyInstaller bridge.spec --clean --noconfirm --distpath "$root\dist" --workpath "$root\backend\build"
    if ($LASTEXITCODE -ne 0) { Write-Error "PyInstaller απέτυχε" }
} finally { Pop-Location }

Write-Host "[4/5] Δοκιμή του bridge.exe..." -ForegroundColor Yellow
node "$root\scripts\smoke-test-bridge.mjs" "$root\dist\bridge\bridge.exe"
if ($LASTEXITCODE -ne 0) { Write-Error "smoke test απέτυχε — δεν βγαίνει installer" }

Write-Host "[5/5] Installer (electron-builder)..." -ForegroundColor Yellow
Push-Location $root
try {
    npm install
    if ($LASTEXITCODE -ne 0) { Write-Error "npm install απέτυχε" }
    npm run dist
    if ($LASTEXITCODE -ne 0) { Write-Error "electron-builder απέτυχε" }
} finally { Pop-Location }
Get-ChildItem "$root\dist\*.exe" | ForEach-Object { Write-Host "Installer: $($_.FullName)" -ForegroundColor Cyan }
