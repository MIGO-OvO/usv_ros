param(
    [string]$Target = '',
    [string]$RemoteBundle = '',
    [switch]$Deploy,
    [switch]$NoBuild,
    [switch]$AllowDirtyLocal,
    [switch]$NoAutoStash
)

$ErrorActionPreference = 'Stop'

try {
    [Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

if (-not $Target) {
    $Target = if ($env:USV_BAT_TARGET) { $env:USV_BAT_TARGET } else { 'jetson@10.42.0.1' }
}
if (-not $RemoteBundle) {
    $RemoteBundle = if ($env:USV_BAT_REMOTE_BUNDLE) { $env:USV_BAT_REMOTE_BUNDLE } else { '~/usv_ros_update.bundle' }
}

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

Assert-SafeArg -Value $Target -Pattern '^([A-Za-z0-9_][A-Za-z0-9_.\-]*@)?[A-Za-z0-9][A-Za-z0-9_.\-]*$' -Name 'Target'
Assert-SafeArg -Value $RemoteBundle -Pattern '^(~/|/)?[A-Za-z0-9_][A-Za-z0-9_./\-]*$' -Name 'RemoteBundle'
if ($RemoteBundle -match '(^|/)\.\.(/|$)') {
    throw "Invalid RemoteBundle: '$RemoteBundle'"
}

$RepoDir = Split-Path -Parent $PSScriptRoot

foreach ($tool in @('git', 'scp')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Required tool '$tool' was not found in PATH."
    }
}
if ($Deploy -and -not (Get-Command 'ssh' -ErrorAction SilentlyContinue)) {
    throw "Required tool 'ssh' was not found in PATH."
}

function Invoke-NativeAllowStderr {
    param([scriptblock]$Action)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Action
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

$dirty = Invoke-NativeAllowStderr { & git -C $RepoDir status --porcelain }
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

$HeadFullRaw = Invoke-NativeAllowStderr { & git -C $RepoDir rev-parse HEAD }
$HeadFull = if ($null -eq $HeadFullRaw) { '' } else { ([string]$HeadFullRaw).Trim() }
if ($LASTEXITCODE -ne 0 -or -not $HeadFull) {
    throw 'Failed to resolve local HEAD commit.'
}
$HeadShortRaw = Invoke-NativeAllowStderr { & git -C $RepoDir rev-parse --short HEAD }
$HeadShort = if ($null -eq $HeadShortRaw) { '' } else { ([string]$HeadShortRaw).Trim() }
$BranchRaw = Invoke-NativeAllowStderr { & git -C $RepoDir branch --show-current }
if ($LASTEXITCODE -ne 0) {
    throw "git branch --show-current failed (exit $LASTEXITCODE)."
}
$Branch = if ($null -eq $BranchRaw) { '' } else { ([string]$BranchRaw).Trim() }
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

Invoke-NativeAllowStderr { & git -C $RepoDir bundle create $Bundle HEAD }
if ($LASTEXITCODE -ne 0) {
    throw "git bundle create failed (exit $LASTEXITCODE)."
}

Write-Host '[usv-hotspot-update] verifying bundle...'
Invoke-NativeAllowStderr { & git -C $RepoDir bundle verify $Bundle }
if ($LASTEXITCODE -ne 0) {
    throw "git bundle verify failed (exit $LASTEXITCODE)."
}

$SshOpts = @(
    '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=15',
    '-o', 'ServerAliveCountMax=3'
)

Write-Host '[usv-hotspot-update] sending bundle over hotspot...'
Invoke-NativeAllowStderr { & scp @SshOpts -- $Bundle "${Target}:${RemoteBundle}" }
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
    /*)
        BUNDLE_PATH="$RAW_BUNDLE"
        ;;
    *)
        BUNDLE_PATH="$HOME/$RAW_BUNDLE"
        ;;
esac

WS_DIR="${USV_WS_DIR:-$HOME/usv_ws}"
PKG_DIR="$WS_DIR/src/usv_ros"
IMPORT_SH="$PKG_DIR/scripts/import_hotspot_update.sh"
STATUS_SH="$PKG_DIR/scripts/status_usv_all.sh"
RUN_DIR="$WS_DIR/.usv_run"
LOG_DIR="$RUN_DIR/logs"
mkdir -p "$LOG_DIR"

if [[ ! -f "$IMPORT_SH" ]]; then
    echo "[usv-hotspot-deploy] ERROR: missing $IMPORT_SH" >&2
    exit 2
fi

if command -v tmux >/dev/null 2>&1 && tmux has-session -t usv_deploy 2>/dev/null; then
    echo "[usv-hotspot-deploy] ERROR: another deploy is already running in tmux session 'usv_deploy'; check $LOG_DIR/hotspot_deploy_*.log or attach with 'tmux attach -t usv_deploy'" >&2
    exit 1
fi

PID_FILE="$RUN_DIR/hotspot_deploy.pid"
if [[ -f "$PID_FILE" ]]; then
    old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$old_pid" ]] && kill -0 "$old_pid" 2>/dev/null; then
        echo "[usv-hotspot-deploy] ERROR: another deploy process (pid=$old_pid) is already running; check $LOG_DIR/hotspot_deploy_*.log" >&2
        exit 1
    fi
    rm -f "$PID_FILE"
fi

if ! grep -Fq -- "core.fileMode=false" "$IMPORT_SH"; then
    echo "[usv-hotspot-deploy] WARNING: remote import_hotspot_update.sh lacks core.fileMode=false; if permission-bit changes block upgrade, run: git -C \"$PKG_DIR\" checkout -- ." >&2
fi

STAMP="$(date -u +%Y%m%d_%H%M%S)_$$"
LOG_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.log"
RC_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.rc"
RC_TMP="${RC_FILE}.tmp.$$"
RUNNER_FILE="$LOG_DIR/hotspot_deploy_${STAMP}.sh"
: > "$LOG_FILE"
rm -f "$RC_FILE" "$RC_TMP"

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
    printf 'printf "%%s\\n" "$rc" > %q && mv -f %q %q\n' "$RC_TMP" "$RC_TMP" "$RC_FILE"
    echo 'exit "$rc"'
} > "$RUNNER_FILE"
chmod +x "$RUNNER_FILE"

DEPLOY_MODE="nohup"
DEPLOY_PID=""
echo "[usv-hotspot-deploy] log=$LOG_FILE"
if command -v tmux >/dev/null 2>&1; then
    DEPLOY_MODE="tmux"
    echo "[usv-hotspot-deploy] running in detached tmux session 'usv_deploy'"
    echo "[usv-hotspot-deploy] if SSH disconnects, reconnect and run: tail -f \"$LOG_FILE\""
    tmux new-session -d -s usv_deploy "$(printf 'bash %q > %q 2>&1' "$RUNNER_FILE" "$LOG_FILE")"
else
    echo "[usv-hotspot-deploy] tmux not found; running detached with nohup"
    echo "[usv-hotspot-deploy] if SSH disconnects, reconnect and run: tail -f \"$LOG_FILE\""
    if command -v setsid >/dev/null 2>&1; then
        nohup setsid bash "$RUNNER_FILE" > "$LOG_FILE" 2>&1 </dev/null &
    else
        nohup bash "$RUNNER_FILE" > "$LOG_FILE" 2>&1 </dev/null &
    fi
    DEPLOY_PID=$!
    echo "$DEPLOY_PID" > "$PID_FILE"
fi

flush_new_log() {
    local total
    total=$(wc -l < "$LOG_FILE" 2>/dev/null || echo 0)
    if (( total > printed )); then
        tail -n +$((printed + 1)) "$LOG_FILE"
        printed=$total
        return 0
    fi
    return 1
}

deploy_alive() {
    if [[ "$DEPLOY_MODE" == "tmux" ]]; then
        tmux has-session -t usv_deploy 2>/dev/null
    else
        [[ -n "$DEPLOY_PID" ]] && kill -0 "$DEPLOY_PID" 2>/dev/null
    fi
}

printed=0
idle_s=0
while [[ ! -f "$RC_FILE" ]]; do
    if flush_new_log; then
        idle_s=0
    else
        idle_s=$((idle_s + 1))
        if (( idle_s >= 30 )); then
            echo "[usv-hotspot-deploy] still running (remote deploy active)..."
            idle_s=0
        fi
    fi
    if [[ ! -f "$RC_FILE" ]] && ! deploy_alive; then
        sleep 1
        if [[ ! -f "$RC_FILE" ]]; then
            flush_new_log || true
            rm -f "$RUNNER_FILE" "$PID_FILE"
            echo "[usv-hotspot-deploy] ERROR: remote deploy process exited unexpectedly without exit code (possible OOM kill); inspect $LOG_FILE" >&2
            exit 1
        fi
        break
    fi
    sleep 1
done

flush_new_log || true
rc="$(tr -d '[:space:]' < "$RC_FILE" 2>/dev/null || true)"
rm -f "$RUNNER_FILE" "$RC_FILE" "$PID_FILE"

if [[ ! "$rc" =~ ^[0-9]+$ ]]; then
    echo "[usv-hotspot-deploy] ERROR: invalid or empty remote exit code (possible full disk); inspect $LOG_FILE" >&2
    exit 1
fi
if (( rc != 0 )); then
    echo "[usv-hotspot-deploy] ERROR: remote import failed (exit=$rc); inspect $LOG_FILE" >&2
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
STATUS_OK="false"
STATUS_OUT=""
for attempt in 1 2 3; do
    STATUS_OUT="$(bash "$STATUS_SH")"
    if printf '%s\n' "$STATUS_OUT" | grep -Fq "roscore: RUNNING" \
        && printf '%s\n' "$STATUS_OUT" | grep -Fq "mavlink_router: RUNNING" \
        && printf '%s\n' "$STATUS_OUT" | grep -Fq "usv_system: RUNNING" \
        && printf '%s\n' "$STATUS_OUT" | grep -Fq "web_port=listening" \
        && ! printf '%s\n' "$STATUS_OUT" | grep -Fq "ros_nodes: DEGRADED" \
        && ! printf '%s\n' "$STATUS_OUT" | grep -Fq "ros_nodes: EMPTY"; then
        STATUS_OK="true"
        break
    fi
    if (( attempt < 3 )) && printf '%s\n' "$STATUS_OUT" | grep -Fq "usv_system: RUNNING"; then
        sleep 3
    else
        break
    fi
done
printf '%s\n' "$STATUS_OUT"
if [[ "$STATUS_OK" != "true" ]]; then
    echo "[usv-hotspot-deploy] ERROR: runtime health check failed after deploy (expected RUNNING core services, web_port=listening, and healthy ros_nodes)" >&2
    exit 1
fi
'@

$RemoteScriptLf = $RemoteScript -replace "`r`n", "`n"
$RawBytes = [System.Text.Encoding]::UTF8.GetBytes($RemoteScriptLf)
$CompressedStream = New-Object System.IO.MemoryStream
$GzipStream = New-Object System.IO.Compression.GZipStream($CompressedStream, [System.IO.Compression.CompressionMode]::Compress)
$GzipStream.Write($RawBytes, 0, $RawBytes.Length)
$GzipStream.Dispose()
$ScriptB64 = [Convert]::ToBase64String($CompressedStream.ToArray())
$CompressedStream.Dispose()
$RemoteCmd = "printf '%s' '$ScriptB64' | base64 -d | gzip -dc | bash -s -- '$RemoteBundle' '$BuildFlag' '$AutoStashFlag' '$HeadFull'"

Write-Host '[usv-hotspot-update] running remote import/build/restart on Jetson...'
Invoke-NativeAllowStderr { & ssh @SshOpts -- $Target $RemoteCmd }
if ($LASTEXITCODE -ne 0) {
    Write-Host "[usv-hotspot-update] ERROR: remote deploy failed (exit $LASTEXITCODE)" -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host ''
Write-Host "[usv-hotspot-update] deploy complete: $HeadShort ($Branch)" -ForegroundColor Green
exit 0
