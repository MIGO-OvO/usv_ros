#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/common_env.sh"

SERVICE_NAME="${SERVICE_NAME:-usv-boot.service}"
USV_RUN_USER="${USV_RUN_USER:-${SUDO_USER:-$(id -un)}}"
USV_HOTSPOT_SSID="${USV_HOTSPOT_SSID:-USV_Control}"
USV_HOTSPOT_PASSWORD="${USV_HOTSPOT_PASSWORD:-12345678}"
USV_ENABLE_HOTSPOT="${USV_ENABLE_HOTSPOT:-false}"
INTERNET_IFACE="${INTERNET_IFACE:-wlan0}"
INTERNET_BAND="${INTERNET_BAND:-2.4g}"
INTERNET_WIFI_RECONNECT="${INTERNET_WIFI_RECONNECT:-false}"
HOTSPOT_IFACE="${HOTSPOT_IFACE:-wlan1}"
HOTSPOT_CONN_NAME="${HOTSPOT_CONN_NAME:-USV_AP}"
HOTSPOT_IP="${HOTSPOT_IP:-10.42.0.1}"
HOTSPOT_BAND="${HOTSPOT_BAND:-5g}"
HOTSPOT_CHANNEL="${HOTSPOT_CHANNEL:-149}"
HOTSPOT_ALLOW_INTERNET_IFACE="${HOTSPOT_ALLOW_INTERNET_IFACE:-false}"
WEB_PORT="${WEB_PORT:-5000}"
USV_BOOT_WAIT_SECONDS="${USV_BOOT_WAIT_SECONDS:-90}"
USV_STRICT_SELF_CHECK="${USV_STRICT_SELF_CHECK:-true}"
USV_KEEP_HOTSPOT_ON_BOOT_ERROR="${USV_KEEP_HOTSPOT_ON_BOOT_ERROR:-true}"
BOOT_CHECK_LOG_FILE="${BOOT_CHECK_LOG_FILE:-$LOG_DIR/boot_check.log}"
STARTED_ROS="false"
HOTSPOT_ATTEMPTED="false"
HOTSPOT_READY="false"

prepare_boot_log() {
    mkdir -p "$RUN_DIR" "$LOG_DIR"
    if [[ -s "$BOOT_CHECK_LOG_FILE" ]]; then
        cp -f "$BOOT_CHECK_LOG_FILE" "${BOOT_CHECK_LOG_FILE}.prev" 2>/dev/null || true
    fi
    : > "$BOOT_CHECK_LOG_FILE"
    if [[ "$(id -u)" -eq 0 && "$USV_RUN_USER" != "root" ]]; then
        chown -R "$USV_RUN_USER:$USV_RUN_USER" "$RUN_DIR" >/dev/null 2>&1 || true
    fi
}

log_boot() {
    echo "[$SERVICE_NAME] $*" | tee -a "$BOOT_CHECK_LOG_FILE"
}

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        log_boot "ERROR: run with sudo or systemd root context"
        exit 1
    fi
}

require_command() {
    local cmd="$1"
    if ! command -v "$cmd" >/dev/null 2>&1; then
        log_boot "ERROR: missing command: $cmd"
        exit 1
    fi
}

is_hotspot_enabled() {
    [[ "$USV_ENABLE_HOTSPOT" == "true" ]]
}

run_as_usv_user() {
    local env_args=(
        "WEB_PORT=$WEB_PORT"
        "USV_ENABLE_HOTSPOT=$USV_ENABLE_HOTSPOT"
        "INTERNET_IFACE=$INTERNET_IFACE"
        "INTERNET_BAND=$INTERNET_BAND"
        "INTERNET_WIFI_RECONNECT=$INTERNET_WIFI_RECONNECT"
        "HOTSPOT_IFACE=$HOTSPOT_IFACE"
        "HOTSPOT_IP=$HOTSPOT_IP"
        "HOTSPOT_CONN_NAME=${HOTSPOT_CONN_NAME:-USV_AP}"
        "HOTSPOT_BAND=$HOTSPOT_BAND"
        "HOTSPOT_CHANNEL=$HOTSPOT_CHANNEL"
        "HOTSPOT_ALLOW_INTERNET_IFACE=$HOTSPOT_ALLOW_INTERNET_IFACE"
        "USV_BOOT_WAIT_SECONDS=$USV_BOOT_WAIT_SECONDS"
        "MAVLINK_ROUTERD_BIN=$MAVLINK_ROUTERD_BIN"
        "FCU_UART_DEVICE=$FCU_UART_DEVICE"
        "FCU_UART_BAUD=$FCU_UART_BAUD"
        "ROUTER_MAVROS_UDP=$ROUTER_MAVROS_UDP"
        "ROUTER_BRIDGE_UDP=$ROUTER_BRIDGE_UDP"
        "ROUTER_TCP_PORT=$ROUTER_TCP_PORT"
    )

    if [[ "$(id -u)" -eq 0 && "$USV_RUN_USER" != "root" ]]; then
        runuser -u "$USV_RUN_USER" -- env "${env_args[@]}" "$@"
    else
        env "${env_args[@]}" "$@"
    fi
}

normalize_nm_wifi_band() {
    case "${1,,}" in
        2.4g|2g|24g|2.4ghz|bg|b/g|g)
            echo "bg"
            ;;
        5g|5ghz|a)
            echo "a"
            ;;
        *)
            log_boot "ERROR: unsupported INTERNET_BAND: $1"
            return 1
            ;;
    esac
}

get_active_wifi_connection_for_iface() {
    local iface="$1"
    nmcli -t -f NAME,DEVICE,TYPE con show --active 2>/dev/null | awk -F: -v iface="$iface" '$2==iface && $3=="802-11-wireless" {print $1; exit}'
}

configure_internet_wifi_band() {
    local nm_band active_conn

    if [[ -z "$INTERNET_IFACE" ]]; then
        log_boot "skip internet wifi band: INTERNET_IFACE empty"
        return 0
    fi
    if ! command -v nmcli >/dev/null 2>&1; then
        log_boot "skip internet wifi band: nmcli missing"
        return 0
    fi
    if command -v ip >/dev/null 2>&1 && ! ip link show "$INTERNET_IFACE" >/dev/null 2>&1; then
        log_boot "skip internet wifi band: iface missing ($INTERNET_IFACE)"
        return 0
    fi

    nm_band="$(normalize_nm_wifi_band "$INTERNET_BAND")"
    active_conn="$(get_active_wifi_connection_for_iface "$INTERNET_IFACE")"
    if [[ -z "$active_conn" ]]; then
        log_boot "skip internet wifi band: no active wifi connection on $INTERNET_IFACE"
        return 0
    fi

    nmcli connection modify "$active_conn" 802-11-wireless.band "$nm_band"
    log_boot "internet wifi profile band set: iface=$INTERNET_IFACE conn=$active_conn band=$INTERNET_BAND"

    if [[ "$INTERNET_WIFI_RECONNECT" == "true" ]]; then
        log_boot "internet wifi reconnect: conn=$active_conn"
        nmcli connection down "$active_conn" >/dev/null 2>&1 || true
        nmcli connection up "$active_conn" >/dev/null
    else
        log_boot "internet wifi reconnect skipped: set INTERNET_WIFI_RECONNECT=true to apply immediately"
    fi
}

wait_for_hotspot() {
    log_boot "wait hotspot ip=$HOTSPOT_IP iface=$HOTSPOT_IFACE"
    for _ in $(seq 1 "$USV_BOOT_WAIT_SECONDS"); do
        if ip -4 addr show "$HOTSPOT_IFACE" 2>/dev/null | grep -Fq "inet $HOTSPOT_IP/"; then
            log_boot "hotspot ip ready"
            return 0
        fi
        sleep 1
    done
    log_boot "ERROR: hotspot ip not ready"
    return 1
}

append_status_snapshot() {
    log_boot "status snapshot begin"
    run_as_usv_user bash "$SCRIPT_DIR/status_usv_all.sh" | tee -a "$BOOT_CHECK_LOG_FILE"
    log_boot "status snapshot end"
}

require_status_line() {
    local pattern="$1"
    local label="$2"
    if ! grep -Fq "$pattern" "$BOOT_CHECK_LOG_FILE"; then
        log_boot "ERROR: self-check missing $label ($pattern)"
        return 1
    fi
}

run_self_check() {
    append_status_snapshot

    require_status_line "roscore: RUNNING" "roscore"
    require_status_line "mavlink_router: RUNNING" "mavlink-router"
    require_status_line "usv_system: RUNNING" "usv roslaunch"
    require_hotspot_self_check
    require_status_line "web_port=listening" "web port"

    if [[ "$USV_STRICT_SELF_CHECK" == "true" ]]; then
        require_status_line "ros_nodes: ALL_OK" "ROS nodes"
    else
        log_boot "strict self-check disabled; ROS node check is informational"
    fi
    if ! grep -Fq "mavros_link: CONNECTED" "$BOOT_CHECK_LOG_FILE"; then
        log_boot "MAVROS 尚未连通，保留 ROS 和 Web 等待链路恢复"
    fi
}

require_hotspot_self_check() {
    if is_hotspot_enabled; then
        require_status_line "conn=active" "hotspot active"
        require_status_line "ip=assigned" "hotspot ip"
    else
        log_boot "hotspot self-check skipped: disabled"
    fi
}

should_keep_hotspot_on_boot_error() {
    case "${USV_KEEP_HOTSPOT_ON_BOOT_ERROR,,}" in
        false|0|no)
            return 1
            ;;
        *)
            return 0
            ;;
    esac
}

is_hotspot_already_ready() {
    local active_uuid expected_band actual_ssid actual_mode actual_band actual_channel actual_psk
    active_uuid="$(nmcli -t -f UUID,NAME,DEVICE,TYPE con show --active 2>/dev/null | awk -F: \
        -v conn="$HOTSPOT_CONN_NAME" -v iface="$HOTSPOT_IFACE" \
        '$2==conn && $3==iface && $4=="802-11-wireless" {print $1; exit}')"
    [[ -n "$active_uuid" ]] || return 1
    ip -4 addr show "$HOTSPOT_IFACE" 2>/dev/null | grep -Fq "inet $HOTSPOT_IP/" || return 1
    actual_ssid="$(nmcli -g 802-11-wireless.ssid con show uuid "$active_uuid" 2>/dev/null | head -n 1 || true)"
    [[ "$actual_ssid" == "$USV_HOTSPOT_SSID" ]] || return 1
    actual_mode="$(nmcli -g 802-11-wireless.mode con show uuid "$active_uuid" 2>/dev/null | head -n 1 || true)"
    [[ -z "$actual_mode" || "$actual_mode" == "ap" ]] || return 1
    expected_band="$(normalize_nm_wifi_band "$HOTSPOT_BAND" 2>/dev/null || true)"
    actual_band="$(nmcli -g 802-11-wireless.band con show uuid "$active_uuid" 2>/dev/null | head -n 1 || true)"
    if [[ -n "$expected_band" && -n "$actual_band" && "$actual_band" != "$expected_band" ]]; then
        return 1
    fi
    actual_channel="$(nmcli -g 802-11-wireless.channel con show uuid "$active_uuid" 2>/dev/null | head -n 1 || true)"
    if [[ -n "$HOTSPOT_CHANNEL" && -n "$actual_channel" && "$actual_channel" != "0" && "$actual_channel" != "$HOTSPOT_CHANNEL" ]]; then
        return 1
    fi
    actual_psk="$(nmcli --show-secrets -g 802-11-wireless-security.psk con show uuid "$active_uuid" 2>/dev/null | head -n 1 || true)"
    if [[ -n "$actual_psk" && "$actual_psk" != "$USV_HOTSPOT_PASSWORD" ]]; then
        return 1
    fi
    return 0
}

cleanup_on_error() {
    local exit_code="${1:-$?}"
    set +e
    trap - ERR TERM INT
    log_boot "ERROR: boot start failed, cleanup begin (exit=$exit_code)"
    if [[ "$STARTED_ROS" == "true" ]]; then
        run_as_usv_user bash "$SCRIPT_DIR/stop_usv_all.sh" | tee -a "$BOOT_CHECK_LOG_FILE" || true
    fi
    if [[ "$HOTSPOT_READY" == "true" ]]; then
        if should_keep_hotspot_on_boot_error; then
            log_boot "preserving hotspot after boot error for wireless recovery"
        else
            bash "$SCRIPT_DIR/stop_hotspot.sh" | tee -a "$BOOT_CHECK_LOG_FILE" || true
        fi
    elif [[ "$HOTSPOT_ATTEMPTED" == "true" ]]; then
        if should_keep_hotspot_on_boot_error; then
            log_boot "hotspot was not ready before boot error; skipping stop_hotspot.sh"
        else
            bash "$SCRIPT_DIR/stop_hotspot.sh" | tee -a "$BOOT_CHECK_LOG_FILE" || true
        fi
    fi
    log_boot "ERROR: boot start failed, cleanup end"
    exit "$exit_code"
}

main() {
    prepare_boot_log
    trap cleanup_on_error ERR
    trap 'cleanup_on_error 143' TERM
    trap 'cleanup_on_error 130' INT

    log_boot "boot start"
    log_boot "run_user=$USV_RUN_USER ssid=$USV_HOTSPOT_SSID hotspot=$USV_ENABLE_HOTSPOT internet_iface=$INTERNET_IFACE internet_band=$INTERNET_BAND hotspot_iface=$HOTSPOT_IFACE band=$HOTSPOT_BAND channel=$HOTSPOT_CHANNEL strict=$USV_STRICT_SELF_CHECK"

    require_root
    if is_hotspot_enabled; then
        require_command nmcli
        require_command ip
    fi
    require_command runuser

    configure_internet_wifi_band

    if is_hotspot_enabled; then
        HOTSPOT_ATTEMPTED="true"
        if is_hotspot_already_ready; then
            HOTSPOT_READY="true"
            log_boot "hotspot already active and ready (conn=$HOTSPOT_CONN_NAME iface=$HOTSPOT_IFACE ip=$HOTSPOT_IP); reusing without disconnect"
        else
            bash "$SCRIPT_DIR/setup_hotspot.sh" "$USV_HOTSPOT_SSID" "$USV_HOTSPOT_PASSWORD" | tee -a "$BOOT_CHECK_LOG_FILE"
            wait_for_hotspot
            HOTSPOT_READY="true"
        fi
    else
        log_boot "skip hotspot setup: disabled"
    fi

    require_command "$MAVLINK_ROUTERD_BIN"

    STARTED_ROS="true"
    run_as_usv_user bash "$SCRIPT_DIR/start_usv_all.sh"
    run_self_check

    log_boot "boot start complete"
    trap - ERR
}

main "$@"
