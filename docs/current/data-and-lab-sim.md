# 数据归档、污染物导出与实验仿真

本文说明运行时存储路径、采样归档与命名规范、高频分光导出、污染物地图证据字段，以及实验仿真模式（Lab）与坐标 Schema v2 的边界。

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

高频原始分光帧独立于前端摘要落盘，配置与运行上行频率均强制不低于 20 Hz。全任务与单窗口原始分光 CSV（含 ZIP 内的原始 CSV）均附带 `sample_id`、`mission_id`、`sample_name`、`sample_started_at`、`loop_index`（检测时刻微泵循环计数）、`received_at_ms`（按同一任务共享 `CLOCK_MONOTONIC` 基准锚定的跨帧单调整数毫秒，并在读取 `raw.csv` 时按单窗口重置单调状态）、`wgs84_lat`、`wgs84_lng`、`position_source`、`simulated` 和 `sample_outcome` 字段，缺失定位时经纬度留空。所有真实/实验记录任务（不仅限于连续走航）均随全任务写入并可导出 `track.csv`（对应流式真相源 `raw/<mission_id>/gnss_track.jsonl`，导出使用与 `raw.csv` 同源单调整数 `received_at_ms`），保留任务开始前基于 `monotonic_ms` 的最多 10 分钟预缓存轨迹点（`preroll=true`）以及无效 fix / 诊断掉线边沿的 `valid=false`、`position_source="gps_lost"` 标记，供桌面谱图分析软件做流体延迟插值定位。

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

## 实验仿真与坐标 Schema v2

实验模式（Lab）用于在无飞控或无检测装置时做半实物仿真，代码位于 `scripts/lab_sim_node.py`、`scripts/lib/lab_sim/`、`scripts/mavlink_trigger_node.py` 和 `scripts/web_config_server.py`；`lab_real` 模式继续启用真实测量门禁。虚拟航点到达通过独立话题接入采样状态机，决策背景见 [ADR 0001](adr/0001-lab-virtual-waypoint-reached.md)。

### 坐标 Schema v2 与 CRS 边界

- 所有空间实体携带双坐标对：`{"coordinate_schema_version": 2, "wgs84": {lat,lng,alt?}, "gcj02": {lat,lng,alt?}}`。
- WGS-84 是计算、持久化、航行、距离、ENU、污染场与 surface 的唯一真源；GCJ-02 仅用于高德底图渲染。
- Web 点击事件带 `input_crs=GCJ02` 提交，由后端统一执行迭代反算并同时返回 `wgs84` 与 `gcj02`。
- QGC 导入读取 `route_waypoints[].wgs84`；旧版裸 `{lat,lng}` 按 GCJ-02 幂等迁移到 Schema v2。
- 桂林默认区域 WGS-84 -> GCJ-02 -> WGS-84 round-trip 地面误差不超过 0.5 m，图面点击/航点/船位 marker 中心偏差不超过 2 CSS px。

### 有界液滴采样与自动扫描航线

模拟数据源下，每个采样事件生成 `droplet_count` 个液滴（默认 12，范围 `3~64`），聚合成单个 `data_point`（携带 `sample_event_id` 与 `droplet_count`）。持久化粒度严格为 1 事件 = 1 次 mission JSON 写入 = 1 个点，不做逐液滴持久化，也不开原始帧流。聚合值发往 `/usv/spectrometer_voltage`，液滴明细发往 `/usv/lab_sim/sample_event`。支持 `waypoint`、`survey`、`manual_route` 和 `auto_scan` 四种模式。

`POST /api/lab/route/auto-scan` 按水域多边形内缩生成或校验弓字形覆盖航线，返回双坐标航点与版本化 `water_snapshot_hash`；`preview=true` 只预览不保存，该接口不会自动启动任务。

### 科研 surface 与图件导出

- `scripts/lib/lab_sim/surface.py` 基于版本化水域快照的 ENU 网格生成 `truth`、`reconstruction`、`error`、`voltage`、`absorbance`、`risk` 六层 surface，边界使用水域多边形 bbox（非采样点 bbox），多边形外严格 mask。
- `scripts/lib/lab_sim/figure_export.py` 的 `export_surface_figure()` 导出 300 DPI PNG/TIFF、SVG/PDF 和 metadata JSON（DPI `72~1200`，尺寸 `0.1~20` inch，缺少 `matplotlib` 抛 `FigureExportError`；`surface` 依赖 `numpy`）。
- 液滴生成、surface 计算与科研出图只在 ROS/Web 承载，ArduPilot、DetFirmware 和 QGC 均不参与。
