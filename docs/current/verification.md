# 验证、回归测试与故障排查

本文整理离线语法检查、分模块单元测试、前端回归、运行时基线验证与常见故障排查入口。完整台架与实船验收流程见 [TESTING.md](../../TESTING.md) 与工作空间 `docs/current/70_verification.md`。

## 离线代码与单元回归

在 `src/usv_ros` 目录运行语法检查和离线回归：

```bash
cd ~/usv_ws/src/usv_ros
python3 -m py_compile scripts/*.py scripts/lib/*.py scripts/lib/lab_sim/*.py scripts/lib/sample_recording/*.py
python3 -B tests/run_non_map_tests.py
python3 -m unittest discover -s tests -p "test_*.py"
```

### 按模块回归命令

| 模块 | 测试命令 |
|---|---|
| 数传 ROS 访问（31020） | `python -B -m unittest discover -s tests -p 'test_ros_radio*.py'`（全链路 Rust/MAVLink2/Flask 互通见地面站仓库 `tools/verify-ros-radio.py`） |
| MAVROS 与 router 恢复 | `python -B -m unittest tests/test_link_recovery.py tests/test_router_supervisor.py tests/test_payload_transport_recovery.py`（地面站：`cargo test -p usv-core --test link_recovery`） |
| 传输与 QGC 启动/仲裁 | `python -B -m unittest tests/test_mavlink_tcp_transport.py tests/test_qgc_payload_startup.py tests/test_payload_status_arbitration.py tests/test_bridge_qml_event_chain.py` |
| 安全契约与清理归属 | `python -B -m unittest tests/test_system_safety_contract.py tests/test_sampling_context_contract.py tests/test_web_control_access.py tests/test_sampling_terminal_contract.py tests/test_sampling_cleanup_ownership.py` |
| Preflight 与停机竞争 | `python -B -m pytest tests/test_preflight_stop_races.py tests/test_preflight_review_regressions.py tests/test_automation_preflight.py tests/test_preflight_web_contract.py tests/test_terminal_reasons.py` |
| 分光冷启动与串口恢复 | `python -B -m pytest tests/test_spectrometer_cold_start.py tests/test_field_transactions.py tests/test_serial_startup_recovery.py tests/test_stop_recovery_contract.py` |
| PID 分阶段超时 | `python -B -m unittest discover -s tests -p 'test_sampling_timeout_budget.py'` |
| 航点采样、无 GPS 与命名 | `python -B -m unittest tests/test_fcu_sampling_result.py tests/test_manual_sampling_gps_policy.py tests/test_sampling_without_gps.py tests/test_qgc_web_recording.py tests/test_recording_names.py` |
| GPS / GNSS 诊断 | `python -B -m unittest discover -s tests -p 'test_gps_diagnostics.py'`（本地 UI 合成服务：`python tests/gps_diagnostics_fixture_server.py`，仅监听 `127.0.0.1:5087`） |
| 污染物地图 mock 流程 | `python3 scripts/verify_pollution_workflow.py --mock --evidence .omo/evidence/pollution-workflow-verify.json` |

说明：`test_bridge_qml_event_chain.py` 需在真实 `pymavlink` 环境下单独运行；`surface` 与 `figure_export` 测试依赖 `numpy` 和 `matplotlib`。

### 前端构建与回归

```bash
cd ~/usv_ws/src/usv_ros/frontend
npm run lint
npm run build
npm run test:automation-controls
npm run test:lab-coordinates
node --test scripts/test-data-loading.mjs scripts/test-spectrometer-diagnostics.mjs
node --test scripts/test-monitor-gps.ts scripts/test-time-series.ts scripts/test-automation-controls.ts
```

监控页浏览器布局回归（拦截所有 API 与 Socket.IO，不连硬件，截图写入 `.omo/monitor-layout/`）：

```bash
# 终端 1
cd ~/usv_ws/src/usv_ros/frontend
npm run dev -- --host 127.0.0.1 --port 5178

# 终端 2（需可用 Playwright 与 Edge，可用 USV_PLAYWRIGHT_PATH 指定已有 Playwright）
node scripts/smoke-monitor.mjs
```

## 运行时基线检查

完整启动后在工作空间根目录执行：

```bash
cd ~/usv_ws
./src/usv_ros/scripts/status_usv_all.sh
rosnode list
rostopic echo -n 1 /mavros/state
rostopic echo -n 1 /usv/bridge_diagnostics
rostopic echo -n 1 /usv/system_health
curl http://127.0.0.1:5000/api/ui/debug
curl http://127.0.0.1:5000/api/diagnostics/system
```

基线通过判据：

- `status_usv_all.sh` 显示 `roscore`、`mavlink_router` 和 `usv_system` 均在运行。
- 活跃节点包含 `/mavros`、`/link_recovery_node`、`/pump_control_node`、`/web_config_server`、`/system_health_node`、`/usv_mavlink_bridge` 和 `/mavlink_trigger_node`。
- `/mavros/state` 中 `connected: True`。
- `/usv/bridge_diagnostics` 的 `tx_named_value`、`pkt_count` 持续递增，且 `fcu_roundtrip_age_s` 周期性回落。
- `/usv/system_health` 包含 `jetson`、`detector`、`ros_nodes` 和 `health`。
- `/api/ui/debug` 返回 `dist_index_exists=true` 或明确的静态页回退状态。

## 故障排查

| 现象 | 优先检查 |
|---|---|
| Web 页面空白 | `GET /api/ui/debug`，核对 `dist_index_exists`、`ui_mode` 和 `/assets/*` |
| 5000 端口不通 | `status_usv_all.sh`、`ss -ltn \| grep 5000`、`usv_system.log` |
| 泵控节点连不上设备 | 串口路径、用户串口权限、ESP32 供电、`DET_ID:USV_DETECTOR` 与 `CAP=WATCHDOG1` 握手 |
| Web 串口测试失败 | 查看 `POST /api/hardware/test-pump-port` 返回的 `identity` 和错误信息 |
| 分光无数据或冷启动失败 | `/usv/spectrometer_status`、`spectrometer_last_txn_error`、I2C 映射、检测板固件状态 |
| 系统健康无数据 | `/usv/system_health`、`/usv/detector_health`、`/api/diagnostics/system` |
| MAVROS 断开 | 飞控线序、`SERIAL2_PROTOCOL=2`、`SERIAL2_BAUD=460`、`mavlink_router.log`、`/usv/link_recovery` |
| GPS 显示异常或地图不落点 | `/api/gps/diagnostics`、`/usv/gps_diagnostics`、FCU 心跳与 `GPS_RAW_INT` 新鲜度 |
| 地面站指令不到 ROS | `/usv/mavlink_cmd_rx`、`/usv/payload_command`、router TCP 5760、目标 sys/comp |
| 地面站无载荷遥测 | `/usv/bridge_diagnostics` 的 `tx_named_value` 与 `fcu_roundtrip_age_s`、飞控/地面站版本是否配套 |
| 担心 `usvoff` 误杀其他进程 | 停止脚本会核对 PID 命令行，只终止 `roscore`、`roslaunch`、`mavlink-router` 及 USV 相关 Python 进程 |
