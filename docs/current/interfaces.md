# ROS 接口、Web API 与检测装置串口协议

本文汇总 `usv_ros` 的 ROS 话题与服务、Web 控制台 REST API、控制鉴权、Socket.IO 事件、外场监控页布局规则，以及 ESP32 检测装置的串口协议。

## ROS 接口

### 主要 Topic

| Topic | 类型 | 方向 | 说明 |
|---|---|---|---|
| `/usv/pump_command` | `std_msgs/String` | sub | 直接下发检测装置文本命令（如 `XEFR90.0P0.1`） |
| `/usv/pump_step` | `std_msgs/String` | sub | 单步采样 JSON |
| `/usv/automation_steps` | `std_msgs/String` | pub/sub | 整套采样步骤 JSON |
| `/usv/pump_angles` | `std_msgs/String` | pub | X/Y/Z/A 角度 JSON |
| `/usv/pump_status` | `std_msgs/String` | pub | 泵和自动化状态 |
| `/usv/automation_status` | `std_msgs/String` | pub | 进度、步骤、循环、PID、Preflight、分光诊断、`mission_injection_session_id` 与终态原因 |
| `/usv/pump_pid_complete` | `std_msgs/String` | pub | PID 完成通知 |
| `/usv/pump_pid_error` | `std_msgs/String` | pub | PID 误差 JSON |
| `/usv/injection_pump_status` | `std_msgs/String` | pub | 进样泵状态 JSON |
| `/usv/spectrometer_voltage` | `std_msgs/String` | pub | 分光电压/吸光度 JSON（仿真模式发布液滴聚合值） |
| `/usv/spectrometer_status` | `std_msgs/String` | pub | ADS 配置、采集与错误状态 |
| `/usv/spectrometer_raw` | `std_msgs/String` | pub | 原始分光包 |
| `/usv/spectrometer_absorbance` | `std_msgs/String` | pub | 吸光度数据 |
| `/usv/detector_health` | `std_msgs/String` | pub | ESP32 温度、heap 与任务栈水位 |
| `/usv/system_health` | `std_msgs/String` | pub | Jetson、ROS 节点与 ESP32 聚合健康状态 |
| `/usv/mission_status` | `std_msgs/String` | pub | 任务阶段（`IDLE`、`SAMPLING`、`RESUMING_AUTO` 等） |
| `/usv/trigger_status` | `std_msgs/String` | pub | 触发状态（开始、停止、暂停、校准等） |
| `/usv/sampling_owner` | `std_msgs/String` | pub/sub | 当前采样归属、`injection_session_id` 与租约续约心跳 |
| `/usv/fcu_sampling` | `std_msgs/String` | pub/sub | 飞控 `31021` 航点采样 START 投递，以及 `usv_mavlink_router_bridge` 从 MAVLink `STATUSTEXT` / `MISSION_CURRENT` 转发的 `"mission_complete"` 与 `"mission_restarted"` 事件 |
| `/mavros/mission/waypoints` | `mavros_msgs/WaypointList` | sub | `AUTO` 航线航点变更监听（`mavlink_trigger_node` 忽略 `seq=0` Home 点变更） |
| `/usv/sampling_result` | `std_msgs/String` | pub/sub | 采样接受与最终结果回报 |
| `/usv/bridge_diagnostics` | `std_msgs/String` | pub | router bridge 诊断 JSON |
| `/usv/gps_diagnostics` | `std_msgs/String` | pub | FCU 原始 GNSS 与定位绑定诊断 JSON（2 Hz） |
| `/usv/link_recovery` | `std_msgs/String` | pub | MAVROS 自动/手动重连恢复状态 |
| `/usv/radio_status` | `std_msgs/String` | pub | `RADIO_STATUS` 电台链路质量 |
| `/usv/payload_command` | `std_msgs/String` | pub/sub | 带执行实例关联的 QGC 命令 |
| `/usv/mavlink_cmd_rx` | `std_msgs/Float32MultiArray` | pub/sub | 飞控内部事件及无关联兼容 STOP |
| `/usv/mavlink_cmd_ack` | `std_msgs/Float32MultiArray` | pub/sub | trigger 请求 bridge 发送 `COMMAND_ACK` |
| `/usv/lab_sim/command` | `std_msgs/String` | sub | 实验仿真控制（`config`/`start`/`stop`/`waypoints`） |
| `/usv/lab_sim/status` | `std_msgs/String` | pub | 虚拟船位、航向与运行状态（latched） |
| `/usv/lab_sim/waypoint_reached` | `std_msgs/String` | pub | 虚拟航点到达事件，不污染 `/mavros/mission/reached` |
| `/usv/lab_sim/sample_event` | `std_msgs/String` | pub | 实验液滴采样明细（`event_id`、`droplets[]`、`mean`） |

### 主要 Service

| Service | 类型 | 说明 |
|---|---|---|
| `/usv/pump_stop` | `std_srvs/Trigger` | 紧急停泵 |
| `/usv/automation_start` | `std_srvs/Trigger` | 启动当前自动化步骤（带上下文启动使用 `srv/ControlCommand.srv`） |
| `/usv/automation_stop` | `std_srvs/Trigger` | 停止自动化并停泵 |
| `/usv/control_command` | `usv_ros/ControlCommand` | 同步控制动作入口（支持 `automation_start`、`automation_cleanup`、`mission_injection_start`、`mission_injection_stop`、`manual_stop_all`、`injection_off` 等） |
| `/usv/automation_pause` | `std_srvs/Trigger` | 暂停自动化 |
| `/usv/automation_resume` | `std_srvs/Trigger` | 恢复自动化 |
| `/usv/injection_pump_on` / `off` / `get_status` | `std_srvs/Trigger` | 进样泵启停与状态查询 |
| `/usv/pump_reconnect` | `std_srvs/Trigger` | 按最新 ROS 参数重连检测装置串口 |
| `/usv/spectrometer_start` / `stop` | `std_srvs/Trigger` | 下发 `ADSSTART` / `ADSSTOP` |
| `/usv/i2c_map_apply` | `std_srvs/Trigger` | 下发当前 I2C 映射 |
| `/usv/trigger_sampling` | `std_srvs/Trigger` | 手动触发带 HOLD 与稳定判定的采样 |
| `/usv/link_reconnect` | `std_srvs/Trigger` | 提交 MAVROS 重连请求 |

常用排查命令：

```bash
rosnode list
rostopic list | grep /usv/
rostopic echo /usv/pump_status
rostopic echo /usv/bridge_diagnostics
rosservice call /usv/pump_stop
```

## Web 控制台与 REST API

后端 `scripts/web_config_server.py` 默认监听 `0.0.0.0:5000`，同时提供前端静态资源、REST API 和 Socket.IO 实时推送，可通过热点、局域网或 Jetson USB 网络访问。前端源码说明见 [frontend/README.md](../../frontend/README.md)。

服务启动时会在后台为已有任务文件建立索引；构建期间请求任务列表会返回 HTTP 503 和重试提示，后续启动直接复用索引并增量刷新变动文件。监控页的参考基线固定采集启动分光后 20 秒内的有效电压平均值，窗口结束后写入参考电压。

### 控制 API 认证

船载热点和局域网内默认免登录即可执行写操作，但服务始终拒绝跨源和跨站写请求。

在非可信网络部署时，通过环境变量开启认证并重启 Web 服务（切勿把令牌写入源码或配置 JSON）：

```bash
export USV_WEB_REQUIRE_AUTH=1
export USV_WEB_CONTROL_TOKEN="<至少16字符的随机令牌>"
```

仅设置令牌不会开启认证；启用 `USV_WEB_REQUIRE_AUTH=1` 后若令牌缺失或短于 16 字符，服务会拒绝启动。认证模式下本机和远程写请求均需携带 Bearer Token 或 HTTP Basic（用户名 `operator`，密码为令牌），浏览器端先访问 `/api/control/auth`；地面站经数传访问时在设置中填写同一令牌。非可信网络环境下应结合 HTTPS/VPN 与网络访问隔离使用。

### 常用 REST API

| 路由 | 说明 |
|---|---|
| `GET/POST /api/config`、`POST /api/config/reset` | 读取、保存、重置运行配置 |
| `POST /api/mission/start\|stop\|pause\|resume` | 控制采样任务 |
| `GET/POST /api/waypoint-sampling` | 航点采样规则配置 |
| `GET /api/mission-config/export`、`POST /api/mission-config/import` | 任务配置导入导出 |
| `POST /api/recording/name`、`POST /api/recording/mission` | 预注册点采样名称（返回 `data.token`）或航点任务名称 |
| `POST /api/motor/command`、`POST /api/motor/stop` | 手动电机命令 |
| `GET/POST /api/pid/config`、`POST /api/pid/test` | PID 参数与 PID 测试 |
| `GET/POST /api/calibration/offsets`、`POST /api/calibration/zero\|reset\|start` | 相对零点与角度回零 |
| `POST /api/injection-pump/on\|off` | 进样泵手动开关 |
| `POST /api/spectrometer/start\|stop\|baseline` | 分光启停与基线设置（`baseline` 支持传 `reference_voltage`） |
| `GET /api/data/voltage`、`POST /api/data/voltage/clear` | 内存电压缓存读取与清空 |
| `GET /api/data/missions`、`GET /api/data/mission/<id>` | 历史任务列表与任务 JSON |
| `GET /api/data/mission/<id>/samples` | 采样窗口摘要列表（不含原始帧） |
| `GET /api/data/mission/<id>/sample/<sample_id>` | 单个采样窗口元数据与摘要 |
| `GET /api/data/mission/<id>/sample/<sample_id>/raw` | 读取窗口原始帧（支持 `limit`、`offset`） |
| `GET /api/data/mission/<id>/sample/<sample_id>/raw.csv`、`GET /api/data/mission/<id>/raw.csv` | 单窗口或全任务高频原始分光 CSV（含单调 `received_at_ms` 与 `loop_index`） |
| `POST /api/data/mission/<id>/sample/<sample_id>/manual-result` | 写入人工化验浓度、单位、方法、记录人与备注 |
| `GET /api/data/mission/<id>/track.csv` | 无截断高密 GNSS 轨迹 CSV（含 10 分钟预缓存 `preroll` 与 `gps_lost` 标记） |
| `GET /api/data/mission/<id>/csv`、`GET /api/data/mission/<id>/archive` | 低频任务摘要 CSV 与整任务 ZIP 归档（含 `raw.csv`、`track.csv`、`raw/gnss_track.jsonl`） |
| `GET /api/data/mission/<id>/geojson`、`GET /api/data/mission/<id>/surface` | 污染物 GeoJSON 与 IDW surface（支持 `metric`、`size`、`power`、`download=true`） |
| `GET /api/map/live` | 当前任务实时点位、轨迹、污染物 surface 与走航门控状态 |
| `GET/POST /api/lab/config`、`GET /api/lab/status`、`POST /api/lab/start\|stop` | 实验仿真配置、状态与启停 |
| `GET/POST /api/lab/water-area`、`POST /api/lab/mission` | 实验水域多边形与虚拟航线 |
| `POST /api/lab/route/auto-scan`、`POST /api/lab/mission/import-qgc` | 弓字形扫描航线生成与飞控航点导入 |
| `GET/POST /api/hardware/config`、`GET /api/hardware/serial-ports` | 硬件连接配置与串口枚举 |
| `POST /api/hardware/test-pump-port`、`POST /api/hardware/apply` | 串口握手测试与配置热应用 |
| `GET /api/logs/files`、`GET /api/logs/<filename>` | 运行日志查看 |
| `GET /api/gps`、`GET /api/gps/diagnostics` | 严格 NavSatFix 接口与只读 GNSS 诊断接口 |
| `GET /api/diagnostics/link\|history\|events\|export`、`GET /api/diagnostics/system` | 链路与系统健康诊断 |
| `POST /api/diagnostics/link/reconnect` | 触发 MAVROS 重连（复用控制鉴权） |
| `GET /api/ui/debug` | 检查当前托管的前端页面来源与 `dist` 状态 |

Socket.IO 实时推送事件：`status`、`pump_angles`、`raw_angles`、`voltage`、`pid_error`、`injection_pump_status`、`log`、`mavros_state`、`bridge_diagnostics`、`radio_status`、`system_health`。

快速接口自检：

```bash
curl http://127.0.0.1:5000/api/ui/debug
curl http://127.0.0.1:5000/api/config
curl http://127.0.0.1:5000/api/hardware/serial-ports
curl http://127.0.0.1:5000/api/diagnostics/system

# 硬件串口热切换示例
curl -X POST http://127.0.0.1:5000/api/hardware/apply \
  -H "Content-Type: application/json" \
  -d '{"pump_serial_port":"/dev/ttyUSB0","pump_baudrate":115200,"pump_timeout":1.0}'
```

### 外场监控页布局与定位显示

监控页按「系统摘要 -> 定位 -> 全宽波形 -> 基线任务 -> 系统状态 -> 高级诊断」组织，使用现有 React/Tailwind/Canvas 体系与像素预算 min/max 降采样，只挂载当前波形，不增加额外数据订阅。

前端显示层对定位状态分四级展示，并与后端严格坐标绑定分开标注：

- 正常：原始 Fix 有效，显示坐标有效且新鲜。
- 降级：有有效显示坐标，但原始 Fix 缺失或坐标超过后端新鲜度阈值。
- 不可用：没有有效显示坐标，或全部候选坐标超过显示层严重超时阈值（默认 10 秒，不小于后端新鲜度阈值）。
- 未知（灰）：请求失败或尚未收到诊断，不声称定位正常。

显示坐标按新鲜优先顺序选用有效 `NavSatFix`、`GLOBAL_POSITION_INT`、有效 `GPS_RAW_INT`。页面可显示 `GLOBAL_POSITION_INT` 不代表后端已准许坐标冻结或地图落点；原始报文、Fix、卫星数、精度、配置、固件和告警全部折叠在底部诊断区。

## 检测装置串口协议

默认串口为 `/dev/ttyUSB0`（`115200 8N1`），文本命令以 `\r\n` 结尾。

`pump_control_node.py` 和 Web `POST /api/hardware/test-pump-port` 共用同一握手流程：打开串口并拉低 `DTR=False`、`RTS=False`（避免复位 ESP32），发送 `HELLO?\r\n` 与 `DET?\r\n`，必须收到 `DET_ID:USV_DETECTOR*`（且正式节点要求 `CAP=WATCHDOG1`）才认定连接有效，不能仅凭串口可打开判断成功。

常用下行文本命令：

| 功能 | 命令示例 | 说明 |
|---|---|---|
| PID 闭环 | `XEFR90.0P0.1` | X 轴正转 90°，精度 0.1° |
| 开环角度 | `XEFV5J90.000` | X 轴正转，5 RPM，90° |
| 连续转动 | `XEFV5JG` | X 轴连续正转 |
| 停止单轴 | `XDFV0J0` | X 轴停止 |
| 全局停止与查询 | `STOPALL`、`PIDSTOP`、`PIDQUERY`、`ADSSTATUS?` | `STOPALL` 停全部步进与进样泵；`PIDSTOP` 仅停 4 轴步进/PID 并回 `PID_STOP:ALL`（保留进样泵）；`PIDQUERY` 查询 PID 参数；`ADSSTATUS?` 为下行分光状态查询（回显 `ADS_STATUS:`） |
| PID 参数 | `PIDCFG:0.14,0.015,0.06,1.0,8.0` | 配置 PID 增益与速度限幅 |
| 进样泵 | `PUMP:ON`、`PUMP:OFF`、`PUMP:SET:60`、`PUMP:STATUS` | 开关、占空比/速度设定与只读状态查询 |
| I2C 映射 | `I2CMAP:X=0,Y=3,Z=4,A=7,SPEC=2` | TCA 通道映射 |
| ADS 配置与启停 | `ADSCFG:CH=2,ADDR=0x40,AIN=AIN0,REF=AVDD,GAIN=1,DR=90,MODE=CONT,PR=20`、`ADSSTART`、`ADSSTOP` | 分光 ADC 参数与采集控制 |
| 四轴绝对校准 | `CALXYZA` | 硬件校准命令（Preflight 与独立回零不发送此指令） |

上行二进制帧头：

| 帧头 | 载荷内容 |
|---|---|
| `0x55 0xCC` | X/Y/Z/A 角度 float |
| `0x55 0xAA` | PID 实时数据 |
| `0x55 0xBB` | PID 测试结果 |
| `0x55 0xDD` | 分光数据（时间戳、通道、状态、raw code、电压） |
| `0x55 0xEE` | ESP32 健康数据（温度、heap、任务数、任务栈水位） |
