@echo off
setlocal EnableExtensions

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
set "OPT_DEPLOY=0"
set "OPT_NO_BUILD=0"
set "OPT_ALLOW_DIRTY=0"
set "OPT_NO_AUTO_STASH=0"

:parse_args
if "%~1"=="" goto run_ps
if /i "%~1"=="-h" goto show_help
if /i "%~1"=="--help" goto show_help
if "%~1"=="/?" goto show_help
if /i "%~1"=="--deploy" (
    set "OPT_DEPLOY=1"
    shift
    goto parse_args
)
if /i "%~1"=="--no-build" (
    set "OPT_NO_BUILD=1"
    shift
    goto parse_args
)
if /i "%~1"=="--allow-dirty-local" (
    set "OPT_ALLOW_DIRTY=1"
    shift
    goto parse_args
)
if /i "%~1"=="--no-auto-stash" (
    set "OPT_NO_AUTO_STASH=1"
    shift
    goto parse_args
)
set "CUR_ARG=%~1"
setlocal EnableDelayedExpansion
set "IS_OPT=0"
if "!CUR_ARG:~0,1!"=="-" set "IS_OPT=1"
if "!IS_OPT!"=="1" (
    endlocal
    echo [usv-hotspot-update] ERROR: unknown option: %~1
    exit /b 2
)
endlocal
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
set "USV_BAT_TARGET=%TARGET%"
set "USV_BAT_REMOTE_BUNDLE=%REMOTE_BUNDLE%"
set "PS_ARGS="
if "%OPT_DEPLOY%"=="1" set "PS_ARGS=%PS_ARGS% -Deploy"
if "%OPT_NO_BUILD%"=="1" set "PS_ARGS=%PS_ARGS% -NoBuild"
if "%OPT_ALLOW_DIRTY%"=="1" set "PS_ARGS=%PS_ARGS% -AllowDirtyLocal"
if "%OPT_NO_AUTO_STASH%"=="1" set "PS_ARGS=%PS_ARGS% -NoAutoStash"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%push_hotspot_update.ps1"%PS_ARGS%
exit /b %ERRORLEVEL%

:show_help
echo Usage: create_hotspot_update.bat [jetson_target] [remote_bundle] [--deploy] [--no-build] [--allow-dirty-local] [--no-auto-stash]
echo.
echo Defaults:
echo   jetson_target = jetson@10.42.0.1
echo   remote_bundle = ~/usv_ros_update.bundle
echo.
echo Examples:
echo   create_hotspot_update.bat
echo   create_hotspot_update.bat --deploy
echo   deploy_hotspot_update.bat
echo   deploy_hotspot_update.bat jetson@10.42.0.1
exit /b 0
