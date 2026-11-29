# usv_ros

[![ROS Noetic](https://img.shields.io/badge/ROS-Noetic-22314E?logo=ros&logoColor=white)](https://wiki.ros.org/noetic)
[![Python](https://img.shields.io/badge/Python-3.8-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MAVLink](https://img.shields.io/badge/MAVLink-v2-0B7285)](https://mavlink.io/)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![Vite](https://img.shields.io/badge/Vite-7-646CFF?logo=vite&logoColor=white)](https://vite.dev/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[中文](README.md) | [English](README.en.md)

`usv_ros` 是水质监测无人船的船载 ROS 载荷栈，运行在 Jetson Nano（Ubuntu 20.04 / ROS Noetic）上。它把 ESP32 检测装置控制、采样自动化、Web 控制台、MAVROS 和定制 MAVLink 桥接组织为一套可部署的船载软件。

本仓库不编译飞控固件和地面站界面，处于整船链路的中间层：上接 Pixhawk（定制 ArduRover）、QGroundControl 和独立 USV GroundStation，下接 ESP32 检测装置（DetFirmware）。整船部署需版本配套：DetFirmware 需支持 `CAP=WATCHDOG1` 和分阶段 PID 超时（`2026.10.25-pid-phases1`），飞控需支持 `V2_EXTENSION 31021` 与 26 字段遥测转发，地面站需匹配 26 字段和 `31020` 数传配置协议。

## 运行拓扑

```text
QGroundControl / USV GroundStation
  |  Plan: MAV_CMD_NAV_SCRIPT_TIME (42702) + V2_EXTENSION 31021
  |  Manual: COMMAND_LONG 31010..31019 / Radio config: V2_EXTENSION 31020
  |  Uplink: NAMED_VALUE_FLOAT (26 fields)
  v
数传电台 -> Pixhawk 6C / 定制 ArduRover
  |  TELEM2, MAVLink2, 460800 bps (SERIAL2_PROTOCOL=2, SERIAL2_BAUD=460)
  v
mavlink-routerd (Jetson Nano, 独立守护进程)
  |-- UDP 127.0.0.1:14550 -> MAVROS
  |-- TCP 127.0.0.1:5760  -> usv_mavlink_router_bridge.py (comp 191)
  v
ROS Noetic / usv_ros -> ESP32 检测装置 (步进泵 / 进样泵 / 角度 / ADS 分光)
```

`launch/usv_bringup.launch` 默认启动 8 个节点：

| 节点 | 脚本 / 入口 | 职责 |
|---|---|---|
| `/mavros` | `mavros/launch/apm.launch` | 飞控状态、任务与模式切换（默认启用 respawn） |
| `/link_recovery_node` | `scripts/link_recovery_node.py` | 监测 MAVROS 断连并按退避策略请求重启 `/mavros` |
| `/pump_control_node` | `scripts/pump_control_node.py` | 串口握手、泵控、Preflight、自动化、进样泵与 ADS 分光 |
| `/web_config_server` | `scripts/web_config_server.py` | 前端托管、REST API、Socket.IO、配置与任务归档 |
| `/lab_sim_node` | `scripts/lab_sim_node.py` | 实验仿真（虚拟船位、航点到达与液滴事件） |
| `/system_health_node` | `scripts/system_health_node.py` | Jetson、ROS 节点与 ESP32 健康聚合 |
| `/usv_mavlink_bridge` | `scripts/usv_mavlink_router_bridge.py` | router TCP 桥接：遥测、命令、ACK、GNSS 诊断与扩展协议 |
| `/mavlink_trigger_node` | `scripts/mavlink_trigger_node.py` | 采样指令解析、任务状态机、航点采样与走航调度 |

## 快速开始

环境要求：Jetson Nano / Ubuntu 20.04、ROS Noetic、Python 3.8（仅重编译 Web 前端时需 Node.js 18+）。

```bash
# 1. 安装依赖并编译工作空间
sudo apt update
sudo apt install ros-noetic-mavros ros-noetic-mavros-extras mavlink-router python3-pip logrotate cron
sudo /opt/ros/noetic/lib/mavros/install_geographiclib_datasets.sh
python3 -m pip install pyserial flask flask-cors flask-socketio eventlet pymavlink

cd ~/usv_ws
rosdep install --from-paths src --ignore-src -r -y
catkin_make && source devel/setup.bash
chmod +x src/usv_ros/scripts/*.sh src/usv_ros/scripts/*.py

# 2. 安装全局运维命令（~/.local/bin，无需 sudo）
bash src/usv_ros/scripts/install_usv_commands.sh install

# 3. 启动并检查状态
usvon
usvstatus
```

Web 控制台默认端口为 `5000`（局域网 `http://<Jetson-IP>:5000`、热点 `http://10.42.0.1:5000`、本机 `http://127.0.0.1:5000`）。已构建前端产物位于 `static/dist/`，仅修改 `frontend/` 代码后需执行 `npm install && npm run build`。

常用运维命令：`usvon`、`usvoff`、`usvrestart`、`usvstatus`、`usvhotspot`、`usvaddr`、`usvupdate`、`usvimport`、`usvbuild`、`usvdeploy`、`usvlogs`。详细参数、router 覆盖、双网卡热点与开机自启见 [部署、运维与日志管理](docs/current/operations.md)。

## 文档导航

详细技术规范按领域拆分在 `docs/` 下，完整索引见 [docs/README.md](docs/README.md)：

| 主题 | 文档 | 覆盖内容 |
|---|---|---|
| 部署与运维 | [docs/current/operations.md](docs/current/operations.md) | `usvctl` 全局命令、auto-stash 更新、router 配置、双网卡热点、`usv-boot.service`、`usvlogs` 与日志下载 |
| 配置与安全 | [docs/current/sampling-and-safety.md](docs/current/sampling-and-safety.md) | 三层配置、Launch 参数、Preflight 与回零、看门狗、停机确认、PID 超时、分光恢复、无 GPS 策略、终态契约 |
| 飞控与链路 | [docs/current/mavlink-and-links.md](docs/current/mavlink-and-links.md) | 手动命令 `31010..31019`、航点 `31021`、26 字段遥测、数传访问 `31020`、MAVROS 恢复、GNSS 现场诊断 |
| 接口与协议 | [docs/current/interfaces.md](docs/current/interfaces.md) | ROS Topics/Services、Web REST API 与鉴权、Socket.IO、监控页布局、ESP32 检测装置串口协议 |
| 数据与仿真 | [docs/current/data-and-lab-sim.md](docs/current/data-and-lab-sim.md) | 运行时路径、采样归档与命名、高频分光 CSV、污染物导出、Lab 仿真、坐标 Schema v2 与科研出图 |
| 测试与排障 | [docs/current/verification.md](docs/current/verification.md) | 离线语法与分模块回归命令、前端回归、运行时基线检查、故障排查速查 |
| 现场验收手册 | [TESTING.md](TESTING.md) | 台架与实船全链路测试步骤 |
| 前端开发 | [frontend/README.md](frontend/README.md) | React/Vite 目录入口与构建说明 |
| 架构决策 | [docs/current/adr/](docs/current/adr/0001-lab-virtual-waypoint-reached.md) | 关键设计决策记录（ADR） |

## 目录结构

```text
usv_ros/
├── config/            # ROS 静态参数基线 (usv_params.yaml)
├── docs/              # 按技术域拆分的现行文档 (current/)、ADR 与历史归档 (archive/)
├── frontend/          # React + Vite Web 控制台源码
├── launch/            # 主启动入口 (usv_bringup.launch)
├── scripts/           # ROS 节点、运维脚本与 lib/ 核心模块
├── srv/               # 自定义 ROS 服务定义 (ControlCommand.srv)
├── static/dist/       # 已构建的 Web 前端产物
└── tests/             # 离线单元测试与回归套件
```

## 开发约束与许可证

- 修改 MAVLink 前先查飞控源码（`Rover/GCS_MAVLink_Rover.cpp`、`Rover/sensors.cpp`、`libraries/GCS_MAVLink/`），不要仅凭文档改协议。
- `src/usv_ros/` 是独立 Git 仓库（`https://github.com/MIGO-OvO/usv_ros.git`），提交时在本目录内操作，使用 `Feat:`、`Fix:`、`Refactor:`、`Docs:` 前缀。
- Windows 环境只做代码编辑与离线回归；固件烧录、停机延迟与实船闭环需在 Jetson、Pixhawk 和 ESP32 硬件上验证。
- 变更 API、ROS 接口或 MAVLink 字段时，同步更新 `docs/current/` 对应文档、[TESTING.md](TESTING.md) 和工作空间 `docs/current/40_interfaces.md`。

`package.xml` 声明本仓库使用 MIT License；当前仓库尚未单独提交 `LICENSE` 文件，对外发布前建议补齐。
