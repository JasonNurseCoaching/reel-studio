@echo off
cd /d "%~dp0"
".venv312\Scripts\python.exe" setup.py start
if errorlevel 1 pause
start "" http://127.0.0.1:8770
