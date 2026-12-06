# Anade "Agente de clips" al menu "Enviar a" del Explorador (clic derecho en un video).
$carpeta = Split-Path -Parent $MyInvocation.MyCommand.Path
$enviarA = [Environment]::GetFolderPath("SendTo")
$ws = New-Object -ComObject WScript.Shell
$acceso = $ws.CreateShortcut((Join-Path $enviarA "Agente de clips.lnk"))
$acceso.TargetPath = Join-Path $carpeta "procesar_videos.bat"
$acceso.WorkingDirectory = $carpeta
$acceso.Save()
Write-Host "Listo: clic derecho en un video -> Enviar a -> Agente de clips"
Read-Host "Pulsa Enter para cerrar"
