@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if "%~1"=="" if not exist "camera.ini" (
    echo Copy camera.ini.example to camera.ini and configure this camera first.
    echo Place the station token in device-token.txt or set INSPECT_TOKEN.
    pause
    exit /b 1
)
set "PKG=opencv-python Pillow"
set "MODULE=cv2,PIL"
for %%A in (%*) do if /i "%%~A"=="--simulate" (
    set "PKG=Pillow"
    set "MODULE=PIL"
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
"%PY%" -c "import requests,%MODULE%" >nul 2>&1
if not errorlevel 1 goto launch
"%PY%" -m pip install --disable-pip-version-check --no-index --find-links "..\wheels" requests %PKG%
if errorlevel 1 goto fail
:launch
"%PY%" camera_agent.py %*
if errorlevel 1 goto fail
exit /b 0
:fail
echo Camera startup failed. Check Python 3.13 x64, wheels, camera.ini and token.
pause
exit /b 1
