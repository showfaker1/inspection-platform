@echo off
setlocal
cd /d "%~dp0"
call start.cmd --hik %*
exit /b %errorlevel%
