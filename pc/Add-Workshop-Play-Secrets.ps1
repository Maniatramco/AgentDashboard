# One-time setup so every merge to main that changes the Android app publishes it to Google Play.
# Adds 3 secrets to Maniatramco/AgentDashboard. Values go straight from your files to GitHub; nothing is printed.
# Run in PowerShell:  powershell -ExecutionPolicy Bypass -File Add-Workshop-Play-Secrets.ps1
$ErrorActionPreference = 'Stop'
$repo = 'Maniatramco/AgentDashboard'
$want = 'github-play@lapi-512917.iam.gserviceaccount.com'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

$tok = gh auth token -h github.com --user Maniatramco 2>$null
if (-not $tok) { Write-Host "Sign in to GitHub as Maniatramco in the browser window that opens." -ForegroundColor Yellow; gh auth login -h github.com -p https -w -s repo; $tok = gh auth token -h github.com --user Maniatramco }
$env:GH_TOKEN = $tok
if ((gh api user --jq .login) -ne 'Maniatramco') { Write-Host "Could not use the Maniatramco GitHub account." -ForegroundColor Red; exit 1 }

# 1. Workshop upload key (next to this script)
$jks = Join-Path $here 'workshop-upload.jks'
$pwf = Join-Path $here 'upload-password.txt'
if (-not (Test-Path $jks) -or -not (Test-Path $pwf)) { Write-Host "workshop-upload.jks / upload-password.txt not found next to this script." -ForegroundColor Red; exit 1 }
[Convert]::ToBase64String([IO.File]::ReadAllBytes($jks)) | gh secret set WORKSHOP_UPLOAD_KEYSTORE_B64 --repo $repo
(Get-Content $pwf -Raw).Trim() | gh secret set WORKSHOP_UPLOAD_PASSWORD --repo $repo
Write-Host "Upload key secrets set." -ForegroundColor Green

# 2. Play service account key (same one the other apps use)
$keys = Get-ChildItem "$env:USERPROFILE\Downloads","$env:USERPROFILE\Desktop","$env:USERPROFILE\Documents" -Filter '*.json' -Recurse -Depth 2 -ErrorAction SilentlyContinue |
  Where-Object { $_.Length -lt 10000 } |
  Where-Object { try { (Get-Content $_.FullName -Raw | ConvertFrom-Json).client_email -eq $want } catch { $false } } |
  Sort-Object LastWriteTime -Desc
if ($keys) {
  Get-Content $keys[0].FullName -Raw | gh secret set PLAY_SERVICE_ACCOUNT_JSON --repo $repo
  Write-Host "PLAY_SERVICE_ACCOUNT_JSON set from $($keys[0].Name)." -ForegroundColor Green
} else {
  Write-Host "No key file for $want found in Downloads/Desktop/Documents." -ForegroundColor Yellow
}
Write-Host ""
gh secret list --repo $repo
Write-Host "Done. Tell Claude 'done'."
