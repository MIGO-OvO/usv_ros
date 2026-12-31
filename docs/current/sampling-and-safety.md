# 配置模型、采样流程与安全契约

本文说明 `usv_ros` 的配置层次、采样启动前准备（Preflight）、设备看门狗、PID 分阶段超时、分光冷启动恢复、无 GPS 采样策略以及自动化终止原因契约。

## 三层配置模型

| 层级 | 路径 | 职责 |
|---|---|---|
| ROS 静态参数 | `config/usv_params.yaml` | launch 时加载，定义泵、I2C、ADS 和 MAVROS 参考参数 |
| Web 运行配置 | `~/usv_ws/config/sampling_config.json` | 采样步骤、Preflight、航点采样规则和硬件串口设置 |
| 角度零点校准 | `~/usv_ws/config/calibration.json` | 各泵轴相对零点 offset 与 `configured_axes` 标记 |

`pump_control_node` 首次打开串口前会读取 `sampling_config.json` 中的硬件设置：默认 `/dev/ttyUSB0` 时优先使用已保存端口，若 launch 显式传入了其他端口则以 launch 参数为准。在 Web 点击「保存并应用」硬件设置时，后端会写入 `sampling_config.json`、更新 `/pump_control_node` 参数并调用 `/usv/pump_reconnect` 重新执行设备握手。

Web 自动化页面修改全局配置、启动前准备、序列步骤或航点规则后会自动合并保存，启动和导出前会等待保存完成。

手动泵控开启时，从 Web 启动自动化，或从地面站发起带请求身份的点采样（`31010`）和连续走航（`31015`），船端先校验配置，再用 `PIDQUERY` 同步串口并发送 `STOPALL`。只有同一连接返回 `STOPALL_OK`，船端才退出手动泵控并进入准备流程。停泵未确认时保留手动模式，本次采样失败。飞控航点、间隔调度和无请求身份的启动仍受手动泵控互锁限制。航行 `MANUAL` 模式与泵手动模式互相独立。

### Launch 参数

`launch/usv_bringup.launch` 暴露的主要参数：

| 分组 | 参数 |
|---|---|
| 泵控与分光 | `pump_port`、`pump_baudrate`、`pump_timeout`、`pid_mode`、`pid_precision`、`spectro_sample_wait_timeout`、`spectro_stale_stop_timeout`、`survey_spectro_attempts`、`survey_spectro_attempt_timeout_s`、`survey_spectro_fresh_window_s`、`survey_auto_baseline_window_s`、`survey_auto_baseline_max_rsd` |
| Web 与数据 | `web_host`、`web_port`、`web_ui`、`data_dir` |
| MAVROS | `enable_mavros`、`mavros_fcu_url`、`mavros_gcs_url`、`mavros_tgt_system`、`mavros_tgt_component`、`mavros_fcu_protocol`、`mavros_respawn` |
| 采样与走航 | `mavros_timeout`、`hold_settle_time`、`stable_check_timeout`、`stable_speed_threshold`、`stable_yaw_rate_threshold`、`sampling_retry_count`、`sampling_on_fail`、`survey_interval_s`、`survey_min_distance_m`、`survey_min_speed_mps`、`survey_max_speed_mps`、`survey_max_position_age_s`、`sampling_max_position_age_s`（`survey_require_valid_spectrometer` 已废弃） |
| MAVLink bridge | `mavlink_source_system`、`mavlink_source_component`、`mavlink_router_url` |
| 节点开关 | `enable_pump`、`enable_web`、`enable_system_health`、`enable_mavlink_trigger`、`enable_mavlink_bridge` |

示例：

```bash
roslaunch usv_ros usv_bringup.launch \
  pump_port:=/dev/ttyUSB0 \
  web_port:=5000 \
  hold_settle_time:=5.0 \
  sampling_retry_count:=1 \
  sampling_on_fail:=SKIP
```

## 启动前准备（Preflight）与相对零点

每次自动化采样启动时，系统先执行一次 Preflight，再进入 `AutomationEngine` 执行正式步骤；单次任务内部循环不会重复执行 Preflight：

1. 扫描本次 steps 中 `enable: "E"` 的 X/Y/Z/A 轴（含连续转动步骤）；启用受管进样泵时：默认 `keep_running=False` 先确认进样泵处于 OFF；若任务级连续进样会话已启用且未发生手动关泵覆盖（`keep_running=True`，且启动与进样阶段前二次核验 `_is_mission_injection_keep_running_valid` 通过），先发送只读 `PUMP:STATUS`（必须回显 `PUMP_STATUS:ON,SPD=<speed>` 且转速匹配）再跳过 `PUMP:OFF` 并按已运行时长折算剩余 `lead_time_s`；若状态查询失败、缺失 `SPD=`、实际 `OFF`、转速不匹配或任务会话已失效，则回退确认/重启进样泵并在放行采样前补足完整 `lead_time_s`（且上轮保留清理若查得 `PUMP:STATUS` 异常会清零起始计时）。
2. 各相关轴以最短路径回到已保存的相对零点，随后全部正转 360° 补偿液体位移。每步发送相对角度 `R` 指令并等待匹配的 `PID_START`、`CMD_OK` 和各轴 `PID_DONE`，不发送归绝对 0° 的 `CAL`，也不改写零点文件。归位、360° 补偿和油相分隔固定使用 0.1° 定位容差（覆盖 MT6701 14-bit 约 0.022° 量化步长与少量噪声），正式步骤仍使用用户配置的 PID 精度。
3. 若配置了油相分隔圈数（`0.01~10` 圈，默认 `0` 表示跳过），油相轴一次发送总角度的相对 `R/PID` 指令（例如 A 轴 5 圈发送一次 `AEFR1800.000P0.1`，不发送开环 `J` 指令）。ROS 启动时通过 `PIDQUERY` 读取设备实际 PID 速度上下限（固件 `out_min` 范围 `0.1~5` rpm，`out_max` 范围 `1~20` rpm，默认 `1/6` rpm），不覆盖设备 PID 参数。行程中需在 120 秒内累计至少 0.1° 的净正向进展，进入剩余 10° 或收到 `PID_SETTLE` 后切入收敛阶段不再要求净正向推进，完成后核验解环累计行程，主机容差为 `min(0.5°, 总角度 × 5%)`。
4. 按进样策略启动或沿用进样泵，确认 `PUMP_OK:SET=…,ON` 并等待剩余或完整 lead time。若本次由走航触发（`spectrometer_autostart=True`），Preflight 在 `spectro_start` 阶段自动检查/启动分光，在 `spectro_wait` 阶段按宽松窗口 `survey_spectro_fresh_window_s`（默认 5 秒）等待有效测量帧，若无有效基线则取当前 `survey_auto_baseline_window_s`（默认 10 秒）内非饱和稳定帧（RSD ≤ `survey_auto_baseline_max_rsd`）均值自动设为基线；失败时自动重试重启分光（最多 `survey_spectro_attempts` 次），耗尽后才以 `spectrometer_not_ready` 终止。之后正式启动采样步骤。QGC 手动点采样沿用 Web 全局步骤和自动进样策略的 `speed`（缺省时用 `default_speed`；`mission_injection_start` 缺省回退至 `inject_pump_speed` 或 `60`）；Survey 默认开启连续走航模式（`survey_continuous_mode=True`，可在 Web 设置页“走航门控配置”开关切换：`loop_count=0`、`stop_on_finish=False`，跳过最小距离、速度上下限与旧分光前置门控，仅做一次 Preflight 后无限循环并由 `31015/31016` 控制启停），旧间隔模式（`survey_continuous_mode=False`）按航点/时间间隔分轮采样并在采样间隔期间关闭进样（AUTO 任务连续进样会话除外）。

### Plan A 任务级连续进样泵（AUTO 航线）

- 飞控处于 `connected + armed + AUTO` 且未处于急停或完航闭锁时，触发节点建立 `auto_mission` 级连续进样会话（`injection_session_id`），在 `AUTO` 航线推进与航点/连续走航切换期间保持进样泵连续供液；单点采样正常完成（`finished` / `completed`）或 `AUTO` 航线内 `31016`（`survey_stop`）在真正开始采集后结束走航时下发 `preserve_injection=True`（故障或 `cleanup_failed` 时自动降级全停），仅确认步进电机停止（`PIDQUERY -> PIDPARAM`，`PIDSTOP -> PID_STOP:ALL`，`XDFV0J0YDFV0J0ZDFV0J0ADFV0J0 -> CMD_OK`）并只读查询 `PUMP:STATUS`，不发送 `STOPALL` 或 `PUMP:OFF`；若 `survey` 尚在 Preflight 阶段就被 `31016`、`auto_inactive` 或完航打断，或尚未开始采集即结束走航，仍补发终态 `cancelled` / `mission_complete` 事件以免 QGC `31015` 悬空。
- QGC `31011` 急停（含 `operator_stop` 经 `/usv/automation_status` 同步闭锁与会话清理）、操作员手动关泵（`manual_override` 锁存，直至该任务会话结束前禁止自动化再自动开启）、离开 `AUTO` / 上锁（`auto_inactive` 或 MAVROS 状态失联 > 3 秒，并串行停仍在 `AUTO` 下启动的活动走航）、`5` 秒 `owner_lost` 心跳超时（同时清理活动任务进样会话）、飞控 `STATUSTEXT` 精确匹配 `"Mission Complete"`（排除 `USVE1:` 前缀）或 `MISSION_CURRENT` 报告任务结束状态（`mission_state == 5`），均会结束 `auto_mission` 进样会话并串行停止相关走航；仅当 `MISSION_CURRENT` 由 `mission_state == 5/2`（或 `STATUSTEXT "Mission Complete"` 稳定至少 2 秒后）迁移回 `mission_state == 3` 时才触发 `"mission_restarted"`（`DO_JUMP` 造成的航点序号回退不再误触发），且 `/mavros/mission/waypoints`（排除 `seq=0` Home 点）变更仅在未处于急停闭锁时清除完航标记（`_mission_injection_halted` 在 `AUTO+armed` 期间保持锁存直至切离 `AUTO` 或上锁）。若 `mission_injection_stop` 到达时自动化仍在运行，泵控通过 `_pending_injection_stop`（并在 `_auto_stop_locked` 停机后二次复核）将该轮收尾自动升级为 `STOPALL` + `PIDQUERY -> PUMP:OFF -> PUMP_OK:OFF`；空闲态与 `5` 秒 `owner_lost` 均直接执行作用域隔离的 `PIDQUERY -> PUMP:OFF -> PUMP_OK:OFF`。

Preflight 配置保存在 `sampling_config.json` 的 `pump_settings.preflight`（旧字段 `separation_rpm` 仅兼容读写，不参与运动；部分更新先递归合并再整体校验，无效请求回滚）：

```json
{"oil_axis": "A", "separation_turns": 2, "separation_rpm": 5}
```

相对零点保存在 `calibration.json` 的 `offsets`（范围 `[0, 360)`），通过 `GET/POST /api/calibration/offsets` 读写，节点可用私有参数 `~calibration_file` 指定同一路径。`configured_axes` 区分未标定与显式保存的 0°；读取无该字段的旧文件时仅信任非 0° offset，不自动改写文件，缺失相关轴零点时明确拒绝启动而不回退到绝对 0°。未校准轴在 Web 显示 `null`，在 QGC 上报 `-1`。

独立回零（Web 回零与 QGC `31014` 共用 `calibration_start`）只按最短相对 `R/PID` 回到保存零点，不执行 360° 补偿或油相分隔。独立校准期间调用 `/api/injection-pump/off` 或 `/usv/injection_pump_off` 只关闭进样泵，校准继续等待各轴完成；取消校准使用全局 STOP。

Preflight 期间 `automation_status` 报告 `running=true`、`automation_step=0` 与 `preflight` 阶段详情，QGC 上报 `USV_STAT=8`（主按钮显示「停止采样准备」）。此时只能停止，不能暂停或恢复，QGC 发送 `31012/31013` 返回失败 ACK。

## 看门狗、归属隔离与停机确认

### 设备看门狗契约

```text
connect -> handshake (DET_ID + CAP=WATCHDOG1) -> WATCHDOG:ARM -> 启动独立 keepalive 线程
        -> 0.5 s 稳定期 -> I2CMAP / ADSCFG / ADSSTART / 首帧事务
```

- 串口握手要求 DetFirmware 声明 `CAP=WATCHDOG1`，旧固件会被拒绝连接。
- keepalive 线程每 500 ms 发送一次 `WATCHDOG:KEEPALIVE`，不依赖 ROS 主循环，也不持有 `_control_lock`，避免配置事务等待 ACK 时饿死看门狗租约。旧连接的 keepalive 线程在重连后自行退出，不会写入新会话。
- 设备超过 3 秒失联即自主停机，且不因迟到心跳自动恢复。

### 归属租约与停机确认

- 所有停止入口（Web、QGC `31011/31016/31019`、飞控接管、断链清理）都先取消旧工作再经独立有界通道下发停止；注射泵队列在连接换代、取消或期限届满后不会重放。
- Web 和 trigger 通过 `ControlCommand.automation_start` 原子装载步骤并返回 `attempt_id` 与 `admission`（`owned` / `rejected` / `unknown`）。`sampling_context` 与 `attempt_id` 贯穿归档、5 秒 owner 租约（每秒续约）和终态关联；快任务提前到达的终态会缓存至启动确认后再消费。
- 内部清理通过 `ControlCommand.automation_cleanup` 在同一控制锁内校验 `attempt_id`，返回 `stopped`、`failed`、`superseded` 或 `not_admitted/not_owned`，旧 owner 的清理不能干扰新任务。
- QGC `31011` 与非保留场景下的 trigger 清理携带 `confirm_stop: true`：停止输出后先用 `PIDQUERY -> PIDPARAM` 排空串口旧响应，再等待最终 `STOPALL -> STOPALL_OK`（必要时同时确认 `ADSSTOP`）；而带 `preserve_injection=True` 的正常完成/走航 `survey_stop` 只等待 `PIDSTOP -> PID_STOP:ALL`、`XDFV0J0YDFV0J0ZDFV0J0ADFV0J0 -> CMD_OK` 与只读 `PUMP:STATUS` 确认步进输出已停，并保留连续进样输出（安全栅栏仍禁止在 `_stop_requested` 下发送 `PUMP:SET`）。串口写入成功不等于硬件停机；超时、异常或已锁存故障均返回失败并保留首因。
- Survey 的启动 RPC 与 `31011/31016` 停止共用独立事务锁，每轮 Survey 持有独立 generation，旧调度无法向重启后的 Survey 分派采样；切入 `MANUAL` 或 `RTL` 后不被迟到失败状态覆盖。
- 未到 `sampling_started` 即失败的 attempt 仍按上下文与结果建立失败记录，在任务 JSON 和 `sample_results.csv` 中保留首因、`start_admission` 和 `cleanup_result`。

## PID 分阶段超时与角度新鲜度

固件是 PID 完成状态的唯一权威来源，三种消息语义严格区分，不允许把超时或失败映射为完成：

```text
PID_DONE:X    -> 该轴完成（从 pending 移除，流程继续）
PID_TIMEOUT:X -> 自动化失败，terminal_reason=pid_timeout，立即终止
PID_FAIL:X    -> 自动化失败，terminal_reason=pid_fail，立即终止
```

DetFirmware `2026.10.25-pid-phases1` 对每轴单次 PID 设置两项独立上限，先到者生效：总时长 600 秒；首次进入剩余解环误差 10° 以内后另计 180 秒收敛上限。进入 1°、回摆或其他轴完成都不重置时钟，小行程从首个控制周期即开始收敛计时。

ROS 侧在正式步骤、独立回零和 Preflight 共用 `/automation/pid_wait_timeout`（默认 610 秒，给固件总上限留 10 秒回传余量；节点私有参数 `~pid_wait_timeout` 可覆盖，范围 `1~1800` 秒）。日志记录 `PID_START`、`PID_SETTLE` 以及板端超时的 `phase=total|settling` 和耗时。

由于 `0xCC` 角度帧不含有效位与源时间戳，Preflight 结合逐轴单调接收间隔（1 秒断流预算）、数值范围校验、通道 age 和独立健康包时间戳（2.5 秒预算，拒绝重复或倒退并支持 uint32 回绕）共同判定角度有效性，任一异常即停机。

## 分光冷启动、新鲜度与串口恢复

- `connect()` 成功只代表串口打开、身份握手和看门狗会话建立，对外发布 `serial_connected`；`ready` 表示 `I2CMAP` 和 `ADSCFG` 回显已核验；`ADS_OK:START` 绝不写入 `_last_valid_spectro_at`，只有收到 ACK 后拿到首个真实有效帧才算采集启动成功。
- 新串口会话建立时先以 `PIDQUERY` 排空旧回复，再等待 `WATCHDOG_OK:ARM`，确认后独立发 keepalive，配置前留 0.5 秒稳定期。ARM 前的旧 watchdog 残余消息不会锁死新会话。
- 首次开串口失败时节点保留 ROS 服务，后台每 5 秒重试；恢复时核验 `STOPALL` 和最多 3 次（间隔 0.2 秒）`ADSSTOP`。恢复只回到空闲状态，不重放旧任务，也不自动开启采集。若串口保持打开但连续超过 `~serial_rx_silence_timeout`（默认 5.0 秒）无任何字节返回，读线程同样判定串口失联并触发重连与 `WATCHDOG:ARM` 恢复；此前锁存的 `cleanup_failed` 会在重新确认停机后回到空闲状态（仍保留 `prior_cleanup_failed` 与 `terminal_reason` 历史）。故障与恢复通过 `USV_STAT=3` 上报 QGC，并在 `/usv/automation_status` 暴露 `serial_recovering` 和 `serial_recovery_error`。
- 一键启动顺序执行 `I2CMAP -> ADSCFG -> ADSSTART -> 首个有效帧`。瞬时 I2C 错误或 ACK 超时最多尝试 3 次（退避 0.15 / 0.30 秒），重试前用独立的 `ADS_STATUS:` 响应排空前次迟到 ACK，`ADSSTART` 失败先确认 `ADSSTOP`。参数错误、回显不匹配或控制器故障直接失败。
- 命令 ACK 预算 2 秒；冷启动和暖启动首帧预算均至少 4 秒（从 `ADSSTART` ACK 计时，超时映射 `spectrometer_frame_timeout`）；新分光平均样本等待默认 10 秒。
- 运行期有效性只由真实有效帧推进，帧龄超过 `measurement_timeout`（默认 2 秒）即判无效，不用旧值完成步骤；普通短断流在 `spectro_stale_stop_timeout`（默认 10 秒，上限 60 秒）内允许有界等待，超时以 `spectrometer_stale` 终止。`I2C_ERROR`、`NOT_CONFIGURED`、`SATURATED` 与测试帧属于明确设备错误，活动任务立即记为 `spectrometer_not_ready` 并停止清理，新有效帧不自动清除已锁存故障。
- 启动失败阶段分别记录为 `serial_failed`、`i2c_map_failed`、`ads_config_failed`、`start_failed`、`frame_timeout`，原因写入 `spectrometer_last_txn_error`；重试成功后清空该字段，但保留当次重试明细供 Web 查看。

## 无 GPS 采样策略

所有真实采样入口（QGC 手动点采样 `31010`、Web 自动化、FCU 航点采样与连续走航）均允许无 GPS 启动；历史配置里的 `require_gps`、`survey_require_gps` 和 `allow_no_gps` 参数均不生效。接单本身只要求串口会话、有效配置与 owner 心跳；正式进入采集前（preflight `verifying` 交接）必须满足当前串口会话的真实有效测量、合法基线与有效配置，否则以 `spectrometer_not_ready` 终止本次 attempt。归零、360° 补偿、油相分隔与进样预启动属于机械准备，不因检测器尚未出帧或基线未设而拒绝。

硬件定位有效时，系统冻结采样开始位置；无定位、失锁或定位过期时，依然创建真实采样记录（坐标为 `null`、`position_source=<source>_no_gps`、`simulated=false`），不伪造坐标也不回填结束位置，无定位记录不进入污染物地图。走航在无可用定位时按时间间隔采样，仅定位有效时检查最小距离；飞控导航自身的定位要求独立于载荷采样。跨端坐标绑定细则见工作空间 `docs/current/80_sample_gps_binding.md`。

## 自动化终止原因契约

`pump_control_node` 对每次自动化终止记录唯一的结构化 `terminal_reason`，遵循根因优先（`_set_terminal_reason` 只保留首次原因，后续停止不覆盖真实故障），通过 `/usv/automation_status` 与 Web `status` 事件下发，并在停止时打印一行结构化日志。

### 枚举与触发条件

| `terminal_reason` | 触发条件 | 语义 |
|---|---|---|
| `completed` | 引擎跑完全部步骤（`finished`） | 正常结束 |
| `operator_stop` | 操作员停止，且此前无故障原因 | 正常结束 |
| `operator_pause`（非 `TERMINAL_REASONS` 枚举） | 操作员暂停（仅处于暂停态；恢复或停止后由真实终态原因收尾） | 非终态暂停 |
| `pid_timeout` | 固件 `PID_TIMEOUT:`（600s 总上限 / 180s 收敛上限）或主机 `pid_wait_timeout`（默认 610s）超期 | 任务失败 |
| `pid_fail` | 固件 `PID_FAIL:` | 任务失败 |
| `spectrometer_start_failed`（状态描述，归入 `configuration_failed` / `controller_fault` / `spectrometer_not_ready`） | 分光启动事务在 `I2CMAP`/`ADSCFG`/`ADSSTART` 阶段失败时按具体环节写入上述真实 `TERMINAL_REASONS` 之一 | 任务失败 |
| `spectrometer_frame_timeout` | `ADSSTART` ACK 后首帧预算内未收到有效帧（至少 4s） | 任务失败 |
| `spectrometer_stale` | 采集中断流超过 `spectro_stale_stop_timeout`（默认 10s） | 任务失败 |
| `spectrometer_not_ready` | 真实测量或基线不合法，或活动任务收到明确设备错误/测试帧 | 任务失败，错误锁存 |
| `watchdog_tripped` | 固件 `WATCHDOG_TRIPPED` / `WATCHDOG_ERR:` | 安全停止 |
| `owner_lost` | `/usv/sampling_owner` 心跳超过 5s 未续约 | 安全停止 |
| `serial_disconnected` | 串口读线程异常（含 RX 静默超时）或 keepalive 写失败 | 安全停止 |
| `controller_fault` | 指令发送失败等控制器级故障 | 任务失败 |
| `configuration_failed` | 无步骤或引擎无法启动 | 启动失败 |
| `cleanup_failed` | 停止清理中停泵确认失败 | 高风险，需人工确认 |
| `unknown_error` | 未分类的引擎错误 | 任务失败 |

### 状态字段与日志格式

`/usv/automation_status`（JSON）关键字段示例：

```json
{
  "status": "stopped",
  "terminal_reason": "watchdog_tripped",
  "last_error": "...",
  "controller_fault": "watchdog_tripped",
  "automation_step": 2,
  "automation_total": 4,
  "current_loop": 1,
  "total_loops": 5,
  "pending_motors": ["X"],
  "spectrometer_state": "stale",
  "spectrometer_txn_phase": "wait_frame",
  "spectrometer_last_txn_error": "no valid spectrometer frame after start",
  "spectrometer_age_s": 3.4,
  "owner_age_s": 0.4,
  "serial_connected": true,
  "sampling_context": {"attempt_id": "..."}
}
```

停止时输出的结构化日志：

```text
[AUTOMATION TERMINAL] reason=owner_lost attempt_id=... source=web step=2/4 loop=1/5 \
pending_motors=['X'] spectro_state=acquiring spectro_txn_phase=running \
spectro_age=3.40s owner_age=5.31s controller_fault=owner_lost serial_connected=True
```
