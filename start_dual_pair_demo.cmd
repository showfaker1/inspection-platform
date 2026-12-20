@echo off
cd /d "%~dp0"
call start.cmd --dual-pair-demo --port 8180 --api-port 8865 --lan-port 8190 %*
exit /b %errorlevel%
