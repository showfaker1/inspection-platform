@echo off
cd /d "%~dp0"
call start.cmd --dual %*
exit /b %errorlevel%
