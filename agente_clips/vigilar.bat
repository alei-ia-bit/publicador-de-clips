@echo off
chcp 65001 >nul
cd /d "%~dp0"
python agente_clips.py vigilar
pause
