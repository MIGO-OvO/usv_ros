@echo off
setlocal
call "%~dp0create_hotspot_update.bat" --deploy %*
exit /b %ERRORLEVEL%
