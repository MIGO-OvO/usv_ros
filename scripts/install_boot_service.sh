#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_NAME="usv-boot.service"
SERVICE_PATH="/etc/systemd/system/$SERVICE_NAME"

SSID="${1:-USV_Control}"
PASSWORD="${2:-12345678}"
RUN_USER="${3:-${SUDO_USER:-$(id -un)}}"
WEB_PORT="${WEB_PORT:-5000}"
USV_ENABLE_HOTSPOT="${USV_ENABLE_HOTSPOT:-false}"
INTERNET_IFACE="${INTERNET_IFACE:-wlan0}"
INTERNET_BAND="${INTERNET_BAND:-2.4g}"
INTERNET_WIFI_RECONNECT="${INTERNET_WIFI_RECONNECT:-false}"
HOTSPOT_IFACE="${HOTSPOT_IFACE:-wlan1}"
HOTSPOT_CONN_NAME="${HOTSPOT_CONN_NAME:-USV_AP}"
HOTSPOT_IP="${HOTSPOT_IP:-10.42.0.1}"
HOTSPOT_ROUTE_METRIC="${HOTSPOT_ROUTE_METRIC:-900}"
HOTSPOT_BAND="${HOTSPOT_BAND:-5g}"
HOTSPOT_CHANNEL="${HOTSPOT_CHANNEL:-149}"
HOTSPOT_ALLOW_INTERNET_IFACE="${HOTSPOT_ALLOW_INTERNET_IFACE:-false}"
USV_BOOT_WAIT_SECONDS="${USV_BOOT_WAIT_SECONDS:-90}"
USV_STRICT_SELF_CHECK="${USV_STRICT_SELF_CHECK:-true}"
USV_KEEP_HOTSPOT_ON_BOOT_ERROR="${USV_KEEP_HOTSPOT_ON_BOOT_ERROR:-true}"
USV_STOP_HOTSPOT="${USV_STOP_HOTSPOT:-false}"
USV_BOOT_START_NOW="${USV_BOOT_START_NOW:-false}"

log() {
    echo "[install-usv-boot] $*"
}

require_root() {
    if [[ "$(id -u)" -ne 0 ]]; then
        log "ERROR: run with sudo"
        exit 1
    fi
}

escape_systemd_env() {
    local value="$1"
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    printf "%s" "$value"
}

systemd_major_version() {
    local ver=""
    if command -v systemctl >/dev/null 2>&1; then
        ver="$(systemctl --version 2>/dev/null | awk 'NR==1 && $2 ~ /^[0-9]+$/ {print $2; exit}')"
    fi
    echo "${ver:-245}"
}

write_service() {
    local esc_ssid esc_password esc_user esc_script_dir esc_ws_dir sd_major restart_block
    esc_ssid="$(escape_systemd_env "$SSID")"
    esc_password="$(escape_systemd_env "$PASSWORD")"
    esc_user="$(escape_systemd_env "$RUN_USER")"
    esc_script_dir="$(escape_systemd_env "$SCRIPT_DIR")"
    esc_ws_dir="$(escape_systemd_env "$WS_DIR")"
    sd_major="$(systemd_major_version)"
    if (( sd_major >= 244 )); then
        restart_block=$'Restart=on-failure\nRestartSec=10'
    else
        log "WARN: systemd $sd_major < 244 does not support Restart=on-failure on Type=oneshot; falling back to Restart=no"
        restart_block="Restart=no"
    fi

    cat > "$SERVICE_PATH" <<EOF
[Unit]
Description=USV ROS payload and Wi-Fi hotspot boot service
After=NetworkManager.service network-online.target
Wants=NetworkManager.service
StartLimitIntervalSec=900
StartLimitBurst=3

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$esc_ws_dir
Environment="USV_RUN_USER=$esc_user"
Environment="USV_HOTSPOT_SSID=$esc_ssid"
Environment="USV_HOTSPOT_PASSWORD=$esc_password"
Environment="WEB_PORT=$WEB_PORT"
Environment="USV_ENABLE_HOTSPOT=$USV_ENABLE_HOTSPOT"
Environment="INTERNET_IFACE=$INTERNET_IFACE"
Environment="INTERNET_BAND=$INTERNET_BAND"
Environment="INTERNET_WIFI_RECONNECT=$INTERNET_WIFI_RECONNECT"
Environment="HOTSPOT_IFACE=$HOTSPOT_IFACE"
Environment="HOTSPOT_CONN_NAME=$HOTSPOT_CONN_NAME"
Environment="HOTSPOT_IP=$HOTSPOT_IP"
Environment="HOTSPOT_ROUTE_METRIC=$HOTSPOT_ROUTE_METRIC"
Environment="HOTSPOT_BAND=$HOTSPOT_BAND"
Environment="HOTSPOT_CHANNEL=$HOTSPOT_CHANNEL"
Environment="HOTSPOT_ALLOW_INTERNET_IFACE=$HOTSPOT_ALLOW_INTERNET_IFACE"
Environment="USV_BOOT_WAIT_SECONDS=$USV_BOOT_WAIT_SECONDS"
Environment="USV_STRICT_SELF_CHECK=$USV_STRICT_SELF_CHECK"
Environment="USV_KEEP_HOTSPOT_ON_BOOT_ERROR=$USV_KEEP_HOTSPOT_ON_BOOT_ERROR"
Environment="USV_STOP_HOTSPOT=$USV_STOP_HOTSPOT"
ExecStart=/usr/bin/env bash "$esc_script_dir/usv_boot_start.sh"
ExecStop=/usr/bin/env bash "$esc_script_dir/usv_boot_stop.sh"
TimeoutStartSec=270
TimeoutStopSec=60
$restart_block

[Install]
WantedBy=multi-user.target
EOF
}

enable_service() {
    systemctl daemon-reload
    systemctl reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl enable "$SERVICE_NAME"
}

start_service_if_requested() {
    if [[ "$USV_BOOT_START_NOW" != "true" ]]; then
        log "installed and enabled: $SERVICE_NAME"
        log "service start now: skipped (set USV_BOOT_START_NOW=true to start immediately)"
        return 0
    fi

    log "start now: $SERVICE_NAME"
    if systemctl start "$SERVICE_NAME"; then
        log "started: $SERVICE_NAME"
        return 0
    fi

    log "ERROR: service start failed: $SERVICE_NAME"
    log "status: sudo systemctl status $SERVICE_NAME"
    log "logs: sudo journalctl -u $SERVICE_NAME -n 120 --no-pager"
    log "boot check: $WS_DIR/.usv_run/logs/boot_check.log"
    return 1
}

main() {
    require_root

    if [[ "$USV_ENABLE_HOTSPOT" == "true" && ${#PASSWORD} -lt 8 ]]; then
        log "ERROR: WPA-PSK password length must be >= 8"
        exit 1
    fi

    if ! id "$RUN_USER" >/dev/null 2>&1; then
        log "ERROR: run user does not exist: $RUN_USER"
        exit 1
    fi

    chmod +x \
        "$SCRIPT_DIR/usv_boot_start.sh" \
        "$SCRIPT_DIR/usv_boot_stop.sh" \
        "$SCRIPT_DIR/start_usv_all.sh" \
        "$SCRIPT_DIR/stop_usv_all.sh" \
        "$SCRIPT_DIR/status_usv_all.sh" \
        "$SCRIPT_DIR/setup_hotspot.sh" \
        "$SCRIPT_DIR/stop_hotspot.sh" \
        "$SCRIPT_DIR/uninstall_boot_service.sh"

    log "write $SERVICE_PATH"
    write_service

    enable_service
    start_service_if_requested

    log "hotspot enabled: $USV_ENABLE_HOTSPOT"
    log "internet iface: $INTERNET_IFACE"
    log "internet band: $INTERNET_BAND"
    log "internet reconnect: $INTERNET_WIFI_RECONNECT"
    log "hotspot iface: $HOTSPOT_IFACE"
    log "hotspot band: $HOTSPOT_BAND"
    log "hotspot channel: $HOTSPOT_CHANNEL"
    log "hotspot route metric: $HOTSPOT_ROUTE_METRIC"
    log "status: sudo systemctl status $SERVICE_NAME"
    log "logs: sudo journalctl -u $SERVICE_NAME -f"
    log "boot check: $WS_DIR/.usv_run/logs/boot_check.log"
}

main "$@"
