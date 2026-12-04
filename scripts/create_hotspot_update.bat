@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM Create, verify, and send a usv_ros git bundle to Jetson over the USV hotspot.
REM Usage:
REM   create_hotspot_update.bat [jetson_target] [remote_bundle] [options]
REM Options:
REM   --deploy             Also import, build, and restart USV on Jetson via detached tmux
REM   --no-build           With --deploy, skip catkin_make
REM   --allow-dirty-local  Allow bundling HEAD even if local repo has uncommitted edits
REM   --no-auto-stash      With --deploy, refuse dirty repo on Jetson instead of auto-stashing
REM   -h, --help           Show this help
REM Defaults:
REM   jetson_target  = jetson@10.42.0.1
REM   remote_bundle  = ~/usv_ros_update.bundle

set "SCRIPT_DIR=%~dp0"
set "TARGET="
set "REMOTE_BUNDLE="
set "PS_ARGS="

:parse_args
if "%~1"=="" goto run_ps
if /i "%~1"=="-h" goto show_help
if /i "%~1"=="--help" goto show_help
if "%~1"=="/?" goto show_help
if /i "%~1"=="--deploy" (
    set "PS_ARGS=!PS_ARGS! -Deploy"
    shift
    goto parse_args
)
if /i "%~1"=="--no-build" (
    set "PS_ARGS=!PS_ARGS! -NoBuild"
    shift
    goto parse_args
)
if /i "%~1"=="--allow-dirty-local" (
    set "PS_ARGS=!PS_ARGS! -AllowDirtyLocal"
    shift
    goto parse_args
)
if /i "%~1"=="--no-auto-stash" (
    set "PS_ARGS=!PS_ARGS! -NoAutoStash"
    shift
    goto parse_args
)
if not defined TARGET (
    set "TARGET=%~1"
) else if not defined REMOTE_BUNDLE (
    set "REMOTE_BUNDLE=%~1"
) else (
    echo [usv-hotspot-update] ERROR: unexpected argument: %~1
    exit /b 2
)
shift
goto parse_args

:run_ps
if not defined TARGET set "TARGET=jetson@10.42.0.1"
if not defined REMOTE_BUNDLE set "REMOTE_BUNDLE=~/usv_ros_update.bundle"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%push_hotspot_update.ps1" -Target "%TARGET%" -RemoteBundle "%REMOTE_BUNDLE%"%PS_ARGS%
exit /b %ERRORLEVEL%

:show_help
echo Usage: create_hotspot_update.bat [jetson_target] [remote_bundle] [--deploy] [--no-build] [--allow-dirty-local] [--no-auto-stash]
echo.
echo Examples:
echo   create_hotspot_update.bat
echo   create_hotspot_update.bat usv --deploy
echo   deploy_hotspot_update.bat usv
exit /b 0
