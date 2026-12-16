@echo off
setlocal
cd /d "%~dp0"
call start.cmd --multi-demo %*
exit /b %errorlevel%
