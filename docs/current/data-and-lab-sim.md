# 数据归档与污染物导出

本文说明运行时存储路径、采样归档与命名规范、高频分光导出、污染物地图证据字段与坐标变换边界。

## 运行时存储路径

所有运行时数据与日志均保存在工作空间根目录，不写入 `src/usv_ros/` 仓库：

| 路径 | 内容 |
|---|---|
| `~/usv_ws/.usv_run/` | PID 文件与运行日志根目录 |
| `~/usv_ws/.usv_run/logs/roscore.log` | ROS Master 日志 |
| `~/usv_ws/.usv_run/logs/mavlink_router.log` | `mavlink-routerd` 日志 |
| `~/usv_ws/.usv_run/logs/usv_system.log` | `roslaunch` 主日志 |
| `~/usv_ws/.usv_run/logs/boot_check.log` | 开机自检日志 |
| `~/usv_ws/.usv_run/bundles/` | `usvlogs pack` 生成的排障日志包 |
| `~/usv_ws/config/sampling_config.json` | Web 采样与硬件配置 |
| `~/usv_ws/config/calibration.json` | 相对零点校准文件 |
| `~/usv_ws/data/missions/mission_*.json` | 任务数据与 `sample_windows[]` 摘要 |
| `~/usv_ws/data/missions/raw/<mission_id>/<sample_id>.jsonl` | 采样窗口原始分光帧（每行一帧，含 `loop_index`） |
| `~/usv_ws/data/missions/raw/<mission_id>/gnss_track.jsonl` | 无截断全量 GNSS 轨迹与 GPS 丢失事件流（含 10 分钟预缓存 `preroll`） |

任务存储目录可通过 roslaunch 参数 `data_dir:=/abs/path` 或环境变量 `USV_MISSION_DATA_DIR` 覆盖。

## 采样归档、命名与导出

Web 服务统一归档网页、QGC 点采样和航点采样数据（采样期间 Web 服务须保持运行，未落盘的原始帧事后无法补回）。Web 根据 trigger 开始通知或泵控持续发布的运行/暂停状态打开同一采样窗口，锁定记录 ID、开始时间和开始位置，收到匹配 `attempt_id` 的最终结果后关窗，数据中心自动刷新列表。

任务运行期持续增量写盘：正常结束标记为 `completed`，Web 重启发现未关窗任务则标记为 `interrupted`。监控页的「导出缓存 CSV」只包含浏览器已接收的数据，正式分析应从「数据中心」下载 Jetson 本地任务归档。

### 命名规则

- 点采样在启动前输入名称，导出文件使用 `名称-时间戳`；地面站先通过 HTTP 或数传调用 `POST /api/recording/name`（如 `{"name":"湖心"}`），拿到 float32 精确整数 `data.token` 后放入 `31010.param1`（`param2=0`）。保存失败、取消或断线时不发送启动；`param1=0` 兼容旧客户端。
- 航点任务上传前通过 `POST /api/recording/mission` 登记任务名称，各点文件使用 `任务名称-航点序号-时间戳`（序号沿用飞控 `waypoint_seq`）。
- 时间戳取采样开始时间，采用 UTC+8 的 `YYYYMMDD_HHMMSS_ffffff`。JSON、JSONL、CSV 和 ZIP 均保留名称，原记录 UUID 与旧归档保持可读。

### 高频原始帧与常用导出命令

走航分析优先下载“高频分光与完整轨迹 ZIP”，直接在分析软件中打开。`raw.csv` 和单窗口 CSV 的 `mission_type` 区分 `underway_survey`、`waypoint_sampling`、`manual` 与 `unknown`。`sample_source`、`waypoint_seq` 和 `attempt_id` 用于回查采样来源。

`wgs84_lat/lng` 保留采样起点。`track_received_at_ms`、`track_wgs84_lat/lng` 取该帧接收前最近的定位，超过 2 秒留空。失锁时 `track_valid=0`，坐标留空。它们记录检测时的船位，进样位置由分析软件按两段流体延迟回推。ZIP 中的 `track.csv` 附带 `mission_id`，保留采样前的轨迹及两帧之间的定位变化。

高频原始分光帧独立于前端摘要落盘，配置与运行上行频率均强制不低于 20 Hz。全任务与单窗口原始分光 CSV（含 ZIP 内的原始 CSV）均附带 `sample_id`、`mission_id`、`sample_name`、`sample_started_at`、`loop_index`（检测时刻微泵循环计数）、`received_at_ms`（按同一任务共享 `CLOCK_MONOTONIC` 基准锚定的跨帧单调整数毫秒，并在读取 `raw.csv` 时按单窗口重置单调状态）、`wgs84_lat`、`wgs84_lng`、`position_source`、`simulated` 和 `sample_outcome` 字段，缺失定位时经纬度留空。所有真实记录任务（不仅限于连续走航）均随全任务写入并可导出 `track.csv`（对应流式真相源 `raw/<mission_id>/gnss_track.jsonl`，导出使用与 `raw.csv` 同源单调整数 `received_at_ms`），保留任务开始前基于 `monotonic_ms` 的最多 10 分钟预缓存轨迹点（`preroll=true`）以及无效 fix / 诊断掉线边沿的 `valid=false`、`position_source="gps_lost"` 标记，供桌面谱图分析软件做流体延迟插值定位。

```bash
curl http://127.0.0.1:5000/api/data/missions
curl http://127.0.0.1:5000/api/data/mission/<mission_id>/archive > mission.zip
curl http://127.0.0.1:5000/api/data/mission/<mission_id>/track.csv > mission_track.csv
curl http://127.0.0.1:5000/api/data/mission/<mission_id>/csv > mission.csv
curl http://127.0.0.1:5000/api/data/mission/<mission_id>/samples
curl http://127.0.0.1:5000/api/data/mission/<mission_id>/sample/<sample_id>/raw
curl "http://127.0.0.1:5000/api/data/mission/<mission_id>/geojson?metric=concentration&download=true" > mission.geojson
curl "http://127.0.0.1:5000/api/data/mission/<mission_id>/surface?metric=concentration&size=80&power=2&download=true" > mission_surface.json
curl http://127.0.0.1:5000/api/map/live > live_map_snapshot.json
```

### 污染物地图现场证据包字段

现场验收证据包至少保存以下字段：

| 字段 | 说明 |
|---|---|
| `mission_id` | Web 任务 ID，对应 `~/usv_ws/data/missions/mission_*.json` |
| `pollutant_name` / `unit` | 单污染物线性模型名称与单位 |
| `calibration_id` / `work_curve_id` | Web 当前校准或工作曲线标识 |
| `sample_total` / `csv_rows` | 原始任务点数与 CSV 行数 |
| `valid_gps_points` / `excluded_points` | 进入 GeoJSON/IDW 的有效 GPS 点数与被质量门控剔除的点数 |
| `surface_grid` | IDW 网格大小（如 `80x80`）与 `power` 参数 |
| `screenshot_path` | Web 地图 16:9 桌面截图路径 |
| `V2_EXTENSION 31021` | 同采样身份的飞控握手、ROS 结果与航点推进记录 |

## 坐标变换边界

- WGS-84 是计算、持久化、航行与 IDW surface 的唯一真源；GCJ-02 仅用于高德底图渲染，由 `scripts/lib/coordinates.py` 执行转换与迭代反算。
