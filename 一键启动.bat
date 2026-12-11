@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Create a Windows virtual environment first:
  echo   py -3 -m venv .venv
  echo   .venv\Scripts\python.exe -m pip install -e .
  pause
  exit /b 1
)
if not defined SHIZHEN_LISTEN_HOST set "SHIZHEN_LISTEN_HOST=127.0.0.1"
echo Open http://127.0.0.1:8858 after the server is ready.
echo Keep this window open. Press Ctrl+C to stop.
".venv\Scripts\python.exe" run.py --host "%SHIZHEN_LISTEN_HOST%" --port 8858
if errorlevel 1 pause
