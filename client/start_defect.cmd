@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "CONFIG=defect.local.ini"
set "TOKENFILE=dual-a-token.txt"
set "SIM="
set "PKG=opencv-python Pillow"
set "MODULE=cv2,PIL"
if /i "%~1"=="--simulate" (
    set "CONFIG=defect.demo.ini"
    set "TOKENFILE=dual-a-demo-token.txt"
    set "SIM=--simulate"
    set "PKG=Pillow"
    set "MODULE=PIL"
) else if not "%~1"=="" (
    echo Usage: start_defect.cmd [--simulate]
    exit /b 1
)
if not exist "%CONFIG%" (
    echo Copy defect.ini.example to %CONFIG% and enter the B computer receiver address.
    echo Place the matching A token in %TOKENFILE% in this folder.
    pause
    exit /b 1
)
set "PY=..\.venv\Scripts\python.exe"
if exist "%PY%" goto check
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto check
py -3.13 -V >nul 2>&1
if errorlevel 1 goto local
py -3.13 -m venv .venv
if errorlevel 1 goto fail
goto check
:local
python -m venv .venv
if errorlevel 1 goto fail
:check
"%PY%" -B -c "import requests,%MODULE%" >nul 2>&1
if not errorlevel 1 goto launch
"%PY%" -m pip install --disable-pip-version-check --no-index --find-links "..\wheels" requests %PKG%
if errorlevel 1 goto fail
:launch
"%PY%" -B -u dual_agent.py --stage A --config "%CONFIG%" %SIM%
if errorlevel 1 goto fail
exit /b 0
:fail
echo Check Python 3.13 x64, wheels, %CONFIG% and %TOKENFILE%.
pause
exit /b 1
