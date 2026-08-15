# Faqat bir marta ishga tushiriladi. Windowsga kirilganda UMS avtomatik ochiladi.
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$StartScript = Join-Path $ProjectDir "start_ums_server.ps1"
$TaskName = "UMS Monitoring Server"
$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$StartScript`""
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "UMS monitoring serverini avtomatik ishga tushiradi." -Force | Out-Null
Write-Host "Tayyor: UMS Windowsga kirilganda avtomatik boshlanadi."
Write-Host "Hozir sinash uchun: Start-ScheduledTask -TaskName '$TaskName'"
