# Hace que Windows revise la carpeta "entrada" del agente de clips cada 5 minutos (sin ventanas).
# Clic derecho -> "Ejecutar con PowerShell". Para quitarlo: desinstalar_tarea_programada.ps1
$ErrorActionPreference = "Stop"
$carpeta = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = (& python -c "import sys; print(sys.executable)").Trim()
$pyw = Join-Path (Split-Path $py) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py }
$accion = New-ScheduledTaskAction -Execute $pyw -Argument "`"$carpeta\agente_clips.py`"" -WorkingDirectory $carpeta
$disparador = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 50) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "Agente de clips" -Action $accion -Trigger $disparador -Settings $ajustes `
    -Description "Titulos, descripciones, hashtags y miniaturas para la bandeja del publicador ($carpeta)" -Force | Out-Null
Write-Host "Listo: cada 5 minutos se procesan los videos que dejes en $carpeta\entrada"
Write-Host "Registro: $carpeta\registro.log"
Read-Host "Pulsa Enter para cerrar"
