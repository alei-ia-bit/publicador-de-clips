@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem Arrastra videos encima de este archivo, o haz doble clic para procesar la carpeta "entrada".
python agente_clips.py %*
echo.
pause
