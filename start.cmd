@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
echo Preparing inspection platform. First launch may take a few minutes...
if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
  if errorlevel 1 goto fail
)
set "PY=.venv\Scripts\python.exe"
"%PY%" -m pip install --disable-pip-version-check --no-index --find-links wheels -r requirements.txt -q
if errorlevel 1 (
  echo Offline dependencies require CPython 3.13 x64. Trying the online installer.
  "%PY%" -m pip install -r requirements.txt
  if errorlevel 1 goto fail
)
"%PY%" -m web.build
if errorlevel 1 goto fail
"%PY%" run.py --open %*
if errorlevel 1 goto fail
exit /b 0
:fail
echo Startup failed. Check Python installation, ports and the messages above.
pause
exit /b 1
