# MAVLink、数传访问、链路恢复与 GNSS 诊断

本文涵盖飞控与地面站之间的 MAVLink 端点、手动与航点采样协议、26 字段上行遥测、数传配置访问（`31020`）、传输守护与 MAVROS 断线恢复，以及 GPS/GNSS 现场诊断边界。

## 端点映射

| 端点 | 默认值 | 用途 |
|---|---|---|
| Pixhawk UART | `/dev/ttyTHS1:460800` | Jetson 与飞控 TELEM2 物理串口 |
| MAVROS | `udp://127.0.0.1:14550@` | 飞控状态、任务与模式切换 |
| Bridge | `tcp:127.0.0.1:5760` | 载荷遥测、命令、ACK、数传配置与 GNSS 诊断 |

`mavlink-routerd` 独占物理串口 `/dev/ttyTHS1`，MAVROS 与自定义 bridge 通过独立本机端口接入，互不抢占。地面站不直连 ROS，飞控固件缓存伴随计算机发送的 `NAMED_VALUE_FLOAT` 字段，再按每链路独立游标以 2 Hz 转发给地面站。

## 下行载荷命令（31010..31019）

bridge 连接 router 后立即发送 component 191 心跳并接收 `COMMAND_LONG`，筛选 `31010..31019` 转发到 `/usv/payload_command`（无关联兼容 STOP 仍走 `/usv/mavlink_cmd_rx`），由 `mavlink_trigger_node` 执行后通过 `/usv/mavlink_cmd_ack` 回复 `COMMAND_ACK`。

| 命令号 | 含义 |
|---:|---|
| `31010` | 手动开始点采样（`param1` 可携带 `/api/recording/name` 返回的命名 token，`param2=0`） |
| `31011` | 全局停止采样（准备期与运行期均停止全部泵输出并核验 `STOPALL_OK`） |
| `31012` | 暂停采样（Preflight 期间拒绝） |
| `31013` | 恢复采样（Preflight 期间拒绝） |
| `31014` | 独立回零（调用 `calibration_start`，按保存零点发最短相对 `R/PID`） |
| `31015` | 开始走航采样 |
| `31016` | 停止走航采样 |
| `31017` | 设置分光 baseline（`param1=0` 取最新有效电压） |
| `31018` | 启动分光信号采集 |
| `31019` | 停止分光信号采集 |

命令回执遵循 `MAV_RESULT`：接受为 `0`、忙碌暂拒为 `1`、失败为 `4`（`5` 表示执行中，不能作为失败返回）。QGC 响应等待上限为分光启动 40 秒、停止类（`31011/31016/31019`）15 秒；发送层在预算内每隔 1 秒最多重发 3 份同身份帧，ROS 侧由内存 `RequestLedger` 按 session/request/command/参数去重（JSONL 仅作尽力诊断，不阻塞物理停止），不重复触发物理动作。

bridge 为每个请求固定 trigger 执行实例；若 trigger 重启而 TCP 未断开，旧请求返回 `executor_restarted` 且不续跑（切勿通过清空 QGC 请求身份文件尝试解锁）。任务节点每秒发布的 `HOLD_NO_MISSION` 表示无任务保持，当控制器 3 秒内处于空闲或停止且没有挂起的 FCU 采样时，bridge 统一上报 `USV_STAT=0`，使地面站按钮状态保持一致。

## 航点定点采样（V2_EXTENSION 31021）

航线规划在采样航点后插入 `MAV_CMD_NAV_SCRIPT_TIME`（42702，`param1=1`）。新任务默认写入 `param3=1800` 秒（范围 `1~2048` 秒，兼容旧固件读取 `param2` 或 255 秒默认值）。

飞控在 `AUTO` 模式下驻留目标航点，进入 `LOIT_RADIUS` 且地速与偏航角速度连续达标 3 秒后，发起 `OFFER -> READY -> START` 握手。bridge 记录关联身份并向 `/usv/fcu_sampling` 投递一次 START；trigger 按从 0 开始的导航航点编号应用采样轮次与失败策略；泵控接管后回复匹配 `fcu_token` 和 `sample_id` 的 `accepted`。

收到 `DONE` 或明确 `SKIP` 时任务继续推进；清理确认后，失败按配置驻留或停止推进；稳船失败、启动未确认、断链或清理失败进入 `HOLD`；人工切出 `AUTO` 时飞控取消对应采样，操作者选择的模式继续生效。旧固件仍兼容 `USV_SMPL`/`USV_DONE`/`USV_FAIL`，手动走航开关沿用 `USV_SURV=1/0`。

## 上行遥测（26 字段）

bridge 以 1 Hz 发送 `HEARTBEAT`，并按各数据源新鲜度上报 26 个 `NAMED_VALUE_FLOAT` 字段（源回调停止后不再用缓存续命）：

| 字段 | 说明 |
|---|---|
| `USV_VOLT` / `USV_ABS` | 分光电压 / 吸光度 |
| `PUMP_X` / `PUMP_Y` / `PUMP_Z` / `PUMP_A` | 相对零点角度，未校准为 `-1`（内部控制与诊断保留原始角度） |
| `USV_STAT` | 任务阶段编码（含准备期 `8`、串口故障/恢复 `3`、空闲 `0` 等） |
| `USV_PKT` | 载荷包计数 |
| `USV_STEP` / `USV_STOT` | 当前自动化步骤 / 总步骤数 |
| `USV_LOOP` / `USV_LTOT` | 当前轮次 / 总轮次 |
| `USV_SCNT` | 采样启动次数（非成功次数） |
| `USV_ADS` | 分光状态：`0` 未知、`1` 停止已确认、`2` 启动中、`3` 采集中、`4` 错误、`5` 停止未确认 |
| `USV_PROTO` | 关联事件与明确采集状态协议能力版本 |
| `USV_PERR` / `USV_PMOD` | PID 误差 / PID 模式（`0` 空闲、`1` 运行、`2` 完成、`3` 错误） |
| `USV_BSET` / `USV_REF` / `USV_BASE` / `USV_VLD` | baseline 已设（0/1）/ 参考电压 / 基线电压 / 分光有效标志（0/1） |
| `USV_JTMP` / `USV_JCPU` / `USV_JMEM` | Jetson CPU 温度（°C）/ CPU 占用（%）/ 内存占用（%），未知为 `-1` |
| `USV_ETMP` / `USV_EHEAP` | ESP32 温度（°C）/ 可用 heap 百分比（%），未知为 `-1` |

## 地面站 ROS 数传配置访问（V2_EXTENSION 31020）

独立 USV GroundStation 在不连接船载 Wi-Fi 热点时，可在设置中切换为数传 MAVLink 通道，通过电台和飞控路由到 Jetson component 191，读写采样配置、PID 参数、零点与回零、预设、航点规则、系统与链路诊断、四轴手动泵控、注射泵和硬件设置。原 HTTP 网页、数据中心、地图和归档下载继续保留，PIDTEST 调试仍走 HTTP。

协议规则：

- 使用标准 `V2_EXTENSION`（`message_type=31020`），载荷头格式为 `<4sBQQIHHH>`（魔数 `USR1`、类型、session、boot、request、index、count、size），每片最多 218 字节 zlib 压缩 JSON。
- 原文上限 128 KiB、压缩上限 64 KiB、请求期限 120 秒；诊断接口返回完整最新状态及最近 20 条事件/历史。
- Web 服务仍在 Jetson 本机运行，bridge 通过 loopback 调用 `ros_web_port`（由 `usv_bringup.launch` 的 `web_port` 传入，默认 5000）；启用 Web 控制认证时两者共用同一令牌。
- bridge 保留 32 个请求槽位和每 session 的 request 高水位：旧请求只读缓存结果，重连更换 `boot` 后拒绝旧动作；STOP 独立处理并沿用最初单调时间以遵守泵控停止截止点。

## 传输守护与 MAVROS 断线恢复

`mavros_link: DISCONNECTED` 说明 MAVROS 在本机 UDP 14550 未收到有效飞控心跳，与 bridge 的 TCP 5760 和地面站飞控在线状态分别判定。

- bridge 每轮 TCP 发送预算为 30 ms（收包处理结束后计时），未写出字节的帧顺延，完整写出才出队；USVE1 分片超过 QGC 的 1 秒组包期限后从头重播。
- bridge 发送过数据后若连续 10 秒无帧写出，或收到飞控证据后每 5 秒发送的标准 `TIMESYNC` 在 15 秒内未收到选定飞控回显，会退役并重建 TCP 连接（不重放 START）。断链取消保留 `transport_session_lost`，重连后 bridge 通过 `recover_only` 向 trigger 校验身份并重放终态。`usvstatus` 的 `bridge_diag` 提供 `fcu_roundtrip_age_s`、`fcu_probe_pending_age_s` 和 `state_read_count` 供巡检。
- `link_recovery_node` 在 MAVROS 持续断连 30 秒，或状态停更 5 秒后再异常 30 秒时，仅请求重启 `/mavros`，后续按 30、60、120 秒（上限 120 秒）退避重试，直到收到新鲜 connected 状态。设置 `mavros_respawn:=false` 会同时关闭自动重启。
- `start_usv_all.sh` 通过 `mavlink-router-supervisor.sh` 守护 router，异常退出后按 2、4、8、16、30 秒退避拉起，稳定运行 60 秒后复位退避；`stop_usv_all.sh` 一并停止守护进程和当前 router 子进程。存活但卡死的 router 仍需结合日志排查。
- Web 监控页「通信链路诊断」提供「重连 MAVROS」（`POST /api/diagnostics/link/reconnect` -> `/usv/link_reconnect`）；独立地面站点击「重读状态」会发送 `COMMAND_LONG 512`（`param1=251`、`param5=1`、`param7=0`；周期读取时 `param5=0`），若定向 191 读数仍缺字段，下次改发同 sysid / component 0 只读广播。恢复请求自动合并并遵守退避，不重放旧采样或泵控命令。

## GPS / GNSS 现场诊断

GPS / GNSS 诊断面板位于 Web「系统监控」页标题下方，用于定位飞控链路、参数配置、原始帧、Fix 与地图位置门控问题。

### 数据与控制边界

- `usv_mavlink_router_bridge.py` 只接受目标 FCU（默认 `1/1`）的 `HEARTBEAT`、`GPS_RAW_INT`、`GLOBAL_POSITION_INT`、`SYS_STATUS`、`STATUSTEXT` 和 `AUTOPILOT_VERSION`，机载电脑或地面站心跳不计为飞控心跳。
- bridge 每 0.5 秒发布 `/usv/gps_diagnostics`（`std_msgs/String` JSON）。ROS 回调不访问 MAVLink socket，诊断不可用时不阻塞控制循环。
- bridge 每 5 秒至多发一个只读请求，轮询 `GPS1_TYPE`、`GPS_AUTO_CONFIG`、`SERIAL3_PROTOCOL` 及缺失的 `AUTOPILOT_VERSION`（不发 `PARAM_SET`，不改消息速率）。参数约 20 秒刷新，超过 60 秒不再用于推断启用状态。
- Web 不打开飞控串口，也不实现 MAVLink parser。`/api/gps` 保持严格 NavSatFix 接口，`/api/gps/diagnostics` 为只读诊断接口并禁用 HTTP 缓存。

### 状态优先级

| 条件（按顺序判定） | 状态 | 颜色 |
|---|---|---|
| 目标 FCU heartbeat 缺失或超过 3 秒 | 飞控通信中断 | 红 |
| 新鲜 `GPS1_TYPE == 0` | GPS 未启用 | 灰 |
| 从未收到 `GPS_RAW_INT` | GPS 原始数据缺失 / 未收到 `GPS_RAW_INT` | 橙 |
| 原始帧超过新鲜度阈值（默认 2 秒） | GPS 数据已过期 | 橙 |
| `fix_type == 0` | 已启用但未识别接收机 | 橙 |
| `fix_type == 1` / `2` | 已识别尚未定位 / 2D Fix | 黄 |
| 坐标不合法 | GPS 坐标无效 | 红 |
| `fix_type >= 3` 且原始坐标合法 | GPS 3D FIX（另区分 DGPS / RTK Float / RTK Fixed） | 绿 |

`MAVROS connected` 独立显示（消息超 3 秒显示未知/已过期），不以 MAVROS 代替 FCU 心跳。

### 坐标绑定与地图门控

诊断响应节选（缺原始帧示例）：

```json
{
  "schema_version": 1,
  "overall": {"state": "raw_missing", "severity": "orange", "message": "GPS原始数据缺失 · 未收到 GPS_RAW_INT"},
  "fcu": {"heartbeat_valid": true, "system_id": 1, "component_id": 1, "heartbeat_age_s": 0.2, "mavros_connected": false},
  "gps_config": {"gps1_type": 1, "auto_config": 1, "serial_protocol": 5, "fresh": true},
  "gps_raw": {"available": false, "age_s": null, "fix_type": null, "satellites": null, "latitude": null, "longitude": null, "altitude": null},
  "global_position": {"available": true, "latitude": 30.0, "longitude": 120.0, "altitude": -900.0, "age_s": 0.1},
  "navsat": {"available": true, "status": -1, "valid_navsat_fix": false},
  "sampling_position": {"valid": false, "reason": "gps_no_fix", "policy": "strict_navsat_freeze_position"},
  "map_position_valid": false
}
```

- `global_position` 来自 `GLOBAL_POSITION_INT`，`navsat` 来自 MAVROS `NavSatFix`，两者分开展示以避免混用高度基准。卫星数 `255`、DOP `65535`、精度 `0` 等哨兵值统一转为 `null`。
- `sampling_position` 执行 `freeze_position()`，保留 `gps_missing`、`gps_no_fix`、`gps_stale`、`gps_invalid_coordinates`、`gps_missing_receive_time` 原因，仅用于判定本次采样能否冻结有效起点坐标（是否允许无 GPS 启动采样见 [sampling-and-safety.md](sampling-and-safety.md#无-gps-采样策略)）。新鲜度唯一硬门控是 Jetson 本地单调接收时钟（`received_monotonic`）；`header.stamp` 与 Jetson 墙钟偏差超过 2 秒仅记录 `header_clock_offset_s` 告警，不单独拒收定位。
- 地图准入采用严格条件：有效 `NavSatFix` + 新鲜有效原始 3D Fix + FCU 心跳。无效消息不移动当前船位也不追加轨迹，界面保留「最后有效 GPS 位置」及 age。
- 固件依据：`ardupilot-usv/libraries/AP_GPS/AP_GPS.cpp` 的 `send_mavlink_gps_raw()` 与 `libraries/GCS_MAVLink/GCS_Common.cpp` 的 `REQUEST_MESSAGE` / `AUTOPILOT_VERSION`。软件可以定位到链路、参数、原始帧、Fix 与采样绑定层，但模块指示灯、天线馈电和遮挡仍需现场排查。
