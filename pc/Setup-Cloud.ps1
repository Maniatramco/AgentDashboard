# Links this PC to the cloud Workshop dashboard (Oracle Cloud). Run once: right-click > Run with PowerShell.
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$url = 'https://130-210-33-235.sslip.io'
Write-Host ""
Write-Host "Workshop cloud setup" -ForegroundColor Cyan
Write-Host "Paste the two values from the GitHub OAuth app page (right-click pastes)."
$id = (Read-Host "Client ID").Trim()
$sec = Read-Host "Client secret" -AsSecureString
$plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)).Trim()
if (-not $id -or -not $plain) { throw "Client ID and secret are both needed." }
$file = Join-Path $dir 'dashboard\cloud.json'
[IO.File]::WriteAllText($file, (@{ url = $url; client_id = $id; client_secret = $plain } | ConvertTo-Json))
icacls $file /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Startup')) 'Workshop cloud link.lnk'))
$lnk.TargetPath = Join-Path $dir 'StartCloudAgent.vbs'; $lnk.Save()
Start-Process wscript.exe -ArgumentList "`"$(Join-Path $dir 'StartCloudAgent.vbs')`""
Write-Host ""
Write-Host "Done. Your PC is now linked. Open $url in any browser." -ForegroundColor Green
Read-Host "Press Enter to close"
