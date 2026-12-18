param([ValidateSet('Install','Remove','Enable','Disable','Status','Stop','Start')]$Mode = 'Install', [string]$BotRoot = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = "FunPayBOT-$($user.User.Value)"
$exe = Join-Path $BotRoot '.venv\Scripts\pythonw.exe'
$task = Get-ScheduledTask -TaskPath '\' | Where-Object TaskName -eq $name
if ($task -and ($task.Actions.Execute -ne $exe -or $task.Description -ne 'FunPayBOT managed task')) {
    throw 'Имя задачи занято другой установкой.'
}
if ($Mode -eq 'Status') {
    if (!$task) { 'absent' } elseif ($task.State -eq 'Running') { 'running' } else { 'stopped' }
    return
}
if ($Mode -eq 'Stop') {
    Stop-ScheduledTask -InputObject $task
    return
}
if ($Mode -eq 'Start') {
    Start-ScheduledTask -InputObject $task
    return
}
if ($Mode -eq 'Remove') {
    if ($task) {
        Stop-ScheduledTask -InputObject $task
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
    }
    return
}
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
if ($Mode -in 'Enable','Disable') {
    $trigger.Enabled = ($Mode -eq 'Enable')
    Set-ScheduledTask -TaskName $name -TaskPath '\' -Trigger $trigger | Out-Null
    return
}
if (!$task) {
    $action = New-ScheduledTaskAction -Execute $exe -Argument 'main.py --run' -WorkingDirectory $PSScriptRoot
    $principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
    $trigger.Enabled = $false
    Register-ScheduledTask -TaskName $name -Description 'FunPayBOT managed task' -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
}
Start-ScheduledTask -TaskName $name -TaskPath '\'
Start-Sleep -Seconds 2
Write-Host "Состояние: Get-ScheduledTask -TaskName '$name'"
Write-Host "Запуск: Start-ScheduledTask -TaskName '$name'"
Write-Host "Остановка: Stop-ScheduledTask -TaskName '$name'"
$scriptPath = $PSCommandPath.Replace("'","''")
Write-Host "Автозапуск при входе: & '$scriptPath' Enable"
Write-Host "Отключить автозапуск: & '$scriptPath' Disable"
Write-Host "Журнал: $PSScriptRoot\data\log.log"
$current = Get-ScheduledTask -TaskName $name -TaskPath '\'
if ($current.State -ne 'Running') { throw 'Задача остановилась. Проверьте журнал.' }
if ($current.Triggers.Enabled) { Write-Host 'Автозапуск уже включён.' }
elseif ((Read-Host 'Включить автозапуск при входе в Windows? [д/Н]') -match '^(д|да|y|yes)$') {
    & $PSCommandPath Enable
}
