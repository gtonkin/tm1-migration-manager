@echo off
rem Starts TM1 Migration Manager with the .venv in this folder. Add --browser to open it in a browser tab.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo The .venv folder is missing. Run:  uv sync --extra dev - see README.md
  pause
  exit /b 1
)
".venv\Scripts\python.exe" run.py %*
if errorlevel 1 pause
