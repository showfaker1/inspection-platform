@echo off
setlocal
cd /d "%~dp0"
call start.cmd --receiver %*
exit /b %errorlevel%
