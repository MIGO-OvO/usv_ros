param(
    [string]$Target = 'jetson@10.42.0.1',
    [string]$RemoteBundle = '~/usv_ros_update.bundle',
    [switch]$Deploy,
    [switch]$NoBuild,
    [switch]$AllowDirtyLocal,
    [switch]$NoAutoStash
)

$ErrorActionPreference = 'Stop'

function Assert-SafeArg {
    param(
        [string]$Value,
        [string]$Pattern,
        [string]$Name
    )
    if (-not $Value -or $Value -cnotmatch $Pattern) {
        throw "Invalid $Name`: '$Value'"
    }
}

Assert-SafeArg -Value $Target -Pattern '^([A-Za-z0-9_.\-]+@)?[A-Za-z0-9_.\-]+$' -Name 'Target'
Assert-SafeArg -Value $RemoteBundle -Pattern '^[~/A-Za-z0-9_.\-]+$' -Name 'RemoteBundle'

$RepoDir = Split-Path -Parent $PSScriptRoot

foreach ($tool in @('git', 'scp')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Required tool '$tool' was not found in PATH."
    }
}
if ($Deploy -and -not (Get-Command 'ssh' -ErrorAction SilentlyContinue)) {
    throw "Required tool 'ssh' was not found in PATH."
}

$dirty = & git -C $RepoDir status --porcelain
if ($LASTEXITCODE -ne 0) {
    throw 'git status failed.'
}
if ($dirty -and -not $AllowDirtyLocal) {
    Write-Host '[usv-hotspot-update] ERROR: local repository has uncommitted changes:' -ForegroundColor Red
    $dirty | ForEach-Object { Write-Host "  $_" }
    Write-Host '[usv-hotspot-update] git bundle only packages committed HEAD.'
    Write-Host '[usv-hotspot-update] Commit your changes first, or pass --allow-dirty-local to push current HEAD.'
    exit 1
}

$HeadFull = (& git -C $RepoDir rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or -not $HeadFull) {
    throw 'Failed to resolve local HEAD commit.'
}
$HeadShort = (& git -C $RepoDir rev-parse --short HEAD).Trim()
$Branch = (& git -C $RepoDir branch --show-current).Trim()
if (-not $Branch) {
    $Branch = 'detached'
}

$Stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$OutDir = Join-Path $RepoDir '.usv_updates'
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
$Bundle = Join-Path $OutDir "usv_ros_update_${Stamp}.bundle"

Write-Host "[usv-hotspot-update] repo=$RepoDir"
Write-Host "[usv-hotspot-update] branch=$Branch head=$HeadShort"
Write-Host "[usv-hotspot-update] target=$Target remote=$RemoteBundle"
Write-Host '[usv-hotspot-update] creating bundle...'

& git -C $RepoDir bundle create $Bundle HEAD
if ($LASTEXITCODE -ne 0) {
    throw "git bundle create failed (exit $LASTEXITCODE)."
}

Write-Host '[usv-hotspot-update] verifying bundle...'
& git -C $RepoDir bundle verify $Bundle
if ($LASTEXITCODE -ne 0) {
    throw "git bundle verify failed (exit $LASTEXITCODE)."
}

$SshOpts = @(
    '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=15',
    '-o', 'ServerAliveCountMax=3'
)

Write-Host '[usv-hotspot-update] sending bundle over hotspot...'
& scp @SshOpts -- $Bundle "${Target}:${RemoteBundle}"
if ($LASTEXITCODE -ne 0) {
    Write-Host '[usv-hotspot-update] ERROR: scp failed' -ForegroundColor Red
    Write-Host "Bundle kept at: $Bundle"
    Write-Host 'Check hotspot Wi-Fi connection (USV_Control) and retry, or run on Jetson:'
    Write-Host "  usvimport $RemoteBundle --auto-stash --build --restart"
    exit $LASTEXITCODE
}

if (-not $Deploy) {
    Write-Host ''
    Write-Host '[usv-hotspot-update] bundle uploaded'
    Write-Host "Local bundle : $Bundle"
    Write-Host "HEAD         : $HeadShort ($Branch)"
    Write-Host 'Next on Jetson:'
    Write-Host "  ssh $Target"
    Write-Host "  usvimport $RemoteBundle --auto-stash --build --restart"
    exit 0
}

$BuildFlag = if ($NoBuild) { 'false' } else { 'true' }
$AutoStashFlag = if ($NoAutoStash) { 'false' } else { 'true' }

$RemoteScript = @'
#!/usr/bin/env bash
set -euo pipefail

RAW_BUNDLE="$1"
DO_BUILD="$2"
DO_AUTO_STASH="$3"
EXPECTED_HEAD="$4"

case "$RAW_BUNDLE" in
    "~/"*)
        BUNDLE_PATH="$HOME/${RAW_BUNDLE:2}"
        ;;
    "~")
        BUNDLE_PATH="$HOME"
        ;;
    *)
        BUNDLE_PATH="$RAW_BUNDLE"
        ;;
esac

WS_DIR="${USV_WS_DIR:-$HOME/usv_ws}"
PKG_DIR="$WS_DIR/src/usv_ros"
IMPORT_SH="$PKG_DIR/scripts/import_hotspot_update.sh"
STATUS_SH="$PKG_DIR/scripts/status_usv_all.sh"
LOG_DIR="$WS_DIR/.usv_run/logs"
mkdir -p "$LOG_DIR"

if [[ ! -f "$IMPORT_SH" ]]; then
    echo "[usv-hotspot-deploy] ERROR: missing $IMPORT_SH" >&2
    exit 2
fi

STAMP="$(date -u +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.log"
RC_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.rc"
RUNNER_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.sh"
: > "$LOG_FILE"
rm -f "$RC_FILE"

IMPORT_CMD=("bash" "$IMPORT_SH" "$BUNDLE_PATH" "--restart")
if [[ "$DO_BUILD" == "true" ]]; then
    IMPORT_CMD+=("--build")
fi
if [[ "$DO_AUTO_STASH" == "true" ]] && grep -Fq -- "--auto-stash" "$IMPORT_SH"; then
    IMPORT_CMD+=("--auto-stash")
fi

{
    echo '#!/usr/bin/env bash'
    echo 'set +e'
    printf 'cd %q\n' "$WS_DIR"
    printf '%q ' "${IMPORT_CMD[@]}"
    printf '\n'
    echo 'rc=$?'
    printf 'printf "%%s\\n" "$rc" > %q\n' "$RC_FILE"
    echo 'exit "$rc"'
} > "$RUNNER_FILE"
chmod +x "$RUNNER_FILE"

echo "[usv-hotspot-deploy] log=$LOG_FILE"
if command -v tmux >/dev/null 2>&1; then
    echo "[usv-hotspot-deploy] running in detached tmux session 'usv_deploy'"
    echo "[usv-hotspot-deploy] if SSH disconnects, reconnect and run: tmux attach -t usv_deploy"
    tmux kill-session -t usv_deploy >/dev/null 2>&1 || true
    tmux new-session -d -s usv_deploy "bash '$RUNNER_FILE' > '$LOG_FILE' 2>&1"
else
    echo "[usv-hotspot-deploy] tmux not found; running detached with nohup"
    nohup setsid bash "$RUNNER_FILE" > "$LOG_FILE" 2>&1 </dev/null &
fi

printed=0
while [[ ! -f "$RC_FILE" ]]; do
    total=$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)
    if (( total > printed )); then
        sed -n "$((printed + 1)),${total}p" "$LOG_FILE"
        printed=$total
    fi
    sleep 1
done

total=$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)
if (( total > printed )); then
    sed -n "$((printed + 1)),${total}p" "$LOG_FILE"
fi

rc="$(cat "$RC_FILE" 2>/dev/null || echo 1)"
rm -f "$RUNNER_FILE"

if [[ "$rc" -ne 0 ]]; then
    echo "[usv-hotspot-deploy] ERROR: remote import failed (exit=$rc)" >&2
    exit "$rc"
fi

REMOTE_HEAD="$(git -C "$PKG_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
REMOTE_SHORT="$(git -C "$PKG_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
echo "[usv-hotspot-deploy] remote_head=$REMOTE_SHORT ($REMOTE_HEAD)"
if [[ "$REMOTE_HEAD" != "$EXPECTED_HEAD" ]]; then
    echo "[usv-hotspot-deploy] ERROR: remote HEAD mismatch (expected $EXPECTED_HEAD)" >&2
    exit 1
fi

echo "[usv-hotspot-deploy] checking runtime status..."
sleep 2
STATUS_OUT="$(bash "$STATUS_SH")"
printf '%s\n' "$STATUS_OUT"
for svc in "roscore: RUNNING" "mavlink_router: RUNNING" "usv_system: RUNNING"; do
    if ! printf '%s\n' "$STATUS_OUT" | grep -Fq "$svc"; then
        echo "[usv-hotspot-deploy] ERROR: service not running after deploy: $svc" >&2
        exit 1
    fi
done
'@

$RemoteScriptLf = $RemoteScript -replace "`r`n", "`n"
$ScriptB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($RemoteScriptLf))
$RemoteCmd = "printf '%s' '$ScriptB64' | base64 -d | bash -s -- '$RemoteBundle' '$BuildFlag' '$AutoStashFlag' '$HeadFull'"

Write-Host '[usv-hotspot-update] running remote import/build/restart on Jetson...'
& ssh @SshOpts $Target $RemoteCmd
if ($LASTEXITCODE -ne 0) {
    Write-Host "[usv-hotspot-update] ERROR: remote deploy failed (exit $LASTEXITCODE)" -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host ''
Write-Host "[usv-hotspot-update] deploy complete: $HeadShort ($Branch)" -ForegroundColor Green
exit 0
