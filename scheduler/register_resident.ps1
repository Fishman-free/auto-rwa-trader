$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$name = 'RWA_Trader_Realtime'
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
$python = if ($existing) { $existing.Actions[0].Execute } else { (Get-Command pythonw.exe).Source }
$script = Join-Path $root 'scripts\serve_dashboard.py'
if ($existing -and -not $existing.Actions[0].Arguments.Contains($script)) { throw 'Task path mismatch' }
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $root -Argument ('"' + $script + '" --port 8788 --always-on')
$who = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$login = New-ScheduledTaskTrigger -AtLogOn -User $who
$watch = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $who -LogonType Interactive -RunLevel Limited
if ($existing -and $existing.State -eq 'Running') { throw 'Stop the previous dashboard after checking for settlement before upgrading.' }
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($login,$watch) -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $name
