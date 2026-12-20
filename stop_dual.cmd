@echo off
cd /d "%~dp0"
if /i "%~1"=="demo" goto demo
if /i "%~1"=="pair" goto pair
echo stop> ".stop-dual"
exit /b 0
:demo
echo stop> ".stop-dual-demo"
exit /b 0
:pair
echo stop> ".stop-dual-pair"
