# usv_ros 文档索引

本目录按技术领域拆分船载 ROS 载荷栈的详细参考文档。快速上手和系统总览见仓库根目录 [README.md](../README.md)（英文版 [README.en.md](../README.en.md)），现场台架与实船验收流程见 [TESTING.md](../TESTING.md)，前端源码入口见 [frontend/README.md](../frontend/README.md)。

## 现行技术文档（`docs/current/`）

| 文档 | 内容范围 |
|---|---|
| [部署、运维与日志管理](current/operations.md) | 全局运维命令（`usvctl` / `usvon` / `usvdeploy` / auto-stash）、router 环境变量、直接 `roslaunch`、双网卡热点、`usv-boot.service` 开机自启、`usvlogs` 日志打包清理与 Windows 下载 |
| [配置模型、采样流程与安全契约](current/sampling-and-safety.md) | 三层配置模型、Launch 参数、启动前准备（Preflight）、相对零点与独立回零、看门狗与停机确认、PID 分阶段超时、分光冷启动与串口恢复、无 GPS 策略、自动化终止原因契约 |
| [MAVLink、数传访问、链路恢复与 GNSS 诊断](current/mavlink-and-links.md) | MAVLink 端点、下行命令 `31010..31019`、航点采样 `31021`、26 字段上行遥测、地面站数传配置访问 `31020`、TCP 传输守护与 MAVROS 断线恢复、GPS/GNSS 现场诊断 |
| [ROS 接口、Web API 与检测装置串口协议](current/interfaces.md) | ROS Topics 与 Services、Web 控制台与控制鉴权、REST API 与 Socket.IO 事件、外场监控页布局、ESP32 检测装置串口握手与命令/二进制帧协议 |
| [数据归档、污染物导出与实验仿真](current/data-and-lab-sim.md) | 运行时存储路径、任务归档与命名规则、高频原始分光 CSV、污染物导出、Lab 实验仿真、坐标 Schema v2、有界液滴采样、自动扫描航线与科研 surface/图件导出 |
| [验证、回归测试与故障排查](current/verification.md) | 离线语法与单元测试、按模块分类的回归命令、前端验证、运行时基线检查与常见故障排查 |

## 架构决策记录（`docs/current/adr/`）

| ADR | 主题 |
|---|---|
| [ADR 0001](current/adr/0001-lab-virtual-waypoint-reached.md) | 实验模式虚拟航点到达事件经独立话题接入采样状态机 |

## 历史归档（`docs/archive/`）

`docs/archive/` 仅保存早期阶段方案与历史路线图，不作为现行实现依据：

- [2026-04-11-roadmap.md](archive/2026-04-11-roadmap.md)
- [2026-05-20-overview.md](archive/2026-05-20-overview.md)
- [2026-05-31-offline-maps-lab-plan.md](archive/2026-05-31-offline-maps-lab-plan.md)
