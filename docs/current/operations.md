# 部署、运维与日志管理

本文涵盖船载 Jetson Nano 上的日常启停、代码更新、router 串口配置、双网卡热点、systemd 开机自启以及 `usvlogs` 日志管理。

## 全局运维命令

将常用运维命令安装到 `~/.local/bin`（无需 `sudo`），可在任意目录操作船载系统：

```bash
cd ~/usv_ws
bash src/usv_ros/scripts/install_usv_commands.sh install
```

安装脚本创建指向 `usvctl.sh` 的符号链接。若目标路径已存在旧版脚本或其他链接，会先迁移备份到 `~/.local/bin/.usv-commands-backup.XXXXXX/` 并逐项打印路径（自定义 `USV_COMMAND_DIR` 时备份在该目录）；若目标是目录，安装会中止并提示手动处理。如果 `~/.local/bin` 不在 `PATH`，脚本只打印需要加入 `~/.bashrc` 的命令，不自动改写用户配置。卸载运行 `./src/usv_ros/scripts/install_usv_commands.sh uninstall`，只删除本仓库建立的链接。

| 命令 | 对应 `usvctl` 子命令 | 说明 |
|---|---|---|
| `usvon` | `usvctl start [args]` | 启动 `roscore`、`mavlink-routerd` 守护进程和 `usv_bringup.launch` |
| `usvoff` | `usvctl stop` | 停止主系统、router 守护及其子进程和 `roscore` |
| `usvrestart` | `usvctl restart [args]` | 停止后重启，附加参数透传给 `roslaunch` |
| `usvstatus` | `usvctl status` | 检查进程、热点、外网频段、ROS 节点、MAVROS 与 bridge 诊断 |
| `usvhotspot` | `usvctl hotspot on\|off\|status` | 启停或查看船载 Wi-Fi 热点 |
| `usvaddr` | `usvctl addr` | 打印 SSH 和 Web 端口转发地址，不依赖 ROS 诊断 |
| `usvupdate` | `usvctl update` | 自动 stash 本地未提交改动并执行 `git pull --ff-only` |
| `usvimport` | `usvctl import [bundle]` | 导入 `create_hotspot_update.bat` 生成的离线 git bundle（支持 `--auto-stash --build --restart`） |
| `usvbuild` | `usvctl build [args]` | 在 `~/usv_ws` 执行 `catkin_make`，透传参数 |
| `usvdeploy` | `usvctl deploy [args]` | 依次执行 stop、update、chmod、build、start |
| `usvlogs` | `usvctl logs ...` | 日志占用查询、排障打包、手动清理与 cron 定时清理 |

`usvctl.sh` 内部通过 `bash` 调用下级 `.sh` 脚本，不依赖子脚本执行位，避免 git 拉取或 stash 后出现 `Permission denied`；热点启停仍沿用 `sudo`。

### 更新与自动备份约束

`usvupdate` 和 `usvbuild` 在主系统运行时拒绝执行，防止运行期替换代码或编译。现场升级直接用 `usvdeploy`，或先执行 `usvoff`。

无线热点离线升级需在 Windows 端确保 `git`、`scp`、`ssh` 在 `PATH` 中（建议配置 SSH 免密公钥），连上船载热点并在 `src\usv_ros` 目录运行 `scripts\deploy_hotspot_update.bat`（默认目标 `jetson@10.42.0.1`，等价于 `create_hotspot_update.bat --deploy`；也可显式传入 `[user@]host` 或已在 `~/.ssh/config` 定义的 Host 别名，如 `scripts\deploy_hotspot_update.bat usv`）。脚本支持 `--no-build`（跳过 `catkin_make`，需配合 `--deploy`）、`--allow-dirty-local`（允许打包当前已提交 `HEAD`）、`--no-auto-stash`（远端存在未提交改动时拒绝更新，需配合 `--deploy`）；执行时会打包并校验 `git bundle`（输出至 `.usv_updates/`，已被 `.gitignore` 忽略）、先上传至临时路径并在远端确认无并发部署后原子替换目标 bundle，在远端分离的 `tmux` 会话 `usv_deploy`（若未安装 `tmux` 则自动回退为 `nohup` + `setsid` 脱离进程）中执行 `import_hotspot_update.sh --restart --build --auto-stash`，结束后校验远端 `HEAD` 与 `status_usv_all.sh`（要求退出码为 `0`、核心进程 `RUNNING`、`web_port=listening` 且输出 `ros_nodes: ALL_OK`）。若部署中无线 SSH 断开，重新连上船载热点后可用 `tail -f ~/usv_ws/.usv_run/logs/hotspot_deploy_*.log` 查看远端进度；`import_hotspot_update.sh` 持 `flock` 文件锁覆盖从 bundle 校验、`fetch` 直到启动完成全流程（并发请求直接拒绝而不会强杀旧构建），并预检未完成的 git merge/rebase/cherry-pick 状态、记录完整 40 位回滚 SHA、在 `--auto-stash` 缺少全局身份时使用本地回退身份，同时忽略仅由 `chmod +x` 引起的文件权限位差异。首次从旧版 Jetson（尚不含 `core.fileMode=false` 的 `import_hotspot_update.sh`）无线升级前，部署包装脚本也会先预检 bundle、`--ff-only` 与脏树状态再放行停机。

`usvupdate` 和 `usvdeploy` 在工作区存在本地改动时，会自动执行 `git stash push --include-untracked`（附带 `usvctl auto-stash before update` 时间标记），再执行 `git pull --ff-only`（`usvimport --auto-stash` 共用同等 stash 备份与人工恢复约束）。更新后保留备份、不自动弹出，确保构建使用干净的远端代码；Git 忽略的数据与日志不进入 stash，本地分支分叉会被 `--ff-only` 拒绝。手动查看或恢复备份：

```bash
git -C ~/usv_ws/src/usv_ros stash list
git -C ~/usv_ws/src/usv_ros stash show --stat <stash_sha>
# 恢复前先执行 usvoff，避免与运行中节点冲突
git -C ~/usv_ws/src/usv_ros stash apply --index <stash_sha>
```

## 完整启动与 router 配置

也可以直接运行仓库内的运维脚本：

```bash
cd ~/usv_ws
./src/usv_ros/scripts/start_usv_all.sh
./src/usv_ros/scripts/status_usv_all.sh
./src/usv_ros/scripts/stop_usv_all.sh
./src/usv_ros/scripts/restart_usv_all.sh
```

开机服务、`usvon` 与 `usvrestart` 均从 `scripts/common_env.sh` 读取默认 router 参数。飞控 TELEM2 需配置为 MAVLink2（`SERIAL2_PROTOCOL=2`、`SERIAL2_BAUD=460` 对应 460800 bps），修改后保存、重启飞控并回读确认。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `FCU_UART_DEVICE` | `/dev/ttyTHS1` | Jetson 接 Pixhawk TELEM2 的串口 |
| `FCU_UART_BAUD` | `460800` | 飞控 MAVLink 串口波特率 |
| `MAVLINK_ROUTERD_BIN` | `mavlink-routerd` | router 可执行文件路径 |
| `ROUTER_MAVROS_UDP` | `127.0.0.1:14550` | MAVROS 使用的 UDP 端点 |
| `ROUTER_BRIDGE_UDP` | `127.0.0.1:14551` | 预留 bridge UDP 端点 |
| `ROUTER_TCP_PORT` | `5760` | bridge 默认 TCP 端点 |
| `WEB_PORT` | `5000` | Web 控制台监听端口 |

单次启动覆盖串口或透传 launch 参数：

```bash
FCU_UART_DEVICE=/dev/ttyUSB1 ./src/usv_ros/scripts/start_usv_all.sh web_port:=5050 pump_port:=/dev/ttyUSB1
```

需要长期覆盖（例如指定特定路径的 `MAVLINK_ROUTERD_BIN`）时，把变量写入 `/etc/default/usv-ros-router`，开机服务和手动脚本都会优先读取该文件。

## 直接 roslaunch（开发调试）

直接 `roslaunch` 不会自动启动 `mavlink-routerd`：

```bash
cd ~/usv_ws
source devel/setup.bash
roslaunch usv_ros usv_bringup.launch
```

无飞控、只调试泵控和 Web 时关闭 MAVLink 相关节点：

```bash
roslaunch usv_ros usv_bringup.launch \
  enable_mavros:=false \
  enable_mavlink_trigger:=false \
  enable_mavlink_bridge:=false
```

前台运行主系统并由脚本保证 router 就绪：

```bash
./src/usv_ros/scripts/start_ros_master.sh
./src/usv_ros/scripts/start_usv_system.sh
```

## Web 访问与双网卡热点

Web 控制台默认地址：

- 局域网：`http://<Jetson-IP>:5000`
- 热点模式：`http://10.42.0.1:5000`
- 本机调试：`http://127.0.0.1:5000`

现场推荐使用双网卡并行：板载 Wi-Fi（`wlan0` 2.4 GHz）、网线或手机 USB 共享作为外网上游，外接 USB Wi-Fi（`wlan1` 5 GHz 信道 149）专门开启船载热点 `USV_AP`（默认地址 `10.42.0.1`）。若 5 GHz 受地区码或驱动限制，改用 `HOTSPOT_BAND=2.4g HOTSPOT_CHANNEL=6`。

```bash
nmcli dev status
nmcli dev wifi connect "<外网SSID>" password "<外网密码>" ifname wlan0
nmcli connection modify "<外网SSID>" 802-11-wireless.band bg

INTERNET_IFACE=wlan0 INTERNET_BAND=2.4g HOTSPOT_IFACE=wlan1 HOTSPOT_BAND=5g HOTSPOT_CHANNEL=149 \
  usvhotspot on USV_Control 12345678
usvhotspot status
usvhotspot off
```

热点配置会自动设置 `ipv4.never-default=yes`、`ipv6.never-default=yes` 和较高 route metric，避免抢占默认路由。`setup_hotspot.sh` 默认拒绝把当前默认路由网卡切为热点（除非显式设置 `HOTSPOT_ALLOW_INTERNET_IFACE=true`），并把 `INTERNET_IFACE` 活动 profile 设为 2.4 GHz；默认不主动重连，避免断开当前 SSH。`status_usv_all.sh` 输出 `internet: ... source=external ... band=2.4g target_band=2.4g ...` 说明外网路由和频段正常。

## 开机自启（systemd）

安装 `usv-boot.service`：

```bash
cd ~/usv_ws
# 默认只自启 ROS 和 Web，不拉起热点，方便接入局域网或走 SSH 隧道
sudo ./src/usv_ros/scripts/install_boot_service.sh USV_Control 12345678

# 双网卡同时自启热点
sudo USV_ENABLE_HOTSPOT=true INTERNET_IFACE=wlan0 INTERNET_BAND=2.4g \
  HOTSPOT_IFACE=wlan1 HOTSPOT_BAND=5g HOTSPOT_CHANNEL=149 \
  ./src/usv_ros/scripts/install_boot_service.sh USV_Control 12345678
```

安装脚本默认只写入并启用服务，不会在安装阶段立刻启动整套链路，避免硬件未就绪时报错。需要立即启动可加 `USV_BOOT_START_NOW=true`；调试阶段可叠加 `USV_STRICT_SELF_CHECK=false`；需要立刻重连切换外网 Wi-Fi 到 2.4 GHz 时加 `INTERNET_WIFI_RECONNECT=true`。

开机启动顺序：若 `USV_ENABLE_HOTSPOT=true` 先恢复热点（仅当热点连接 UUID、网卡、IP/CIDR、SSID、AP 模式、频段、信道与密码完全一致时直接复用，否则重建；并将热点启动置于 `mavlink-routerd` 检查之前，避免缺 router 阻塞无线恢复入口），再以安装调用者身份启动 `start_usv_all.sh`，等待 ROS Master、router 和新启动的 Web HTTP 接口就绪后执行自检，并将结果写入 `~/usv_ws/.usv_run/logs/boot_check.log`。MAVROS 未连接时，ROS 和 Web 会继续运行等待链路恢复。`install_boot_service.sh` 会将 `USV_KEEP_HOTSPOT_ON_BOOT_ERROR`（默认 `true`）与 `USV_STOP_HOTSPOT`（默认 `false`，`usv_boot_stop.sh` 默认保留热点除非显式置为 `true`）写入单个 `usv-boot.service`，并设置 `StartLimitIntervalSec=900`、`StartLimitBurst=3`、`TimeoutStartSec=270`（systemd `< 244` 自动降级 `Restart=no`）；即使 ROS 启动或自检失败，也会在清理残余 ROS 进程后保留已拉起的船载热点以便无线 SSH 排查修复。

不启用热点时，电脑侧通过 SSH 端口转发访问 Web 控制台（如果本机 5000 被占用可改为 `-L 5050:127.0.0.1:5000`）：

```bash
ssh -N -L 5000:127.0.0.1:5000 jetson@<Jetson_IP>
```

常用服务管理命令：

```bash
sudo systemctl status usv-boot.service
sudo journalctl -u usv-boot.service -f
sudo systemctl restart usv-boot.service
sudo ./src/usv_ros/scripts/uninstall_boot_service.sh
```

## 日志管理（usvlogs）与 Windows 下载

`usvlogs`（与 `usvctl logs` 等价）依赖 Python 3、`logrotate` 和 `cron`：

```bash
usvlogs usage
usvlogs pack field-1022                  # 输出 ~/usv_ws/.usv_run/bundles/field-1022.tar.gz
usvlogs pack field-1022-more --count 5
usvlogs clean                            # 仅预览轮转与清理目标
usvlogs clean --apply                    # 执行清理，删除后不可恢复
usvlogs auto on                          # 写入当前用户 cron，每 10 分钟检查一次
usvlogs auto status
usvlogs auto off
```

打包与清理行为：

- 日志包默认收集最近 3 个 ROS 会话、最近 3 个 ROS 根目录日志及三类启动日志（含当前文件与未压缩的 `.1` 轮转文件）。单文件截取末尾 2 MiB，总包上限 64 MiB，包内 `manifest.json` 记录原始与截取大小，同名包不覆盖。它用于快速排障，不是完整现场证据备份。
- 清理先用 `logrotate` 对超过 10 MiB 的启动日志和 ROS `*.log` 做 `copytruncate` 轮转（保留 5 份，复制与截断间可能丢少量行），再按从旧到新清理 ROS 会话、根目录日志和日志包。每类至少保留最近 3 份，同时保护 `latest` 会话、当前用户进程打开的文件以及最近 1 小时修改的日志；无法检查进程时跳过过期删除并告警。
- 容量预算为 ROS 共用 512 MiB、日志包 256 MiB，数量与活动保护优先于预算（超预算仅告警，不是硬磁盘配额）。手动清理可用 `clean --keep 5 --max-mib 1024` 覆盖参数。采样数据、pcap、QGC tlog 和系统 journal 不在清理范围内。
- 自动清理默认关闭，无需 `sudo`，只以运行 USV 的普通用户启用（切勿用 root 管理普通用户的 ROS 日志）。先用 `systemctl is-active cron` 确认服务在线，运行记录查 `journalctl -t usv-logs`；自定义日志目录时用 `usvlogs --ros-dir /path/to/log auto on`（默认遵循 `ROS_LOG_DIR` 和 `ROS_HOME`）。

在 Windows 工作区根目录双击 `download_jetson_logs.bat`，输入 Jetson IP 和日志包名即可通过 OpenSSH `scp` 下载到 `.usv_run/downloads/`（默认用户 `jetson`，远端工作区 `~/usv_ws`）。下载失败会报错且不覆盖已有包；该脚本只拉取已由 `usvlogs pack` 生成的包，不做远程打包或清理。自定义用户或路径时运行：

```powershell
powershell -NoProfile -File .\src\usv_ros\scripts\download_jetson_logs.ps1 -User boat -RemoteWorkspace /home/boat/usv_ws
```
