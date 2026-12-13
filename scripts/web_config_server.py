#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web Configuration Server (Web 配置服务器)
==========================================
提供 HTTP 接口和 WebSocket 实时通信用于配置自动化采样参数。
架构: 分离式前端 (static/) + Flask-SocketIO 后端

功能:
  - 提供 Web UI 配置采样参数
  - 实时转子角度监控 (WebSocket)
  - 预设管理 (PresetManager)
  - 保存/加载配置文件 (JSON)
  - 提供 REST API 供其他节点调用

Target: Jetson Nano
Python: 3.8

访问地址: http://10.42.0.1:5000 (Nano 热点 IP)

依赖:
  pip3 install flask flask-cors flask-socketio eventlet
"""

from __future__ import print_function

import json
import copy
import csv
import hashlib
import io
import math
import os
import sys
import tempfile
import threading
import time
import zipfile
import uuid
import secrets
from collections import OrderedDict, deque
from datetime import datetime

try:
    from flask import Flask, request, jsonify, send_file, send_from_directory, abort, Response
    from flask_cors import CORS
    from flask_socketio import SocketIO, emit
    from werkzeug.serving import make_server
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False
    print("警告: Flask/SocketIO 未安装，请运行: pip3 install flask flask-cors flask-socketio eventlet")

# 尝试导入 ROS，如果失败则以独立模式运行
try:
    import rospy
    from std_msgs.msg import String
    from std_srvs.srv import Trigger
    try:
        from usv_ros.srv import ControlCommand
    except ImportError:
        ControlCommand = object
    ROS_AVAILABLE = True
except ImportError:
    ROS_AVAILABLE = False
    print("警告: ROS 未导入，以独立模式运行 (无 ROS 集成)")
    # 创建 mock rospy 用于独立模式
    class MockRospy:
        def init_node(self, *args, **kwargs): pass
        def get_param(self, name, default): return default
        def loginfo(self, msg, *args): print("[INFO]", msg % args if args else msg)
        def logwarn(self, msg, *args): print("[WARN]", msg % args if args else msg)
        def logerr(self, msg, *args): print("[ERROR]", msg % args if args else msg)
        def Subscriber(self, *args, **kwargs): return None
        def Publisher(self, *args, **kwargs):
            class MockPub:
                def publish(self, msg): pass
            return MockPub()
        def ServiceProxy(self, *args, **kwargs): return None
        def wait_for_service(self, *args, **kwargs): raise Exception("ROS not available")
        def is_shutdown(self): return False
        def spin(self):
            while True: time.sleep(1)
        def Rate(self, hz):
            class MockRate:
                def sleep(self): time.sleep(1.0/hz)
            return MockRate()

    rospy = MockRospy()

    class String:
        def __init__(self): self.data = ""

    class Trigger:
        pass

    class ControlCommand:
        pass

# 确保脚本目录与地图资源子目录在路径中
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
MAP_RESOURCES_DIR = os.path.join(SCRIPT_DIR, "map_resources")
for _path in (REPO_ROOT, SCRIPT_DIR, MAP_RESOURCES_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from preset_manager import PresetManager
import map_tile_cache as mtc
from mission_plan_service import MAX_SAMPLE_TIMEOUT_S, MAV_CMD_NAV_WAYPOINT, build_mission_plan, upload_mission_plan
from scripts.lib.lab_sim.coordinates import (
    Coordinate,
    CoordinateError,
    CoordinatePair,
    parse_coordinate,
    wgs84_to_gcj02 as lab_wgs84_to_gcj02,
)
from scripts.lib.lab_sim.models import CoordinatePairRef, ModelParseError, SamplingEvent
from scripts.lib.lab_sim.route_planner import RoutePlannerError, plan_coverage_route
from scripts.lib.sample_recording import MIN_RAW_RECORD_HZ, SampleRecordingStorage, coerce_received_at_ms, normalize_raw_frame
from scripts.lib.sample_recording.models import safe_id
from scripts.lib.sample_recording.naming import (
    recording_name, recording_stem, mission_file_id, attachment_header, recording_config,
)
from scripts.lib.sample_recording.record import bind_web_context, freeze_position, navsat_position, position_local_age_s, finite
from scripts.lib.gps_diagnostics import diagnose
from scripts.lib.automation_preflight import (
    DEFAULT_PREFLIGHT, normalize_preflight, normalize_calibration_axes,
    calibrated_offsets, relative_angles,
)
from scripts.lib.sample_recording.downsampling import MinMaxSeries
from scripts.lib.runtime_hardware import hardware_to_pump_runtime_params

# 配置文件路径
CONFIG_DIR = os.path.expanduser("~/usv_ws/config")
CONFIG_FILE = os.path.join(CONFIG_DIR, "sampling_config.json")
CALIBRATION_FILE = os.path.join(CONFIG_DIR, "calibration.json")
DATA_DIR = os.path.expanduser("~/usv_ws/data/missions")
LOG_DIR = os.path.expanduser("~/usv_ws/logs")

MAX_LIVE_TRACK_POINTS = 1000
MAX_LIVE_DATA_POINTS = 500
MAX_VOLTAGE_HISTORY = 300
SOCKET_VOLTAGE_EMIT_INTERVAL_S = 0.05
SOCKET_ANGLE_EMIT_INTERVAL_S = 0.1
SOCKET_HEALTH_EMIT_INTERVAL_S = 1.0
MISSION_DATA_POINT_INTERVAL_S = 0.5
MISSION_DATA_POINT_CHECKPOINT_INTERVAL = 10
# 抵消短暂磁盘阻塞，避免原始帧在 ROS 回调队列中被提前丢弃。
RAW_RECORDING_QUEUE_SIZE = 256
REALTIME_BUFFER_CAPACITY = 512
MAX_REALTIME_SAMPLE_AGE_MS = 1000
REALTIME_INPUT_DROP_THRESHOLD_V = 0.020
DEFAULT_SURFACE_SIZE = 50
MAX_SURFACE_SIZE = 80
MAX_AUTO_SCAN_WAYPOINTS = 1000
POSITION_STALE_AFTER_S = 5.0
ANGLE_AXES = ("X", "Y", "Z", "A")
ANGLE_STALE_AFTER_MS = 1000


DEFAULT_MAPPING_PROFILE = {
    "survey_min_distance_m": 5.0,
    "survey_min_speed_mps": 0.0,
    "survey_max_speed_mps": 0.0,
    "survey_max_position_age_s": 2.0,
    "survey_continuous_mode": True,
    "survey_reaction_lag_s": 0.0,
    "survey_tail_flush_margin_s": 5.0,
    "survey_tail_flush_rpm": 0.0,
}
SURVEY_GATE_REASON_LABELS = {
    "no_gps": "GPS unavailable",
    "gps_stale": "GPS stale",
    "gps_missing_receive_time": "GPS receive time missing",
    "distance_too_short": "distance too short",
    "speed_too_low": "speed too low",
    "speed_too_high": "speed too high",
    "spectrometer_invalid": "spectrometer invalid",
    "unknown": "unknown",
}


def _to_float_or_none(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _text_or_default(value, default, max_len):
    text = str(default if value is None else value).strip()
    return text[:max_len] or default


def _bool_or_default(value, default=False):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def wgs84_to_gcj02(lat, lng):
    """Convert WGS84 coordinates to GCJ-02 for AMap display."""
    try:
        wgs84 = parse_coordinate(lat, lng)
    except CoordinateError:
        return None
    gcj02 = lab_wgs84_to_gcj02(wgs84)
    return {"lat": gcj02.lat, "lng": gcj02.lng}


def make_position_snapshot(lat, lng, alt=None, timestamp=None, source="real", lab_mode=False):
    lat = _to_float_or_none(lat)
    lng = _to_float_or_none(lng)
    if lat is None or lng is None:
        return None
    gcj = wgs84_to_gcj02(lat, lng)
    alt_value = _to_float_or_none(alt)
    position = {
        "timestamp": timestamp or datetime.now().isoformat(),
        "wgs84": {"lat": lat, "lng": lng, "alt": alt_value},
        "gcj02": {"lat": gcj["lat"], "lng": gcj["lng"], "alt": alt_value},
        "position_source": str(source or "real"),
        "lab_mode": bool(lab_mode),
    }
    return position


def make_lab_position_snapshot(lat, lng, alt=None, timestamp=None):
    alt_value = _to_float_or_none(alt)
    try:
        pair = CoordinatePair.from_wgs84(parse_coordinate(lat, lng, alt_value))
    except CoordinateError:
        return None
    coord = pair.as_dict()
    return {
        "timestamp": timestamp or datetime.now().isoformat(),
        "wgs84": coord["wgs84"],
        "gcj02": coord["gcj02"],
        "position_source": "lab_sim",
        "lab_mode": True,
    }


def normalize_lab_config(config, allow_legacy_bare=True):
    raw = config if isinstance(config, dict) else {}
    sim_raw = raw.get("sim", {}) if isinstance(raw.get("sim", {}), dict) else {}

    def to_bool(name, default=False):
        value = raw.get(name, default)
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    def sim_float(name, default, min_value=None, max_value=None):
        value = _to_float_or_none(sim_raw.get(name, default))
        if value is None:
            value = default
        if min_value is not None:
            value = max(min_value, value)
        if max_value is not None:
            value = min(max_value, value)
        return value

    position_source = str(raw.get("position_source", "lab_sim") or "lab_sim").strip().lower()
    if position_source not in ("lab_sim", "real", "none"):
        position_source = "lab_sim"
    profile = str(raw.get("profile", "semi_hardware") or "semi_hardware").strip().lower()
    if profile not in ("semi_hardware", "software_only"):
        profile = "semi_hardware"
    data_source = str(raw.get("data_source", "simulated") or "simulated").strip().lower()
    if data_source not in ("simulated", "real"):
        data_source = "simulated"

    start = _coordinate_or_none(
        sim_raw.get("start"),
        "$.sim.start",
        allow_legacy_bare=allow_legacy_bare,
    )
    if start is None and ("start_lat" in sim_raw or "start_lng" in sim_raw):
        start = _coordinate_or_none(
            {"lat": sim_raw.get("start_lat"), "lng": sim_raw.get("start_lng")},
            "$.sim.start",
            allow_legacy_bare=True,
        )
    if start is None:
        start = _coordinate_or_none(
            {"lat": 25.314167, "lng": 110.412778},
            "$.sim.start",
            allow_legacy_bare=True,
        )

    return {
        "coordinate_schema_version": 2,
        "enabled": to_bool("enabled", False),
        "profile": profile,
        "position_source": position_source,
        "data_source": data_source,
        "bypass_pid_wait": to_bool("bypass_pid_wait", True),
        "real_propulsion_enabled": to_bool("real_propulsion_enabled", False),
        "include_lab_data_by_default": to_bool("include_lab_data_by_default", False),
        "sim": {
            "start": _coordinate_payload(start),
            "start_lat": start.gcj02.lat,
            "start_lng": start.gcj02.lng,
            "heading_deg": sim_float("heading_deg", 0.0, 0.0, 360.0),
            "max_speed_mps": sim_float("max_speed_mps", 1.0, 0.0, 20.0),
            "wheel_base_m": sim_float("wheel_base_m", 0.6, 0.05, 10.0),
            "arrival_radius_m": sim_float("arrival_radius_m", 3.0, 0.5, 100.0),
            "sample_dwell_s": sim_float("sample_dwell_s", 3.0, 0.0, 600.0),
        },
        "mission": normalize_lab_mission(raw.get("mission"), allow_legacy_bare=allow_legacy_bare),
        "pollution": normalize_lab_pollution(raw.get("pollution"), allow_legacy_bare=allow_legacy_bare),
        "water_area": normalize_lab_water_area(raw.get("water_area"), allow_legacy_bare=allow_legacy_bare),
    }


def _coordinate_payload(pair):
    payload = pair.as_dict()
    payload["lat"] = pair.gcj02.lat
    payload["lng"] = pair.gcj02.lng
    payload["deprecated_aliases"] = {"lat": "gcj02.lat", "lng": "gcj02.lng"}
    return payload


def _coordinate_runtime_payload(pair):
    payload = pair.as_dict()
    payload["lat"] = pair.wgs84.lat
    payload["lng"] = pair.wgs84.lng
    payload["runtime_crs"] = "wgs84"
    payload["deprecated_aliases"] = {"lat": "wgs84.lat", "lng": "wgs84.lng"}
    return payload


def _coordinate_or_none(raw, path, allow_legacy_bare=True):
    if not isinstance(raw, dict):
        return None
    input_crs = str(raw.get("input_crs", "") or "").strip().lower()
    if input_crs:
        if input_crs not in ("gcj02", "wgs84"):
            raise ModelParseError("unsupported_crs", path + ".input_crs", input_crs)
        if input_crs == "wgs84":
            if "gcj02" in raw or "lat" in raw or "lng" in raw:
                raise ModelParseError(
                    "ambiguous_coordinate",
                    path,
                    "WGS84 input must contain only the labeled wgs84 coordinate",
                )
            wgs84_raw = raw.get("wgs84")
            if not isinstance(wgs84_raw, dict):
                raise ModelParseError("expected_object", path + ".wgs84", type(wgs84_raw).__name__)
            return CoordinatePair.from_wgs84(parse_coordinate(
                wgs84_raw.get("lat"),
                wgs84_raw.get("lng"),
                wgs84_raw.get("alt"),
            ))

        if "wgs84" in raw or "lat" in raw or "lng" in raw:
            raise ModelParseError(
                "ambiguous_coordinate",
                path,
                "GCJ02 input must contain only the labeled gcj02 coordinate",
            )
        gcj02_raw = raw.get("gcj02")
        if not isinstance(gcj02_raw, dict):
            raise ModelParseError("expected_object", path + ".gcj02", type(gcj02_raw).__name__)
        return CoordinatePair.from_gcj02(parse_coordinate(
            gcj02_raw.get("lat"),
            gcj02_raw.get("lng"),
            gcj02_raw.get("alt"),
        ))
    has_wgs84 = "wgs84" in raw
    has_gcj02 = "gcj02" in raw
    if has_wgs84 or has_gcj02:
        if not has_wgs84 or not has_gcj02:
            raise ModelParseError("missing_crs", path, "both wgs84 and gcj02 are required")
        if raw.get("coordinate_schema_version", 2) != 2:
            raise ModelParseError("unsupported_schema", path + ".coordinate_schema_version", str(raw.get("coordinate_schema_version")))
        ref = CoordinatePairRef.from_dict({"wgs84": raw.get("wgs84"), "gcj02": raw.get("gcj02")}, path)
        return CoordinatePair(
            2,
            Coordinate(ref.wgs84.lat, ref.wgs84.lng, ref.wgs84.alt),
            Coordinate(ref.gcj02.lat, ref.gcj02.lng, ref.gcj02.alt),
        )
    if "lat" not in raw and "lng" not in raw:
        return None
    if not allow_legacy_bare:
        raise ModelParseError("ambiguous_coordinate", path, "bare lat/lng has no CRS")
    return CoordinatePair.from_gcj02(parse_coordinate(raw.get("lat"), raw.get("lng"), raw.get("alt")))


def _runtime_coordinate_or_none(raw, path):
    pair = _coordinate_or_none(raw, path, allow_legacy_bare=False)
    if pair is None:
        return None
    return _coordinate_runtime_payload(pair)


def _lab_runtime_mission(mission):
    raw = mission if isinstance(mission, dict) else {}
    runtime_waypoints = []
    for index, waypoint in enumerate(raw.get("waypoints", []) or []):
        runtime = _runtime_coordinate_or_none(waypoint, "$.mission.waypoints[%d]" % index)
        if runtime is None:
            continue
        if isinstance(waypoint, dict) and waypoint.get("seq") is not None:
            runtime["seq"] = waypoint.get("seq")
        else:
            runtime["seq"] = len(runtime_waypoints)
        runtime_waypoints.append(runtime)
    center = _runtime_coordinate_or_none(raw.get("center"), "$.mission.center") if raw.get("center") else None
    return {"waypoints": runtime_waypoints, "center": center}


def _lab_runtime_config(lab_config):
    runtime = copy.deepcopy(lab_config if isinstance(lab_config, dict) else {})
    sim = dict(runtime.get("sim", {}) if isinstance(runtime.get("sim", {}), dict) else {})
    start = _runtime_coordinate_or_none(sim.get("start"), "$.sim.start")
    if start is not None:
        sim["start"] = start
        sim["start_lat"] = start["lat"]
        sim["start_lng"] = start["lng"]
        sim["runtime_crs"] = "wgs84"
    runtime["sim"] = sim
    runtime["mission"] = _lab_runtime_mission(runtime.get("mission", {}))
    runtime["runtime_crs"] = "wgs84"
    return runtime


def normalize_lab_mission(config, allow_legacy_bare=True):
    """规范实验虚拟航线: waypoints 列表 + 自动计算的 center(航线包络中心)。"""
    raw = config if isinstance(config, dict) else {}
    waypoints = []
    for i, wp in enumerate(raw.get("waypoints", []) or []):
        coord = _coordinate_or_none(wp, "$.mission.waypoints[%d]" % i, allow_legacy_bare=allow_legacy_bare)
        if coord is None:
            continue
        payload = _coordinate_payload(coord)
        payload["seq"] = i
        waypoints.append(payload)
    center = _coordinate_or_none(raw.get("center"), "$.mission.center", allow_legacy_bare=allow_legacy_bare)
    if center is None and waypoints:
        center = CoordinatePair.from_gcj02(parse_coordinate(
            sum(w["gcj02"]["lat"] for w in waypoints) / len(waypoints),
            sum(w["gcj02"]["lng"] for w in waypoints) / len(waypoints),
        ))
    return {"waypoints": waypoints, "center": _coordinate_payload(center) if center else None}


def normalize_lab_pollution(config, allow_legacy_bare=True):
    """规范模拟污染源: 模式 center(航线中心)/manual(手动放置) + 强度/半径。"""
    raw = config if isinstance(config, dict) else {}
    mode = str(raw.get("mode", "center") or "center").strip().lower()
    if mode not in ("center", "manual"):
        mode = "center"

    def fnum(name, default, lo, hi):
        v = _to_float_or_none(raw.get(name, default))
        if v is None:
            v = default
        return max(lo, min(hi, v))

    value_min = fnum("value_min", 0.0, 0.0, float("inf"))
    value_max = _to_float_or_none(raw.get("value_max", 1.0))
    if value_max is None:
        value_max = 1.0
    if value_max <= value_min:
        value_max = value_min + 0.000001

    source = _coordinate_or_none(raw.get("source"), "$.pollution.source", allow_legacy_bare=allow_legacy_bare)

    return {
        "mode": mode,
        "source": _coordinate_payload(source) if source else None,
        "strength": fnum("strength", 0.8, 0.0, 1.0),
        "radius_m": fnum("radius_m", 150.0, 1.0, 100000.0),
        "reference_voltage": fnum("reference_voltage", 3.0, 0.1, 10.0),
        "value_min": value_min,
        "value_max": value_max,
    }


def normalize_lab_water_area(config, allow_legacy_bare=True):
    raw = config if isinstance(config, dict) else {}
    polygon = []
    for index, point in enumerate(raw.get("polygon", []) or []):
        coord = _coordinate_or_none(point, "$.water_area.polygon[%d]" % index, allow_legacy_bare=allow_legacy_bare)
        if coord is not None:
            polygon.append(_coordinate_payload(coord))
    enabled = raw.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    return {"enabled": bool(enabled), "polygon": polygon}


def _auto_scan_coordinate(raw, path, request_input_crs=None):
    if not isinstance(raw, dict):
        raise ModelParseError("expected_object", path, type(raw).__name__)
    input_crs = str(raw.get("input_crs", request_input_crs or "") or "").strip().lower()
    if input_crs == "gcj02" and "wgs84" not in raw and "gcj02" not in raw:
        return CoordinatePair.from_gcj02(parse_coordinate(raw.get("lat"), raw.get("lng"), raw.get("alt")))
    if input_crs and input_crs != "gcj02":
        raise ModelParseError("unsupported_crs", path + ".input_crs", input_crs)
    coord = _coordinate_or_none(raw, path, allow_legacy_bare=False)
    if coord is None:
        raise ModelParseError("missing_coordinate", path, "coordinate point is required")
    return coord


def _auto_scan_polygon(data):
    raw_polygon = data.get("polygon")
    if not isinstance(raw_polygon, list):
        raise ModelParseError("expected_array", "$.polygon", type(raw_polygon).__name__)
    request_input_crs = data.get("input_crs")
    polygon = [
        _auto_scan_coordinate(point, "$.polygon[%d]" % index, request_input_crs)
        for index, point in enumerate(raw_polygon)
    ]
    if len(polygon) < 3:
        raise ModelParseError("invalid_polygon", "$.polygon", "at least three vertices are required")
    return polygon


def _auto_scan_number(data, name, default):
    value = data.get(name, default)
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ModelParseError("invalid_parameters", "$.'%s'" % name, "must be numeric") from exc
    if not math.isfinite(parsed):
        raise ModelParseError("invalid_parameters", "$.'%s'" % name, "must be finite")
    return parsed


def _auto_scan_max_waypoints(data):
    value = data.get("max_waypoints", 500)
    if isinstance(value, bool):
        raise ModelParseError("invalid_parameters", "$.max_waypoints", "must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ModelParseError("invalid_parameters", "$.max_waypoints", "must be an integer") from exc
    if parsed < 2 or parsed > MAX_AUTO_SCAN_WAYPOINTS:
        raise ModelParseError(
            "invalid_parameters",
            "$.max_waypoints",
            "must be between 2 and %d" % MAX_AUTO_SCAN_WAYPOINTS,
        )
    return parsed


def _auto_scan_snapshot_hash(polygon):
    snapshot = [
        {"lat": round(point.wgs84.lat, 9), "lng": round(point.wgs84.lng, 9)}
        for point in polygon
    ]
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _auto_scan_route_waypoints(route):
    waypoints = []
    for index, point in enumerate(route):
        payload = CoordinatePair.from_wgs84(parse_coordinate(point["lat"], point["lng"])).as_dict()
        payload["seq"] = index
        waypoints.append(payload)
    return waypoints


def build_auto_scan_route_response(data):
    polygon = _auto_scan_polygon(data)
    heading_deg = _auto_scan_number(data, "heading_deg", data.get("angle_deg", data.get("scan_angle_deg", 0.0)))
    strip_spacing_m = _auto_scan_number(data, "strip_spacing_m", data.get("strip_spacing", 10.0))
    inward_margin_m = _auto_scan_number(data, "inward_margin_m", data.get("margin_m", 0.0))
    max_waypoints = _auto_scan_max_waypoints(data)
    wgs_polygon = tuple({"lat": point.wgs84.lat, "lng": point.wgs84.lng} for point in polygon)
    try:
        route = plan_coverage_route(
            wgs_polygon,
            heading_deg=heading_deg,
            strip_spacing_m=strip_spacing_m,
            inward_margin_m=inward_margin_m,
            max_waypoints=max_waypoints,
        )
    except RoutePlannerError as exc:
        raise ModelParseError(exc.code, "$.route", exc.detail) from exc
    route_waypoints = _auto_scan_route_waypoints(route)
    return {
        "route_waypoints": route_waypoints,
        "water_snapshot_hash": _auto_scan_snapshot_hash(polygon),
        "waypoint_count": len(route_waypoints),
        "preview": _bool_or_default(data.get("preview", False), False),
        "parameters": {
            "heading_deg": heading_deg,
            "strip_spacing_m": strip_spacing_m,
            "inward_margin_m": inward_margin_m,
            "max_waypoints": max_waypoints,
        },
    }


def _coordinate_error_response(error):
    code = getattr(error, "code", "invalid_coordinate")
    path = getattr(error, "path", getattr(error, "field", "coordinate"))
    detail = getattr(error, "detail", getattr(error, "reason", str(error)))
    return {
        "success": False,
        "message": str(error),
        "error": {"code": code, "path": path, "detail": detail},
    }


def normalize_sampling_config(config):
    raw = config if isinstance(config, dict) else {}
    sample_timeout_s = _to_float_or_none(raw.get("sample_timeout_s", 0.0))
    if sample_timeout_s is None:
        sample_timeout_s = 0.0
    return {"sample_timeout_s": int(max(0, min(MAX_SAMPLE_TIMEOUT_S, sample_timeout_s)))}


def _point_in_polygon(lat, lng, polygon):
    inside = False
    count = len(polygon)
    previous = polygon[-1]
    for current in polygon:
        curr_lat = current["lat"]
        curr_lng = current["lng"]
        prev_lat = previous["lat"]
        prev_lng = previous["lng"]
        cross = (lng - curr_lng) * (prev_lat - curr_lat) - (lat - curr_lat) * (prev_lng - curr_lng)
        if abs(cross) < 1e-12:
            within_lat = min(curr_lat, prev_lat) - 1e-12 <= lat <= max(curr_lat, prev_lat) + 1e-12
            within_lng = min(curr_lng, prev_lng) - 1e-12 <= lng <= max(curr_lng, prev_lng) + 1e-12
            if within_lat and within_lng:
                return True
        if (curr_lat > lat) != (prev_lat > lat):
            crossing_lng = (prev_lng - curr_lng) * (lat - curr_lat) / (prev_lat - curr_lat) + curr_lng
            if lng <= crossing_lng:
                inside = not inside
        previous = current
    return inside if count >= 3 else False


def normalize_pollution_metric_config(config):
    raw = config if isinstance(config, dict) else {}
    enabled = _bool_or_default(raw.get("enabled", False), False)
    slope = _to_float_or_none(raw.get("slope", 1.0))
    intercept = _to_float_or_none(raw.get("intercept", 0.0))
    if slope is None:
        slope = 1.0
    if intercept is None:
        intercept = 0.0
    unit = _text_or_default(raw.get("unit", "mg/L"), "mg/L", 32)
    display_name = _text_or_default(raw.get("display_name", "浓度"), "浓度", 64)
    pollutant_name = _text_or_default(raw.get("pollutant_name", display_name), display_name, 64)
    method_name = _text_or_default(raw.get("method_name", "吸光度线性工作曲线"), "吸光度线性工作曲线", 64)
    calibration_id = _text_or_default(raw.get("calibration_id", ""), "", 96)
    calibrated_at = _text_or_default(raw.get("calibrated_at", ""), "", 64)
    return {
        "enabled": enabled,
        "slope": slope,
        "intercept": intercept,
        "unit": unit,
        "display_name": display_name,
        "pollutant_name": pollutant_name,
        "method_name": method_name,
        "wavelength_nm": _to_float_or_none(raw.get("wavelength_nm")),
        "calibration_id": calibration_id,
        "calibrated_at": calibrated_at,
        "min_valid": _to_float_or_none(raw.get("min_valid")),
        "max_valid": _to_float_or_none(raw.get("max_valid")),
        "lod": _to_float_or_none(raw.get("lod")),
        "loq": _to_float_or_none(raw.get("loq")),
        "clamp_negative": _bool_or_default(raw.get("clamp_negative", False), False),
    }


def normalize_mapping_profile_config(config):
    raw = config if isinstance(config, dict) else {}

    def fnum(name):
        value = _to_float_or_none(raw.get(name, DEFAULT_MAPPING_PROFILE[name]))
        if value is None:
            value = DEFAULT_MAPPING_PROFILE[name]
        return max(0.0, value)

    min_speed = fnum("survey_min_speed_mps")
    max_speed = fnum("survey_max_speed_mps")
    if max_speed > 0.0 and max_speed < min_speed:
        max_speed = min_speed

    tail_rpm = fnum("survey_tail_flush_rpm")
    if tail_rpm > 0.0:
        tail_rpm = max(0.1, min(20.0, tail_rpm))
    else:
        tail_rpm = 0.0

    return {
        "survey_min_distance_m": fnum("survey_min_distance_m"),
        "survey_min_speed_mps": min_speed,
        "survey_max_speed_mps": max_speed,
        "survey_max_position_age_s": fnum("survey_max_position_age_s"),
        "survey_continuous_mode": _bool_or_default(
            raw.get("survey_continuous_mode", DEFAULT_MAPPING_PROFILE["survey_continuous_mode"]),
            DEFAULT_MAPPING_PROFILE["survey_continuous_mode"],
        ),
        "survey_reaction_lag_s": min(600.0, fnum("survey_reaction_lag_s")),
        "survey_tail_flush_margin_s": min(120.0, fnum("survey_tail_flush_margin_s")),
        "survey_tail_flush_rpm": tail_rpm,
    }


def resolve_pollution_metric(voltage, absorbance, metric_config=None):
    absorbance_value = _to_float_or_none(absorbance)
    voltage_value = _to_float_or_none(voltage)
    cfg = normalize_pollution_metric_config(metric_config or {})
    concentration = None
    metric_used = "absorbance"
    if cfg["enabled"] and absorbance_value is not None:
        concentration = cfg["slope"] * absorbance_value + cfg["intercept"]
        if cfg["clamp_negative"] and concentration < 0.0:
            concentration = 0.0
        if math.isfinite(concentration):
            metric_used = "concentration"
        else:
            concentration = None
    return {
        "voltage": voltage_value,
        "absorbance": absorbance_value,
        "concentration": concentration,
        "concentration_unit": cfg["unit"],
        "concentration_display_name": cfg["display_name"],
        "pollutant_name": cfg["pollutant_name"],
        "method_name": cfg["method_name"],
        "wavelength_nm": cfg["wavelength_nm"],
        "calibration_id": cfg["calibration_id"],
        "calibrated_at": cfg["calibrated_at"],
        "min_valid": cfg["min_valid"],
        "max_valid": cfg["max_valid"],
        "lod": cfg["lod"],
        "loq": cfg["loq"],
        "clamp_negative": cfg["clamp_negative"],
        "metric_used": metric_used,
    }


def _metric_config_snapshot(metric_config=None):
    cfg = normalize_pollution_metric_config(metric_config or {})
    return {
        "enabled": cfg["enabled"],
        "slope": cfg["slope"],
        "intercept": cfg["intercept"],
        "unit": cfg["unit"],
        "display_name": cfg["display_name"],
        "pollutant_name": cfg["pollutant_name"],
        "method_name": cfg["method_name"],
        "wavelength_nm": cfg["wavelength_nm"],
        "calibration_id": cfg["calibration_id"],
        "calibrated_at": cfg["calibrated_at"],
        "min_valid": cfg["min_valid"],
        "max_valid": cfg["max_valid"],
        "lod": cfg["lod"],
        "loq": cfg["loq"],
        "clamp_negative": cfg["clamp_negative"],
    }


def _detector_health_summary(system_health=None):
    if not isinstance(system_health, dict):
        return None
    for key in ("detector", "health"):
        section = system_health.get(key)
        if isinstance(section, dict):
            summary = section.get("summary") or section.get("level") or section.get("status")
            if summary is not None:
                return str(summary)
    summary = (
        system_health.get("detector_health_summary")
        or system_health.get("summary")
        or system_health.get("status")
    )
    return str(summary) if summary is not None else None


def _position_with_age(position=None, now=None):
    if not isinstance(position, dict):
        return None
    result = copy.deepcopy(position)
    received_at = _to_float_or_none(result.get("received_at"))
    if received_at is not None and not result.get('frozen_at_start'):
        current_time = time.time() if now is None else now
        age_s = max(0.0, current_time - received_at)
        result["position_age_s"] = age_s
        if age_s > POSITION_STALE_AFTER_S:
            result["gps_valid"] = False
    return result


def build_sample_quality(
    spectrometer_raw=None,
    position=None,
    metric_config=None,
    system_health=None,
    quality=None,
):
    raw = spectrometer_raw if isinstance(spectrometer_raw, dict) else {}
    pos = position if isinstance(position, dict) else {}
    overrides = quality if isinstance(quality, dict) else {}

    def pick(name, value):
        return overrides.get(name, value)

    position_source = str(pos.get("position_source") or ("real" if pos else "none"))
    gps_valid = bool(pos.get("wgs84")) and position_source == "real" and not bool(pos.get("lab_mode", False))
    if "gps_valid" in pos:
        gps_valid = gps_valid and bool(pos.get("gps_valid"))
    gps_fix_type = pos.get("gps_fix_type")
    try:
        gps_fix_type = int(gps_fix_type) if gps_fix_type is not None else None
    except (TypeError, ValueError):
        gps_fix_type = None

    return {
        "spectrometer_valid": _bool_or_default(pick("spectrometer_valid", raw.get("valid")), False),
        "baseline_set": _bool_or_default(pick("baseline_set", raw.get("baseline_set")), False),
        "baseline_voltage": _to_float_or_none(pick("baseline_voltage", raw.get("baseline_voltage"))),
        "reference_voltage": _to_float_or_none(pick("reference_voltage", raw.get("reference_voltage"))),
        "gps_valid": bool(pick("gps_valid", gps_valid)),
        "position_source": str(pick("position_source", position_source)),
        "gps_fix_type": pick("gps_fix_type", gps_fix_type),
        "hdop": _to_float_or_none(pick("hdop", pos.get("hdop"))),
        "speed_mps": _to_float_or_none(pick("speed_mps", pos.get("speed_mps"))),
        "detector_health_summary": pick("detector_health_summary", _detector_health_summary(system_health)),
        "metric_config_snapshot": _metric_config_snapshot(metric_config),
    }


def _extract_metric_value(point, metric):
    metric = (metric or "auto").strip().lower()
    if metric == "auto":
        metric = point.get("metric_used") or ("concentration" if point.get("concentration") is not None else "absorbance")
    if metric == "concentration":
        value = point.get("concentration")
        if value is None:
            value = point.get("absorbance")
    elif metric == "voltage":
        value = point.get("voltage")
    else:
        value = point.get("absorbance")
    return _to_float_or_none(value)


def _point_coord_for_summary(point):
    if not isinstance(point, dict):
        return None
    for key in ("gcj02", "wgs84"):
        coord = point.get(key)
        if not isinstance(coord, dict):
            continue
        lat = _to_float_or_none(coord.get("lat"))
        lng = _to_float_or_none(coord.get("lng"))
        if lat is not None and lng is not None:
            return {"lat": lat, "lng": lng}
    return None


def _point_metric_config_for_summary(point):
    if not isinstance(point, dict):
        return {}
    quality = point.get("quality")
    if isinstance(quality, dict):
        snapshot = quality.get("metric_config_snapshot")
        if isinstance(snapshot, dict):
            return snapshot
    return point


def _first_text_value(*values):
    for value in values:
        if value is not None and str(value) != "":
            return str(value)
    return None


def _mission_has_only_lab_sim_sampling_points(mission_data):
    data = mission_data if isinstance(mission_data, dict) else {}
    points = [point for point in data.get("data_points", []) or [] if isinstance(point, dict)]
    if not points:
        return False
    return all(
        bool(point.get("lab_mode")) and point.get("method_name") == "lab_sim_sampling_event"
        for point in points
    )


def _include_lab_from_request(mission_data, raw_value):
    value = "" if raw_value is None else str(raw_value).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return _mission_has_only_lab_sim_sampling_points(mission_data)


def _point_summary_surface_reason(point, include_lab=False):
    if not isinstance(point, dict):
        return "invalid_point"
    if point.get("lab_mode") and not include_lab:
        return "lab_excluded"
    if _point_coord_for_summary(point) is None:
        return "missing_gps"

    quality = point.get("quality")
    quality = quality if isinstance(quality, dict) else {}
    if quality.get("spectrometer_valid") is False:
        return "spectrometer_invalid"
    if quality.get("gps_valid") is False:
        return "gps_invalid"

    raw_value = point.get("concentration")
    metric_name = "concentration"
    if raw_value is None:
        raw_value = point.get("absorbance")
        metric_name = "absorbance"
    value = _to_float_or_none(raw_value)
    if value is None:
        if raw_value is not None:
            try:
                raw_float = float(raw_value)
            except (TypeError, ValueError):
                raw_float = None
            if raw_float is not None and not math.isfinite(raw_float):
                return "non_finite_metric"
        return "missing_metric"

    if metric_name == "concentration":
        cfg = _point_metric_config_for_summary(point)
        min_valid = _to_float_or_none(cfg.get("min_valid"))
        max_valid = _to_float_or_none(cfg.get("max_valid"))
        if min_valid is not None and value < min_valid:
            return "below_min_valid"
        if max_valid is not None and value > max_valid:
            return "above_max_valid"
    return ""


def build_mission_summary(mission_data):
    data = mission_data if isinstance(mission_data, dict) else {}
    points = data.get("data_points", [])
    points = points if isinstance(points, list) else []
    include_lab = _mission_has_only_lab_sim_sampling_points(data)
    excluded_reasons = {}
    concentration_values = []
    valid_surface_point_count = 0
    pollutant_name = None
    unit = None
    calibration_id = None

    def count(reason):
        excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1

    for point in points:
        point = point if isinstance(point, dict) else {}
        cfg = _point_metric_config_for_summary(point)
        pollutant_name = pollutant_name or _first_text_value(
            point.get("pollutant_name"),
            cfg.get("pollutant_name"),
            point.get("concentration_display_name"),
            cfg.get("display_name"),
        )
        unit = unit or _first_text_value(point.get("concentration_unit"), cfg.get("unit"))
        calibration_id = calibration_id or _first_text_value(point.get("calibration_id"), cfg.get("calibration_id"))

        concentration = _to_float_or_none(point.get("concentration"))
        if concentration is not None:
            concentration_values.append(concentration)

        reason = _point_summary_surface_reason(point, include_lab=include_lab)
        if reason:
            count(reason)
        else:
            valid_surface_point_count += 1

    excluded_count = sum(excluded_reasons.values())
    quality_summary = {
        "total_points": len(points),
        "valid_surface_point_count": valid_surface_point_count,
        "excluded_count": excluded_count,
        "excluded_reasons": excluded_reasons,
    }
    return {
        "point_count": len(points),
        "valid_surface_point_count": valid_surface_point_count,
        "pollutant_name": pollutant_name,
        "unit": unit,
        "calibration_id": calibration_id,
        "concentration_min": min(concentration_values) if concentration_values else None,
        "concentration_max": max(concentration_values) if concentration_values else None,
        "surface_ready": valid_surface_point_count >= 3,
        "quality_summary": quality_summary,
    }


class CalibrationManager(object):
    """零点校准管理器"""
    def __init__(self, file_path=CALIBRATION_FILE):
        self.file_path = file_path
        self.offsets = {"X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0}
        self.configured_axes = set()
        self.load()

    def load(self):
        if os.path.exists(self.file_path):
            try:
                with open(self.file_path, 'r') as f:
                    data = json.load(f)
                    offsets = calibrated_offsets(data)
                    self.offsets.update(offsets)
                    self.configured_axes = set(offsets)
            except Exception as e:
                print(f"Error loading calibration: {e}")

    def save(self):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                    dir=os.path.dirname(self.file_path), delete=False) as handle:
                temporary = handle.name
                json.dump({'offsets': self.offsets,
                           'configured_axes': sorted(self.configured_axes)}, handle, indent=2)
            os.replace(temporary, self.file_path)
            return True
        except Exception as e:
            print(f"Error saving calibration: {e}")
            return False
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def update_offsets(self, offsets):
        validated = calibrated_offsets({'offsets': offsets, 'configured_axes': list(offsets)})
        previous, configured = dict(self.offsets), set(self.configured_axes)
        self.offsets.update(validated)
        self.configured_axes.update(validated)
        if self.save():
            return True
        self.offsets, self.configured_axes = previous, configured
        return False

    def set_zero(self, axis, raw_angle):
        """设置当前角度为零点 (Offset = Raw)"""
        if axis in self.offsets:
            return self.update_offsets({axis: raw_angle})

    def reset(self, axis=None):
        previous, configured = dict(self.offsets), set(self.configured_axes)
        if axis:
            if axis in self.offsets:
                self.offsets[axis] = 0.0
                self.configured_axes.discard(axis)
        else:
            self.offsets = {"X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0}
            self.configured_axes.clear()
        if self.save():
            return True
        self.offsets, self.configured_axes = previous, configured
        return False

    def get_corrected_angle(self, axis, raw_angle):
        """获取校准后的角度"""
        return relative_angles({axis: raw_angle},
            {key: self.offsets[key] for key in self.configured_axes}).get(axis)

class MissionDataManager(object):
    """任务数据管理器。"""

    def __init__(self, data_dir=DATA_DIR, cache_capacity=4, cache_max_bytes=128 * 1024 * 1024):
        self.data_dir = os.path.abspath(os.path.expanduser(data_dir))
        self.current_mission_file = None
        self.current_mission_data = []
        self._write_lock = threading.RLock()
        self._mission_list_lock = threading.Lock()
        self._mission_list_cache = None
        self._mission_cache = OrderedDict()
        self._mission_files = {}
        self._cache_capacity = max(1, int(cache_capacity))
        # File bytes are a proxy, not the decoded Python heap size.
        self._cache_max_bytes = max(0, int(cache_max_bytes))
        self._ensure_dir()
        self._mission_list_path = os.path.join(self.data_dir, ".mission-list-v1.json")
        try:
            with open(self._mission_list_path, "r", encoding="utf-8") as index_file:
                index = json.load(index_file)
        except (OSError, ValueError):
            index = {}
        self._mission_list_index = index if isinstance(index, dict) else {}
        self._recover_incomplete_missions()

    def _ensure_dir(self):
        if not os.path.exists(self.data_dir):
            os.makedirs(self.data_dir)

    @staticmethod
    def _atomic_write_json(path, data):
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            prefix=".%s." % os.path.basename(path),
            suffix=".tmp",
            dir=directory,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file_obj:
                json.dump(data, file_obj, ensure_ascii=False, indent=2)
                file_obj.flush()
                os.fsync(file_obj.fileno())
            os.replace(temp_path, path)
            if os.name == "posix":
                try:
                    directory_fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    @staticmethod
    def _has_closed_mission_header(file_obj):
        # Files written by this manager put end_time before the large arrays.
        header = file_obj.read(4096).lstrip()
        if not header.startswith("{"):
            return False
        field_text = header[1:].lstrip()
        decoder = json.JSONDecoder()
        try:
            while field_text.startswith('"'):
                field, end = decoder.raw_decode(field_text)
                rest = field_text[end:].lstrip()
                if not rest.startswith(":"):
                    break
                value_text = rest[1:].lstrip()
                if value_text.startswith(("[", "{")):
                    break
                value, end = decoder.raw_decode(value_text)
                rest = value_text[end:].lstrip()
                if field == "end_time" and rest.startswith((",", "}")):
                    return value is not None
                if not rest.startswith(","):
                    break
                field_text = rest[1:].lstrip()
        except ValueError:
            pass
        return False

    def _recover_incomplete_missions(self):
        recovered_at = datetime.now().isoformat()
        for filename in os.listdir(self.data_dir):
            if mission_file_id(filename) is None:
                continue
            path = os.path.join(self.data_dir, filename)
            try:
                with open(path, "r", encoding="utf-8") as file_obj:
                    if self._has_closed_mission_header(file_obj):
                        continue
                    file_obj.seek(0)
                    data = json.load(file_obj)
                if not isinstance(data, dict) or data.get("end_time") is not None:
                    continue
                state = str(data.get("state", "running") or "running").lower()
                if state not in ("running", "open"):
                    continue
                data["state"] = "interrupted"
                data["end_time"] = recovered_at
                data["recovered_at"] = recovered_at
                data["interruption_reason"] = "web_server_restarted"
                self._atomic_write_json(path, data)
            except (OSError, ValueError, TypeError):
                continue

    def start_mission(self, mission_name="", file_stem=None):
        """开始新任务记录。"""
        with self._write_lock:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            if file_stem:
                if '/' in file_stem or '\\' in file_stem or os.path.basename(file_stem) != file_stem:
                    raise ValueError('采样文件名称无效')
                timestamp = mission_file_id(file_stem + '.json')
                if not timestamp:
                    raise ValueError('采样文件名称无效')
            filename = file_stem + '.json' if file_stem else f"mission_{timestamp}.json"
            if os.path.exists(os.path.join(self.data_dir, filename)):
                raise FileExistsError('采样文件已存在，请重新启动采样')
            self.current_mission_file = os.path.join(self.data_dir, filename)
            self._mission_files[timestamp] = filename
            self.current_mission_data = {
                "mission_id": timestamp,
                "file_stem": file_stem,
                "name": mission_name or f"Mission {timestamp}",
                "state": "running",
                "start_time": datetime.now().isoformat(),
                "end_time": None,
                "track_points": [],
                "route_waypoints": [],
                "sampling_events": [],
                "data_points": []
            }
            self._save_current()
            return filename

    def is_recording(self):
        """是否正在记录任务数据。"""
        return bool(self.current_mission_file)

    def stop_mission(self):
        """停止任务记录。"""
        with self._write_lock:
            if self.current_mission_file:
                self.current_mission_data["state"] = "completed"
                self.current_mission_data["end_time"] = datetime.now().isoformat()
                self._save_current()
                self.current_mission_file = None
                self.current_mission_data = []

    def set_route_waypoints(self, waypoints):
        """缓存当前任务航线航点。"""
        if self.current_mission_file and isinstance(self.current_mission_data, dict):
            self.current_mission_data["route_waypoints"] = list(waypoints or [])
            self._save_current()

    def add_track_point(self, position):
        """添加轨迹点。"""
        if self.current_mission_file and isinstance(self.current_mission_data, dict) and position:
            points = self.current_mission_data.setdefault("track_points", [])
            points.append(position)
            if len(points) > MAX_LIVE_TRACK_POINTS:
                self.current_mission_data["track_points"] = points[-MAX_LIVE_TRACK_POINTS:]
            if len(points) % 10 == 0:
                self._save_current()

    def add_data_point(
        self,
        voltage,
        absorbance=0.0,
        position=None,
        waypoint_seq=None,
        step_index=None,
        loop_index=None,
        sample_id=None,
        spectrometer_raw=None,
        pollution_metric=None,
        position_source=None,
        lab_mode=False,
        quality=None,
        system_health=None,
        mission_status=None,
        route_snapshot_id=None,
        route_source=None,
    ):
        """添加数据点（含电压、吸光度、地理位置和污染指标）。"""
        if self.current_mission_file:
            metric = resolve_pollution_metric(voltage, absorbance, pollution_metric)
            position_payload = _position_with_age(position)
            point = {
                "timestamp": datetime.now().isoformat(),
                "voltage": metric["voltage"],
                "absorbance": metric["absorbance"],
                "concentration": metric["concentration"],
                "concentration_unit": metric["concentration_unit"],
                "concentration_display_name": metric["concentration_display_name"],
                "pollutant_name": metric["pollutant_name"],
                "method_name": metric["method_name"],
                "wavelength_nm": metric["wavelength_nm"],
                "calibration_id": metric["calibration_id"],
                "calibrated_at": metric["calibrated_at"],
                "min_valid": metric["min_valid"],
                "max_valid": metric["max_valid"],
                "lod": metric["lod"],
                "loq": metric["loq"],
                "clamp_negative": metric["clamp_negative"],
                "metric_used": metric["metric_used"],
                "quality": build_sample_quality(
                    spectrometer_raw=spectrometer_raw,
                    position=position_payload,
                    metric_config=pollution_metric,
                    system_health=system_health,
                    quality=quality,
                ),
            }
            if position_payload:
                point.update(position_payload)
            if "position_source" not in point:
                point["position_source"] = str(position_source or ("real" if position_payload else "none"))
            if "lab_mode" not in point:
                point["lab_mode"] = bool(lab_mode)
            if mission_status is not None:
                point["mission_status"] = str(mission_status)
            if route_snapshot_id is not None:
                point["route_snapshot_id"] = str(route_snapshot_id)
            if route_source is not None:
                point["route_source"] = str(route_source)
            if waypoint_seq is not None:
                try:
                    point["waypoint_seq"] = int(waypoint_seq)
                except (TypeError, ValueError):
                    point["waypoint_seq"] = waypoint_seq
            if step_index is not None:
                try:
                    point["step_index"] = int(step_index)
                except (TypeError, ValueError):
                    point["step_index"] = step_index
            if loop_index is not None:
                try:
                    point["loop_index"] = int(loop_index)
                except (TypeError, ValueError):
                    point["loop_index"] = loop_index
            if sample_id is not None:
                point["sample_id"] = sample_id
            if spectrometer_raw is not None:
                point["raw"] = spectrometer_raw
            self.current_mission_data["data_points"].append(point)
            # 摘要点仅供地图和前端趋势展示。原始分光帧由独立存储层高频落盘，
            # 不能被每个实验模式摘要点的全量任务 JSON 写入阻塞。
            if len(self.current_mission_data["data_points"]) % MISSION_DATA_POINT_CHECKPOINT_INTERVAL == 0:
                self._save_current()

    @staticmethod
    def _mean_event_droplet_value(droplets, key):
        values = []
        for droplet in droplets:
            if not isinstance(droplet, dict):
                continue
            value = _to_float_or_none(droplet.get(key))
            if value is not None:
                values.append(value)
        if not values:
            return 0.0
        return sum(values) / len(values)

    @classmethod
    def _sampling_event_data_point(cls, event_payload):
        event_id = str(event_payload.get("event_id", ""))
        droplets = [
            droplet for droplet in event_payload.get("droplets", [])
            if isinstance(droplet, dict)
        ]
        valid_droplets = [droplet for droplet in droplets if bool(droplet.get("valid", False))]
        aggregate_droplets = valid_droplets or droplets
        position = event_payload.get("position", {})
        position = position if isinstance(position, dict) else {}
        route_ref = event_payload.get("route_ref", {})
        route_ref = route_ref if isinstance(route_ref, dict) else {}
        quality_flags = event_payload.get("quality_flags", [])
        quality_flags = quality_flags if isinstance(quality_flags, list) else []
        point = {
            "timestamp": datetime.now().isoformat(),
            "voltage": cls._mean_event_droplet_value(aggregate_droplets, "voltage"),
            "absorbance": cls._mean_event_droplet_value(aggregate_droplets, "absorbance"),
            "concentration": _to_float_or_none(event_payload.get("mean")),
            "concentration_unit": "",
            "concentration_display_name": str(event_payload.get("analyte_id", "")),
            "pollutant_name": str(event_payload.get("analyte_id", "")),
            "method_name": "lab_sim_sampling_event",
            "metric_used": "sampling_event_mean",
            "position_source": "lab_sim",
            "lab_mode": True,
            "sample_id": (event_payload.get('sample_record') or {}).get('sample_id', event_id),
            "sample_event_id": event_id,
            "sample_event_mode": str(event_payload.get("mode", "")),
            "route_ref": dict(route_ref),
            "droplet_count": len(droplets),
            "valid_count": int(event_payload.get("valid_count", 0) or 0),
            "quality_flags": list(quality_flags),
            "quality": {
                "spectrometer_valid": bool(event_payload.get("valid_count", 0)),
                "gps_valid": bool(position.get("wgs84")),
                "position_source": "lab_sim",
                "quality_flags": list(quality_flags),
            },
        }
        if isinstance(position.get("wgs84"), dict):
            point["wgs84"] = dict(position["wgs84"])
        if isinstance(position.get("gcj02"), dict):
            point["gcj02"] = dict(position["gcj02"])
        if route_ref.get("waypoint_index") is not None:
            point["waypoint_seq"] = route_ref.get("waypoint_index")
        return point

    def add_sampling_event(self, sampling_event):
        if not self.current_mission_file or not isinstance(self.current_mission_data, dict):
            return None
        if isinstance(sampling_event, SamplingEvent):
            event = sampling_event
        else:
            event = SamplingEvent.from_dict(sampling_event)
        event_payload = event.to_dict()
        if isinstance(sampling_event, dict) and isinstance(sampling_event.get('sample_record'), dict):
            event_payload['sample_record'] = copy.deepcopy(sampling_event['sample_record'])
        self.current_mission_data.setdefault("sampling_events", []).append(event_payload)
        self.current_mission_data.setdefault("data_points", []).append(
            self._sampling_event_data_point(event_payload)
        )
        self._save_current()
        return event_payload

    def save_current(self):
        self._save_current()

    def _save_current(self):
        """保存当前任务数据到文件。"""
        with self._write_lock:
            if self.current_mission_file:
                self._atomic_write_json(self.current_mission_file, self.current_mission_data)

    @staticmethod
    def _with_summary(data):
        if not isinstance(data, dict):
            return data
        result = dict(data)
        result.setdefault("state", "completed" if result.get("end_time") else "interrupted")
        result["summary"] = build_mission_summary(result)
        return result

    def _mission_list_fingerprint(self):
        """返回任务文件版本，用于列表缓存失效判断。"""
        if not os.path.isdir(self.data_dir):
            return None
        try:
            entries = []
            files = {}
            for name in os.listdir(self.data_dir):
                mission_id = mission_file_id(name)
                if mission_id is None:
                    continue
                files[mission_id] = name
                stat = os.stat(os.path.join(self.data_dir, name))
                entries.append((name, stat.st_mtime_ns, stat.st_size, stat.st_ino))
            self._mission_files = files
            return tuple(sorted(entries))
        except OSError:
            return None

    def list_missions(self):
        """Use saved list rows for unchanged files, including after a restart."""
        with self._mission_list_lock:
            return self._list_missions_locked()

    def _list_missions_locked(self):
        with self._write_lock:
            fingerprint = self._mission_list_fingerprint()
        if fingerprint is None:
            return []
        if self._mission_list_cache is not None and self._mission_list_cache[0] == fingerprint:
            return self._mission_list_cache[1]

        missions = []
        new_index = {}

        # Load newest last so likely first-page selections remain in the LRU.
        for filename, mtime_ns, size, inode in fingerprint:
            version = [mtime_ns, size, inode]
            cached = self._mission_list_index.get(filename)
            if isinstance(cached, dict) and cached.get("version") == version and isinstance(cached.get("row"), dict):
                row = cached["row"]
            else:
                try:
                    data = self.get_mission(mission_file_id(filename))
                    if not isinstance(data, dict):
                        continue
                    summary = data["summary"]
                    row = {
                        "id": data.get("mission_id", filename),
                        "name": data.get("name", filename),
                        "file_stem": data.get("file_stem"),
                        "state": data.get("state"),
                        "start_time": data.get("start_time"),
                        "end_time": data.get("end_time"),
                        "track_count": len(data.get("track_points", [])),
                        "route_count": len(data.get("route_waypoints", [])),
                        "summary": summary,
                        **summary,
                    }
                except (OSError, ValueError, TypeError):
                    continue
            missions.append(row)
            new_index[filename] = {"version": version, "row": row}

        if new_index != self._mission_list_index:
            try:
                self._atomic_write_json(self._mission_list_path, new_index)
            except OSError as exc:
                rospy.logwarn("Could not persist mission list: %s", exc)
            self._mission_list_index = new_index

        # 按时间倒序
        missions.sort(key=lambda row: str(row.get("start_time") or ""), reverse=True)
        self._mission_list_cache = (fingerprint, missions)
        return missions

    def get_mission(self, mission_id):
        """Borrow a read-only mission snapshot; mutations must use save/update APIs.

        History and summary are parsed once per file version. Read-through is
        serialized with saves/deletes so concurrent HTTP requests share the load.
        """
        with self._write_lock:
            return self._get_mission_locked(str(mission_id))

    def _get_mission_locked(self, mission_id):
        if (
            self.current_mission_file
            and isinstance(self.current_mission_data, dict)
            and str(self.current_mission_data.get("mission_id")) == str(mission_id)
        ):
            return self._with_summary(self.current_mission_data)
        path = self._mission_path(mission_id)
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            self._mission_cache.pop(mission_id, None)
            return None
        fingerprint = (stat.st_mtime_ns, stat.st_size)
        cached = self._mission_cache.get(mission_id)
        if cached is not None and cached[0] == fingerprint:
            self._mission_cache.move_to_end(mission_id)
            return cached[1]
        self._mission_cache.pop(mission_id, None)
        # An external atomic replacement during parsing must not poison the cache.
        for _ in range(3):
            with open(path, 'r', encoding='utf-8') as f:
                opened = os.fstat(f.fileno())
                data = json.load(f)
            after = os.stat(path)
            fingerprint = (opened.st_mtime_ns, opened.st_size)
            if (after.st_mtime_ns, after.st_size, after.st_ino) == (opened.st_mtime_ns, opened.st_size, opened.st_ino):
                data = self._with_summary(data)
                if opened.st_size <= self._cache_max_bytes:
                    self._mission_cache[mission_id] = [fingerprint, data, None]
                    while (len(self._mission_cache) > self._cache_capacity or
                           sum(entry[0][1] for entry in self._mission_cache.values()) > self._cache_max_bytes):
                        self._mission_cache.popitem(last=False)
                return data
        raise OSError("mission changed repeatedly while reading")

    def get_mission_overview(self, mission_id):
        """Data-center projection; full mission/export/map APIs stay lossless."""
        with self._write_lock:
            data = self.get_mission(mission_id)
            if not data:
                return None
            cached = self._mission_cache.get(str(mission_id))
            if cached is not None and cached[1] is data and cached[2] is not None:
                return cached[2]
            points = data.get("data_points", [])
            reducer = MinMaxSeries(1500)
            for point in points:
                reducer.add({key: point[key] for key in ("timestamp", "voltage", "absorbance") if key in point})
            overview = {key: data.get(key) for key in ("mission_id", "name", "state", "start_time", "end_time", "summary")}
            overview.update(data_points=reducer.samples(),
                            samples=[window for window in data.get("sample_windows", []) or [] if isinstance(window, dict)],
                            point_count=len(points), trend_method="minmax")
            if cached is not None and cached[1] is data:
                cached[2] = overview
            return overview

    def save_mission(self, mission_id, data):
        with self._write_lock:
            try:
                return self._save_mission_locked(mission_id, data)
            finally:
                self._mission_cache.pop(str(mission_id), None)
                self._mission_list_cache = None

    def _save_mission_locked(self, mission_id, data):
        if isinstance(data, dict) and "summary" in data:
            data = dict(data)
            data.pop("summary", None)
        if (
            self.current_mission_file
            and isinstance(self.current_mission_data, dict)
            and str(self.current_mission_data.get("mission_id")) == str(mission_id)
        ):
            self.current_mission_data = data
            self._save_current()
            return True
        path = self._mission_path(mission_id)
        if not os.path.exists(path):
            return False
        self._atomic_write_json(path, data)
        return True

    def delete_mission(self, mission_id):
        """删除任务。"""
        with self._write_lock:
            self._mission_cache.pop(str(mission_id), None)
            self._mission_list_cache = None
            return self._delete_mission_locked(mission_id)

    def _delete_mission_locked(self, mission_id):
        path = self._mission_path(mission_id)
        if os.path.exists(path):
            os.remove(path)
            return True
        return False

    def _mission_path(self, mission_id):
        mission_id = str(mission_id)
        if safe_id(mission_id) != mission_id:
            raise ValueError('unsafe mission_id')
        filename = self._mission_files.get(mission_id)
        if filename is None or not os.path.isfile(os.path.join(self.data_dir, filename)):
            self._mission_list_fingerprint()
            filename = self._mission_files.get(mission_id, 'mission_' + mission_id + '.json')
        return os.path.join(self.data_dir, filename)

# 默认配置
DEFAULT_CONFIG = {
    "recording": {"mission_name": "", "sample_names": {}},
    "version": "1.0",
    "updated_at": "",
    "mission": {
        "name": "默认采样任务",
        "description": ""
    },
    "pump_settings": {
        "pid_mode": True,
        "pid_precision": 0.1,
        "default_speed": 60,
        "calibration_axes": ["X", "Y", "Z", "A"],
        "preflight": dict(DEFAULT_PREFLIGHT),
        "injection_pump_policy": {
            "mode": "manual",
            "lead_time_s": 0.0,
            "stop_on_finish": True
        }
    },
    "sampling_sequence": {
        "loop_count": 1,
        "steps": [
            {
                "name": "启动油相泵",
                "X": {"enable": "D"},
                "Y": {"enable": "D"},
                "Z": {"enable": "D"},
                "A": {"enable": "E", "direction": "F", "speed": "3", "angle": "360"},
                "interval": 2000
            },
            {
                "name": "进样混合",
                "X": {"enable": "E", "direction": "F", "speed": "5", "angle": "180"},
                "Y": {"enable": "E", "direction": "F", "speed": "5", "angle": "90"},
                "Z": {"enable": "D"},
                "A": {"enable": "E", "direction": "F", "speed": "3", "angle": "180"},
                "interval": 5000
            },
            {
                "name": "停止",
                "X": {"enable": "D"},
                "Y": {"enable": "D"},
                "Z": {"enable": "D"},
                "A": {"enable": "D"},
                "interval": 1000
            }
        ]
    },
    "waypoint_sampling": {},
    "sampling": {
        "sample_timeout_s": 0.0
    },
    "automation_policy": {},
    "mapping_profile": copy.deepcopy(DEFAULT_MAPPING_PROFILE),
    "detection_settings": {
        "duration": 5.0,
        "sample_rate": 100
    },
    "pollution_metric": {
        "enabled": False,
        "slope": 1.0,
        "intercept": 0.0,
        "unit": "mg/L",
        "display_name": "浓度",
        "pollutant_name": "浓度",
        "method_name": "吸光度线性工作曲线",
        "wavelength_nm": None,
        "calibration_id": "",
        "calibrated_at": "",
        "min_valid": None,
        "max_valid": None,
        "lod": None,
        "loq": None,
        "clamp_negative": False
    },
    "hardware": {
        "pump_serial_port": "/dev/ttyUSB0",
        "pump_baudrate": 115200,
        "pump_timeout": 1.0,
        "ads_address": "0x40",
        "spectro_channel": 2,
        "mux": "AIN0_AVSS",
        "gain": 1,
        "vref_mode": "AVDD",
        "adc_rate": 90,
        "publish_rate": 90,
        "spectro_output_hz": 10,
        "continuous_mode": True,
        "auto_start": False,
        "reference_voltage": 0.0,
        "baseline_voltage": 0.0,
        "i2c_mapping": {"X": 0, "Y": 3, "Z": 4, "A": 7}
    },
    "lab_mode": {
        "enabled": False,
        "profile": "semi_hardware",
        "position_source": "lab_sim",
        "data_source": "simulated",
        "bypass_pid_wait": True,
        "real_propulsion_enabled": False,
        "include_lab_data_by_default": False,
        "sim": {
            "start": {
                "coordinate_schema_version": 2,
                "wgs84": {"lat": 25.32259176452231, "lng": 110.39774012635971, "alt": None},
                "gcj02": {"lat": 25.314167, "lng": 110.412778, "alt": None},
                "lat": 25.314167,
                "lng": 110.412778,
                "deprecated_aliases": {"lat": "gcj02.lat", "lng": "gcj02.lng"},
            },
            "start_lat": 25.314167,
            "start_lng": 110.412778,
            "heading_deg": 0.0,
            "max_speed_mps": 1.0,
            "wheel_base_m": 0.6,
            "arrival_radius_m": 3.0,
            "sample_dwell_s": 3.0
        },
        "mission": {"waypoints": [], "center": None},
        "pollution": {
            "mode": "center",
            "source": None,
            "strength": 0.8,
            "radius_m": 150.0,
            "reference_voltage": 3.0,
            "value_min": 0.0,
            "value_max": 1.0
        },
        "water_area": {"enabled": False, "polygon": []}
    }
}


class ConfigManager(object):
    """配置文件管理器。"""

    @staticmethod
    def _legacy_injection_default_speed(sequence):
        sequence = sequence or {}
        raw_steps = sequence.get('steps', [])
        for raw_step in raw_steps if isinstance(raw_steps, list) else []:
            step = raw_step if isinstance(raw_step, dict) else {}
            pump = step.get('pump') if isinstance(step.get('pump'), dict) else {}
            if not pump.get('enable', False):
                continue
            try:
                speed = int(float(pump.get('speed', 0) or 0))
            except (TypeError, ValueError):
                speed = 0
            speed = max(0, min(100, speed))
            if speed > 0:
                return speed
        return 0

    @staticmethod
    def _normalize_sampling_sequence(sequence):
        sequence = sequence or {}
        raw_steps = sequence.get('steps', [])
        normalized_steps = []
        for raw_step in raw_steps if isinstance(raw_steps, list) else []:
            step = dict(raw_step or {})
            step.pop('pump', None)
            normalized_steps.append(step)

        normalized = dict(sequence)
        normalized['steps'] = normalized_steps
        try:
            raw_loop_count = sequence.get('loop_count', 1)
            normalized['loop_count'] = int(raw_loop_count if raw_loop_count not in (None, '') else 1)
        except (TypeError, ValueError):
            normalized['loop_count'] = 1
        normalized['loop_count'] = max(0, normalized['loop_count'])
        return normalized

    @staticmethod
    def _is_unmodified_default_waypoint_item(item):
        """Return whether a waypoint rule still matches the legacy 1-loop template."""
        if not isinstance(item, dict):
            return False
        try:
            hold = float(item.get('hold_before_sampling_s', 3.0))
        except (TypeError, ValueError):
            return False
        loops = item.get('loop_count')
        retries = item.get('retry_count', 0)
        return (bool(item.get('enabled', True)) is True
                and not isinstance(loops, bool) and loops == 1
                and not isinstance(retries, bool) and retries == 0
                and hold == 3.0
                and str(item.get('on_fail', 'LOITER')).strip().upper() == 'LOITER')

    @staticmethod
    def _normalize_waypoint_sampling(data, default_loop_count=1):
        normalized = {}
        try:
            fallback_loops = max(0, int(default_loop_count if default_loop_count not in (None, '') else 1))
        except (TypeError, ValueError):
            fallback_loops = 1
        raw = data if isinstance(data, dict) else {}
        for key, value in raw.items():
            try:
                seq_key = str(int(key))
            except (TypeError, ValueError):
                continue
            item = dict(value or {}) if isinstance(value, dict) else {}
            try:
                raw_loop_count = item.get('loop_count')
                loop_count = int(raw_loop_count if raw_loop_count not in (None, '') else fallback_loops)
            except (TypeError, ValueError):
                loop_count = fallback_loops
            try:
                retry_count = int(item.get('retry_count', 0) or 0)
            except (TypeError, ValueError):
                retry_count = 0
            try:
                hold_before_sampling_s = float(item.get('hold_before_sampling_s', 3.0))
            except (TypeError, ValueError):
                hold_before_sampling_s = 3.0
            on_fail = str(item.get('on_fail', 'LOITER') or 'LOITER').strip().upper()
            normalized[seq_key] = {
                'enabled': bool(item.get('enabled', True)),
                'loop_count': max(0, loop_count),
                'retry_count': max(0, retry_count),
                'hold_before_sampling_s': max(0.0, hold_before_sampling_s),
                'on_fail': on_fail if on_fail in ('LOITER', 'HOLD', 'SKIP', 'ABORT') else 'HOLD',
            }
        return normalized

    @staticmethod
    def _normalize_injection_pump_policy(data, default_speed=60):
        raw = data if isinstance(data, dict) else {}
        mode = str(raw.get('mode', 'manual') or 'manual').strip().lower()
        aliases = {
            'off': 'manual',
            'disabled': 'manual',
            'sample': 'automation',
            'sampling': 'automation',
            'task': 'automation',
            'auto': 'automation',
        }
        mode = aliases.get(mode, mode)
        if mode not in ('manual', 'automation', 'survey'):
            mode = 'manual'
        try:
            speed = int(float(raw.get('speed', default_speed) if raw.get('speed', None) not in (None, '') else default_speed))
        except (TypeError, ValueError):
            speed = int(default_speed or 0)
        try:
            lead_time_s = float(raw.get('lead_time_s', 0.0) if raw.get('lead_time_s', None) not in (None, '') else 0.0)
        except (TypeError, ValueError):
            lead_time_s = 0.0
        return {
            'mode': mode,
            'speed': max(0, min(100, speed)),
            'lead_time_s': max(0.0, min(600.0, lead_time_s)),
            'stop_on_finish': bool(raw.get('stop_on_finish', True)),
        }

    @classmethod
    def _normalize_pump_settings(cls, data):
        base = copy.deepcopy(DEFAULT_CONFIG.get('pump_settings', {}))
        raw = data if isinstance(data, dict) else {}
        base.update(raw)
        try:
            base['default_speed'] = max(0, min(100, int(float(base.get('default_speed', 60) or 0))))
        except (TypeError, ValueError):
            base['default_speed'] = 60
        try:
            base['pid_precision'] = max(0.001, float(base.get('pid_precision', 0.1) or 0.1))
        except (TypeError, ValueError):
            base['pid_precision'] = 0.1
        base['pid_mode'] = bool(base.get('pid_mode', True))
        base['injection_pump_policy'] = cls._normalize_injection_pump_policy(
            base.get('injection_pump_policy', {}),
            default_speed=base.get('default_speed', 60),
        )
        base['preflight'] = normalize_preflight(base.get('preflight', {}))
        base['calibration_axes'] = normalize_calibration_axes(base.get('calibration_axes'))
        return base

    @staticmethod
    def _normalize_pollution_metric(data):
        return normalize_pollution_metric_config(data)

    @staticmethod
    def _normalize_automation_policy(data):
        """Discard the retired GPS requirement from legacy configurations."""
        raw = data if isinstance(data, dict) else {}
        return {key: value for key, value in raw.items() if key != 'require_gps'}

    @staticmethod
    def _normalize_mapping_profile(data):
        return normalize_mapping_profile_config(data)

    @staticmethod
    def _normalize_lab_mode(data):
        return normalize_lab_config(data)

    @staticmethod
    def _normalize_sampling(data):
        return normalize_sampling_config(data)

    def __init__(self, config_file=CONFIG_FILE):
        self.config_file = config_file
        self._lock = threading.RLock()
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        self._ensure_dir()

    def _ensure_dir(self):
        """确保配置目录存在。"""
        config_dir = os.path.dirname(self.config_file)
        if not os.path.exists(config_dir):
            os.makedirs(config_dir)

    def load(self):
        """加载配置文件。"""
        with self._lock:
            return self._load_locked()

    def _repair_legacy_default_waypoint_loops_locked(self):
        """Sync legacy unmodified 1-loop waypoint placeholders to the global loop count."""
        global_loops = self.config.get('sampling_sequence', {}).get('loop_count', 1)
        wp_cfg = self.config.get('waypoint_sampling', {})
        if (global_loops != 1 and wp_cfg
                and all(self._is_unmodified_default_waypoint_item(item) for item in wp_cfg.values())):
            for item in wp_cfg.values():
                item['loop_count'] = global_loops
            return True
        return False

    def _load_locked(self):
        try:
            if os.path.exists(self.config_file):
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                    self._merge_config(loaded)
                repaired = self._repair_legacy_default_waypoint_loops_locked()
                if repaired or not self._same_persisted_lab_config(loaded, self.config):
                    self.save()
                return True
        except (OSError, ValueError, ModelParseError, CoordinateError) as e:
            rospy.logwarn("Failed to load config: %s", str(e))
        return False

    def save(self):
        """保存配置文件。"""
        with self._lock:
            return self._save_locked()

    def _save_locked(self):
        temporary = None
        try:
            self.config['sampling_sequence'] = self._normalize_sampling_sequence(
                self.config.get('sampling_sequence', {})
            )
            self.config['pump_settings'] = self._normalize_pump_settings(
                self.config.get('pump_settings', {})
            )
            self.config['waypoint_sampling'] = self._normalize_waypoint_sampling(
                self.config.get('waypoint_sampling', {}),
                default_loop_count=self.config['sampling_sequence']['loop_count'],
            )
            self.config['sampling'] = self._normalize_sampling(
                self.config.get('sampling', {})
            )
            self.config['pollution_metric'] = self._normalize_pollution_metric(
                self.config.get('pollution_metric', {})
            )
            self.config['mapping_profile'] = self._normalize_mapping_profile(
                self.config.get('mapping_profile', {})
            )
            self.config['lab_mode'] = self._normalize_lab_mode(
                self.config.get('lab_mode', {})
            )
            self.config['automation_policy'] = self._normalize_automation_policy(
                self.config.get('automation_policy', {})
            )
            self._migrate_legacy_hardware_defaults()
            self.config['updated_at'] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                    dir=os.path.dirname(self.config_file), delete=False) as f:
                temporary = f.name
                json.dump(self.config, f, ensure_ascii=False, indent=2)
            os.replace(temporary, self.config_file)
            return True
        except (OSError, TypeError, ValueError, ModelParseError, CoordinateError) as e:
            rospy.logerr("Failed to save config: %s", str(e))
            return False
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def _merge_config(self, loaded):
        """合并加载的配置到默认配置。"""
        loaded = loaded if isinstance(loaded, dict) else {}
        loaded_pump_settings = loaded.get('pump_settings') if isinstance(loaded.get('pump_settings'), dict) else {}
        loaded_has_default_speed = 'default_speed' in loaded_pump_settings
        loaded_legacy_speed = self._legacy_injection_default_speed(loaded.get('sampling_sequence', {}))

        def merge(base, update):
            for key, value in update.items():
                if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                    merge(base[key], value)
                else:
                    base[key] = value
        merge(self.config, loaded)
        if isinstance(loaded.get('recording'), dict) and 'sample_names' in loaded['recording']:
            self.config['recording']['sample_names'] = copy.deepcopy(loaded['recording']['sample_names'])
        self.config['recording'] = recording_config(self.config.get('recording', {}))
        if 'waypoint_sampling' in loaded:
            self.config['waypoint_sampling'] = copy.deepcopy(loaded['waypoint_sampling'])
        self._migrate_legacy_hardware_defaults()
        pump_settings = self.config.setdefault('pump_settings', {})
        try:
            default_speed = int(float(pump_settings.get('default_speed', 0) or 0))
        except (TypeError, ValueError):
            default_speed = 0
        legacy_speed = self._legacy_injection_default_speed(self.config.get('sampling_sequence', {}))
        if (not loaded_has_default_speed and loaded_legacy_speed > 0) or (default_speed <= 0 and legacy_speed > 0):
            pump_settings['default_speed'] = loaded_legacy_speed if loaded_legacy_speed > 0 else legacy_speed
        self.config['pump_settings'] = self._normalize_pump_settings(
            self.config.get('pump_settings', {})
        )
        self.config['sampling_sequence'] = self._normalize_sampling_sequence(
            self.config.get('sampling_sequence', {})
        )
        self.config['waypoint_sampling'] = self._normalize_waypoint_sampling(
            self.config.get('waypoint_sampling', {}),
            default_loop_count=self.config['sampling_sequence']['loop_count'],
        )
        self.config['sampling'] = self._normalize_sampling(
            self.config.get('sampling', {})
        )
        self.config['pollution_metric'] = self._normalize_pollution_metric(
            self.config.get('pollution_metric', {})
        )
        self.config['mapping_profile'] = self._normalize_mapping_profile(
            self.config.get('mapping_profile', {})
        )
        self.config['lab_mode'] = self._normalize_lab_mode(
            self.config.get('lab_mode', {})
        )
        self.config['automation_policy'] = self._normalize_automation_policy(
            self.config.get('automation_policy', {})
        )

    @staticmethod
    def _same_persisted_lab_config(left, right):
        left_raw = left.get('lab_mode') if isinstance(left, dict) else {}
        right_raw = right.get('lab_mode') if isinstance(right, dict) else {}
        left_copy = copy.deepcopy(left_raw if isinstance(left_raw, dict) else {})
        right_copy = copy.deepcopy(right_raw if isinstance(right_raw, dict) else {})
        return left_copy == right_copy

    def _migrate_legacy_hardware_defaults(self):
        """Normalize persisted rates so raw spectrometer capture meets the minimum target."""
        hardware = self.config.get('hardware', {})
        if not isinstance(hardware, dict):
            hardware = {}
            self.config['hardware'] = hardware
        for key, maximum in (('adc_rate', 2000), ('publish_rate', 200)):
            default = DEFAULT_CONFIG['hardware'][key]
            try:
                value = int(float(hardware.get(key, default) or default))
            except (TypeError, ValueError):
                value = default
            hardware[key] = max(MIN_RAW_RECORD_HZ, min(maximum, value))

    def update(self, data):
        """更新配置。"""
        with self._lock:
            return self._update_locked(data)

    def _update_locked(self, data):
        if 'pump_settings' in data:
            settings = data['pump_settings']
            if not isinstance(settings, dict):
                raise ValueError('pump_settings must be an object')
            for key in ('preflight', 'injection_pump_policy'):
                if key in settings and not isinstance(settings[key], dict):
                    raise ValueError('pump_settings.%s must be an object' % key)
        if 'automation_policy' in data:
            policy = data['automation_policy']
            if not isinstance(policy, dict):
                raise ValueError('automation_policy must be an object')
        previous = copy.deepcopy(self.config)
        try:
            old_loops = previous.get('sampling_sequence', {}).get('loop_count', 1)
            self._merge_config(data)
            if ('sampling_sequence' in data and isinstance(data['sampling_sequence'], dict)
                    and 'loop_count' in data['sampling_sequence']
                    and 'waypoint_sampling' not in data):
                new_loops = self.config.get('sampling_sequence', {}).get('loop_count', 1)
                if new_loops != old_loops:
                    for item in self.config.get('waypoint_sampling', {}).values():
                        if isinstance(item, dict) and (
                                item.get('loop_count') == old_loops
                                or self._is_unmodified_default_waypoint_item(item)):
                            item['loop_count'] = new_loops
            if self.save():
                return True
        except Exception:
            self.config = previous
            raise
        self.config = previous
        return False

    def reset(self):
        """重置为默认配置。"""
        with self._lock:
            return self._reset_locked()

    def _reset_locked(self):
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        self.config['sampling_sequence'] = self._normalize_sampling_sequence(
            self.config.get('sampling_sequence', {})
        )
        self.config['pump_settings'] = self._normalize_pump_settings(
            self.config.get('pump_settings', {})
        )
        self.config['waypoint_sampling'] = self._normalize_waypoint_sampling(
            self.config.get('waypoint_sampling', {}),
            default_loop_count=self.config['sampling_sequence']['loop_count'],
        )
        self.config['sampling'] = self._normalize_sampling(
            self.config.get('sampling', {})
        )
        self.config['pollution_metric'] = self._normalize_pollution_metric(
            self.config.get('pollution_metric', {})
        )
        self.config['mapping_profile'] = self._normalize_mapping_profile(
            self.config.get('mapping_profile', {})
        )
        self.config['lab_mode'] = self._normalize_lab_mode(
            self.config.get('lab_mode', {})
        )
        self.config['automation_policy'] = self._normalize_automation_policy(
            self.config.get('automation_policy', {})
        )
        return self.save()

    def get(self):
        """获取当前配置。"""
        with self._lock:
            return self._get_locked()

    def _get_locked(self):
        self._migrate_legacy_hardware_defaults()
        config = self.config.copy()
        config['sampling_sequence'] = self._normalize_sampling_sequence(
            config.get('sampling_sequence', {})
        )
        config['pump_settings'] = self._normalize_pump_settings(
            config.get('pump_settings', {})
        )
        config['waypoint_sampling'] = self._normalize_waypoint_sampling(
            config.get('waypoint_sampling', {}),
            default_loop_count=config['sampling_sequence']['loop_count'],
        )
        config['sampling'] = self._normalize_sampling(
            config.get('sampling', {})
        )
        config['pollution_metric'] = self._normalize_pollution_metric(
            config.get('pollution_metric', {})
        )
        config['mapping_profile'] = self._normalize_mapping_profile(
            config.get('mapping_profile', {})
        )
        config['lab_mode'] = self._normalize_lab_mode(
            config.get('lab_mode', {})
        )
        config['automation_policy'] = self._normalize_automation_policy(
            config.get('automation_policy', {})
        )
        return config


class WebConfigServer(object):
    """Web 配置服务器 ROS 节点。"""

    def __init__(self, standalone=False):
        """
        初始化 Web 配置服务器。

        Args:
            standalone: 是否以独立模式运行 (不依赖 ROS)
        """
        self.standalone = standalone or not ROS_AVAILABLE

        if not self.standalone:
            try:
                rospy.init_node('web_config_server', anonymous=False)
            except Exception as e:
                print("警告: 无法初始化 ROS 节点，切换到独立模式")
                print("  错误:", str(e))
                self.standalone = True

        # 参数
        if not self.standalone:
            self.host = rospy.get_param('~host', '0.0.0.0')
            self.port = rospy.get_param('~port', 5000)
            self.mission_data_dir = rospy.get_param(
                '~data_dir',
                os.environ.get('USV_MISSION_DATA_DIR', DATA_DIR),
            )
        else:
            self.host = '0.0.0.0'
            self.port = 5000
            self.mission_data_dir = os.environ.get('USV_MISSION_DATA_DIR', DATA_DIR)

        # 管理器
        self.config_manager = ConfigManager()
        self.config_manager.load()
        self.preset_manager = PresetManager()
        self.data_manager = MissionDataManager(self.mission_data_dir)
        self._mission_list_builder = None
        self.sample_storage = SampleRecordingStorage(self.data_manager.data_dir)
        self.current_sample_window = None
        self.calibration_manager = CalibrationManager()
        self.tile_cache = mtc.MapTileCache(logger=rospy.logwarn)

        # 日志缓冲
        self.log_buffer = []
        self.log_lock = threading.Lock()
        self.max_logs = 100

        # 状态缓存
        self.pump_connected = False
        self.automation_running = False
        self.automation_paused = False
        self.current_angles = dict.fromkeys(ANGLE_AXES)
        self.raw_angles = {"X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0}
        self.latest_angle_telemetry = {
            "angles": dict(self.current_angles),
            "raw_angles": dict(self.raw_angles),
            "source": "not_received",
            "received_at": None,
            "age_ms": None,
            "detector_angle_age_ms": None,
            "stale": True,
            "valid": False,
        }
        self.current_voltage = 0.0
        self.current_absorbance = 0.0
        self.spectrometer_status = "idle"
        self.latest_spectrometer_payload = {}
        self.latest_sampling_event = None
        self.mission_status = "IDLE"
        self.latest_trigger_status = {"status": "", "received_at": None}
        self.latest_survey_gate = None
        self.latest_survey_sample_done_at = None
        self.injection_pump_status = {
            "enabled": False,
            "speed": 0,
            "last_response": "",
            "last_error": "",
        }
        self.manual_status = {
            "enabled": False,
            "automation_active": False,
            "spectrometer_active": False,
        }
        self.current_position = None
        self._latest_real_gps = None
        self._gps_evidence = {}
        self._gps_mavros = {}
        self._last_valid_gps_at = None
        self.live_track_points = []
        self._gps_preroll_buffer = deque(maxlen=36000)
        self._gnss_track_lock = threading.RLock()
        self._last_gps_valid_state = None
        self._survey_stop_pending_attempt = None
        self.route_waypoints = []
        self.route_snapshot_id = None
        self.route_source = "none"
        self.current_waypoint_seq = None
        self.latest_automation_status = {}
        self.latest_calibration_status = {}
        self._sampling_results = OrderedDict()
        self._sampling_context = {}
        self._trigger_attempt_id = None
        self._web_attempt_id = None
        self._web_start_lock = threading.Lock()
        self._web_state_lock = threading.Lock()
        self._sample_lifecycle_lock = threading.RLock()
        self._web_stop_generation = 0
        self.latest_system_health = {}
        self.system_health_history = []
        self.system_health_history_max = 300
        self.lab_status = {
            "enabled": False,
            "running": False,
            "position_source": "lab_sim",
            "speed_mps": 0.0,
            "heading_deg": 0.0,
            "mission": {
                "active": False,
                "total": 0,
                "target_seq": None,
                "reached_count": 0,
                "completed": False,
                "waiting_sampling_done": False,
            },
            "virtual_propulsion": {"left": 0.0, "right": 0.0, "real_output_enabled": False},
        }
        self.data_recording_source = None
        self.control_events = []
        self.control_events_max = 100
        self.voltage_history = []
        self.voltage_history_max = MAX_VOLTAGE_HISTORY
        self._realtime_lock = threading.Lock()
        self._voltage_realtime_buffer = []
        self._last_realtime_voltage = None
        self._pending_angle_snapshot = None
        self._voltage_sequence = 0
        self._angle_sequence = 0
        self._last_voltage_flush_at = time.monotonic()
        self._last_realtime_health_flush_at = time.monotonic()
        self._last_mission_data_point_at = 0.0
        self._mission_sample_lock = threading.Lock()
        self._mission_record_event = threading.Event()
        self._latest_mission_sample = None
        self._last_recorded_mission_sequence = None
        self._realtime_stats = {
            "received": 0,
            "accepted": 0,
            "recorded": 0,
            "record_errors": 0,
            "batched": 0,
            "batches": 0,
            "ui_dropped": 0,
            "stale_dropped": 0,
            "input_drop_20mv": 0,
            "non_detector_samples": 0,
            "latest_ingress_lag_ms": 0,
            "max_ingress_lag_ms": 0,
            "mission_recorded": 0,
            "mission_record_errors": 0,
            "mission_write_ms": 0,
            "mission_write_max_ms": 0,
        }

        # ROS 订阅 (仅在非独立模式)
        if not self.standalone:
            self.status_sub = rospy.Subscriber('/usv/pump_status', String, self._status_cb)
            self.angles_sub = rospy.Subscriber('/usv/pump_angles', String, self._angles_cb)
            self.angle_telemetry_sub = rospy.Subscriber('/usv/pump_angle_telemetry', String, self._angle_telemetry_cb)
            self.injection_status_sub = rospy.Subscriber('/usv/injection_pump_status', String, self._injection_status_cb)
            self.voltage_sub = rospy.Subscriber(
                '/usv/spectrometer_voltage',
                String,
                self._voltage_cb,
                queue_size=1,
            )
            self.spectrometer_raw_sub = rospy.Subscriber(
                '/usv/spectrometer_raw',
                String,
                self._spectrometer_raw_cb,
                queue_size=RAW_RECORDING_QUEUE_SIZE,
            )
            self.spectro_status_sub = rospy.Subscriber('/usv/spectrometer_status', String, self._spectro_status_cb)
            self.mission_sub = rospy.Subscriber('/usv/mission_status', String, self._mission_status_cb)
            self.trigger_status_sub = rospy.Subscriber('/usv/trigger_status', String, self._trigger_status_cb)
            self.automation_status_sub = rospy.Subscriber('/usv/automation_status', String, self._automation_status_cb)
            self.sampling_result_sub = rospy.Subscriber('/usv/sampling_result', String, self._sampling_result_cb)
            self.control_events_sub = rospy.Subscriber('/usv/control_events', String, self._control_event_cb)
            self.manual_status_sub = rospy.Subscriber('/usv/manual_status', String, self._manual_status_cb)
            self.lab_sim_status_sub = rospy.Subscriber('/usv/lab_sim/status', String, self._lab_sim_status_cb)
            self.lab_sample_event_sub = rospy.Subscriber('/usv/lab_sim/sample_event', String, self._lab_sample_event_cb)
            self.system_health_sub = rospy.Subscriber('/usv/system_health', String, self._system_health_cb)
            self.gps_diagnostics_sub = rospy.Subscriber('/usv/gps_diagnostics', String, self._gps_diagnostics_cb, queue_size=1)
            try:
                from sensor_msgs.msg import NavSatFix
                self.gps_sub = rospy.Subscriber('/mavros/global_position/global', NavSatFix, self._gps_cb)
            except Exception:
                self.gps_sub = None
                rospy.logwarn("sensor_msgs not available, GPS map tracking disabled")
            try:
                from mavros_msgs.msg import WaypointList
                self.waypoints_sub = rospy.Subscriber('/mavros/mission/waypoints', WaypointList, self._waypoints_cb)
            except Exception:
                self.waypoints_sub = None
                rospy.logwarn("mavros_msgs WaypointList not available, route map tracking disabled")
            self.steps_pub = rospy.Publisher('/usv/automation_steps', String, queue_size=1)
            self.owner_pub = rospy.Publisher('/usv/sampling_owner', String, queue_size=1)
            self.command_pub = rospy.Publisher('/usv/pump_command', String, queue_size=10)
            self.spectro_cmd_pub = rospy.Publisher('/usv/spectrometer_command', String, queue_size=10)
            self.lab_sim_command_pub = rospy.Publisher('/usv/lab_sim/command', String, queue_size=5)
        else:
            self.status_sub = None
            self.angles_sub = None
            self.angle_telemetry_sub = None
            self.injection_status_sub = None
            self.voltage_sub = None
            self.spectrometer_raw_sub = None
            self.spectro_status_sub = None
            self.mission_sub = None
            self.trigger_status_sub = None
            self.automation_status_sub = None
            self.sampling_result_sub = None
            self.control_events_sub = None
            self.manual_status_sub = None
            self.lab_sim_status_sub = None
            self.lab_sample_event_sub = None
            self.system_health_sub = None
            self.gps_sub = None
            self.waypoints_sub = None
            self.steps_pub = None
            self.command_pub = None
            self.spectro_cmd_pub = None
            self.lab_sim_command_pub = None

        # Flask & SocketIO
        self.app = None
        self.socketio = None
        self.server_thread = None

        # ========== 通信诊断状态 ==========
        self._mavros_state = {"connected": False, "armed": False, "mode": ""}
        self._mavros_state_received_at = None
        self._link_recovery = {}
        self._link_recovery_received_at = None
        self._bridge_diag = {}           # 最新的桥接诊断数据
        self._radio_status = {}          # 最新的电台链路状态
        self._diag_history = []          # 诊断历史 (最近 200 条)
        self._diag_history_max = 200
        self._link_events = []           # 链路事件日志 (最近 500 条)
        self._link_events_max = 500

        # 通信诊断 ROS 订阅
        if not self.standalone:
            try:
                from mavros_msgs.msg import State as MavrosState
                self._mavros_state_sub = rospy.Subscriber(
                    '/mavros/state', MavrosState, self._web_mavros_state_cb)
            except ImportError:
                self._mavros_state_sub = None
                rospy.logwarn("mavros_msgs not available, MAVROS state monitoring disabled")
            self._bridge_diag_sub = rospy.Subscriber(
                '/usv/bridge_diagnostics', String, self._bridge_diag_cb)
            self._radio_status_sub = rospy.Subscriber(
                '/usv/radio_status', String, self._radio_status_cb)
            self._link_recovery_sub = rospy.Subscriber(
                '/usv/link_recovery', String, self._link_recovery_cb)
        else:
            self._mavros_state_sub = None
            self._bridge_diag_sub = None
            self._radio_status_sub = None

        if FLASK_AVAILABLE:
            self._setup_flask()
        else:
            rospy.logerr("Flask/SocketIO not available!")

        mode_str = "独立模式 (无 ROS)" if self.standalone else "ROS 模式"
        rospy.loginfo("Web Config Server initialized (%s)", mode_str)
        rospy.loginfo("  URL: http://%s:%d", self.host, self.port)

    def _data_recording_active(self):
        is_recording = getattr(self.data_manager, "is_recording", None)
        if callable(is_recording):
            return bool(is_recording())
        return bool(getattr(self.data_manager, "current_mission_file", None))

    def _lab_mission_recording_active(self):
        mission = self.lab_status.get("mission", {}) if isinstance(self.lab_status, dict) else {}
        if not isinstance(mission, dict):
            return False
        try:
            total = int(mission.get("total", 0) or 0)
        except (TypeError, ValueError):
            total = 0
        if total <= 0 or bool(mission.get("completed", False)):
            return False
        return bool(
            self.lab_status.get("running", False)
            or mission.get("active", False)
            or mission.get("waiting_sampling_done", False)
        )

    def _start_data_recording_if_needed(self, source="unknown"):
        with self._ensure_gnss_track_lock():
            if self._data_recording_active():
                if not self.data_recording_source:
                    self.data_recording_source = source
                return
            now_wall_ms = int(round(time.time() * 1000.0))
            now_mono_ms = round(time.monotonic() * 1000.0, 3)
            mono_cutoff_ms = now_mono_ms - 600_000.0
            cutoff = (now_wall_ms / 1000.0) - 600.0
            preroll_points = []
            for pt in list(self._ensure_gnss_preroll_buffer()):
                pt_mono = finite(pt.get("monotonic_ms"))
                if pt_mono is not None:
                    keep = float(pt_mono) >= mono_cutoff_ms
                else:
                    keep = finite(pt.get("received_at")) is not None and float(pt["received_at"]) >= cutoff
                if keep:
                    preroll_points.append(dict(pt, preroll=True))
            context = self._current_sample_context()
            name = context.get('sample_name') or context.get('mission_name')
            stem = recording_stem(name, context['timestamp_start'], context.get('waypoint_seq'))
            cfg = self.config_manager.get() or {}
            mission_name = name or cfg.get('mission', {}).get('name', '')
            if stem:
                self.data_manager.start_mission(mission_name, file_stem=stem)
            else:
                self.data_manager.start_mission(mission_name)
            self._last_mission_data_point_at = 0.0
            with self._mission_sample_lock:
                self._latest_mission_sample = None
                self._last_recorded_mission_sequence = None
            self.data_recording_source = source
            mission_data = self._active_mission_data()
            mission_id = mission_data.get("mission_id") if mission_data else None
            if mission_data is not None:
                profile = normalize_mapping_profile_config(cfg.get("mapping_profile", {}))
                mission_data["underway_metadata"] = {
                    "recording_source": source,
                    "clock_anchor_wall_ms": now_wall_ms,
                    "clock_anchor_monotonic_ms": now_mono_ms,
                    "survey_continuous_mode": bool(profile.get("survey_continuous_mode", True)),
                }
                self._save_current_mission_data()
            if mission_id and hasattr(self, "sample_storage"):
                self.sample_storage.anchor_mission_clock(
                    mission_id, wall_time_ms=now_wall_ms, monotonic_ms=now_mono_ms
                )
            if mission_id and hasattr(self, "sample_storage") and preroll_points:
                try:
                    self.sample_storage.append_track_points(mission_id, preroll_points)
                except Exception as exc:
                    rospy.logwarn("Failed to flush GNSS preroll points: %s", str(exc))
            if self.route_waypoints:
                self.data_manager.set_route_waypoints(self.route_waypoints)
            if self.current_position:
                self.data_manager.add_track_point(self.current_position)

    def _stop_data_recording_if_active(self):
        with self._ensure_gnss_track_lock():
            self._close_sample_window_if_open()
            if self._data_recording_active():
                mission_id = (getattr(self.data_manager, "current_mission_data", None) or {}).get("mission_id") if getattr(self, "data_manager", None) else None
                if mission_id and hasattr(self, "sample_storage"):
                    try:
                        self.sample_storage.sync_track_file(mission_id)
                    except Exception as exc:
                        rospy.logwarn("Failed to sync GNSS track file: %s", str(exc))
                self.data_manager.stop_mission()
            self.data_recording_source = None
            self._survey_stop_pending_attempt = None
        with self._mission_sample_lock:
            self._latest_mission_sample = None
            self._last_recorded_mission_sequence = None

    def _record_latest_mission_point(self, now=None):
        """按固定节拍记录最新分光值，避免在 ROS 电压回调中执行文件 I/O。"""
        if not self.automation_running or not self._data_recording_active():
            return False

        now = time.monotonic() if now is None else float(now)
        if now - self._last_mission_data_point_at < MISSION_DATA_POINT_INTERVAL_S:
            return False

        with self._mission_sample_lock:
            sample = dict(self._latest_mission_sample or {})
            last_recorded_sequence = self._last_recorded_mission_sequence

        sequence = sample.get("seq")
        if not sample or sequence == last_recorded_sequence:
            return False
        if sample.get("sample_event_aggregate"):
            with self._mission_sample_lock:
                self._last_recorded_mission_sequence = sequence
            return False

        automation = self.latest_automation_status if isinstance(self.latest_automation_status, dict) else {}
        window = self.current_sample_window or {}
        # GPS at acquisition start, never the moving map marker / closing fix.
        position = window.get('gps_start') if window else self.current_position
        if window and position:
            frozen = position
            position = make_position_snapshot(frozen['lat'], frozen['lng'], frozen.get('alt'),
                                              source='lab_sim' if window.get('simulated') else 'real',
                                              lab_mode=bool(window.get('simulated')))
            position.update({key: frozen[key] for key in
                             ('received_at', 'gps_timestamp', 'position_age_s', 'fix_status', 'frozen_at_start')
                             if key in frozen})
        started_at = time.perf_counter()
        try:
            try:
                self.data_manager.add_data_point(
                    sample.get("voltage", 0.0),
                    sample.get("absorbance", 0.0),
                    position=position,
                    waypoint_seq=window.get('waypoint_id', self.current_waypoint_seq),
                    step_index=automation.get("step_index", automation.get("current_step")),
                    loop_index=automation.get("loop_index", automation.get("current_loop")),
                    sample_id=window.get('sample_id', automation.get("sample_id")),
                    spectrometer_raw=sample.get("raw_summary", {}),
                    pollution_metric=self._current_metric_config(),
                    lab_mode=bool(position.get("lab_mode", False)) if position else False,
                    system_health=self.latest_system_health,
                    mission_status=self.mission_status,
                    route_snapshot_id=self.route_snapshot_id,
                    route_source=self.route_source,
                )
            except TypeError:
                # Test doubles and older integrations may still expose the legacy two-argument API.
                self.data_manager.add_data_point(
                    sample.get("voltage", 0.0),
                    sample.get("absorbance", 0.0),
                )
        except Exception as exc:
            elapsed_ms = int(round((time.perf_counter() - started_at) * 1000.0))
            with self._realtime_lock:
                self._realtime_stats["mission_record_errors"] += 1
                self._realtime_stats["mission_write_ms"] = elapsed_ms
                self._realtime_stats["mission_write_max_ms"] = max(
                    self._realtime_stats["mission_write_max_ms"],
                    elapsed_ms,
                )
            rospy.logwarn("Mission voltage persistence failed: %s", str(exc))
            return False

        elapsed_ms = int(round((time.perf_counter() - started_at) * 1000.0))
        self._last_mission_data_point_at = now
        with self._mission_sample_lock:
            self._last_recorded_mission_sequence = sequence
        with self._realtime_lock:
            self._realtime_stats["mission_recorded"] += 1
            self._realtime_stats["mission_write_ms"] = elapsed_ms
            self._realtime_stats["mission_write_max_ms"] = max(
                self._realtime_stats["mission_write_max_ms"],
                elapsed_ms,
            )
        return True

    def _mission_recording_loop(self):
        while not rospy.is_shutdown():
            self._mission_record_event.wait(MISSION_DATA_POINT_INTERVAL_S)
            self._mission_record_event.clear()
            self._record_latest_mission_point()

    def _save_current_mission_data(self):
        save_current = getattr(self.data_manager, "save_current", None)
        if callable(save_current):
            save_current()

    def _active_mission_data(self):
        data = getattr(self.data_manager, "current_mission_data", None)
        return data if isinstance(data, dict) else None

    def _current_sample_context(self):
        context = dict(getattr(self, '_sampling_context', {}) or {})
        source = context.get('source', 'unknown')
        mode = 'waypoint' if source in ('fcu', 'waypoint') else ('survey' if source == 'survey' else 'manual')
        waypoint_seq = context.get('waypoint_seq') if mode == 'waypoint' else None
        mavlink_sample_id = context.get('sample_id') if source == 'fcu' else None
        return {
            "record_id": context.get('record_id'),
            "sample_name": context.get('sample_name'),
            "mission_name": context.get('mission_name'),
            "timestamp_start": context.get('timestamp_start', time.time()),
            "gps_snapshot": copy.deepcopy(context.get('gps_snapshot')),
            "simulated": bool(context.get('simulated', False)),
            "waypoint_id": context.get('waypoint_seq'),
            "mode": mode,
            "source": source,
            "attempt_id": context.get('attempt_id'),
            "waypoint_seq": waypoint_seq,
            "mavlink_sample_id": mavlink_sample_id,
            "route_ref": {
                "route_snapshot_id": self.route_snapshot_id,
                "route_source": self.route_source,
            },
        }

    def _expire_spectrometer_measurement(self):
        raw = self.latest_spectrometer_payload
        if not isinstance(raw, dict) or not raw.get('valid') or raw.get('received_at') is None:
            return
        try:
            age = time.time() - float(raw['received_at'])
            fresh = math.isfinite(age) and 0.0 <= age <= 2.0
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            self.latest_spectrometer_payload = dict(raw, valid=False, stale=True, status='stale')
            self.spectrometer_status = 'stale'
            if self.socketio:
                self.socketio.emit('spectrometer_status', 'stale')
                self.socketio.emit('voltage', {'value': self.current_voltage, 'sample': False,
                                              'status': 'stale', 'raw': self.latest_spectrometer_payload})

    def _start_sample_window_if_needed(self):
        if self.current_sample_window is not None:
            return
        mission_data = self._active_mission_data()
        if not mission_data:
            return
        try:
            self.current_sample_window = self.sample_storage.start_window(
                mission_data,
                self._current_sample_context(),
                self.current_position,
            )
            self._save_current_mission_data()
        except (OSError, ValueError) as exc:
            rospy.logwarn("Unable to start sample window: %s", str(exc))

    def _close_sample_window_if_open(self):
        if self.current_sample_window is None:
            return
        mission_data = self._active_mission_data()
        if not mission_data:
            self.current_sample_window = None
            return
        try:
            window = self.current_sample_window
            raw = self.latest_spectrometer_payload or {}
            # Do not attach a previous acquisition's water-quality result.
            if (raw.get('sample_record') or {}).get('sample_id') == window.get('sample_id'):
                window['water_quality'] = copy.deepcopy(raw['sample_record']['water_quality'])
            self.sample_storage.close_window(mission_data, self.current_sample_window, self.current_position)
            self._save_current_mission_data()
        except (OSError, ValueError) as exc:
            rospy.logwarn("Unable to close sample window: %s", str(exc))
        finally:
            self.current_sample_window = None

    def _spectrometer_raw_cb(self, msg):
        if self.current_sample_window is None:
            return
        try:
            payload = json.loads(msg.data)
        except (TypeError, ValueError):
            rospy.logwarn("Invalid spectrometer raw JSON skipped")
            return
        if not isinstance(payload, dict):
            rospy.logwarn("Invalid spectrometer raw payload skipped")
            return
        if payload.get('simulated') or (isinstance(payload.get('status'), int) and payload['status'] & 0x10):
            rospy.logwarn('Detector test frame excluded from real sample recording')
            return
        try:
            frame = normalize_raw_frame(payload, latest_voltage=self.latest_spectrometer_payload)
            with self._sample_lifecycle_lock:
                window = self.current_sample_window
                if window is None or window.get('state') == 'closed':
                    return
                self.sample_storage.append_raw_frame(window, frame)
            with self._realtime_lock:
                self._realtime_stats["recorded"] += 1
        except (OSError, ValueError) as exc:
            with self._realtime_lock:
                self._realtime_stats["record_errors"] += 1
            rospy.logwarn("Unable to append spectrometer raw frame: %s", str(exc))

    def _status_cb(self, msg):
        with self._sample_lifecycle_lock:
            self._status_cb_locked(msg)

    def _status_cb_locked(self, msg):
        """泵状态回调。"""
        status_raw = msg.data or ""
        status = status_raw.lower()

        # pump_connected 只在明确收到 connected/disconnected/error 时变更
        if 'connected' in status and 'disconnected' not in status:
            self.pump_connected = True
        elif 'disconnected' in status or status.startswith('error:'):
            self.pump_connected = False

        if self._recording_attempt_id() and ('automation:' in status or status == 'stopped'):
            return  # uncorrelated legacy messages cannot end a newer owned job

        # automation_running 从 automation: 前缀中提取
        # 注意：mission_status 已由 /usv/mission_status（mavlink_trigger_node）统一驱动，
        # 此处仅更新 automation_running 标志，不再覆盖 mission_status 以避免与新阶段状态冲突。
        if 'automation:' in status:
            automation_status = status.split('automation:', 1)[1].strip()
            if '运行' in automation_status or 'running' in automation_status:
                self.automation_running = True
                self.automation_paused = False
            elif '暂停' in automation_status or 'paused' in automation_status:
                self.automation_running = False
                self.automation_paused = True
            elif '已完成' in automation_status or 'finished' in automation_status or '完成' in automation_status:
                self.automation_running = False
                self.automation_paused = False
            elif '已停止' in automation_status or 'stopped' in automation_status:
                self.automation_running = False
                self.automation_paused = False
        elif status == 'stopped':
            self.automation_running = False
            self.automation_paused = False

    def _recording_attempt_id(self):
        window = getattr(self, 'current_sample_window', None)
        if isinstance(window, dict) and window.get('attempt_id'):
            return window['attempt_id']
        return (getattr(self, '_sampling_context', None) or {}).get('attempt_id')

    @staticmethod
    def _automation_terminal(data):
        status = str(data.get('status', '') or '').lower()
        return any(token in status for token in ('finish', 'done', 'stop', 'error', 'fail', 'owner_lost', 'timeout', 'cancel'))

    def _finish_owned_recording(self, data):
        if not isinstance(data, dict) or data.get('_recording_finished'):
            return False
        context = data.get('sampling_context')
        expected = self._recording_attempt_id()
        if (not expected or not isinstance(context, dict) or context.get('attempt_id') != expected
                or not self._automation_terminal(data)):
            return False
        pending_attempt = getattr(self, '_survey_stop_pending_attempt', None)
        if self.current_sample_window is None:
            if (self.data_recording_source == 'survey'
                    and pending_attempt is not None
                    and pending_attempt in (expected, '__any__')):
                self.automation_running = False
                self.automation_paused = False
                self._survey_stop_pending_attempt = None
                self._stop_data_recording_if_active()
                self._sampling_context = {}
                data['_recording_finished'] = True
                return True
            if data.get('outcome') != 'failed' or not data.get('start_admission'):
                return False
            self._start_data_recording_if_needed(source='survey' if context.get('source') == 'survey' else 'trigger')
            self._start_sample_window_if_needed()
            if self.current_sample_window is None:
                return False
        source = self.current_sample_window.get('source')
        if source in ('manual', 'fcu', 'survey', 'lab') and not data.get('outcome'):
            # Trigger owns final cleanup for these jobs. Pump 'finished' alone
            # can still be followed by a failed cleanup/result from trigger.
            return False
        self.automation_running = False
        self.automation_paused = False
        window = self.current_sample_window
        status = str(data.get('status', '')).lower()
        reason = data.get('terminal_reason') or context.get('terminal_reason') or status
        cleanup_failed = bool(data.get('cleanup_failed', context.get('cleanup_failed', False)))
        outcome = data.get('outcome') or 'failed'
        if data.get('outcome'):
            if cleanup_failed and outcome == 'succeeded':
                outcome = 'failed'
        elif status == 'finished' and reason in ('finished', 'completed') and not cleanup_failed:
            outcome = 'succeeded'
        elif status in ('stopped', 'cancelled') and reason in ('stopped', 'cancelled', 'operator_stop') and not cleanup_failed:
            outcome = 'cancelled'
        window.update(outcome=outcome, terminal_reason=reason, cleanup_failed=cleanup_failed)
        for key in ('preflight_phase', 'terminal_reason_at', 'spectrometer_age_s', 'owner_age_s',
                    'start_admission', 'cleanup_result'):
            window[key] = data.get(key, context.get(key))
        self._close_sample_window_if_open()
        pending_attempt = getattr(self, '_survey_stop_pending_attempt', None)
        if self.data_recording_source not in ('survey', 'lab') or (
                self.data_recording_source == 'survey' and pending_attempt is not None
                and pending_attempt in (expected, '__any__')):
            self._survey_stop_pending_attempt = None
            self._stop_data_recording_if_active()
        self._sampling_context = {}
        data['_recording_finished'] = True
        return True

    def _sampling_result_cb(self, msg):
        try:
            result = json.loads(msg.data)
            if (not isinstance(result, dict) or not isinstance(result.get('attempt_id'), str)
                    or not result['attempt_id'] or len(result['attempt_id']) > 64
                    or result.get('source') not in ('manual', 'fcu', 'survey', 'lab')
                    or result.get('outcome') not in ('succeeded', 'failed', 'cancelled', 'skipped')):
                return
            record = result.get('sample_record') or {}
            data = dict(result, status='finished', terminal_reason=result.get('reason'),
                        sampling_context={'attempt_id': result['attempt_id'], 'source': result['source']},
                        spectrometer_age_s=record.get('spectrometer_age_s'), owner_age_s=record.get('owner_age_s'))
        except (ValueError, TypeError, AttributeError):
            return
        with self._sample_lifecycle_lock:
            self._sampling_results.setdefault(result['attempt_id'], data)
            while len(self._sampling_results) > 32:
                self._sampling_results.popitem(last=False)
            self._finish_owned_recording(self._sampling_results[result['attempt_id']])

    def _automation_status_cb(self, msg):
        with self._sample_lifecycle_lock:
            self._automation_status_cb_locked(msg)

    def _automation_status_cb_locked(self, msg):
        """结构化自动化状态回调。"""
        try:
            data = json.loads(msg.data)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        calibration = data.get('calibration')
        self.latest_calibration_status = calibration if isinstance(calibration, dict) else {}
        self.socketio.emit('calibration_status', self.latest_calibration_status)
        expected = self._recording_attempt_id()
        context = data.get('sampling_context')
        attempt_id = context.get('attempt_id') if isinstance(context, dict) else None
        if self._sampling_results.get(attempt_id, {}).get('_recording_finished'):
            return
        # Pump status is latched and repeated; it also opens recordings when
        # the one-shot trigger start notification was not received.
        if (self.current_sample_window is None and isinstance(context, dict)
                and (not expected or attempt_id == expected)
                and context.get('source') in ('manual', 'fcu', 'survey', 'lab')
                and attempt_id and context.get('record_id')
                and (data.get('running') or data.get('paused'))):
            self._sampling_context = copy.deepcopy(context)
            source = context['source'] if context['source'] in ('survey', 'lab') else 'trigger'
            self._start_data_recording_if_needed(source=source)
            self._start_sample_window_if_needed()
            expected = self._recording_attempt_id()
        if expected and (not isinstance(context, dict) or context.get('attempt_id') != expected):
            return
        self.latest_automation_status = data
        if 'running' in data or 'paused' in data:
            self.automation_paused = bool(data.get('paused', False))
            self.automation_running = bool(data.get('running', False)) and not self.automation_paused
        if self._finish_owned_recording(self._sampling_results.get(expected)):
            return
        terminal_status = self._automation_terminal(data)
        if terminal_status:
            self.automation_running = False
            self.automation_paused = False
            with self._web_state_lock:
                if isinstance(context, dict) and context.get('attempt_id') == self._web_attempt_id:
                    self._web_attempt_id = None
            if self._finish_owned_recording(data):
                return
            if not expected and self.data_recording_source == "web":
                self._stop_data_recording_if_active()

    def _trigger_status_cb(self, msg):
        with self._sample_lifecycle_lock:
            self._trigger_status_cb_locked(msg)

    def _trigger_status_cb_locked(self, msg):
        """采样生命周期回调，用于 Web 数据中心自动建档。"""
        raw_status = str(getattr(msg, "data", "") or "")
        if raw_status.startswith('sampling_measurement:'):
            try:
                record = json.loads(raw_status.split(':', 1)[1])
                window = self.current_sample_window
                if window and record.get('sample_id') == window.get('sample_id'):
                    window['water_quality'] = copy.deepcopy(record.get('water_quality', {}))
                    window['spectrometer']['measurement'] = copy.deepcopy(record.get('spectrometer', {}))
                    self._save_current_mission_data()
            except (TypeError, ValueError):
                pass
            return
        if raw_status.startswith('sampling_context:'):
            try:
                context = json.loads(raw_status.split(':', 1)[1])
                self._trigger_attempt_id = context.get('attempt_id') if isinstance(context, dict) else None
                if isinstance(context, dict) and self._sampling_results.get(context.get('attempt_id'), {}).get('_recording_finished'):
                    return
                self._sampling_context = context if isinstance(context, dict) else {}
                self._finish_owned_recording(self._sampling_results.get(self._recording_attempt_id()))
            except (TypeError, ValueError):
                self._sampling_context = {}
            return
        status = raw_status.lower()
        received_at = datetime.now().isoformat()
        self.latest_trigger_status = {
            "status": raw_status,
            "received_at": received_at,
        }
        if status.startswith("survey_gate_skipped:"):
            reason = raw_status.split(":", 1)[1].strip() or "unknown"
            self.latest_survey_gate = {
                "status": raw_status,
                "reason": reason,
                "reason_label": SURVEY_GATE_REASON_LABELS.get(reason, reason),
                "skipped": True,
                "received_at": received_at,
            }
        elif "survey_sample_done" in status:
            self.latest_survey_sample_done_at = received_at
        if 'survey_started' in status:
            if (self.current_sample_window is not None
                    and getattr(self, '_survey_stop_pending_attempt', None) is not None):
                self.current_sample_window.setdefault('outcome', 'unknown')
                self.current_sample_window.setdefault('terminal_reason', 'result_missing')
                self._stop_data_recording_if_active()
            self._survey_stop_pending_attempt = None
            self._start_data_recording_if_needed(source="survey")
        if 'sampling_started' in status:
            if self._sampling_results.get(self._trigger_attempt_id, {}).get('_recording_finished'):
                return
            self.automation_running = True
            source = "lab" if self._lab_mission_recording_active() else "trigger"
            self._start_data_recording_if_needed(source=source)
            self._start_sample_window_if_needed()
            self._finish_owned_recording(self._sampling_results.get(self._recording_attempt_id(), self.latest_automation_status))
        elif (
            'sampling_stopped' in status
            or 'survey_stopped' in status
            or 'manual_start_rejected' in status
            or 'start_failed' in status
        ):
            recording_attempt = self._recording_attempt_id()
            if recording_attempt and not self._finish_owned_recording(
                    self._sampling_results.get(recording_attempt, self.latest_automation_status)):
                if 'survey_stopped' in status:
                    self._survey_stop_pending_attempt = recording_attempt
                return
            if 'sampling_stopped' in status or 'survey_stopped' in status:
                self._close_sample_window_if_open()
                self._sampling_context = {}
            self.automation_running = False
            keep_recording = (
                'sampling_stopped' in status
                and self.data_recording_source in ("survey", "lab")
            )
            if not keep_recording:
                self._survey_stop_pending_attempt = None
                self._stop_data_recording_if_active()
        if self.socketio:
            self.socketio.emit("survey_status", self._survey_status_snapshot())

    def _injection_status_cb(self, msg):
        """进样泵状态回调。"""
        try:
            data = json.loads(msg.data)
            self.injection_pump_status = {
                "enabled": bool(data.get("enabled", False)),
                "speed": int(data.get("speed", 0)),
                "last_response": data.get("last_response", ""),
                "last_error": data.get("last_error", ""),
            }
            if self.socketio:
                self.socketio.emit('injection_pump_status', self.injection_pump_status)
        except Exception as e:
            rospy.logerr("Error parsing injection pump status: %s", str(e))

    @staticmethod
    def _axis_values(data):
        if not isinstance(data, dict):
            return {}
        values = {}
        for axis in ANGLE_AXES:
            if axis not in data or data[axis] is None:
                continue
            values[axis] = float(data[axis])
        return values

    def _parse_angle_message(self, text):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                nested = data.get("angles")
                if isinstance(nested, dict):
                    return self._axis_values(nested), data
                return self._axis_values(data), data
        except ValueError:
            pass

        values = {}
        for pair in text.split(','):
            if ':' in pair:
                key, val = pair.split(':', 1)
                key = key.strip()
                if key in ANGLE_AXES:
                    values[key] = float(val)
        return values, {}

    def _update_angle_values(self, raw_angles):
        if not raw_angles:
            return {}
        self.raw_angles.update(raw_angles)
        corrected_angles = {
            axis: self.calibration_manager.get_corrected_angle(axis, angle)
            for axis, angle in raw_angles.items()
            if axis in ANGLE_AXES
        }
        self.current_angles.update(corrected_angles)
        return corrected_angles

    def _refresh_relative_angles(self):
        self._update_angle_values(self.raw_angles)
        self.latest_angle_telemetry = self._build_angle_telemetry(self.latest_angle_telemetry)
        self._emit_angle_state()

    def _build_angle_telemetry(self, source_payload=None):
        source_payload = source_payload if isinstance(source_payload, dict) else {}
        received_at = source_payload.get("received_at")
        try:
            received_at = float(received_at) if received_at is not None else None
        except (TypeError, ValueError):
            received_at = None

        if received_at:
            age_ms = max(0, int((time.time() - received_at) * 1000))
        else:
            age_ms = source_payload.get("age_ms")
            try:
                age_ms = int(age_ms) if age_ms is not None else None
            except (TypeError, ValueError):
                age_ms = None

        detector_age_ms = source_payload.get("detector_angle_age_ms")
        try:
            detector_age_ms = int(detector_age_ms) if detector_age_ms is not None else None
        except (TypeError, ValueError):
            detector_age_ms = None

        stale = bool(source_payload.get("stale", False))
        stale = stale or received_at is None
        stale = stale or (age_ms is not None and age_ms > ANGLE_STALE_AFTER_MS)
        stale = stale or (detector_age_ms is not None and detector_age_ms > ANGLE_STALE_AFTER_MS)

        return {
            "angles": dict(self.current_angles),
            "raw_angles": dict(self.raw_angles),
            "source": source_payload.get("source", "legacy_angle_topic"),
            "received_at": received_at,
            "age_ms": age_ms,
            "detector_angle_age_ms": detector_age_ms,
            "channel_age_ms": source_payload.get("channel_age_ms"),
            "stale": bool(stale),
            "valid": bool(source_payload.get("valid", bool(received_at))),
        }

    def _emit_angle_state(self):
        self._angle_sequence += 1
        snapshot = dict(self.latest_angle_telemetry)
        snapshot.update({
            "schema_version": 1,
            "seq": self._angle_sequence,
            "angles": dict(self.current_angles),
            "raw_angles": dict(self.raw_angles),
            "oldest_age_ms": self.latest_angle_telemetry.get("detector_angle_age_ms"),
        })
        with self._realtime_lock:
            self._pending_angle_snapshot = snapshot

    def _angle_telemetry_cb(self, msg):
        try:
            data = json.loads(msg.data)
            if not isinstance(data, dict):
                return
            raw_payload = data.get("raw_angles") if isinstance(data.get("raw_angles"), dict) else data.get("angles")
            raw_angles = self._axis_values(raw_payload if isinstance(raw_payload, dict) else {})
            self._update_angle_values(raw_angles)
            self.latest_angle_telemetry = self._build_angle_telemetry(data)
            self._emit_angle_state()
        except Exception as e:
            rospy.logerr(f"Error parsing angle telemetry: {e}")

    def _angles_cb(self, msg):
        try:
            raw_angles, meta = self._parse_angle_message(msg.data)
            if not raw_angles:
                return
            self._update_angle_values(raw_angles)
            if not self.latest_angle_telemetry.get("valid"):
                meta = dict(meta or {})
                meta.setdefault("received_at", time.time())
                meta.setdefault("valid", True)
                self.latest_angle_telemetry = self._build_angle_telemetry(meta)
            self._emit_angle_state()
        except Exception as e:
            rospy.logerr(f"Error parsing angles: {e}")

    def _voltage_cb(self, msg):
        """分光数据回调，兼容新的 JSON String 格式。"""
        try:
            data = json.loads(msg.data)
        except Exception:
            data = {"voltage": 0.0, "raw": msg.data}
        if not isinstance(data, dict):
            data = {"voltage": 0.0, "raw": data}

        server_received_at_ms = int(time.time() * 1000)
        try:
            source_sequence = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            source_sequence = 0
        self._voltage_sequence = max(self._voltage_sequence + 1, source_sequence)
        try:
            received_at_ms = int(data.get("received_at_ms") or server_received_at_ms)
        except (TypeError, ValueError):
            received_at_ms = server_received_at_ms
        if received_at_ms <= 0:
            received_at_ms = server_received_at_ms
        ingress_lag_ms = max(0, server_received_at_ms - received_at_ms)

        with self._realtime_lock:
            self._realtime_stats["received"] += 1
            self._realtime_stats["latest_ingress_lag_ms"] = ingress_lag_ms
            self._realtime_stats["max_ingress_lag_ms"] = max(
                self._realtime_stats["max_ingress_lag_ms"],
                ingress_lag_ms,
            )
            if ingress_lag_ms > MAX_REALTIME_SAMPLE_AGE_MS:
                self._realtime_stats["stale_dropped"] += 1
                return

        self.current_voltage = float(data.get('voltage', data.get('sample_voltage', 0.0)) or 0.0)
        self.current_absorbance = float(data.get('absorbance', 0.0) or 0.0)
        self.spectrometer_status = str(data.get('status', self.spectrometer_status))
        self.latest_spectrometer_payload = data
        raw_code = data.get("raw_code")
        is_detector_sample = (
            isinstance(raw_code, (int, float))
            and not isinstance(raw_code, bool)
        )
        with self._realtime_lock:
            if is_detector_sample:
                if (
                    self._last_realtime_voltage is not None
                    and self._last_realtime_voltage - self.current_voltage
                    > REALTIME_INPUT_DROP_THRESHOLD_V
                ):
                    self._realtime_stats["input_drop_20mv"] += 1
                self._last_realtime_voltage = self.current_voltage
            else:
                self._realtime_stats["non_detector_samples"] += 1
        try:
            source_timestamp_ms = int(data.get("source_timestamp_ms", data.get("timestamp_ms", 0)) or 0)
        except (TypeError, ValueError):
            source_timestamp_ms = 0
        realtime_sample = {
            "seq": self._voltage_sequence,
            "source_timestamp_ms": source_timestamp_ms,
            "received_at_ms": received_at_ms,
            "server_received_at_ms": server_received_at_ms,
            "ingress_lag_ms": ingress_lag_ms,
            "voltage": self.current_voltage,
            "absorbance": self.current_absorbance,
            "raw_code": raw_code,
            "valid": bool(data.get("valid", False)),
            "status": self.spectrometer_status,
            "reference_voltage": data.get("reference_voltage"),
            "baseline_voltage": data.get("baseline_voltage"),
            "baseline_set": data.get("baseline_set"),
        }
        with self._realtime_lock:
            self._realtime_stats["accepted"] += 1
            if len(self._voltage_realtime_buffer) >= REALTIME_BUFFER_CAPACITY:
                self._voltage_realtime_buffer.pop(0)
                self._realtime_stats["ui_dropped"] += 1
            self._voltage_realtime_buffer.append(realtime_sample)

        if self.automation_running:
            window = self.current_sample_window
            if window and not bool(data.get('simulated', False)) and not window.get('simulated'):
                status_bits = data.get('status')
                stress = isinstance(status_bits, int) and bool(status_bits & 0x10)
                if not stress:
                    window['spectrometer']['measurement'] = copy.deepcopy(data)
                    metric = resolve_pollution_metric(self.current_voltage, self.current_absorbance,
                                                      self._current_metric_config())
                    window['water_quality'] = {
                        'concentration': metric['concentration'] if data.get('valid') else None,
                        'unit': metric['concentration_unit'],
                        'calibration_id': metric['calibration_id'],
                        'method_name': metric['method_name'],
                    }
            sample_event_aggregate = bool(data.get("sample_event_id"))
            raw_summary = self._spectrometer_raw_summary(data)
            with self._mission_sample_lock:
                self._latest_mission_sample = {
                    "seq": self._voltage_sequence,
                    "voltage": self.current_voltage,
                    "absorbance": self.current_absorbance,
                    "raw_summary": raw_summary,
                    "sample_event_aggregate": sample_event_aggregate,
                }
            self._mission_record_event.set()
            self.voltage_history.append({
                "timestamp": datetime.now().isoformat(),
                "voltage": self.current_voltage,
                "absorbance": self.current_absorbance,
                "raw": raw_summary,
            })
            if len(self.voltage_history) > self.voltage_history_max:
                self.voltage_history = self.voltage_history[-self.voltage_history_max:]

    def _spectro_status_cb(self, msg):
        """分光采集状态回调。"""
        status = (msg.data or "").strip() or self.spectrometer_status
        self.spectrometer_status = status
        if self.socketio:
            self.socketio.emit('spectrometer_status', status)

    def _mission_status_cb(self, msg):
        """任务状态回调"""
        self.mission_status = msg.data
        waypoint_seq = self._parse_status_waypoint(msg.data)
        if waypoint_seq is not None:
            self.current_waypoint_seq = waypoint_seq
        if self.socketio:
            self.socketio.emit("survey_status", self._survey_status_snapshot())

    def _control_event_cb(self, msg):
        try:
            event = json.loads(msg.data)
            self.control_events.append(event)
            if len(self.control_events) > self.control_events_max:
                self.control_events = self.control_events[-self.control_events_max:]
            if self.socketio:
                self.socketio.emit('control_event', event)
        except Exception as e:
            rospy.logerr("Error parsing control event: %s", str(e))

    def _manual_status_cb(self, msg):
        try:
            data = json.loads(msg.data)
            self.manual_status = {
                "enabled": bool(data.get("enabled", False)),
                "automation_active": bool(data.get("automation_active", False)),
                "spectrometer_active": bool(data.get("spectrometer_active", False)),
            }
            if self.socketio:
                self.socketio.emit('manual_status', self.manual_status)
        except Exception as e:
            rospy.logerr("Error parsing manual status: %s", str(e))

    def _current_lab_config(self):
        return normalize_lab_config(self.config_manager.get().get("lab_mode", {}))

    @staticmethod
    def _sampling_event_status_summary(event_payload):
        if not isinstance(event_payload, dict):
            return None
        droplets = event_payload.get("droplets", [])
        droplets = droplets if isinstance(droplets, list) else []
        valid_count = event_payload.get("valid_count")
        try:
            valid_count = int(valid_count)
        except (TypeError, ValueError):
            valid_count = sum(1 for droplet in droplets if isinstance(droplet, dict) and droplet.get("valid"))
        position = event_payload.get("position", {})
        position = position if isinstance(position, dict) else {}
        route_ref = event_payload.get("route_ref", {})
        route_ref = route_ref if isinstance(route_ref, dict) else {}
        quality_flags = event_payload.get("quality_flags", [])
        quality_flags = quality_flags if isinstance(quality_flags, list) else []
        droplet_count = len(droplets)
        return {
            "event_id": str(event_payload.get("event_id", "")),
            "mode": str(event_payload.get("mode", "")),
            "analyte_id": str(event_payload.get("analyte_id", "")),
            "route_ref": dict(route_ref),
            "position": copy.deepcopy(position),
            "droplet_count": droplet_count,
            "valid_count": valid_count,
            "mean": event_payload.get("mean"),
            "median": event_payload.get("median"),
            "standard_deviation": event_payload.get("standard_deviation"),
            "quality_flags": list(quality_flags),
            "timestamp": event_payload.get("timestamp"),
            "progress_percent": 100.0 if droplet_count else 0.0,
        }

    def _lab_sample_event_cb(self, msg):
        try:
            data = json.loads(msg.data)
        except Exception as exc:
            rospy.logwarn("Invalid lab sample event JSON: %s", str(exc))
            return
        if not isinstance(data, dict):
            return
        try:
            event_payload = SamplingEvent.from_dict(data).to_dict()
            if isinstance(data.get('sample_record'), dict):
                event_payload['sample_record'] = copy.deepcopy(data['sample_record'])
        except (ModelParseError, CoordinateError, ValueError, TypeError) as exc:
            rospy.logwarn("Invalid lab sample event payload: %s", str(exc))
            return

        if self._data_recording_active():
            try:
                stored_event = self.data_manager.add_sampling_event(event_payload)
                if stored_event:
                    event_payload = stored_event
            except (ModelParseError, CoordinateError, ValueError, TypeError) as exc:
                rospy.logwarn("Failed to persist lab sample event: %s", str(exc))
                return

        self.latest_sampling_event = event_payload
        point = MissionDataManager._sampling_event_data_point(event_payload)
        self.current_voltage = float(point.get("voltage", 0.0) or 0.0)
        self.current_absorbance = float(point.get("absorbance", 0.0) or 0.0)
        self.spectrometer_status = "sample_event"

        summary = self._sampling_event_status_summary(event_payload) or {}
        raw = dict(summary)
        raw.update({
            "sample_event_id": summary.get("event_id"),
            "sample_event_mode": summary.get("mode"),
            "voltage": self.current_voltage,
            "absorbance": self.current_absorbance,
            "value": summary.get("mean"),
            "simulated": True,
            "valid": bool(summary.get("valid_count")),
        })
        route_ref = summary.get("route_ref") if isinstance(summary.get("route_ref"), dict) else {}
        if route_ref.get("waypoint_index") is not None:
            raw["waypoint_seq"] = route_ref.get("waypoint_index")
        self.latest_spectrometer_payload = raw

        if self.socketio:
            self.socketio.emit("sample_event", summary)
            self.socketio.emit("lab_status", self._lab_status_snapshot())

    def _lab_sampling_snapshot(self, lab_config):
        raw_status = str(self.latest_trigger_status.get("status", "") or "")
        status_lower = raw_status.lower()
        started_at = self.latest_trigger_status.get("received_at")
        sim_cfg = lab_config.get("sim", {}) if isinstance(lab_config.get("sim"), dict) else {}
        duration_s = max(0.0, float(sim_cfg.get("sample_dwell_s", 0.0) or 0.0))
        active = "sampling_started" in status_lower and self.automation_running
        elapsed_s = 0.0
        if active and started_at:
            try:
                elapsed_s = max(0.0, (datetime.now() - datetime.fromisoformat(started_at)).total_seconds())
            except ValueError:
                elapsed_s = 0.0
        progress = 100.0 if "sampling_stopped" in status_lower else 0.0
        if active and duration_s > 0:
            progress = min(99.0, max(0.0, (elapsed_s / duration_s) * 100.0))
        remaining_s = max(0.0, duration_s - elapsed_s) if active and duration_s > 0 else 0.0
        snapshot = {
            "active": bool(active),
            "status": raw_status,
            "mission_status": self.mission_status,
            "started_at": started_at,
            "duration_s": duration_s,
            "elapsed_s": round(elapsed_s, 3),
            "remaining_s": round(remaining_s, 3),
            "progress_percent": round(progress, 1),
        }
        latest_event = self._sampling_event_status_summary(self.latest_sampling_event)
        if latest_event:
            snapshot["latest_event"] = latest_event
            snapshot["droplet_count"] = latest_event["droplet_count"]
            snapshot["valid_count"] = latest_event["valid_count"]
            snapshot["aggregate_value"] = latest_event["mean"]
        return snapshot

    def _lab_signal_snapshot(self):
        raw = self.latest_spectrometer_payload if isinstance(self.latest_spectrometer_payload, dict) else {}
        return {
            "value": self.current_voltage,
            "absorbance": self.current_absorbance,
            "status": self.spectrometer_status,
            "simulated": bool(raw.get("simulated", False)),
            "valid": bool(raw.get("valid", False)),
            "pollution_value": raw.get("value"),
            "waypoint_seq": raw.get("waypoint_seq"),
            "timestamp": raw.get("timestamp"),
            "raw": self._spectrometer_raw_summary(raw),
        }

    @staticmethod
    def _spectrometer_raw_summary(raw):
        if not isinstance(raw, dict):
            return {}
        allowed = (
            "sample_event_id",
            "sample_event_mode",
            "droplet_count",
            "valid_count",
            "voltage",
            "sample_voltage",
            "absorbance",
            "value",
            "simulated",
            "valid",
            "status",
            "reference_voltage",
            "baseline_voltage",
            "baseline_set",
            "waypoint_seq",
            "timestamp",
            "timestamp_ms",
            "source_timestamp_ms",
            "received_at",
            "received_at_ms",
            "seq",
            "raw_code",
        )
        summary = {key: raw[key] for key in allowed if key in raw}
        if "droplets" in raw:
            droplets = raw.get("droplets")
            summary["droplets_omitted"] = len(droplets) if isinstance(droplets, list) else True
        return summary

    @staticmethod
    def _live_data_point_summary(point):
        if not isinstance(point, dict):
            return point
        sanitized = dict(point)
        raw = sanitized.get("raw")
        if isinstance(raw, dict):
            sanitized["raw"] = WebConfigServer._spectrometer_raw_summary(raw)
        sanitized.pop("droplets", None)
        return sanitized

    def _lab_status_snapshot(self):
        lab_config = self._current_lab_config()
        status = copy.deepcopy(self.lab_status)
        status["sampling"] = self._lab_sampling_snapshot(lab_config)
        status["signal"] = self._lab_signal_snapshot()
        status["trigger_status"] = dict(self.latest_trigger_status)
        return status

    def _push_lab_mission(self, lab_config):
        """把实验虚拟航线下发给 lab_sim 节点 (mission 指令)。"""
        if not self.lab_sim_command_pub:
            return
        runtime_mission = _lab_runtime_mission((lab_config.get("mission", {}) or {}))
        waypoints = runtime_mission.get("waypoints", [])
        msg = String()
        msg.data = json.dumps({"cmd": "mission", "waypoints": waypoints, "start": False}, ensure_ascii=False)
        self.lab_sim_command_pub.publish(msg)

    def _lab_sim_status_cb(self, msg):
        """Handle simulated lab navigation state and feed the map/data path."""
        try:
            data = json.loads(msg.data)
        except Exception:
            return
        if not isinstance(data, dict):
            return

        virtual_propulsion = data.get("virtual_propulsion", {})
        if not isinstance(virtual_propulsion, dict):
            virtual_propulsion = {}
        mission = data.get("mission", {})
        if not isinstance(mission, dict):
            mission = {}
        self.lab_status = {
            "enabled": True,
            "running": bool(data.get("running", False)),
            "position_source": "lab_sim",
            "speed_mps": float(data.get("speed_mps", 0.0) or 0.0),
            "heading_deg": float(data.get("heading_deg", 0.0) or 0.0),
            "mission": {
                "active": bool(mission.get("active", False)),
                "total": int(mission.get("total", 0) or 0),
                "target_seq": mission.get("target_seq"),
                "reached_count": int(mission.get("reached_count", 0) or 0),
                "completed": bool(mission.get("completed", False)),
                "waiting_sampling_done": bool(mission.get("waiting_sampling_done", False)),
            },
            "virtual_propulsion": {
                "left": float(virtual_propulsion.get("left", 0.0) or 0.0),
                "right": float(virtual_propulsion.get("right", 0.0) or 0.0),
                "real_output_enabled": bool(virtual_propulsion.get("real_output_enabled", False)),
            },
        }
        lab_cfg = self._current_lab_config()
        allow_sim_pos = not (
            lab_cfg.get("enabled")
            and lab_cfg.get("position_source", "lab_sim") != "lab_sim"
        )
        position = make_lab_position_snapshot(
            data.get("lat"),
            data.get("lng"),
            data.get("alt"),
            timestamp=data.get("timestamp"),
        )
        if position and allow_sim_pos:
            position["speed_mps"] = self.lab_status["speed_mps"]
            position["heading_deg"] = self.lab_status["heading_deg"]
            position["virtual_propulsion"] = dict(self.lab_status["virtual_propulsion"])
            position["monotonic_ms"] = round(time.monotonic() * 1000.0, 3)
            self.current_position = position
            self.live_track_points.append(position)
            if len(self.live_track_points) > MAX_LIVE_TRACK_POINTS:
                self.live_track_points = self.live_track_points[-MAX_LIVE_TRACK_POINTS:]
            with self._sample_lifecycle_lock:
                self._record_gnss_track_point(position, valid=True)
                if self._data_recording_active():
                    self.data_manager.add_track_point(position)
            if self.socketio:
                self.socketio.emit("map_position", position)
        with self._sample_lifecycle_lock:
            if self.data_recording_source == "lab" and not self._lab_mission_recording_active():
                self._stop_data_recording_if_active()
        if self.socketio:
            self.socketio.emit("lab_status", self._lab_status_snapshot())

    def _ensure_gnss_preroll_buffer(self):
        buf = getattr(self, "_gps_preroll_buffer", None)
        if buf is None:
            buf = deque(maxlen=36000)
            self._gps_preroll_buffer = buf
        return buf

    def _ensure_gnss_track_lock(self):
        lock = getattr(self, "_gnss_track_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._gnss_track_lock = lock
        return lock

    @staticmethod
    def _normalize_track_point_record(item, valid=None, source_timestamp_ms=None, default_preroll=False):
        pos = dict(item or {})
        received_at = finite(pos.get("received_at"))
        if received_at is None:
            ts = pos.get("timestamp")
            if isinstance(ts, str):
                try:
                    received_at = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    received_at = None
        had_explicit_time = received_at is not None
        if received_at is None and valid is not None:
            received_at = time.time()
        monotonic_ms = finite(pos.get("monotonic_ms"))
        if monotonic_ms is None and valid is not None and not had_explicit_time:
            monotonic_ms = round(time.monotonic() * 1000.0, 3)
        received_at_ms = coerce_received_at_ms(pos.get("received_at_ms"), received_at)
        wgs84 = pos.get("wgs84") if isinstance(pos.get("wgs84"), dict) else {}
        gcj02 = pos.get("gcj02") if isinstance(pos.get("gcj02"), dict) else {}
        lat = finite(pos.get("wgs84_lat", pos.get("lat", wgs84.get("lat"))))
        lng = finite(pos.get("wgs84_lng", pos.get("lng", pos.get("lon", wgs84.get("lng")))))
        gcj_lat = finite(pos.get("gcj02_lat", gcj02.get("lat")))
        gcj_lng = finite(pos.get("gcj02_lng", gcj02.get("lng")))
        coords_ok = (
            lat is not None
            and lng is not None
            and -90.0 <= lat <= 90.0
            and -180.0 <= lng <= 180.0
        )
        explicit_valid = pos.get("valid")
        if explicit_valid is None and "gps_valid" in pos and pos.get("gps_valid") is not None:
            explicit_valid = pos.get("gps_valid")
        resolved_valid = (True if explicit_valid is None else bool(explicit_valid)) if valid is None else bool(valid)
        if valid is True and not coords_ok:
            return None
        if resolved_valid and not coords_ok:
            resolved_valid = False
        source = str(pos.get("position_source") or ("gps_lost" if not resolved_valid else "real"))
        return {
            "received_at": float(received_at) if received_at is not None else None,
            "received_at_ms": int(received_at_ms) if received_at_ms is not None else None,
            "monotonic_ms": float(monotonic_ms) if monotonic_ms is not None else None,
            "source_timestamp_ms": finite(
                source_timestamp_ms if source_timestamp_ms is not None else pos.get("source_timestamp_ms")
            ),
            "wgs84_lat": float(lat) if resolved_valid and lat is not None else None,
            "wgs84_lng": float(lng) if resolved_valid and lng is not None else None,
            "gcj02_lat": float(gcj_lat) if resolved_valid and gcj_lat is not None else None,
            "gcj02_lng": float(gcj_lng) if resolved_valid and gcj_lng is not None else None,
            "alt": finite(pos.get("alt")),
            "speed_mps": finite(pos.get("speed_mps")),
            "navsat_status": pos.get("navsat_status"),
            "gps_fix_type": pos.get("gps_fix_type"),
            "hdop": finite(pos.get("hdop")),
            "position_source": source,
            "simulated": bool(pos.get("simulated", source == "lab_sim")),
            "valid": resolved_valid,
            "preroll": bool(pos.get("preroll", default_preroll)),
        }

    def _record_gnss_track_point(self, position, valid=True, source_timestamp_ms=None):
        point = self._normalize_track_point_record(
            position, valid=bool(valid), source_timestamp_ms=source_timestamp_ms, default_preroll=False
        )
        if point is None:
            return None
        with self._ensure_gnss_track_lock():
            buf = self._ensure_gnss_preroll_buffer()
            buf.append(point)
            mono_ms = finite(point.get("monotonic_ms"))
            if mono_ms is not None:
                mono_cutoff_ms = float(mono_ms) - 600_000.0
                wall_cutoff = (
                    float(point["received_at"]) - 600.0
                    if finite(point.get("received_at")) is not None else None
                )
                while buf:
                    head_mono = finite(buf[0].get("monotonic_ms"))
                    if head_mono is not None:
                        if float(head_mono) < mono_cutoff_ms:
                            buf.popleft()
                            continue
                        break
                    head_wall = finite(buf[0].get("received_at"))
                    if head_wall is None or (wall_cutoff is not None and float(head_wall) < wall_cutoff):
                        buf.popleft()
                        continue
                    break
            else:
                cutoff = float(point["received_at"]) - 600.0
                while buf and (finite(buf[0].get("received_at")) is None or float(buf[0]["received_at"]) < cutoff):
                    buf.popleft()
            if getattr(self, "_data_recording_active", None) and self._data_recording_active():
                mission_id = (
                    (getattr(self.data_manager, "current_mission_data", None) or {}).get("mission_id")
                    if getattr(self, "data_manager", None) else None
                )
                if mission_id and hasattr(self, "sample_storage"):
                    try:
                        self.sample_storage.append_track_point(mission_id, point)
                    except Exception as exc:
                        rospy.logwarn("Failed to append GNSS track point: %s", str(exc))
        return point

    def _gps_diagnostics_cb(self, msg):
        try:
            evidence = json.loads(msg.data)
            if isinstance(evidence, dict) and isinstance(evidence.get('records'), dict):
                self._gps_evidence = evidence
                lab = self._current_lab_config()
                if lab.get("enabled") and lab.get("position_source", "lab_sim") == "lab_sim":
                    return
                diag = self._gps_diagnostics_snapshot()
                is_valid = bool(diag.get('map_position_valid'))
                with self._ensure_gnss_track_lock():
                    prev_valid = getattr(self, '_last_gps_valid_state', None)
                    self._last_gps_valid_state = is_valid
                    if prev_valid is True and not is_valid:
                        self._record_gnss_track_point(
                            {
                                'received_at': time.time(),
                                'monotonic_ms': round(time.monotonic() * 1000.0, 3),
                                'position_source': 'gps_lost',
                                'simulated': False,
                            },
                            valid=False,
                        )
        except (TypeError, ValueError):
            pass

    def _gps_diagnostics_snapshot(self):
        limit = rospy.get_param('/mavlink_trigger_node/sampling_max_position_age_s', 2.0) if not self.standalone else 2.0
        result = diagnose(getattr(self, '_gps_evidence', {}), self._latest_real_gps,
                          getattr(self, '_gps_mavros', {}), limit)
        result['last_valid_gps_at'] = getattr(self, '_last_valid_gps_at', None)
        return result

    def _map_position_snapshot(self):
        position = copy.deepcopy(self.current_position)
        if position and position.get('position_source') == 'real':
            position['gps_valid'] = self._gps_diagnostics_snapshot()['map_position_valid']
            position['last_valid'] = not position['gps_valid']
            stamp = finite(position.get('received_at'))
            position['age_s'] = max(0, time.time() - stamp) if stamp is not None else None
        return position

    def _gps_cb(self, msg):
        """GPS 回调：缓存 WGS84 船位，并生成高德展示用 GCJ-02 坐标。

        实验模式 (position_source=lab_sim) 下忽略真实 GPS, 由 lab_sim 独占船位,
        避免真实 GPS 与虚拟船位同时写入导致地图船位跳变。
        """
        # Separate hardware fix from the display position, even in lab_real mode.
        self._latest_real_gps = navsat_position(msg)
        lab = self._current_lab_config()
        if lab.get("enabled") and lab.get("position_source", "lab_sim") == "lab_sim":
            return
        if not self._gps_diagnostics_snapshot()['map_position_valid']:
            with self._ensure_gnss_track_lock():
                prev_valid = getattr(self, '_last_gps_valid_state', None)
                record_lost = prev_valid is True or (prev_valid is None and self._data_recording_active())
                self._last_gps_valid_state = False
                if record_lost:
                    self._record_gnss_track_point(
                        {
                            'received_at': time.time(),
                            'monotonic_ms': round(time.monotonic() * 1000.0, 3),
                            'position_source': 'gps_lost',
                            'simulated': False,
                        },
                        valid=False,
                    )
            return
        self._last_valid_gps_at = self._latest_real_gps['received_at']
        position = make_position_snapshot(
            getattr(msg, "latitude", None),
            getattr(msg, "longitude", None),
            getattr(msg, "altitude", None),
            source="real",
            lab_mode=False,
        )
        if not position:
            return
        position["received_at"] = time.time()
        position["monotonic_ms"] = round(time.monotonic() * 1000.0, 3)
        position['gps_valid'] = True
        position['last_valid'] = False
        gps_fix_type = getattr(msg, "fix_type", None)
        status = getattr(msg, "status", None)
        if gps_fix_type is None and status is not None:
            gps_fix_type = getattr(status, "status", None)
        if gps_fix_type is not None:
            try:
                position["gps_fix_type"] = int(gps_fix_type)
            except (TypeError, ValueError):
                position["gps_fix_type"] = gps_fix_type
        hdop = _to_float_or_none(getattr(msg, "hdop", None))
        if hdop is not None:
            position["hdop"] = hdop
        speed_mps = _to_float_or_none(getattr(msg, "speed_mps", None))
        if speed_mps is not None:
            position["speed_mps"] = speed_mps
        self.current_position = position
        self.live_track_points.append(position)
        if len(self.live_track_points) > MAX_LIVE_TRACK_POINTS:
            self.live_track_points = self.live_track_points[-MAX_LIVE_TRACK_POINTS:]
        latest_real = self._latest_real_gps if isinstance(self._latest_real_gps, dict) else {}
        with self._ensure_gnss_track_lock():
            self._last_gps_valid_state = True
            self._record_gnss_track_point(
                position,
                valid=True,
                source_timestamp_ms=latest_real.get("source_timestamp_ms"),
            )
        if self._data_recording_active():
            self.data_manager.add_track_point(position)
        if self.socketio:
            self.socketio.emit("map_position", position)

    @staticmethod
    def _route_snapshot_id(waypoints):
        compact = []
        for wp in waypoints or []:
            coord = wp.get("wgs84") if isinstance(wp, dict) else None
            if not isinstance(coord, dict):
                continue
            compact.append({
                "seq": wp.get("seq"),
                "lat": _to_float_or_none(coord.get("lat")),
                "lng": _to_float_or_none(coord.get("lng")),
            })
        if not compact:
            return None
        payload = json.dumps(compact, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]

    def _waypoints_cb(self, msg):
        """MAVROS 航点列表回调：缓存航线，用于地图叠加。"""
        waypoints = []
        raw_waypoints = list(getattr(msg, "waypoints", []) or [])
        has_non_route_items = any(
            int(getattr(wp, "command", MAV_CMD_NAV_WAYPOINT) or 0) != MAV_CMD_NAV_WAYPOINT
            for wp in raw_waypoints[1:]
        )
        for raw_seq, wp in enumerate(raw_waypoints):
            command = int(getattr(wp, "command", MAV_CMD_NAV_WAYPOINT) or 0)
            if command != MAV_CMD_NAV_WAYPOINT:
                continue
            if raw_seq == 0 and has_non_route_items:
                continue
            lat = getattr(wp, "x_lat", None)
            lng = getattr(wp, "y_long", None)
            alt = getattr(wp, "z_alt", None)
            position = make_position_snapshot(lat, lng, alt)
            if not position:
                continue
            waypoints.append({
                "seq": len(waypoints),
                "command": command,
                "frame": getattr(wp, "frame", None),
                "is_current": bool(getattr(wp, "is_current", False)),
                "autocontinue": bool(getattr(wp, "autocontinue", False)),
                **position,
            })
        self.route_waypoints = waypoints
        self.route_snapshot_id = self._route_snapshot_id(waypoints)
        self.route_source = "mavros" if waypoints else "none"
        if self._data_recording_active():
            self.data_manager.set_route_waypoints(waypoints)
        if self.socketio:
            self.socketio.emit("map_route", waypoints)

    def _apply_uploaded_mission_route(self, nav_waypoints):
        waypoints = []
        for seq, wp in enumerate(nav_waypoints or []):
            position = make_position_snapshot(wp.get("lat"), wp.get("lng"), wp.get("alt", 0.0))
            if not position:
                continue
            waypoints.append({
                "seq": int(wp.get("seq", seq)),
                "command": MAV_CMD_NAV_WAYPOINT,
                "frame": 3,
                "is_current": seq == 0,
                "autocontinue": True,
                **position,
            })
        self.route_waypoints = waypoints
        self.route_snapshot_id = self._route_snapshot_id(waypoints)
        self.route_source = "web_upload" if waypoints else "none"
        if self._data_recording_active():
            self.data_manager.set_route_waypoints(waypoints)
        if self.socketio:
            self.socketio.emit("map_route", waypoints)

    @staticmethod
    def _parse_status_waypoint(status):
        parts = str(status or "").split(":")
        if len(parts) < 2:
            return None
        try:
            return int(parts[1])
        except (TypeError, ValueError):
            return None

    def _current_metric_config(self):
        return self.config_manager.get().get("pollution_metric", {})

    def _current_mapping_profile(self):
        return normalize_mapping_profile_config(
            self.config_manager.get().get("mapping_profile", {})
        )

    def _survey_status_snapshot(self):
        mission_upper = str(self.mission_status or "").upper()
        return {
            "mission_status": self.mission_status,
            "surveying": (
                mission_upper.startswith("SURVEYING")
                or mission_upper.startswith("WAITING_STABLE:SURVEY_PREFLIGHT")
            ),
            "trigger_status": dict(self.latest_trigger_status),
            "last_gate": dict(self.latest_survey_gate) if isinstance(self.latest_survey_gate, dict) else None,
            "last_sample_done_at": self.latest_survey_sample_done_at,
            "mapping_profile": self._current_mapping_profile(),
        }

    def _resolve_prewarm_bbox(self, client_bbox):
        """预热范围: 优先航点包络(wgs84, 匹配谷歌国际版底图), 无航点回退到前端当前视野。

        返回 (min_lng, min_lat, max_lng, max_lat) 或 None。
        """
        lngs, lats = [], []
        for wp in (self.route_waypoints or []):
            coord = wp.get("wgs84") or wp.get("gcj02") if isinstance(wp, dict) else None
            if isinstance(coord, dict):
                lng, lat = coord.get("lng"), coord.get("lat")
                if isinstance(lng, (int, float)) and isinstance(lat, (int, float)):
                    lngs.append(float(lng))
                    lats.append(float(lat))
        if lngs and lats:
            pad = 0.003  # 约 300m 余量, 覆盖航线两侧岸线
            return (min(lngs) - pad, min(lats) - pad,
                    max(lngs) + pad, max(lats) + pad)
        # 回退: 前端当前视野 bbox
        if isinstance(client_bbox, dict):
            try:
                return (float(client_bbox["min_lng"]), float(client_bbox["min_lat"]),
                        float(client_bbox["max_lng"]), float(client_bbox["max_lat"]))
            except (KeyError, TypeError, ValueError):
                return None
        return None

    def _emit_prewarm_progress(self, status):
        if self.socketio:
            self.socketio.emit("map_prewarm_progress", status)

    @staticmethod
    def _probe_online():
        """探测能否到达谷歌瓦片端点, 用于在线/离线状态显示。"""
        try:
            req = mtc.Request(
                "https://mt0.google.com/vt/lyrs=s&hl=en&x=0&y=0&z=1",
                headers={"User-Agent": "USV-OfflineMap/1.0",
                         "Referer": "https://www.google.com/maps"})
            resp = mtc.urlopen(req, timeout=2.5)
            resp.read(64)
            return True
        except Exception:
            return False


    def _current_live_samples(self):
        data = getattr(self.data_manager, "current_mission_data", {})
        if isinstance(data, dict):
            points = list(data.get("data_points", []) or [])
            return [self._live_data_point_summary(point) for point in points[-MAX_LIVE_DATA_POINTS:]]
        return []

    def _current_live_mission_data(self):
        data = getattr(self.data_manager, "current_mission_data", {})
        live_data = dict(data) if isinstance(data, dict) else {}
        live_data.setdefault("mission_id", "live")
        live_data.setdefault("name", "live")
        live_data["data_points"] = self._current_live_samples()
        live_data["track_points"] = self.live_track_points[-MAX_LIVE_TRACK_POINTS:]
        live_data["route_waypoints"] = self.route_waypoints
        return live_data

    def _build_live_surface(self, metric="auto", size=DEFAULT_SURFACE_SIZE, power=2.0, include_lab=False):
        return self._build_idw_surface(
            self._current_live_mission_data(),
            metric,
            size=size,
            power=power,
            include_lab=include_lab,
        )

    @staticmethod
    def _is_download_request():
        return str(request.args.get("download", "")).strip().lower() in ("1", "true", "yes", "on")

    @staticmethod
    def _json_download_response(payload, filename):
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": attachment_header(filename)},
        )

    @staticmethod
    def _point_display_coord(point):
        coord = (point.get("wgs84") or point.get("gcj02")) if isinstance(point, dict) else None
        if not isinstance(coord, dict):
            return None
        lat = _to_float_or_none(coord.get("lat"))
        lng = _to_float_or_none(coord.get("lng"))
        if lat is None or lng is None:
            return None
        return lng, lat

    @staticmethod
    def _point_quality_flags(point):
        quality = point.get("quality") if isinstance(point, dict) else None
        quality = quality if isinstance(quality, dict) else {}
        flags = []
        if quality.get("spectrometer_valid") is False:
            flags.append("spectrometer_invalid")
        if quality.get("gps_valid") is False:
            flags.append("gps_invalid")
        if quality.get("baseline_set") is False:
            flags.append("baseline_unset")
        if point.get("lab_mode"):
            flags.append("lab_mode")
        return "|".join(flags)

    @staticmethod
    def _point_metric_config_snapshot(point):
        quality = point.get("quality") if isinstance(point, dict) else None
        quality = quality if isinstance(quality, dict) else {}
        snapshot = quality.get("metric_config_snapshot")
        if isinstance(snapshot, dict):
            return snapshot
        return point if isinstance(point, dict) else {}

    @staticmethod
    def _surface_metric_name(point, metric):
        metric_name = (metric or "auto").strip().lower()
        if metric_name == "auto":
            metric_name = point.get("metric_used") or (
                "concentration" if point.get("concentration") is not None else "absorbance"
            )
        if metric_name == "concentration" and point.get("concentration") is None and point.get("absorbance") is not None:
            metric_name = "absorbance"
        if metric_name not in ("concentration", "voltage", "absorbance"):
            metric_name = "absorbance"
        return metric_name

    def _surface_raw_metric_value(self, point, metric):
        metric_name = self._surface_metric_name(point, metric)
        if metric_name == "concentration":
            return point.get("concentration")
        if metric_name == "voltage":
            return point.get("voltage")
        return point.get("absorbance")

    def _surface_metric_metadata(self, point, metric):
        metric_name = self._surface_metric_name(point or {}, metric)
        if metric_name == "voltage":
            return "voltage", "V"
        if metric_name == "concentration":
            cfg = self._point_metric_config_snapshot(point or {})
            label = (
                (point or {}).get("concentration_display_name")
                or (point or {}).get("pollutant_name")
                or cfg.get("display_name")
                or cfg.get("pollutant_name")
                or "concentration"
            )
            unit = (point or {}).get("concentration_unit") or cfg.get("unit") or ""
            return str(label), str(unit)
        return "absorbance", ""

    def _point_surface_exclusion_reason(self, point, metric="auto", include_lab=False):
        if not isinstance(point, dict):
            return "invalid_point"
        if point.get("lab_mode") and not include_lab:
            return "lab_excluded"
        coord = self._point_display_coord(point)
        if not coord:
            return "missing_gps"

        quality = point.get("quality") if isinstance(point, dict) else None
        quality = quality if isinstance(quality, dict) else {}
        if quality.get("spectrometer_valid") is False:
            return "spectrometer_invalid"
        if quality.get("gps_valid") is False and not (include_lab and point.get("lab_mode")):
            return "gps_invalid"

        raw_value = self._surface_raw_metric_value(point, metric)
        value = _to_float_or_none(raw_value)
        if value is None:
            if raw_value is not None:
                try:
                    raw_float = float(raw_value)
                except (TypeError, ValueError):
                    raw_float = None
                if raw_float is not None and not math.isfinite(raw_float):
                    return "non_finite_metric"
            return "missing_metric"

        if self._surface_metric_name(point, metric) == "concentration":
            cfg = self._point_metric_config_snapshot(point)
            min_valid = _to_float_or_none(cfg.get("min_valid"))
            max_valid = _to_float_or_none(cfg.get("max_valid"))
            if min_valid is not None and value < min_valid:
                return "below_min_valid"
            if max_valid is not None and value > max_valid:
                return "above_max_valid"
        return ""

    def _point_surface_contract(self, point, metric="auto", include_lab=False):
        reason = self._point_surface_exclusion_reason(
            point,
            metric,
            include_lab=include_lab,
        )
        return not bool(reason), reason

    def _mission_csv_text(self, data):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "timestamp", "voltage", "absorbance", "concentration",
            "concentration_unit", "metric_used", "wgs84_lat", "wgs84_lng",
            "gcj02_lat", "gcj02_lng", "position_source", "lab_mode",
            "waypoint_seq", "step_index", "loop_index", "pollutant_name",
            "method_name", "calibration_id", "quality_flags",
            "valid_for_surface", "excluded_reason",
        ])
        for point in data.get("data_points", []):
            wgs84 = point.get("wgs84", {}) if isinstance(point.get("wgs84"), dict) else {}
            gcj02 = point.get("gcj02", {}) if isinstance(point.get("gcj02"), dict) else {}
            valid_for_surface, excluded_reason = self._point_surface_contract(
                point,
                "auto",
                include_lab=False,
            )
            writer.writerow([
                point.get("timestamp", ""), point.get("voltage", ""),
                point.get("absorbance", ""), point.get("concentration", ""),
                point.get("concentration_unit", ""), point.get("metric_used", ""),
                wgs84.get("lat", ""), wgs84.get("lng", ""),
                gcj02.get("lat", ""), gcj02.get("lng", ""),
                point.get("position_source", ""), point.get("lab_mode", False),
                point.get("waypoint_seq", ""), point.get("step_index", ""),
                point.get("loop_index", ""), point.get("pollutant_name", ""),
                point.get("method_name", ""), point.get("calibration_id", ""),
                self._point_quality_flags(point),
                "true" if valid_for_surface else "false",
                excluded_reason,
            ])
        return output.getvalue()

    @staticmethod
    def _raw_csv_columns(sample_id_first=False):
        columns = [
            "frame_index", "received_at", "received_at_ms", "source_timestamp_ms",
            "timestamp_ms", "seq", "tca_channel", "voltage", "absorbance",
            "raw_code", "valid", "status", "i2c_error", "not_configured", "saturated",
            "loop_index",
        ]
        sample_columns = [
            "mission_id", "sample_name", "sample_started_at", "wgs84_lat", "wgs84_lng",
            "position_source", "simulated", "sample_outcome",
        ]
        if sample_id_first:
            return ["sample_id"] + columns + sample_columns
        return columns + ["sample_id"] + sample_columns

    @staticmethod
    def _raw_csv_row(frame, frame_index):
        return [
            frame_index,
            frame.get("received_at"),
            frame.get("received_at_ms"),
            frame.get("source_timestamp_ms"),
            frame.get("timestamp_ms"),
            frame.get("seq"),
            frame.get("tca_channel"),
            frame.get("voltage"),
            frame.get("absorbance"),
            frame.get("raw_code"),
            frame.get("valid"),
            frame.get("status"),
            frame.get("i2c_error"),
            frame.get("not_configured"),
            frame.get("saturated"),
            frame.get("loop_index"),
        ]

    @staticmethod
    def _track_csv_columns():
        return [
            "track_index", "received_at", "received_at_ms", "source_timestamp_ms",
            "wgs84_lat", "wgs84_lng", "gcj02_lat", "gcj02_lng", "alt", "speed_mps",
            "navsat_status", "gps_fix_type", "hdop", "position_source", "simulated",
            "valid", "preroll",
        ]

    def _iter_mission_track_csv_chunks(self, data):
        mission_id = safe_id((data or {}).get("mission_id"), "mission")
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(self._track_csv_columns())
        yield output.getvalue()

        def _point_stream():
            yielded_any = False
            if hasattr(self, "sample_storage"):
                for pt in self.sample_storage.iter_track_points(mission_id):
                    if isinstance(pt, dict):
                        yielded_any = True
                        yield pt
            if not yielded_any:
                legacy_points = (data or {}).get("track_points") or (data or {}).get("track") or []
                for item in legacy_points:
                    if not isinstance(item, dict):
                        continue
                    normalized = self._normalize_track_point_record(item, valid=None, default_preroll=False)
                    if normalized is not None:
                        yield normalized

        last_received_ms = None
        for index, point in enumerate(_point_stream()):
            output.seek(0)
            output.truncate(0)
            received_at = finite(point.get("received_at"))
            received_at_ms = coerce_received_at_ms(
                point.get("received_at_ms"), received_at, min_ms=last_received_ms
            )
            if received_at_ms is not None:
                last_received_ms = received_at_ms
            writer.writerow([
                index,
                received_at,
                received_at_ms,
                point.get("source_timestamp_ms"),
                point.get("wgs84_lat"),
                point.get("wgs84_lng"),
                point.get("gcj02_lat"),
                point.get("gcj02_lng"),
                point.get("alt"),
                point.get("speed_mps"),
                point.get("navsat_status"),
                point.get("gps_fix_type"),
                point.get("hdop"),
                point.get("position_source"),
                point.get("simulated"),
                point.get("valid", True),
                point.get("preroll", False),
            ])
            yield output.getvalue()

    @staticmethod
    def _raw_csv_sample_values(mission_id, window):
        start = window.get("gps_start")
        start = start if isinstance(start, dict) else {}
        lat = finite(window.get("latitude", start.get("lat")))
        lng = finite(window.get("longitude", start.get("lng")))
        if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
            lat = lng = None
        source = window.get("position_source") or start.get("position_source")
        return [
            mission_id, window.get("sample_name"), window.get("start_time") or window.get("timestamp_start"), lat, lng,
            source, bool(window.get("simulated")) or source == "lab_sim",
            window.get("outcome") or ("running" if window.get("state") == "open" else "unknown"),
        ]

    def _iter_raw_csv_chunks(self, mission_id, windows, sample_id_first=False):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(self._raw_csv_columns(sample_id_first))
        yield output.getvalue()
        last_received_ms = None
        for window in windows:
            sample_id = safe_id(window.get("sample_id"), "sample")
            if sample_id != str(window.get("sample_id")):
                continue
            sample_values = self._raw_csv_sample_values(mission_id, window)
            last_received_ms = None
            for index, raw_frame in enumerate(self.sample_storage.iter_raw_frames(mission_id, sample_id)):
                frame = dict(raw_frame)
                received_at = finite(frame.get("received_at"))
                received_at_ms = coerce_received_at_ms(
                    frame.get("received_at_ms"), received_at, min_ms=last_received_ms
                )
                if received_at_ms is not None:
                    last_received_ms = received_at_ms
                    frame["received_at_ms"] = received_at_ms
                output.seek(0)
                output.truncate(0)
                row = self._raw_csv_row(frame, index)
                row = [sample_id] + row if sample_id_first else row + [sample_id]
                writer.writerow(row + sample_values)
                yield output.getvalue()

    def _iter_mission_raw_csv_chunks(self, data):
        return self._iter_raw_csv_chunks(
            safe_id(data.get("mission_id"), "mission"),
            self.sample_storage.list_windows(data),
            sample_id_first=True,
        )

    def _build_mission_archive(self, data):
        mission_id = safe_id(data.get("mission_id"), "mission")
        root = data.get('file_stem') or "mission_%s" % mission_id
        archive_file = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b")
        try:
            with zipfile.ZipFile(archive_file, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    root + "/mission.json",
                    json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
                )
                archive.writestr(root + "/summary.csv", self._mission_csv_text(data).encode("utf-8"))
                # Window closure is a storage lifecycle, never a success result.
                results = io.StringIO()
                columns = ['sample_id', 'sample_name', 'mission_name', 'file_stem', 'attempt_id', 'state', 'outcome', 'terminal_reason',
                           'preflight_phase', 'terminal_reason_at', 'cleanup_failed',
                           'spectrometer_age_s', 'owner_age_s', 'start_admission', 'cleanup_result']
                writer = csv.DictWriter(results, fieldnames=columns, extrasaction='ignore')
                writer.writeheader()
                for window in self.sample_storage.list_windows(data):
                    row = dict(window, outcome=window.get('outcome') or 'unknown')
                    row['cleanup_result'] = json.dumps(window['cleanup_result'], ensure_ascii=False) if window.get('cleanup_result') is not None else ''
                    writer.writerow(row)
                archive.writestr(root + '/sample_results.csv', results.getvalue().encode('utf-8'))
                with archive.open(root + "/raw.csv", "w") as csv_file:
                    for chunk in self._iter_mission_raw_csv_chunks(data):
                        csv_file.write(chunk.encode("utf-8"))
                with archive.open(root + "/track.csv", "w") as csv_file:
                    for chunk in self._iter_mission_track_csv_chunks(data):
                        csv_file.write(chunk.encode("utf-8"))
                track_path = self.sample_storage.track_abspath(mission_id) if hasattr(self, "sample_storage") else None
                if track_path and os.path.isfile(track_path):
                    archive.write(track_path, root + "/raw/gnss_track.jsonl")
                for window in self.sample_storage.list_windows(data):
                    sample_id = safe_id(window.get("sample_id"), "sample")
                    stem = window.get('file_stem') or sample_id
                    spectrometer = window.get("spectrometer")
                    raw_file = spectrometer.get("raw_file") if isinstance(spectrometer, dict) else None
                    if raw_file:
                        raw_path = self.sample_storage._raw_abspath(str(raw_file))
                        if os.path.isfile(raw_path):
                            archive.write(raw_path, root + "/raw/%s.jsonl" % stem)
                    with archive.open(root + "/raw_csv/%s.csv" % stem, "w") as csv_file:
                        for chunk in self._iter_raw_csv_chunks(mission_id, [window]):
                            csv_file.write(chunk.encode("utf-8"))
            archive_file.seek(0)
            return archive_file
        except Exception:
            archive_file.close()
            raise

    def _build_map_meta(self, mission_data, metric="auto", include_lab=False, surface=None):
        data = mission_data or {}
        excluded_reasons = {}
        valid_count = 0
        metric_label, unit = self._surface_metric_metadata({}, metric)
        pollutant_name = None
        calibration_id = None

        def count(reason):
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1

        for point in data.get("data_points", []) or []:
            reason = self._point_surface_exclusion_reason(point, metric, include_lab=include_lab)
            if reason:
                count(reason)
                continue
            valid_count += 1
            if valid_count == 1:
                metric_label, unit = self._surface_metric_metadata(point, metric)
                pollutant_name = point.get("pollutant_name") or metric_label
                calibration_id = point.get("calibration_id") or None

        meta = {
            "metric": metric,
            "metric_label": metric_label,
            "unit": unit,
            "pollutant_name": pollutant_name or metric_label,
            "calibration_id": calibration_id,
            "valid_surface_point_count": valid_count,
            "excluded_count": sum(excluded_reasons.values()),
            "excluded_reasons": excluded_reasons,
            "include_lab": bool(include_lab),
            "idw": {
                "size": DEFAULT_SURFACE_SIZE,
                "power": 2.0,
            },
        }
        if isinstance(surface, dict):
            meta.update({
                "surface_valid": bool(surface.get("valid", False)),
                "point_count": surface.get("point_count", valid_count),
                "min": surface.get("min"),
                "max": surface.get("max"),
                "idw": {
                    "size": surface.get("size"),
                    "power": surface.get("power"),
                },
            })
        return meta

    def _build_mission_geojson(self, mission_data, metric="auto", include_lab=False):
        features = []
        data = mission_data or {}
        route_coords = []
        for wp in data.get("route_waypoints", []) or []:
            coord = self._point_display_coord(wp)
            if not coord:
                continue
            route_coords.append([coord[0], coord[1]])
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [coord[0], coord[1]]},
                "properties": {
                    "layer": "waypoint",
                    "seq": wp.get("seq"),
                },
            })
        if len(route_coords) >= 2:
            features.insert(0, {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": route_coords},
                "properties": {"layer": "route"},
            })

        track_coords = []
        for point in data.get("track_points", []) or []:
            if point.get("lab_mode") and not include_lab:
                continue
            coord = self._point_display_coord(point)
            if coord:
                track_coords.append([coord[0], coord[1]])
        if len(track_coords) >= 2:
            features.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": track_coords},
                "properties": {"layer": "track"},
            })

        for point in data.get("data_points", []) or []:
            if point.get("lab_mode") and not include_lab:
                continue
            coord = self._point_display_coord(point)
            value = _extract_metric_value(point, metric)
            if not coord or value is None:
                continue
            valid_for_surface, excluded_reason = self._point_surface_contract(
                point,
                metric,
                include_lab=include_lab,
            )
            features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [coord[0], coord[1]]},
                "properties": {
                    "layer": "sample",
                    "timestamp": point.get("timestamp"),
                    "value": value,
                    "metric": metric if metric != "auto" else point.get("metric_used", "absorbance"),
                    "voltage": point.get("voltage"),
                    "absorbance": point.get("absorbance"),
                    "concentration": point.get("concentration"),
                    "concentration_unit": point.get("concentration_unit"),
                    "pollutant_name": point.get("pollutant_name"),
                    "method_name": point.get("method_name"),
                    "calibration_id": point.get("calibration_id"),
                    "quality_flags": self._point_quality_flags(point),
                    "valid_for_surface": valid_for_surface,
                    "excluded_reason": excluded_reason,
                    "waypoint_seq": point.get("waypoint_seq"),
                    "step_index": point.get("step_index"),
                    "loop_index": point.get("loop_index"),
                    "position_source": point.get("position_source", "none"),
                    "lab_mode": bool(point.get("lab_mode", False)),
                },
            })
        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": self._build_map_meta(data, metric, include_lab=include_lab),
            "properties": {
                "mission_id": data.get("mission_id"),
                "name": data.get("name"),
            },
        }

    def _build_idw_surface(self, mission_data, metric="auto", size=DEFAULT_SURFACE_SIZE, power=2.0, include_lab=False):
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = DEFAULT_SURFACE_SIZE
        size = max(3, min(MAX_SURFACE_SIZE, size))
        try:
            power = float(power)
        except (TypeError, ValueError):
            power = 2.0
        power = max(0.5, min(5.0, power))
        water_area = normalize_lab_water_area(self.config_manager.get().get("lab_mode", {}).get("water_area", {}))
        polygon = water_area.get("polygon", [])
        mask_enabled = bool(water_area.get("enabled")) and len(polygon) >= 3

        valid_points = []
        excluded_reasons = {}
        metric_label, unit = self._surface_metric_metadata({}, metric)

        def count_excluded(reason):
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1

        for point in (mission_data or {}).get("data_points", []) or []:
            reason = self._point_surface_exclusion_reason(
                point,
                metric,
                include_lab=include_lab,
            )
            if reason:
                count_excluded(reason)
                continue
            coord = self._point_display_coord(point)
            value = _extract_metric_value(point, metric)
            if coord is None:
                count_excluded("missing_gps")
                continue
            if value is None:
                count_excluded("missing_metric")
                continue
            if not valid_points:
                metric_label, unit = self._surface_metric_metadata(point, metric)
            valid_points.append({"lng": coord[0], "lat": coord[1], "value": value})

        values = [p["value"] for p in valid_points]
        if len(valid_points) < 3:
            return {
                "valid": False,
                "reason": "至少需要 3 个带 GPS 的有效采样点才能生成 IDW 插值面",
                "metric": metric,
                "grid": [],
                "bounds": None,
                "min": min(values) if values else None,
                "max": max(values) if values else None,
                "point_count": len(valid_points),
                "excluded_count": sum(excluded_reasons.values()),
                "excluded_reasons": excluded_reasons,
                "masked_count": 0,
                "water_area": water_area,
                "metric_label": metric_label,
                "unit": unit,
                "size": size,
                "power": power,
                "meta": self._build_map_meta(mission_data, metric, include_lab=include_lab, surface={
                    "valid": False,
                    "point_count": len(valid_points),
                    "min": min(values) if values else None,
                    "max": max(values) if values else None,
                    "size": size,
                    "power": power,
                }),
            }

        lngs = [p["lng"] for p in valid_points]
        lats = [p["lat"] for p in valid_points]
        min_lng, max_lng = min(lngs), max(lngs)
        min_lat, max_lat = min(lats), max(lats)
        lng_span = max(max_lng - min_lng, 0.00001)
        lat_span = max(max_lat - min_lat, 0.00001)
        grid = []
        masked_count = 0
        for yi in range(size):
            lat = min_lat + lat_span * yi / float(size - 1)
            for xi in range(size):
                lng = min_lng + lng_span * xi / float(size - 1)
                if mask_enabled and not _point_in_polygon(lat, lng, polygon):
                    masked_count += 1
                    continue
                exact = None
                weighted_sum = 0.0
                weight_total = 0.0
                for p in valid_points:
                    distance = math.hypot((lng - p["lng"]) * 111320.0, (lat - p["lat"]) * 110540.0)
                    if distance < 0.001:
                        exact = p["value"]
                        break
                    weight = 1.0 / math.pow(distance, power)
                    weighted_sum += weight * p["value"]
                    weight_total += weight
                value = exact if exact is not None else weighted_sum / weight_total
                grid.append({"lng": lng, "lat": lat, "value": value})
        return {
            "valid": True,
            "reason": "",
            "metric": metric,
            "grid": grid,
            "bounds": {
                "southwest": {"lng": min_lng, "lat": min_lat},
                "northeast": {"lng": max_lng, "lat": max_lat},
            },
            "min": min(values),
            "max": max(values),
            "point_count": len(valid_points),
            "excluded_count": sum(excluded_reasons.values()),
            "excluded_reasons": excluded_reasons,
            "masked_count": masked_count,
            "water_area": water_area,
            "metric_label": metric_label,
            "unit": unit,
            "size": size,
            "power": power,
            "meta": self._build_map_meta(mission_data, metric, include_lab=include_lab, surface={
                "valid": True,
                "point_count": len(valid_points),
                "min": min(values),
                "max": max(values),
                "size": size,
                "power": power,
            }),
        }

    def _add_log(self, message, level='info'):
        """添加日志并推送到 WebSocket"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        log_entry = "[{}] {}".format(timestamp, message)

        with self.log_lock:
            self.log_buffer.append(log_entry)
            if len(self.log_buffer) > self.max_logs:
                self.log_buffer = self.log_buffer[-self.max_logs:]

        # 推送实时日志
        if self.socketio:
            self.socketio.emit('log', {
                'message': message,
                'level': level,
                'timestamp': timestamp
            })

    # ========== 通信诊断回调 ==========

    def _web_mavros_state_cb(self, msg):
        """MAVROS State 回调 - 用于通信诊断"""
        self._mavros_state_received_at = time.monotonic()
        self._gps_mavros = {'connected': bool(msg.connected), 'received_monotonic': time.monotonic()}
        prev_connected = self._mavros_state.get("connected", False)
        self._mavros_state = {
            "connected": msg.connected,
            "armed": msg.armed,
            "mode": msg.mode,
        }
        if prev_connected and not msg.connected:
            self._add_link_event("mavros_disconnect", "MAVROS 与飞控断开连接")
        elif not prev_connected and msg.connected:
            self._add_link_event("mavros_connect", "MAVROS 已连接飞控 mode=%s" % msg.mode)
        if self.socketio:
            self.socketio.emit('mavros_state', self._mavros_state)

    def _link_recovery_cb(self, msg):
        try:
            data = json.loads(msg.data)
            if not isinstance(data, dict):
                return
        except (TypeError, ValueError):
            return
        previous = self._link_recovery
        self._link_recovery = data
        self._link_recovery_received_at = time.monotonic()
        if (data.get('state'), data.get('attempts')) != (previous.get('state'), previous.get('attempts')):
            self._add_link_event('link_recovery', data.get('message', '') +
                                 ('：' + data['last_error'] if data.get('last_error') else ''))

    def _bridge_diag_cb(self, msg):
        """桥接节点诊断数据回调"""
        try:
            data = json.loads(msg.data)
            self._bridge_diag = data
            self._diag_history.append(data)
            if len(self._diag_history) > self._diag_history_max:
                self._diag_history = self._diag_history[-self._diag_history_max:]
            if self.socketio:
                self.socketio.emit('bridge_diagnostics', data)
        except Exception:
            pass

    def _radio_status_cb(self, msg):
        """电台链路状态回调"""
        try:
            data = json.loads(msg.data)
            self._radio_status = data
            if self.socketio:
                self.socketio.emit('radio_status', data)
        except Exception:
            pass

    def _system_health_cb(self, msg):
        """系统健康状态回调"""
        try:
            data = json.loads(msg.data)
            if not isinstance(data, dict):
                return
            self.latest_system_health = data
            self.system_health_history.append(data)
            if len(self.system_health_history) > self.system_health_history_max:
                self.system_health_history = self.system_health_history[-self.system_health_history_max:]
            if self.socketio:
                self.socketio.emit('system_health', data)
        except Exception:
            pass

    def _add_link_event(self, event_type, detail):
        """记录链路事件"""
        entry = {
            "ts": datetime.now().isoformat(),
            "type": event_type,
            "detail": detail,
        }
        self._link_events.append(entry)
        if len(self._link_events) > self._link_events_max:
            self._link_events = self._link_events[-self._link_events_max:]

    def _resolve_static_folder(self):
        candidates = []
        if ROS_AVAILABLE:
            try:
                import rospkg
                pkg_path = rospkg.RosPack().get_path('usv_ros')
                candidates.append(os.path.join(pkg_path, 'static'))
            except Exception:
                pass

        candidates.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '../static')))

        for folder in candidates:
            if os.path.isdir(folder):
                return folder
        return candidates[-1]

    def _call_control_command(self, action, payload=None, source="web"):
        payload = dict(payload or {})
        issued = time.monotonic()
        from flask import has_request_context
        if has_request_context() and request.remote_addr in ('127.0.0.1', '::1'):
            radio_issued = request.headers.get('X-USV-Radio-Issued')
            if radio_issued is not None:
                try:
                    radio_issued = float(radio_issued)
                except (TypeError, ValueError):
                    return False, '数传控制时间无效', {}
                if not math.isfinite(radio_issued) or not 0 <= issued - radio_issued <= 10.0:
                    return False, '数传控制请求已过期，未执行', {}
                issued = radio_issued
        payload['_issued_monotonic'] = issued
        try:
            rospy.wait_for_service('/usv/control_command', timeout=2.0)
            service = rospy.ServiceProxy('/usv/control_command', ControlCommand)
            command_id = "%s-%d" % (action, int(time.time() * 1000))
            resp = service(command_id, source, action, json.dumps(payload))
            result = {}
            try:
                result = json.loads(getattr(resp, "result_json", "") or "{}")
            except Exception:
                result = {}
            return bool(resp.success), str(resp.message), result
        except Exception as e:
            return False, str(e), {}

    def _cancel_pending_web_start(self):
        with self._web_state_lock:
            self._web_stop_generation += 1
            self._web_attempt_id = None

    def _stop_all_control(self):
        self._cancel_pending_web_start()
        return self._call_control_command('manual_stop_all', {'confirm_stop': True})

    def _publish_spectrometer_command(self, payload):
        """Send a spectrometer runtime command through the synchronous control transaction service."""
        action_map = {
            "set_i2c_map": "spectrometer_i2c_map",
            "configure": "spectrometer_configure",
            "start": "spectrometer_start",
            "stop": "spectrometer_stop",
            "set_baseline": "spectrometer_baseline",
        }
        cmd = str((payload or {}).get("cmd", "")).strip().lower()
        action = action_map.get(cmd)
        if not action:
            return False, "unsupported spectrometer command: %s" % cmd
        ok, message, _ = self._call_control_command(action, payload)
        return ok, message


    _hardware_to_pump_runtime_params = staticmethod(hardware_to_pump_runtime_params)

    def _set_pump_runtime_params(self, hw):
        mapping, spectrometer, angle_stream = self._hardware_to_pump_runtime_params(hw)
        rospy.set_param('/pump_control_node/serial_port', hw['pump_serial_port'])
        rospy.set_param('/pump_control_node/baudrate', int(hw['pump_baudrate']))
        rospy.set_param('/pump_control_node/timeout', float(hw['pump_timeout']))
        rospy.set_param('/pump_control_node/i2c_mapping', mapping)
        rospy.set_param('/pump_control_node/spectrometer', spectrometer)
        rospy.set_param('/pump_control_node/angle_stream', angle_stream)
        return mapping, spectrometer, angle_stream

    def _publish_hardware_runtime_config(self, hw, force_start=False):
        """Push saved hardware config into pump_control_node after serial reconnect."""
        mapping = {
            "angles": dict(hw.get("i2c_mapping", {})),
            "spectro_channel": int(hw.get("spectro_channel", 2)),
        }
        ok, message = self._publish_spectrometer_command({
            "cmd": "set_i2c_map",
            "mapping": mapping,
        })
        results = {
            "i2c_mapping": {
                "success": ok,
                "message": "I2C 映射已下发" if ok else message,
            },
            "spectrometer": None,
        }
        if not ok:
            results["spectrometer"] = {
                "success": False,
                "message": "I2C 映射下发失败，跳过分光配置",
            }
            return results

        ok, message = self._publish_spectrometer_command({
            "cmd": "configure",
            "ads_address": hw.get("ads_address", "0x40"),
            "mux": hw.get("mux", "AIN0"),
            "gain": int(hw.get("gain", 1)),
            "vref_mode": hw.get("vref_mode", "AVDD"),
            "adc_rate": max(MIN_RAW_RECORD_HZ, int(hw.get("adc_rate", 90))),
            "publish_rate": max(MIN_RAW_RECORD_HZ, int(hw.get("publish_rate", 90))),
            "spectro_output_hz": int(hw.get("spectro_output_hz", 10)),
            "continuous_mode": bool(hw.get("continuous_mode", True)),
            "reference_voltage": float(hw.get("reference_voltage", 0.0)),
            "baseline_voltage": float(hw.get("baseline_voltage", 0.0)),
        })
        if not ok:
            results["spectrometer"] = {
                "success": False,
                "message": message,
            }
            return results

        if force_start or hw.get("auto_start", False):
            ok, message = self._publish_spectrometer_command({"cmd": "start"})
            results["spectrometer"] = {
                "success": ok,
                "message": "分光配置已下发并启动" if ok else message,
            }
        else:
            results["spectrometer"] = {
                "success": True,
                "message": "分光配置已下发，未自动启动",
            }
        return results

    def _setup_flask(self):
        """设置 Flask 和 SocketIO 应用。"""
        # 设置静态文件目录
        static_folder = self._resolve_static_folder()
        dist_folder = os.path.join(static_folder, 'dist')
        dist_index = os.path.join(dist_folder, 'index.html')

        self.app = Flask(__name__, static_folder=static_folder, static_url_path='/static')

        # 禁用浏览器缓存 (开发模式)
        self.app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

        from scripts.lib.web_access import install_control_access
        install_control_access(self.app)

        # 使用 threading 模式以兼容 ROS
        self.socketio = SocketIO(self.app, async_mode='threading')

        @self.app.after_request
        def prevent_stale_frontend_cache(response):
            path = request.path or "/"
            if not (path.startswith("/api/") or path.startswith("/socket.io")):
                response.headers["Cache-Control"] = "no-store, no-cache, max-age=0, must-revalidate"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"
            return response

        def json_object():
            data = request.get_json(silent=True)
            return data if isinstance(data, dict) else None

        def to_float(value, default, min_value=None, max_value=None):
            try:
                result = float(value)
            except (TypeError, ValueError):
                result = default
            if min_value is not None:
                result = max(min_value, result)
            if max_value is not None:
                result = min(max_value, result)
            return result

        def to_int(value, default, min_value=None, max_value=None):
            try:
                result = int(float(value))
            except (TypeError, ValueError):
                result = default
            if min_value is not None:
                result = max(min_value, result)
            if max_value is not None:
                result = min(max_value, result)
            return result

        def clean_string(value, default='', max_len=160):
            if value is None:
                value = default
            if not isinstance(value, str):
                value = str(value)
            return value.strip()[:max_len]

        def normalize_hardware(data, current_hw=None):
            def clamp_channel(value, default=0):
                return to_int(value, default, 0, 7)

            def to_bool(value, default=False):
                if isinstance(value, bool):
                    return value
                if isinstance(value, str):
                    text = value.strip().lower()
                    if text in ('1', 'true', 'yes', 'on', 'enabled'):
                        return True
                    if text in ('0', 'false', 'no', 'off', 'disabled'):
                        return False
                return default if value is None else bool(value)

            def normalize_gain(value, default=1):
                raw = to_int(value, default, 1, 128)
                return min((1, 2, 4), key=lambda allowed: abs(allowed - raw))

            def normalize_vref(value):
                text = clean_string(value, 'AVDD', 32).upper()
                if text in ('INT', 'INTERNAL', 'INT_2V048'):
                    return 'INT'
                if text == 'AVDD':
                    return 'AVDD'
                return 'AVDD'

            hw = dict(current_hw or DEFAULT_CONFIG['hardware'])
            for key in DEFAULT_CONFIG['hardware']:
                if key in data:
                    hw[key] = data[key]
            hw['pump_serial_port'] = clean_string(
                hw.get('pump_serial_port'), DEFAULT_CONFIG['hardware']['pump_serial_port'], 128
            ) or DEFAULT_CONFIG['hardware']['pump_serial_port']
            hw['pump_baudrate'] = to_int(hw.get('pump_baudrate'), 115200, 1200, 3000000)
            hw['pump_timeout'] = to_float(hw.get('pump_timeout'), 1.0, 0.1, 10.0)
            hw['ads_address'] = clean_string(hw.get('ads_address'), '0x40', 16) or '0x40'
            hw['spectro_channel'] = clamp_channel(hw.get('spectro_channel'), 2)
            mux = clean_string(hw.get('mux'), 'AIN0', 32).upper()
            hw['mux'] = mux if mux.startswith('AIN') else 'AIN0'
            hw['gain'] = normalize_gain(hw.get('gain'), 1)
            hw['vref_mode'] = normalize_vref(hw.get('vref_mode'))
            hw['adc_rate'] = to_int(hw.get('adc_rate'), 90, MIN_RAW_RECORD_HZ, 2000)
            hw['publish_rate'] = to_int(hw.get('publish_rate'), 90, MIN_RAW_RECORD_HZ, 200)
            hw['spectro_output_hz'] = to_int(hw.get('spectro_output_hz'), 10, 1, 50)
            hw['continuous_mode'] = to_bool(hw.get('continuous_mode'), True)
            hw['auto_start'] = to_bool(hw.get('auto_start'), False)
            hw['reference_voltage'] = to_float(hw.get('reference_voltage'), 0.0, 0.0, 10.0)
            hw['baseline_voltage'] = to_float(hw.get('baseline_voltage'), 0.0, -10.0, 10.0)

            mapping = hw.get('i2c_mapping') if isinstance(hw.get('i2c_mapping'), dict) else {}
            default_map = DEFAULT_CONFIG['hardware']['i2c_mapping']
            hw['i2c_mapping'] = {
                axis: clamp_channel(mapping.get(axis, default_map[axis]), default_map[axis])
                for axis in ('X', 'Y', 'Z', 'A')
            }
            return hw


        # ================= HTTP 路由 =================
        def get_ui_mode():
            ui_mode = None
            try:
                ui_mode = rospy.get_param('~web_ui', None)
            except Exception:
                ui_mode = None
            if ui_mode:
                return str(ui_mode).strip().lower()
            env_mode = os.environ.get('USV_WEB_UI', '').strip().lower()
            if env_mode in ('dist', 'vite'):
                return env_mode
            return 'auto'

        @self.app.route('/')
        def index():
            ui_mode = get_ui_mode()
            if ui_mode != 'static' and os.path.isfile(dist_index):
                return send_from_directory(dist_folder, 'index.html')
            return send_from_directory(static_folder, 'index.html')

        @self.app.route('/api/ui/debug', methods=['GET'])
        def ui_debug():
            ui_mode = get_ui_mode()
            return jsonify({
                "ui_mode": ui_mode,
                "static_folder": static_folder,
                "dist_index": dist_index,
                "dist_index_exists": os.path.isfile(dist_index)
            })

        @self.app.route('/assets/<path:filename>')
        def dist_assets(filename):
            ui_mode = get_ui_mode()
            if ui_mode == 'static':
                abort(404)
            assets_dir = os.path.join(dist_folder, 'assets')
            if not os.path.isfile(os.path.join(assets_dir, filename)):
                abort(404)
            return send_from_directory(assets_dir, filename)

        @self.app.route('/<path:spa_path>')
        def spa_fallback(spa_path):
            """Serve the React app for BrowserRouter routes such as /map."""
            if (
                spa_path.startswith('api/')
                or spa_path.startswith('socket.io')
                or spa_path.startswith('assets/')
                or spa_path.startswith('static/')
            ):
                abort(404)
            ui_mode = get_ui_mode()
            if ui_mode != 'static':
                dist_file = os.path.join(dist_folder, spa_path)
                if os.path.isfile(dist_file):
                    return send_from_directory(dist_folder, spa_path)
                if os.path.splitext(spa_path)[1]:
                    abort(404)
            if ui_mode != 'static' and os.path.isfile(dist_index):
                return send_from_directory(dist_folder, 'index.html')
            static_file = os.path.join(static_folder, spa_path)
            if os.path.isfile(static_file):
                return send_from_directory(static_folder, spa_path)
            if os.path.splitext(spa_path)[1]:
                abort(404)
            return send_from_directory(static_folder, 'index.html')

        @self.app.route('/api/config', methods=['GET'])
        def get_config():
            return jsonify(self.config_manager.get())

        @self.app.route('/api/recording/name', methods=['POST'])
        def prepare_recording_name():
            data = json_object()
            try:
                name = recording_name((data or {}).get('name'), required=True)
            except ValueError as exc:
                return jsonify(success=False, message=str(exc)), 400
            with self.config_manager._lock:
                names = self.config_manager.get().get('recording', {}).get('sample_names', {})
                names = dict(list(names.items())[-63:])
                token = secrets.randbelow(2 ** 24 - 1) + 1
                while str(token) in names:
                    token = secrets.randbelow(2 ** 24 - 1) + 1
                names[str(token)] = name
                if not self.config_manager.update({'recording': {'sample_names': names}}):
                    return jsonify(success=False, message='采样名称保存失败'), 500
            return jsonify(success=True, data={'token': token, 'name': name})

        @self.app.route('/api/recording/mission', methods=['POST'])
        def name_recording_mission():
            data = json_object()
            try:
                name = recording_name((data or {}).get('name'), required=True)
            except ValueError as exc:
                return jsonify(success=False, message=str(exc)), 400
            if not self.config_manager.update({'recording': {'mission_name': name}}):
                return jsonify(success=False, message='任务名称保存失败'), 500
            return jsonify(success=True, data={'name': name})

        @self.app.route('/api/config', methods=['POST'])
        def save_config():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            try:
                saved = self.config_manager.update(data)
            except ValueError as exc:
                return jsonify(success=False, message=str(exc)), 400
            if saved:
                self._add_log("配置已保存", "success")
                return jsonify({"success": True, "message": "配置已保存"})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/config/reset', methods=['POST'])
        def reset_config():
            self.config_manager.reset()
            self._add_log("配置已重置", "warning")
            return jsonify({"success": True, "message": "已重置为默认配置"})

        @self.app.route('/api/map/config', methods=['GET'])
        def get_map_config():
            """下发离线地图配置: 瓦片代理走本地, 无需 Key。

            默认底图为谷歌 (gsatellite, GCJ-02, 原生可到 z=20); 高德
            satellite/annotation 仍在 styles 列表中可选, 但原生仅到 z=18。
            """
            return jsonify({
                "success": True,
                "data": {
                    "enabled": True,
                    "provider": "leaflet-google-raster",
                    # v3 deliberately busts browser caches created before the
                    # google source switch. The style segment keeps each source
                    # /layer cache separated on disk and in the browser.
                    "map_datum": "wgs84",

                    "tile_url": "/api/map/tile/{style}/{z}/{x}/{y}.png?v=3",
                    "styles": list(mtc.VALID_STYLES),
                    "default_style": mtc.DEFAULT_BASE_STYLE,
                    "min_zoom": mtc.ZOOM_HARD_MIN,
                    "max_zoom": mtc.ZOOM_HARD_MAX,
                    "default_center": {"lng": 110.412778, "lat": 25.314167},
                    "default_zoom": 15,
                    "prewarm_zoom": {
                        "min": mtc.DEFAULT_ZOOM_MIN,
                        "max": mtc.DEFAULT_ZOOM_MAX,
                    },
                },
            })

        @self.app.route('/api/map/tile/<style>/<int:z>/<int:x>/<int:y>.png', methods=['GET'])
        def get_map_tile(style, z, x, y):
            """瓦片代理: 缓存优先, 在线回源落盘, 离线未命中返占位瓦片。"""
            data, hit = self.tile_cache.get_tile(style, z, x, y)
            resp = Response(data, mimetype='image/png')
            if hit == "placeholder":
                resp.headers['Cache-Control'] = 'no-store, no-cache, max-age=0, must-revalidate'
                resp.headers['Pragma'] = 'no-cache'
                resp.headers['Expires'] = '0'
            else:
                resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            resp.headers['X-Tile-Source'] = hit
            resp.headers['X-Tile-Style'] = style
            return resp

        @self.app.route('/api/map/cache/stats', methods=['GET'])
        def get_map_cache_stats():
            return jsonify({
                "success": True,
                "data": {
                    "cache": self.tile_cache.stats(),
                    "prewarm": self.tile_cache.prewarm_status(),
                    "offline_mode": self.tile_cache.offline_mode,
                },
            })

        @self.app.route('/api/map/cache/prewarm', methods=['POST'])
        def start_map_prewarm():
            data = json_object() or {}
            bbox = self._resolve_prewarm_bbox(data.get("bbox"))
            if not bbox:
                return jsonify({"success": False,
                                "message": "无可用范围(无航点且未提供视野)"}), 400
            ok, info = self.tile_cache.start_prewarm(
                bbox,
                data.get("zoom_min", mtc.DEFAULT_ZOOM_MIN),
                data.get("zoom_max", mtc.DEFAULT_ZOOM_MAX),
                data.get("styles") or list(mtc.DEFAULT_PREWARM_STYLES),
                progress_cb=self._emit_prewarm_progress,
            )
            status = 200 if ok else 409
            return jsonify({"success": ok, "message": info.get("message"),
                            "data": info}), status

        @self.app.route('/api/map/cache/prewarm/stop', methods=['POST'])
        def stop_map_prewarm():
            return jsonify({"success": True, "data": self.tile_cache.stop_prewarm()})

        @self.app.route('/api/map/cache/clear', methods=['POST'])
        def clear_map_cache():
            ok, message = self.tile_cache.clear()
            return jsonify({"success": ok, "message": message,
                            "data": self.tile_cache.stats()})

        @self.app.route('/api/map/offline-mode', methods=['GET'])
        def get_offline_mode():
            return jsonify({"success": True, "data": {"offline_mode": self.tile_cache.offline_mode}})

        @self.app.route('/api/map/offline-mode', methods=['POST'])
        def set_offline_mode():
            data = json_object() or {}
            enabled = self.tile_cache.set_offline_mode(bool(data.get("enabled", False)))
            self._add_log("地图缓存策略: 缓存优先, 联网自动回源")
            return jsonify({"success": True, "data": {"offline_mode": enabled},
                            "message": "已使用缓存优先策略"})

        @self.app.route('/api/map/cache/import', methods=['POST'])
        def import_map_pack():
            """上传离线瓦片包(tar), 校验后合并进缓存。multipart 字段名: pack。"""
            upload = request.files.get("pack") if request.files else None
            if upload is None or not upload.filename:
                return jsonify({"success": False, "message": "未提供瓦片包文件(字段 pack)"}), 400
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".tar", prefix="usv_mapimport_")
            try:
                os.close(tmp_fd)
                upload.save(tmp_path)
                ok, summary = mtc.import_pack(
                    tmp_path, cache_dir=self.tile_cache.cache_dir, logger=rospy.logwarn)
                if ok:
                    self._add_log("离线地图包导入: 新增 %d 张, 跳过 %d 张" % (
                        summary.get("added", 0), summary.get("skipped", 0)), "success")
                status = 200 if ok else 400
                return jsonify({"success": ok, "message": summary.get("message"),
                                "data": summary}), status
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        @self.app.route('/api/map/ping', methods=['GET'])
        def map_ping():
            return jsonify({"success": True, "online": self._probe_online()})

        @self.app.route('/api/map/live', methods=['GET'])
        def get_live_map():
            metric = request.args.get("metric", "auto")
            size = request.args.get("size", DEFAULT_SURFACE_SIZE)
            power = request.args.get("power", 2.0)
            include_lab = str(request.args.get("include_lab", "")).strip().lower() in ("1", "true", "yes", "on")
            return jsonify({
                "success": True,
                "data": {
                    "position": self._map_position_snapshot(),
                    "track_points": self.live_track_points[-MAX_LIVE_TRACK_POINTS:],
                    "route_waypoints": self.route_waypoints,
                    "data_points": self._current_live_samples(),
                    "surface": self._build_live_surface(metric, size=size, power=power, include_lab=include_lab),
                    "metric_config": self._current_metric_config(),
                    "mapping_profile": self._current_mapping_profile(),
                    "survey_status": self._survey_status_snapshot(),
                    "mission_status": self.mission_status,
                    "automation_running": self.automation_running,
                    "lab_config": self._current_lab_config(),
                    "lab_status": self._lab_status_snapshot(),
                },
            })

        @self.app.route('/api/map/live/surface', methods=['GET'])
        def get_live_surface():
            metric = request.args.get("metric", "auto")
            size = request.args.get("size", DEFAULT_SURFACE_SIZE)
            power = request.args.get("power", 2.0)
            include_lab = str(request.args.get("include_lab", "")).strip().lower() in ("1", "true", "yes", "on")
            return jsonify({
                "success": True,
                "data": self._build_live_surface(metric, size=size, power=power, include_lab=include_lab),
            })

        @self.app.route('/api/lab/config', methods=['GET'])
        def get_lab_config():
            return jsonify({
                "success": True,
                "data": self._current_lab_config(),
                "status": self._lab_status_snapshot(),
            })

        @self.app.route('/api/lab/config', methods=['POST'])
        def save_lab_config():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            try:
                normalized = normalize_lab_config(data, allow_legacy_bare=False)
            except (ModelParseError, CoordinateError) as exc:
                return jsonify(_coordinate_error_response(exc)), 400
            if self.config_manager.update({"lab_mode": normalized}):
                if self.lab_sim_command_pub:
                    msg = String()
                    msg.data = json.dumps({"cmd": "config", "config": _lab_runtime_config(normalized)}, ensure_ascii=False)
                    self.lab_sim_command_pub.publish(msg)
                return jsonify({"success": True, "message": "lab config saved", "data": normalized})
            return jsonify({"success": False, "message": "save failed"}), 500

        @self.app.route('/api/lab/start', methods=['POST'])
        def start_lab_sim():
            lab_config = self._current_lab_config()
            if not lab_config.get("enabled", False):
                lab_config["enabled"] = True
                self.config_manager.update({"lab_mode": lab_config})
            if self.lab_sim_command_pub:
                runtime_config = _lab_runtime_config(lab_config)
                waypoints = (runtime_config.get("mission", {}) or {}).get("waypoints", [])
                payload = {"cmd": "start", "config": runtime_config, "reset_to_start": True}
                if waypoints:
                    payload["waypoints"] = waypoints
                msg = String()
                msg.data = json.dumps(payload, ensure_ascii=False)
                self.lab_sim_command_pub.publish(msg)
            self.lab_status.update({
                "enabled": True,
                "running": True,
                "position_source": lab_config.get("position_source", "lab_sim"),
            })
            return jsonify({"success": True, "message": "lab simulation started", "data": self._lab_status_snapshot()})

        @self.app.route('/api/lab/stop', methods=['POST'])
        def stop_lab_sim():
            if self.lab_sim_command_pub:
                msg = String()
                msg.data = json.dumps({"cmd": "stop"}, ensure_ascii=False)
                self.lab_sim_command_pub.publish(msg)
            self.lab_status["running"] = False
            self.lab_status["virtual_propulsion"] = {"left": 0.0, "right": 0.0, "real_output_enabled": False}
            return jsonify({"success": True, "message": "lab simulation stopped", "data": self._lab_status_snapshot()})

        @self.app.route('/api/lab/status', methods=['GET'])
        def get_lab_status():
            return jsonify({
                "success": True,
                "data": {
                    "config": self._current_lab_config(),
                    "status": self._lab_status_snapshot(),
                    "position": self._map_position_snapshot(),
                    "track_points": self.live_track_points[-MAX_LIVE_TRACK_POINTS:],
                },
            })

        @self.app.route('/api/lab/water-area', methods=['GET'])
        def get_lab_water_area():
            return jsonify({
                "success": True,
                "data": self._current_lab_config().get("water_area", {"enabled": False, "polygon": []}),
            })

        @self.app.route('/api/lab/water-area', methods=['POST'])
        def save_lab_water_area():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            lab = self._current_lab_config()
            try:
                lab["water_area"] = normalize_lab_water_area(data, allow_legacy_bare=False)
            except (ModelParseError, CoordinateError) as exc:
                return jsonify(_coordinate_error_response(exc)), 400
            if self.config_manager.update({"lab_mode": lab}):
                return jsonify({"success": True, "message": "water area saved", "data": lab["water_area"]})
            return jsonify({"success": False, "message": "save failed"}), 500

        @self.app.route('/api/lab/mission', methods=['POST'])
        def save_lab_mission():
            """保存实验虚拟航线 (Web 绘制)。整体覆盖 lab_mode.mission。"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            lab = self._current_lab_config()
            try:
                lab["mission"] = normalize_lab_mission(data, allow_legacy_bare=False)
            except (ModelParseError, CoordinateError) as exc:
                return jsonify(_coordinate_error_response(exc)), 400
            if self.config_manager.update({"lab_mode": lab}):
                self._push_lab_mission(lab)
                return jsonify({"success": True, "message": "实验航线已保存",
                                "data": lab["mission"]})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/lab/route/auto-scan', methods=['POST'])
        def generate_lab_auto_scan_route():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            try:
                route_data = build_auto_scan_route_response(data)
            except (ModelParseError, CoordinateError) as exc:
                return jsonify(_coordinate_error_response(exc)), 400
            saved = False
            if not route_data["preview"]:
                lab = self._current_lab_config()
                lab["mission"] = {"waypoints": route_data["route_waypoints"], "center": None}
                if not self.config_manager.update({"lab_mode": lab}):
                    return jsonify({"success": False, "message": "save failed"}), 500
                self._push_lab_mission(lab)
                saved = True
            response_data = dict(route_data)
            response_data["saved"] = saved
            return jsonify({"success": True, "message": "auto-scan route generated", "data": response_data})

        @self.app.route('/api/lab/mission/import-qgc', methods=['POST'])
        def import_lab_mission_from_qgc():
            """从飞控当前缓存航点 (route_waypoints) 导入为实验虚拟航线。"""
            waypoints = []
            for wp in (self.route_waypoints or []):
                coord = wp.get("wgs84") if isinstance(wp, dict) else None
                if not isinstance(coord, dict):
                    continue
                try:
                    pair = CoordinatePair.from_wgs84(parse_coordinate(
                        coord.get("lat"),
                        coord.get("lng"),
                        coord.get("alt"),
                    ))
                except CoordinateError:
                    continue
                waypoints.append(_coordinate_payload(pair))
            if not waypoints:
                return jsonify({"success": False, "message": "无可导入航点 (飞控未上传 mission)"}), 400
            lab = self._current_lab_config()
            lab["mission"] = normalize_lab_mission({"waypoints": waypoints}, allow_legacy_bare=False)
            if self.config_manager.update({"lab_mode": lab}):
                self._push_lab_mission(lab)
                return jsonify({"success": True, "message": "已从 QGC 导入 %d 个航点" % len(waypoints),
                                "data": lab["mission"]})
            return jsonify({"success": False, "message": "保存失败"}), 500

        # 任务控制 API
        @self.app.route('/api/gps/diagnostics', methods=['GET'])
        def gps_diagnostics():
            response = jsonify(self._gps_diagnostics_snapshot())
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.app.route('/api/gps', methods=['GET'])
        def gps_status():
            position = copy.deepcopy(self._latest_real_gps or {})
            limit = rospy.get_param('/mavlink_trigger_node/sampling_max_position_age_s', 2.0) if not self.standalone else 2.0
            valid, reason = False, 'gps_missing'
            if position:
                try:
                    freeze_position(position, limit)
                    valid, reason = True, None
                except ValueError as exc:
                    reason = str(exc)
            received = position.get('received_monotonic')
            age = position_local_age_s(position) if received is not None else None
            return jsonify(valid=valid, reason=reason, latitude=finite(position.get('lat')),
                           longitude=finite(position.get('lon')), altitude=finite(position.get('alt')),
                           fix_status=position.get('fix_status'), position_age_s=age,
                           gps_timestamp=finite(position.get('gps_timestamp')), position_source='gps')

        @self.app.route('/api/mission/start', methods=['POST'])
        def start_mission(): return self._trigger_mission('start')

        @self.app.route('/api/mission/stop', methods=['POST'])
        def stop_mission(): return self._trigger_mission('stop')

        @self.app.route('/api/mission/pause', methods=['POST'])
        def pause_mission(): return self._trigger_mission('pause')

        @self.app.route('/api/mission/resume', methods=['POST'])
        def resume_mission(): return self._trigger_mission('resume')

        @self.app.route('/api/mission/plan/validate', methods=['POST'])
        def validate_mission_plan():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            config = self.config_manager.get()
            plan = build_mission_plan(data, sampling_config=config.get('waypoint_sampling', {}))
            status = 200 if plan["valid"] else 400
            return jsonify({
                "success": plan["valid"],
                "message": "mission plan valid" if plan["valid"] else "; ".join(plan["errors"]),
                "data": plan,
            }), status

        @self.app.route('/api/mission/plan/upload', methods=['POST'])
        def upload_mission_plan_route():
            if self.standalone:
                return jsonify({"success": False, "message": "standalone mode cannot upload MAVROS missions"}), 400
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            try:
                mission_name = recording_name(data.get('mission_name'))
            except ValueError as exc:
                return jsonify(success=False, message=str(exc)), 400
            if mission_name and not self.config_manager.update({'recording': {'mission_name': mission_name}}):
                return jsonify(success=False, message='任务名称保存失败'), 500
            config = self.config_manager.get()
            plan_payload = dict(data)
            plan_payload.pop('mission_name', None)
            result = upload_mission_plan(plan_payload, sampling_config=config.get('waypoint_sampling', {}))
            if result.get("success"):
                if "sample_timeout_s" in data:
                    self.config_manager.update({"sampling": {"sample_timeout_s": data["sample_timeout_s"]}})
                self._apply_uploaded_mission_route(result.get("data", {}).get("nav_waypoints", []))
                return jsonify(result)
            status = 400 if not result.get("data", {}).get("valid", False) else 500
            return jsonify(result), status

        # 预设管理 API (新)
        @self.app.route('/api/presets/auto', methods=['GET'])
        def get_auto_presets():
            return jsonify({"success": True, "data": self.preset_manager.get_auto_preset_names()})

        @self.app.route('/api/preset/auto/<name>', methods=['GET'])
        def load_auto_preset(name):
            data = self.preset_manager.load_auto_preset(name)
            if data:
                normalized = ConfigManager._normalize_sampling_sequence({
                    'steps': data.get('steps', []),
                    'loop_count': data.get('loop_count', 1),
                })
                data['steps'] = normalized['steps']
                data['loop_count'] = normalized['loop_count']
                return jsonify({"success": True, "data": data})
            return jsonify({"success": False, "message": "预设不存在"}), 404

        @self.app.route('/api/preset/auto/<name>', methods=['POST'])
        def save_auto_preset(name):
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            normalized = ConfigManager._normalize_sampling_sequence({
                'steps': data.get('steps', []),
                'loop_count': data.get('loop_count', 1),
            })
            if self.preset_manager.save_auto_preset(name, normalized['steps'], normalized['loop_count']):
                self._add_log(f"预设 '{name}' 已保存", "success")
                return jsonify({"success": True, "message": "预设已保存"})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/preset/auto/<name>', methods=['DELETE'])
        def delete_auto_preset(name):
            if self.preset_manager.delete_preset('auto', name):
                self._add_log(f"预设 '{name}' 已删除", "warning")
                return jsonify({"success": True, "message": "预设已删除"})
            return jsonify({"success": False, "message": "删除失败"}), 500

        # ================= 航点采样配置 API =================
        @self.app.route('/api/waypoint-sampling', methods=['GET'])
        def get_waypoint_sampling():
            """获取全部航点采样配置。"""
            config = self.config_manager.get()
            return jsonify({"success": True, "data": config.get('waypoint_sampling', {})})

        @self.app.route('/api/waypoint-sampling', methods=['POST'])
        def save_waypoint_sampling():
            """保存全部航点采样配置（整体覆盖）。"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            config = self.config_manager.get()
            global_loops = config.get('sampling_sequence', {}).get('loop_count', 1)
            normalized = ConfigManager._normalize_waypoint_sampling(
                data, default_loop_count=global_loops)
            if self.config_manager.update({'waypoint_sampling': normalized}):
                self._add_log("航点采样配置已保存", "success")
                return jsonify({"success": True, "message": "航点采样配置已保存", "data": normalized})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/waypoint-sampling/<seq>', methods=['GET'])
        def get_waypoint_sampling_item(seq):
            """获取单个航点的采样配置。"""
            config = self.config_manager.get()
            wp_cfg = config.get('waypoint_sampling', {})
            try:
                seq_key = str(int(seq))
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "航点编号无效"}), 400
            item = wp_cfg.get(seq_key)
            if item is None:
                return jsonify({"success": True, "data": None, "message": "该航点未配置，将使用全局默认值"})
            return jsonify({"success": True, "data": item})

        @self.app.route('/api/waypoint-sampling/<seq>', methods=['POST'])
        def save_waypoint_sampling_item(seq):
            """保存单个航点的采样配置。"""
            try:
                seq_key = str(int(seq))
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "航点编号无效"}), 400
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            config = self.config_manager.get()
            wp_cfg = dict(config.get('waypoint_sampling', {}))
            wp_cfg[seq_key] = data
            global_loops = config.get('sampling_sequence', {}).get('loop_count', 1)
            normalized = ConfigManager._normalize_waypoint_sampling(
                wp_cfg, default_loop_count=global_loops)
            if self.config_manager.update({'waypoint_sampling': normalized}):
                self._add_log(f"航点 {seq_key} 采样配置已保存", "success")
                return jsonify({"success": True, "message": "已保存", "data": normalized.get(seq_key)})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/waypoint-sampling/<seq>', methods=['DELETE'])
        def delete_waypoint_sampling_item(seq):
            """删除单个航点的采样配置。"""
            try:
                seq_key = str(int(seq))
            except (TypeError, ValueError):
                return jsonify({"success": False, "message": "航点编号无效"}), 400
            config = self.config_manager.get()
            wp_cfg = dict(config.get('waypoint_sampling', {}))
            if seq_key in wp_cfg:
                del wp_cfg[seq_key]
                if self.config_manager.update({'waypoint_sampling': wp_cfg}):
                    self._add_log(f"航点 {seq_key} 采样配置已删除", "warning")
                    return jsonify({"success": True, "message": "已删除"})
                return jsonify({"success": False, "message": "保存失败"}), 500
            return jsonify({"success": True, "message": "该航点本无配置"})

        @self.app.route('/api/waypoint-sampling/sync', methods=['POST'])
        def sync_waypoint_sampling_from_mavros():
            """按飞控任务中的导航航点顺序同步采样配置。"""
            if self.standalone:
                return jsonify({"success": False, "message": "独立模式不支持飞控同步"}), 400
            try:
                from mavros_msgs.msg import WaypointList
                from mavros_msgs.srv import WaypointPull
                rospy.wait_for_service('/mavros/mission/pull', timeout=5.0)
                resp = rospy.ServiceProxy('/mavros/mission/pull', WaypointPull)()
                if not resp.success:
                    return jsonify(success=False, message="飞控任务拉取失败"), 500
                waypoint_list = rospy.wait_for_message('/mavros/mission/waypoints', WaypointList, timeout=3.0)
                if len(waypoint_list.waypoints) != resp.wp_received:
                    return jsonify(success=False, message="飞控任务回读数量不一致"), 500
                # Rover reserves item zero for Home.
                nav_count = sum(wp.command == MAV_CMD_NAV_WAYPOINT for wp in waypoint_list.waypoints[1:])
                if not nav_count:
                    return jsonify(success=False, message="飞控任务没有导航航点"), 400

                config = self.config_manager.get()
                wp_cfg = dict(config.get('waypoint_sampling', {}))
                global_loops = int(
                    config.get('sampling_sequence', {}).get('loop_count', 1)
                    if config.get('sampling_sequence', {}).get('loop_count', 1) not in (None, '')
                    else 1
                )
                default_item = {
                    'enabled': True,
                    'loop_count': global_loops,
                    'retry_count': 0,
                    'hold_before_sampling_s': 3.0,
                    'on_fail': 'LOITER',
                }
                synced = 0
                for seq in range(nav_count):
                    seq_key = str(seq)
                    if seq_key not in wp_cfg:
                        wp_cfg[seq_key] = dict(default_item)
                        synced += 1
                    elif global_loops != 1 and ConfigManager._is_unmodified_default_waypoint_item(wp_cfg[seq_key]):
                        wp_cfg[seq_key] = dict(wp_cfg[seq_key], loop_count=global_loops)

                valid_keys = {str(seq) for seq in range(nav_count)}
                removed_keys = [k for k in list(wp_cfg.keys()) if k not in valid_keys]
                for k in removed_keys:
                    del wp_cfg[k]

                normalized = ConfigManager._normalize_waypoint_sampling(
                    wp_cfg, default_loop_count=global_loops)
                if not self.config_manager.update({'waypoint_sampling': normalized}):
                    return jsonify(success=False, message="航点配置保存失败"), 500
                self._add_log("已从飞控同步 %d 个航点采样配置" % nav_count, "success")
                return jsonify({
                    "success": True,
                    "message": "已同步 %d 个航点（新增 %d，移除 %d）" % (nav_count, synced, len(removed_keys)),
                    "data": normalized,
                    "synced": synced,
                    "total": nav_count,
                    "removed": len(removed_keys),
                })
            except Exception as e:
                return jsonify({"success": False, "message": "同步失败: %s" % str(e)}), 500

        # ================= 任务配置导入导出 API =================
        @self.app.route('/api/mission-config/export', methods=['GET'])
        def export_mission_config():
            """导出完整任务配置为 JSON 文件。"""
            config = self.config_manager.get()
            export_data = {
                "version": config.get("version", "1.0"),
                "exported_at": datetime.now().isoformat(),
                "mission": config.get("mission", {}),
                "pump_settings": config.get("pump_settings", {}),
                "sampling_sequence": config.get("sampling_sequence", {}),
                "waypoint_sampling": config.get("waypoint_sampling", {}),
                "automation_policy": config.get("automation_policy", {}),
            }
            return Response(
                json.dumps(export_data, ensure_ascii=False, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": "attachment; filename=usv_mission_config_%s.json" %
                         datetime.now().strftime("%Y%m%d_%H%M%S")}
            )

        @self.app.route('/api/mission-config/import', methods=['POST'])
        def import_mission_config():
            """导入任务配置 JSON。"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400

            patch = {}
            if 'mission' in data and isinstance(data['mission'], dict):
                patch['mission'] = data['mission']
            if 'pump_settings' in data and isinstance(data['pump_settings'], dict):
                patch['pump_settings'] = data['pump_settings']
            if 'sampling_sequence' in data and isinstance(data['sampling_sequence'], dict):
                patch['sampling_sequence'] = data['sampling_sequence']
            if 'waypoint_sampling' in data and isinstance(data['waypoint_sampling'], dict):
                seq_source = (ConfigManager._normalize_sampling_sequence(data['sampling_sequence'])
                              if 'sampling_sequence' in patch
                              else self.config_manager.get().get('sampling_sequence', {}))
                patch['waypoint_sampling'] = ConfigManager._normalize_waypoint_sampling(
                    data['waypoint_sampling'],
                    default_loop_count=seq_source.get('loop_count', 1),
                )
            if 'automation_policy' in data:
                policy = data['automation_policy']
                if not isinstance(policy, dict):
                    return jsonify(success=False, message='automation_policy must be an object'), 400
                patch['automation_policy'] = policy

            if not patch:
                return jsonify({"success": False, "message": "未找到可导入的配置字段"}), 400

            if self.config_manager.update(patch):
                self._add_log("任务配置已导入 (%d 个字段)" % len(patch), "success")
                return jsonify({"success": True, "message": "任务配置已导入", "fields": list(patch.keys())})
            return jsonify({"success": False, "message": "保存失败"}), 500

        # ================= 电机控制 API =================
        @self.app.route('/api/motor/command', methods=['POST'])
        def send_motor_command():
            """发送电机控制指令"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            command = clean_string(data.get('command', ''), '', 256)
            if not command:
                return jsonify({"success": False, "message": "指令为空"}), 400

            if self.standalone:
                self._add_log(f"[模拟] 发送指令: {command}", "info")
                return jsonify({"success": True, "message": "指令已发送 (模拟模式)"})

            try:
                if command.strip().upper() in ('STOP', 'STOPALL', 'XDFV0J0YDFV0J0ZDFV0J0ADFV0J0'):
                    ok, message, _ = self._stop_all_control()
                    return jsonify(success=ok, message=message), (200 if ok else 500)
                # 通过 ROS 服务发送指令
                if hasattr(self, 'command_pub') and self.command_pub:
                    self.command_pub.publish(command)
                    self._add_log(f"指令已发送: {command}", "success")
                    return jsonify({"success": True, "message": "指令已发送"})
                else:
                    return jsonify({"success": False, "message": "ROS Publisher 未初始化"})
            except Exception as e:
                return jsonify({"success": False, "message": str(e)}), 500

        @self.app.route('/api/motor/stop', methods=['POST'])
        def stop_all_motors():
            """紧急停止所有电机"""
            if self.standalone:
                self._add_log("[模拟] 紧急停止所有电机", "warning")
                return jsonify({"success": True, "message": "已停止 (模拟模式)"})

            try:
                ok, message, _ = self._stop_all_control()
                self._add_log('紧急停止: ' + message, 'warning' if ok else 'error')
                return jsonify(success=ok, message=message)
            except Exception as e:
                return jsonify({"success": False, "message": str(e)}), 500

        # ================= PID 配置 API =================
        @self.app.route('/api/pid/config', methods=['GET'])
        def get_pid_config():
            """获取当前 PID 参数"""
            pid_config = getattr(self, 'pid_config', {
                "Kp": 0.14, "Ki": 0.015, "Kd": 0.06,
                "output_min": 1.0, "output_max": 8.0
            })
            return jsonify({"success": True, "data": pid_config})

        @self.app.route('/api/pid/config', methods=['POST'])
        def set_pid_config():
            """设置 PID 参数"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            self.pid_config = {
                "Kp": to_float(data.get("Kp"), 0.14, 0.0, 100.0),
                "Ki": to_float(data.get("Ki"), 0.015, 0.0, 100.0),
                "Kd": to_float(data.get("Kd"), 0.06, 0.0, 100.0),
                "output_min": to_float(data.get("output_min"), 1.0, -1000.0, 1000.0),
                "output_max": to_float(data.get("output_max"), 8.0, -1000.0, 1000.0)
            }
            if self.pid_config["output_min"] > self.pid_config["output_max"]:
                self.pid_config["output_min"], self.pid_config["output_max"] = (
                    self.pid_config["output_max"], self.pid_config["output_min"]
                )

            # 生成 PIDCFG 指令
            cmd = "PIDCFG:{Kp},{Ki},{Kd},{output_min},{output_max}\r\n".format(**self.pid_config)

            if not self.standalone and hasattr(self, 'command_pub') and self.command_pub:
                self.command_pub.publish(cmd)

            self._add_log(f"PID 参数已更新: Kp={self.pid_config['Kp']}", "success")
            return jsonify({"success": True, "message": "PID 参数已更新"})

        @self.app.route('/api/pid/test', methods=['POST'])
        def start_pid_test():
            """启动 PID 测试"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            motor = clean_string(data.get('motor', 'X'), 'X', 1).upper()
            direction = clean_string(data.get('direction', 'F'), 'F', 1).upper()
            if motor not in ('X', 'Y', 'Z', 'A'):
                return jsonify({"success": False, "message": "电机轴无效"}), 400
            if direction not in ('F', 'B'):
                return jsonify({"success": False, "message": "方向无效"}), 400
            angle = to_float(data.get('angle'), 90.0, 0.0, 3600.0)
            runs = to_int(data.get('runs'), 5, 1, 50)

            cmd = f"PIDTEST:{motor},{direction},{angle},{runs}\r\n"

            if self.standalone:
                self._add_log(f"[模拟] PID 测试: {cmd.strip()}", "info")
                return jsonify({"success": True, "message": "测试已启动 (模拟模式)"})

            if hasattr(self, 'command_pub') and self.command_pub:
                self.command_pub.publish(cmd)
                self._add_log(f"PID 测试已启动: {motor}轴 {angle}°", "info")
                return jsonify({"success": True, "message": "测试已启动"})

            return jsonify({"success": False, "message": "ROS Publisher 未初始化"})

        # ================= 校准启动 API =================
        @self.app.route('/api/calibration/start', methods=['POST'])
        def start_calibration():
            """驱动选定泵轴运动到 Web 校准后的角度 0°。"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            if not self.standalone and (
                    getattr(self, 'automation_running', False)
                    or getattr(self, 'automation_paused', False)):
                return jsonify({"success": False, "message": "自动采样运行或暂停中，不能运动回零"}), 409
            raw_motors = data.get('motors')
            if isinstance(raw_motors, str) and raw_motors.strip():
                motors = ''.join(dict.fromkeys(
                    ch for ch in clean_string(raw_motors, '', 4).upper() if ch in 'XYZA'
                ))
            elif raw_motors is None or (isinstance(raw_motors, str) and not raw_motors.strip()):
                configured_axes = (self.config_manager.get().get('pump_settings') or {}).get('calibration_axes')
                motors = ''.join(normalize_calibration_axes(configured_axes))
            else:
                motors = ''
            if not motors:
                return jsonify({"success": False, "message": "校准电机无效"}), 400

            if self.standalone:
                self._add_log(f"[模拟] 运动到校准零点: {motors}", "info")
                return jsonify({"success": True, "message": "运动回零已启动 (模拟模式)"})

            ok, message, result = self._call_control_command('calibration_start', {'axes': motors})
            return jsonify(success=ok, message='正在校准' if ok else message, data=result), 200 if ok else 409

        # ================= WebSocket 事件 =================
        @self.socketio.on('connect')
        def handle_connect():
            automation = self.latest_automation_status if isinstance(self.latest_automation_status, dict) else {}
            emit('status', {
                "pump_connected": self.pump_connected,
                "automation_running": self.automation_running,
                "automation_paused": self.automation_paused,
                "mission_status": self.mission_status,
                "spectrometer_status": self.spectrometer_status,
                "automation_step": automation.get("automation_step", 0),
                "automation_total": automation.get("automation_total", 0),
                "current_loop": automation.get("current_loop", 0),
                "total_loops": automation.get("total_loops", 0),
                "preflight": automation.get('preflight'),
            })
            emit('calibration_status', self.latest_calibration_status)
            emit('angles', self.current_angles)
            emit('angle_telemetry', self.latest_angle_telemetry)
            emit('angle_snapshot', dict(self.latest_angle_telemetry, schema_version=1, seq=self._angle_sequence))
            emit('voltage', {
                "value": self.current_voltage,
                "absorbance": self.current_absorbance,
                "status": self.spectrometer_status,
                "reference_voltage": self.latest_spectrometer_payload.get('reference_voltage'),
                "baseline_voltage": self.latest_spectrometer_payload.get('baseline_voltage'),
                "baseline_set": self.latest_spectrometer_payload.get('baseline_set'),
                "sample": False,
                "raw": self.latest_spectrometer_payload,
            })
            emit('injection_pump_status', self.injection_pump_status)
            emit('system_health', self.latest_system_health)
            emit('realtime_health', self._realtime_stats_snapshot())

        # ================= 数据 API =================
        @self.app.route('/api/data/voltage', methods=['GET'])
        def get_voltage_history():
            return jsonify({"success": True, "data": self.voltage_history[-self.voltage_history_max:]})

        @self.app.route('/api/data/voltage/clear', methods=['POST'])
        def clear_voltage_history():
            self.voltage_history = []
            return jsonify({"success": True, "message": "历史数据已清除"})

        @self.app.route('/api/control/events', methods=['GET'])
        def get_control_events():
            limit = min(max(int(request.args.get('limit', 20)), 1), self.control_events_max)
            return jsonify({"success": True, "data": self.control_events[-limit:]})

        @self.app.route('/api/manual/status', methods=['GET'])
        def get_manual_status():
            return jsonify({
                "success": True,
                "data": self.manual_status,
                "events": self.control_events[-20:],
            })

        @self.app.route('/api/manual/mode', methods=['POST'])
        def set_manual_mode():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            if self.standalone:
                self.manual_status["enabled"] = bool(data.get("enabled", False))
                return jsonify({"success": True, "message": "standalone manual mode", "data": self.manual_status})
            ok, message, result = self._call_control_command("manual_mode", {"enabled": bool(data.get("enabled", False))})
            if result:
                self.manual_status.update(result)
            return jsonify({"success": ok, "message": message, "data": self.manual_status}), (200 if ok else 409)

        @self.app.route('/api/manual/pump-step', methods=['POST'])
        def manual_pump_step():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "request body must be a JSON object"}), 400
            if self.standalone:
                return jsonify({"success": True, "message": "standalone manual pump step", "data": data})
            ok, message, result = self._call_control_command("manual_step", data)
            return jsonify({"success": ok, "message": message, "data": result}), (200 if ok else 409)

        @self.app.route('/api/manual/stop-all', methods=['POST'])
        def manual_stop_all():
            if self.standalone:
                return jsonify({"success": True, "message": "standalone stop all"})
            ok, message, result = self._stop_all_control()
            return jsonify({"success": ok, "message": message, "data": result}), (200 if ok else 500)

        @self.app.route('/api/spectrometer/start', methods=['POST'])
        def start_spectrometer():
            if self.standalone:
                self.spectrometer_status = "acquiring"
                return jsonify({"success": True, "message": "模拟模式已启动分光采集"})

            # Single authoritative transaction: sync the saved hardware config
            # into the ROS runtime params, then run the same verified
            # prepare-and-start chain that QGC 31018 triggers.
            current = self.config_manager.get()
            hw = normalize_hardware({}, current.get('hardware', DEFAULT_CONFIG['hardware']))
            self._set_pump_runtime_params(hw)
            payload = {
                "mapping": {
                    "angles": dict(hw.get("i2c_mapping", {})),
                    "spectro_channel": int(hw.get("spectro_channel", 2)),
                },
                "spectro": {
                    "ads_address": hw.get("ads_address", "0x40"),
                    "mux": hw.get("mux", "AIN0"),
                    "gain": int(hw.get("gain", 1)),
                    "vref_mode": hw.get("vref_mode", "AVDD"),
                    "adc_rate": max(MIN_RAW_RECORD_HZ, int(hw.get("adc_rate", 90))),
                    "publish_rate": max(MIN_RAW_RECORD_HZ, int(hw.get("publish_rate", 90))),
                    "spectro_output_hz": int(hw.get("spectro_output_hz", 10)),
                    "continuous_mode": bool(hw.get("continuous_mode", True)),
                    "reference_voltage": float(hw.get("reference_voltage", 0.0)),
                    "baseline_voltage": float(hw.get("baseline_voltage", 0.0)),
                },
            }
            ok, message, _ = self._call_control_command("spectrometer_start", payload)
            if ok:
                self.spectrometer_status = "starting"
            return jsonify({
                "success": ok,
                "message": "分光配置已下发并启动" if ok else message,
                "results": {
                    "i2c_mapping": {"success": ok},
                    "spectrometer": {"success": ok, "message": message},
                },
            })

        @self.app.route('/api/spectrometer/stop', methods=['POST'])
        def stop_spectrometer():
            if self.standalone:
                self.spectrometer_status = "stopped"
                return jsonify({"success": True, "message": "模拟模式已停止分光采集"})

            ok, message = self._publish_spectrometer_command({"cmd": "stop"})
            if ok:
                self.spectrometer_status = "stopping"
            return jsonify({
                "success": ok,
                "message": "分光采集停止指令已发送" if ok else message,
            })

        # ================= Spectrometer API =================
        @self.app.route('/api/spectrometer/baseline', methods=['POST'])
        def set_spectrometer_baseline():
            self._expire_spectrometer_measurement()
            raw = self.latest_spectrometer_payload if isinstance(self.latest_spectrometer_payload, dict) else {}
            payload = request.get_json(silent=True)
            has_explicit_reference = isinstance(payload, dict) and 'reference_voltage' in payload

            if has_explicit_reference:
                requested_reference = payload.get('reference_voltage')
                try:
                    if isinstance(requested_reference, bool):
                        raise ValueError('boolean is not a voltage')
                    reference_voltage = float(requested_reference)
                except (TypeError, ValueError):
                    return jsonify({
                        "success": False,
                        "message": "reference_voltage must be a finite positive number",
                    }), 400
                has_valid_sample = True
            else:
                reference_voltage = self.current_voltage
                has_valid_sample = self.standalone or bool(raw.get('valid', False))

            if not has_valid_sample or not math.isfinite(reference_voltage) or reference_voltage <= 0:
                return jsonify({
                    "success": False,
                    "message": "No valid spectrometer sample is available for baseline reference",
                }), 400

            current = self.config_manager.get()
            hw = normalize_hardware(
                {},
                current.get('hardware', dict(DEFAULT_CONFIG['hardware'])),
            )
            if reference_voltage - float(hw.get("baseline_voltage", 0.0) or 0.0) <= 1e-6:
                return jsonify({
                    "success": False,
                    "message": "reference_voltage must be above baseline_voltage",
                }), 400

            if self.standalone:
                ok, message = True, "baseline reference set"
            else:
                ok, message = self._publish_spectrometer_command({
                    "cmd": "set_baseline",
                    "reference_voltage": reference_voltage,
                })

            if not ok:
                return jsonify({"success": False, "message": message}), 500

            hw = normalize_hardware(
                {"reference_voltage": reference_voltage},
                hw,
            )
            current['hardware'] = hw
            config_saved = self.config_manager.update(current)

            self.current_absorbance = 0.0
            self.spectrometer_status = "baseline_set"
            self.latest_spectrometer_payload = dict(raw)
            self.latest_spectrometer_payload.update({
                "reference_voltage": reference_voltage,
                "baseline_voltage": hw.get("baseline_voltage", 0.0),
                "baseline_set": True,
            })
            if self.socketio:
                self.socketio.emit('voltage', {
                    "value": self.current_voltage,
                    "absorbance": self.current_absorbance,
                    "status": self.spectrometer_status,
                    "reference_voltage": reference_voltage,
                    "baseline_voltage": hw.get("baseline_voltage", 0.0),
                    "baseline_set": True,
                    "sample": True,
                    "raw": self.latest_spectrometer_payload,
                })

            return jsonify({
                "success": True,
                "message": "Baseline reference voltage set",
                "reference_voltage": reference_voltage,
                "config_saved": bool(config_saved),
            })

        # ================= 任务数据 API =================
        @self.app.route('/api/data/missions', methods=['GET'])
        def list_missions():
            if self._mission_list_builder is not None and self._mission_list_builder.is_alive():
                return jsonify({"success": False, "message": "正在生成采样记录索引，请稍后刷新"}), 503, {"Retry-After": "5"}
            return jsonify({"success": True, "data": self.data_manager.list_missions()})

        @self.app.route('/api/data/mission/<mission_id>', methods=['GET'])
        def get_mission_data(mission_id):
            data = (self.data_manager.get_mission_overview(mission_id)
                    if request.args.get("view") == "data-center"
                    else self.data_manager.get_mission(mission_id))
            if data:
                return jsonify({"success": True, "data": data})
            return jsonify({"success": False, "message": "任务不存在"}), 404

        @self.app.route('/api/data/mission/<mission_id>/samples', methods=['GET'])
        def list_mission_samples(mission_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            return jsonify({
                "success": True,
                "data": {
                    "mission_id": mission_id,
                    "samples": self.sample_storage.list_windows(data),
                },
            })

        @self.app.route('/api/data/mission/<mission_id>/sample/<sample_id>', methods=['GET'])
        def get_mission_sample(mission_id, sample_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            for window in self.sample_storage.list_windows(data):
                if str(window.get("sample_id")) == str(sample_id):
                    return jsonify({"success": True, "data": window})
            return jsonify({"success": False, "error": "采样窗口不存在"}), 404

        @self.app.route('/api/data/mission/<mission_id>/sample/<sample_id>/raw', methods=['GET'])
        def get_mission_sample_raw(mission_id, sample_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            if not any(str(window.get("sample_id")) == str(sample_id) for window in self.sample_storage.list_windows(data)):
                return jsonify({"success": False, "error": "采样窗口不存在"}), 404
            try:
                limit = int(request.args.get("limit", 2000))
                offset = int(request.args.get("offset", 0))
                frames = self.sample_storage.read_raw_frames(mission_id, sample_id, limit=limit, offset=offset)
            except (TypeError, ValueError) as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
            return jsonify({
                "success": True,
                "data": {
                    "mission_id": mission_id,
                    "sample_id": sample_id,
                    "count": len(frames),
                    "frames": frames,
                },
            })

        @self.app.route('/api/data/voltage-series', methods=['GET'])
        def get_voltage_series():
            mission_id = request.args.get("mission_id", "")
            sample_id = request.args.get("sample_id", "")
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            if not any(str(window.get("sample_id")) == sample_id for window in self.sample_storage.list_windows(data)):
                return jsonify({"success": False, "error": "采样窗口不存在"}), 404
            try:
                from_ms = request.args.get("from_ms")
                to_ms = request.args.get("to_ms")
                series = self.sample_storage.read_raw_series(
                    mission_id,
                    sample_id,
                    from_ms=float(from_ms) if from_ms is not None else None,
                    to_ms=float(to_ms) if to_ms is not None else None,
                    max_points=int(request.args.get("max_points", 2000)),
                )
            except (TypeError, ValueError) as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
            return jsonify({"success": True, "data": dict(series, mission_id=mission_id, sample_id=sample_id)})

        @self.app.route('/api/data/mission/<mission_id>/sample/<sample_id>/raw.csv', methods=['GET'])
        def export_mission_sample_raw_csv(mission_id, sample_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            window = next((w for w in self.sample_storage.list_windows(data) if str(w.get('sample_id')) == str(sample_id)), None)
            if window is None:
                return jsonify({"success": False, "error": "采样窗口不存在"}), 404

            return Response(
                self._iter_raw_csv_chunks(mission_id, [window]),
                mimetype="text/csv",
                headers={"Content-Disposition": attachment_header((window.get('file_stem') or sample_id) + '.csv')},
            )

        @self.app.route('/api/data/mission/<mission_id>/raw.csv', methods=['GET'])
        def export_mission_raw_csv(mission_id):
            """下载全任务高频原始分光帧；地图摘要 CSV 仍使用 /csv。"""
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            filename = (data['file_stem'] + '.csv') if data.get('file_stem') else "mission_%s_raw.csv" % safe_id(mission_id, "mission")
            return Response(
                self._iter_mission_raw_csv_chunks(data),
                mimetype="text/csv",
                headers={"Content-Disposition": attachment_header(filename)},
            )

        @self.app.route('/api/data/mission/<mission_id>/track.csv', methods=['GET'])
        def export_mission_track_csv(mission_id):
            """下载全任务无截断高频 GNSS 轨迹（含任务前预缓存点）。"""
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            filename = (data['file_stem'] + '_track.csv') if data.get('file_stem') else "mission_%s_track.csv" % safe_id(mission_id, "mission")
            return Response(
                self._iter_mission_track_csv_chunks(data),
                mimetype="text/csv",
                headers={"Content-Disposition": attachment_header(filename)},
            )

        @self.app.route('/api/data/mission/<mission_id>/sample/<sample_id>/manual-result', methods=['POST'])
        def update_mission_sample_manual_result(mission_id, sample_id):
            # Keep read/modify/save in one transaction. History uses copy-on-write
            # windows, so concurrent readers never see an uncommitted result.
            with self.data_manager._write_lock:
                return save_manual_result_locked(mission_id, sample_id)

        def save_manual_result_locked(mission_id, sample_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "error": "任务不存在"}), 404
            data = dict(data)
            if not (self.data_manager.current_mission_file and
                    str(self.data_manager.current_mission_data.get("mission_id")) == str(mission_id)):
                data["sample_windows"] = copy.deepcopy(data.get("sample_windows", []))
            try:
                window = self.sample_storage.update_manual_result(data, sample_id, request.get_json(silent=True) or {})
            except ValueError as exc:
                return jsonify({"success": False, "error": str(exc)}), 400
            if window is None:
                return jsonify({"success": False, "error": "采样窗口不存在"}), 404
            try:
                saved = self.data_manager.save_mission(mission_id, data)
            except OSError:
                saved = False
            if not saved:
                return jsonify({"success": False, "error": "保存失败"}), 500
            return jsonify({"success": True, "data": window})

        @self.app.route('/api/data/mission/<mission_id>/geojson', methods=['GET'])
        def get_mission_geojson(mission_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "message": "任务不存在"}), 404
            metric = request.args.get("metric", "auto")
            include_lab = _include_lab_from_request(data, request.args.get("include_lab"))
            payload = {
                "success": True,
                "data": self._build_mission_geojson(data, metric, include_lab=include_lab),
            }
            if self._is_download_request():
                return self._json_download_response(payload, (data.get('file_stem') or f"mission_{mission_id}") + '.geojson')
            return jsonify(payload)

        @self.app.route('/api/data/mission/<mission_id>/surface', methods=['GET'])
        def get_mission_surface(mission_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "message": "任务不存在"}), 404
            metric = request.args.get("metric", "auto")
            size = request.args.get("size", DEFAULT_SURFACE_SIZE)
            power = request.args.get("power", 2.0)
            include_lab = _include_lab_from_request(data, request.args.get("include_lab"))
            payload = {
                "success": True,
                "data": self._build_idw_surface(data, metric, size=size, power=power, include_lab=include_lab),
            }
            if self._is_download_request():
                return self._json_download_response(payload, (data.get('file_stem') or f"mission_{mission_id}") + '_surface.json')
            return jsonify(payload)

        @self.app.route('/api/data/mission/<mission_id>/archive', methods=['GET'])
        def download_mission_archive(mission_id):
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "message": "mission not found"}), 404
            archive_file = self._build_mission_archive(data)
            filename = (data.get('file_stem') or "mission_%s" % safe_id(mission_id, "mission")) + '.zip'
            try:
                try:
                    response = send_file(
                        archive_file,
                        mimetype="application/zip",
                        as_attachment=True,
                        download_name=filename,
                    )
                except TypeError:
                    response = send_file(
                        archive_file,
                        mimetype="application/zip",
                        as_attachment=True,
                        attachment_filename=filename,
                    )
            except Exception:
                archive_file.close()
                raise
            response.headers['Content-Disposition'] = attachment_header(filename)
            response.call_on_close(archive_file.close)
            return response

        @self.app.route('/api/data/mission/<mission_id>', methods=['DELETE'])
        def delete_mission_data(mission_id):
            if self.data_manager.delete_mission(mission_id):
                return jsonify({"success": True, "message": "任务已删除"})
            return jsonify({"success": False, "message": "删除失败"}), 500

        @self.app.route('/api/data/mission/<mission_id>/csv', methods=['GET'])
        def download_mission_csv(mission_id):
            """下载任务数据为 CSV 文件。"""
            data = self.data_manager.get_mission(mission_id)
            if not data:
                return jsonify({"success": False, "message": "任务不存在"}), 404
            return Response(
                self._mission_csv_text(data),
                mimetype="text/csv",
                headers={"Content-Disposition": attachment_header((data.get('file_stem') or f"mission_{mission_id}") + '.csv')}
            )

        # ================= 系统日志 API =================
        _LOG_WHITELIST = {"usv_system.log", "roscore.log", "mavlink_router.log"}

        def _safe_log_path(filename):
            """安全检查日志文件名（防止路径穿越）。"""
            if not filename or '/' in filename or '\\' in filename or '..' in filename:
                return None
            if filename not in _LOG_WHITELIST:
                return None
            path = os.path.join(LOG_DIR, filename)
            if not os.path.isfile(path):
                return None
            return path

        @self.app.route('/api/logs/files', methods=['GET'])
        def list_log_files():
            """列出可查看的日志文件。"""
            files = []
            if os.path.isdir(LOG_DIR):
                for name in sorted(os.listdir(LOG_DIR)):
                    if name in _LOG_WHITELIST:
                        path = os.path.join(LOG_DIR, name)
                        stat = os.stat(path)
                        files.append({
                            "name": name,
                            "size": stat.st_size,
                            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        })
            return jsonify({"success": True, "data": files})

        @self.app.route('/api/logs/<filename>', methods=['GET'])
        def get_log_content(filename):
            """获取日志文件最后 N 行。"""
            path = _safe_log_path(filename)
            if not path:
                return jsonify({"success": False, "message": "文件不存在或不允许访问"}), 404
            lines_count = min(int(request.args.get('lines', 100)), 2000)
            try:
                import collections
                with open(path, 'r', encoding='utf-8', errors='replace') as f:
                    tail = collections.deque(f, maxlen=lines_count)
                return jsonify({"success": True, "data": list(tail)})
            except Exception as e:
                return jsonify({"success": False, "message": str(e)}), 500

        # ================= 零点校准 API =================
        @self.app.route('/api/calibration/offsets', methods=['GET'])
        def get_offsets():
            return jsonify({"success": True, "data": self.calibration_manager.offsets,
                            "configured_axes": sorted(self.calibration_manager.configured_axes)})

        @self.app.route('/api/calibration/offsets', methods=['POST'])
        def save_offsets():
            if (self.automation_running or self.automation_paused
                    or any(self.latest_calibration_status.get(flag)
                           for flag in ('active', 'stopping'))):
                return jsonify(success=False, message='任务运行期间不能修改相对零点'), 409
            data = json_object()
            if data is None or not isinstance(data.get('offsets'), dict):
                return jsonify(success=False, message='offsets 应为 X/Y/Z/A 角度对象'), 400
            try:
                ok = self.calibration_manager.update_offsets(data['offsets'])
            except (TypeError, ValueError) as exc:
                return jsonify(success=False, message=str(exc)), 400
            if ok:
                self._refresh_relative_angles()
            return jsonify(success=ok, message='相对零点已保存' if ok else '相对零点保存失败'), 200 if ok else 500

        @self.app.route('/api/calibration/zero', methods=['POST'])
        def set_zero():
            if (self.automation_running or self.automation_paused
                    or any(self.latest_calibration_status.get(flag)
                           for flag in ('active', 'stopping'))):
                return jsonify(success=False, message='任务运行期间不能修改相对零点'), 409
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            axis = clean_string(data.get('axis'), '', 1).upper()

            if not axis:
                if hasattr(self, 'raw_angles'):
                    if not self.calibration_manager.update_offsets(self.raw_angles):
                        return jsonify(success=False, message='零点保存失败'), 500
                self._refresh_relative_angles()
                return jsonify({"success": True, "message": "所有轴零点已设置"})

            if hasattr(self, 'raw_angles') and axis in self.raw_angles:
                if not self.calibration_manager.set_zero(axis, self.raw_angles[axis]):
                    return jsonify(success=False, message='零点保存失败'), 500
                self._refresh_relative_angles()
                return jsonify({"success": True, "message": f"{axis} 轴零点已设置"})

            return jsonify({"success": False, "message": "无法获取当前原始角度"}), 400

        @self.app.route('/api/calibration/reset', methods=['POST'])
        def reset_zero():
            if (self.automation_running or self.automation_paused
                    or any(self.latest_calibration_status.get(flag)
                           for flag in ('active', 'stopping'))):
                return jsonify(success=False, message='任务运行期间不能修改相对零点'), 409
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            axis = clean_string(data.get('axis'), '', 1).upper() or None
            if not self.calibration_manager.reset(axis):
                return jsonify(success=False, message='零点保存失败'), 500
            self._refresh_relative_angles()
            return jsonify({"success": True, "message": "零点已重置"})

        # ================= 进样泵控制 API =================
        @self.app.route('/api/injection-pump/status', methods=['POST'])
        def get_injection_pump_status():
            if self.standalone:
                return jsonify({"success": True, "data": self.injection_pump_status, "message": "模拟模式"})

            try:
                ok, message, result = self._call_control_command("injection_status", {})
                if ok:
                    self.injection_pump_status.update({
                        "enabled": bool(result.get("enabled", False)),
                        "speed": int(result.get("speed", 0)),
                        "last_response": result.get("last_response", ""),
                        "last_error": result.get("last_error", ""),
                    })
                return jsonify({"success": ok, "data": self.injection_pump_status, "message": message})
                service = rospy.ServiceProxy('/usv/injection_pump_get_status', Trigger)
                resp = service()
                if resp.success:
                    data = json.loads(resp.message)
                    self.injection_pump_status = {
                        "enabled": bool(data.get("enabled", False)),
                        "speed": int(data.get("speed", 0)),
                        "last_response": data.get("last_response", ""),
                        "last_error": data.get("last_error", ""),
                    }
                return jsonify({"success": resp.success, "data": self.injection_pump_status, "message": resp.message})
            except Exception as e:
                return jsonify({"success": False, "message": str(e), "data": self.injection_pump_status}), 500

        @self.app.route('/api/injection-pump/on', methods=['POST'])
        def turn_injection_pump_on():
            data = request.get_json(silent=True) or {}
            requested_speed = data.get('speed')
            current_speed = int(self.injection_pump_status.get("speed", 0) or 0)
            speed = (
                to_int(requested_speed, current_speed, 0, 100)
                if requested_speed is not None
                else current_speed
            )

            if self.standalone:
                if speed <= 0:
                    self.injection_pump_status["last_error"] = "进样泵转速为 0，请先设置转速"
                    return jsonify({"success": False, "data": self.injection_pump_status, "message": self.injection_pump_status["last_error"]}), 400
                self.injection_pump_status["enabled"] = True
                self.injection_pump_status["speed"] = speed
                self.injection_pump_status["last_response"] = f"PUMP:SET:{speed}"
                self.injection_pump_status["last_error"] = ""
                return jsonify({"success": True, "data": self.injection_pump_status, "message": "模拟模式已开启"})

            try:
                ok, message, result = self._call_control_command("injection_on", {"speed": speed})
                if result:
                    self.injection_pump_status.update(result)
                return jsonify({"success": ok, "data": self.injection_pump_status, "message": message}), (200 if ok else 400)
                if speed > 0:
                    command = f'PUMP:SET:{speed}'
                    if not self.command_pub:
                        return jsonify({"success": False, "message": "ROS Publisher 未初始化", "data": self.injection_pump_status}), 500
                    msg = String()
                    msg.data = command
                    self.command_pub.publish(msg)
                    self.injection_pump_status["enabled"] = True
                    self.injection_pump_status["speed"] = speed
                    self.injection_pump_status["last_response"] = command
                    self.injection_pump_status["last_error"] = ""
                    return jsonify({"success": True, "data": self.injection_pump_status, "message": "进样泵启动指令已发送"})

                service = rospy.ServiceProxy('/usv/injection_pump_on', Trigger)
                resp = service()
                return jsonify({"success": resp.success, "data": self.injection_pump_status, "message": resp.message})
            except Exception as e:
                return jsonify({"success": False, "message": str(e), "data": self.injection_pump_status}), 500

        @self.app.route('/api/injection-pump/off', methods=['POST'])
        def turn_injection_pump_off():
            if self.standalone:
                self.injection_pump_status["enabled"] = False
                self.injection_pump_status["speed"] = 0
                return jsonify({"success": True, "data": self.injection_pump_status, "message": "模拟模式已关闭"})

            try:
                ok, message, result = self._call_control_command("injection_off", {})
                if result:
                    self.injection_pump_status.update(result)
                return jsonify({"success": ok, "data": self.injection_pump_status, "message": message})
                service = rospy.ServiceProxy('/usv/injection_pump_off', Trigger)
                resp = service()
                return jsonify({"success": resp.success, "data": self.injection_pump_status, "message": resp.message})
            except Exception as e:
                return jsonify({"success": False, "message": str(e), "data": self.injection_pump_status}), 500

        @self.app.route('/api/injection-pump/set', methods=['POST'])
        def set_injection_pump_speed():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            speed = to_int(data.get('speed'), 0, 0, 100)
            command = f'PUMP:SET:{speed}'

            if self.standalone:
                self.injection_pump_status["enabled"] = speed > 0
                self.injection_pump_status["speed"] = speed
                self.injection_pump_status["last_response"] = command
                self.injection_pump_status["last_error"] = ""
                return jsonify({"success": True, "data": self.injection_pump_status, "message": "模拟模式已设置"})

            ok, message, result = self._call_control_command("injection_set_speed", {"speed": speed})
            if result:
                self.injection_pump_status.update(result)
            return jsonify({"success": ok, "data": self.injection_pump_status, "message": message}), (200 if ok else 500)

            if self.command_pub:
                msg = String()
                msg.data = command
                self.command_pub.publish(msg)
                self.injection_pump_status["enabled"] = speed > 0
                self.injection_pump_status["speed"] = speed
                self.injection_pump_status["last_response"] = command
                self.injection_pump_status["last_error"] = ""
                return jsonify({"success": True, "data": self.injection_pump_status, "message": "进样泵转速已发送"})

            return jsonify({"success": False, "message": "ROS Publisher 未初始化", "data": self.injection_pump_status}), 500

        # ================= 硬件配置 API =================
        @self.app.route('/api/hardware/config', methods=['GET'])
        def get_hardware_config():
            hw = self.config_manager.get().get('hardware', DEFAULT_CONFIG['hardware'])
            return jsonify({"success": True, "data": hw})

        @self.app.route('/api/hardware/config', methods=['POST'])
        def save_hardware_config():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            current = self.config_manager.get()
            hw = normalize_hardware(data, current.get('hardware', dict(DEFAULT_CONFIG['hardware'])))
            current['hardware'] = hw
            if self.config_manager.update(current):
                self._add_log("硬件配置已保存", "success")
                return jsonify({"success": True, "message": "硬件配置已保存", "data": hw})
            return jsonify({"success": False, "message": "保存失败"}), 500

        @self.app.route('/api/hardware/serial-ports', methods=['GET'])
        def list_serial_ports():
            ports = []
            try:
                import serial.tools.list_ports as lp
                for p in lp.comports():
                    ports.append({
                        "path": p.device,
                        "description": p.description or "",
                        "hwid": p.hwid or ""
                    })
            except Exception:
                pass
            # 补充 /dev/serial/by-id 映射
            by_id_dir = "/dev/serial/by-id"
            try:
                import glob
                for link in glob.glob(os.path.join(by_id_dir, "*")):
                    real = os.path.realpath(link)
                    found = False
                    for p in ports:
                        if p["path"] == real:
                            p["by_id"] = link
                            found = True
                            break
                    if not found:
                        ports.append({"path": real, "description": os.path.basename(link), "hwid": "", "by_id": link})
            except Exception:
                pass
            return jsonify({"success": True, "ports": ports})



        @self.app.route('/api/hardware/test-pump-port', methods=['POST'])
        def test_pump_port():
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            port = clean_string(data.get('serial_port'), '/dev/ttyUSB0', 128) or '/dev/ttyUSB0'
            baud = to_int(data.get('baudrate'), 115200, 1200, 3000000)
            tout = to_float(data.get('timeout'), 1.0, 0.1, 10.0)
            conn = None
            try:
                import serial as pyserial
                deadline = time.time() + max(2.5, tout)
                conn = pyserial.Serial()
                conn.port = port
                conn.baudrate = baud
                conn.timeout = 0.1
                conn.write_timeout = tout
                conn.rtscts = False
                conn.dsrdtr = False
                conn.dtr = False
                conn.rts = False
                conn.open()
                try:
                    conn.dtr = False
                    conn.rts = False
                except (OSError, pyserial.SerialException, ValueError):
                    pass
                time.sleep(0.05)
                conn.reset_input_buffer()
                line = b''
                identity = ''
                commands = (b'HELLO?\r\n', b'DET?\r\n')
                next_probe = 0
                probe_count = 0
                while time.time() < deadline:
                    if time.time() >= next_probe:
                        cmd = commands[probe_count % len(commands)]
                        conn.write(cmd)
                        conn.flush()
                        probe_count += 1
                        next_probe = time.time() + 0.5
                    chunk = conn.read(1)
                    if not chunk:
                        continue
                    if chunk in (b'\n', b'\r'):
                        text = line.decode('utf-8', errors='ignore').strip()
                        if text.startswith('DET_ID:USV_DETECTOR'):
                            identity = text
                            break
                        line = b''
                    else:
                        line += chunk
                        if len(line) > 120:
                            line = b''
                if identity:
                    return jsonify({"success": True, "message": f"已识别检测装置: {identity}", "identity": identity})
                return jsonify({"success": False, "message": f"串口 {port} 可打开，但未收到检测装置握手响应"})
            except Exception as e:
                return jsonify({"success": False, "message": str(e)})
            finally:
                if conn:
                    conn.close()



        @self.app.route('/api/hardware/apply', methods=['POST'])
        def apply_hardware_config():
            """保存硬件配置并通知节点运行时重连。"""
            data = json_object()
            if data is None:
                return jsonify({"success": False, "message": "请求体应为 JSON 对象"}), 400
            # 先保存
            current = self.config_manager.get()
            hw = normalize_hardware(data, current.get('hardware', dict(DEFAULT_CONFIG['hardware'])))
            current['hardware'] = hw
            if not self.config_manager.update(current):
                return jsonify({"success": False, "message": "保存失败"}), 500

            results = {"pump": None, "i2c_mapping": None, "spectrometer": None}

            # 通知 pump 节点重连
            pump_ready = True
            if not self.standalone:
                try:
                    self._set_pump_runtime_params(hw)
                    svc = rospy.ServiceProxy('/usv/pump_reconnect', Trigger)
                    svc.wait_for_service(timeout=3.0)
                    resp = svc()
                    results["pump"] = {"success": resp.success, "message": resp.message}
                    pump_ready = bool(resp.success)
                except Exception as e:
                    results["pump"] = {"success": False, "message": str(e)}
                    pump_ready = False

                if pump_ready:
                    runtime_results = self._publish_hardware_runtime_config(hw)
                    results.update(runtime_results)
                else:
                    results["i2c_mapping"] = {
                        "success": False,
                        "message": "泵控重连失败，未下发 I2C 映射",
                    }
                    results["spectrometer"] = {
                        "success": False,
                        "message": "泵控重连失败，未下发分光配置",
                    }

            else:
                results["pump"] = {"success": True, "message": "独立模式，跳过"}
                results["i2c_mapping"] = {"success": True, "message": "独立模式，跳过"}
                results["spectrometer"] = {"success": True, "message": "独立模式，跳过"}

            self._add_log("硬件配置已应用", "info")
            return jsonify({"success": True, "message": "硬件配置已应用", "data": hw, "results": results})

        # ================= 通信诊断 API =================
        @self.app.route('/api/diagnostics/link', methods=['GET'])
        def get_link_diagnostics():
            """获取完整通信链路诊断报告"""
            # 检查 ROS 节点状态
            nodes = []
            if ROS_AVAILABLE and not self.standalone:
                try:
                    import rosnode
                    node_list = rosnode.get_node_names()
                    for n in ['/mavros', '/usv_mavlink_bridge', '/mavlink_trigger_node',
                              '/pump_control_node', '/web_config_server', '/link_recovery_node']:
                        nodes.append({"name": n, "alive": n in node_list})
                except Exception:
                    nodes = [{"name": "unknown", "alive": False, "error": "rosnode API unavailable"}]

            # 检查 mavlink-routerd 进程状态
            router_alive = False
            try:
                import subprocess
                # Check using pgrep since process might not be started from the exact pid file or pid file could be stale
                result = subprocess.run(["pgrep", "-x", "mavlink-routerd"], capture_output=True, text=True, timeout=2.0)
                if result.returncode == 0 and result.stdout.strip():
                    router_alive = True
            except Exception:
                pass
            nodes.append({"name": "mavlink-routerd", "alive": router_alive})

            now = time.monotonic()
            state_age = now - self._mavros_state_received_at if self._mavros_state_received_at is not None else None
            mavros = dict(self._mavros_state, state_age_s=state_age,
                          stale=state_age is None or state_age > 5.0)
            mavros['connected'] = bool(mavros['connected'] and not mavros['stale'])
            recovery = dict(self._link_recovery, available=self._link_recovery_received_at is not None and
                            now - self._link_recovery_received_at <= 6.0)

            return jsonify({
                "success": True,
                "data": {
                    "mavros": mavros,
                    "recovery": recovery,
                    "bridge": self._bridge_diag,
                    "nodes": nodes,
                    "link_events_recent": self._link_events[-20:],
                }
            })

        @self.app.route('/api/diagnostics/link/reconnect', methods=['POST'])
        def reconnect_link():
            if self.standalone or not ROS_AVAILABLE:
                return jsonify(success=False, message='ROS 重连服务不可用'), 503
            try:
                rospy.wait_for_service('/usv/link_reconnect', timeout=2.0)
                response = rospy.ServiceProxy('/usv/link_reconnect', Trigger)()
                self._add_link_event('link_reconnect_requested', response.message)
                return jsonify(success=response.success, message=response.message), 200 if response.success else 409
            except Exception as exc:
                return jsonify(success=False, message='重连请求失败：%s' % exc), 503

        @self.app.route('/api/diagnostics/history', methods=['GET'])
        def get_diag_history():
            """获取桥接节点诊断历史 (用于趋势分析)"""
            return jsonify({"success": True, "data": self._diag_history})

        @self.app.route('/api/diagnostics/events', methods=['GET'])
        def get_link_events():
            """获取链路事件日志"""
            return jsonify({"success": True, "data": self._link_events})

        @self.app.route('/api/diagnostics/system', methods=['GET'])
        def get_system_health():
            """获取系统健康状态和短历史"""
            return jsonify({
                "success": True,
                "data": {
                    "latest": self.latest_system_health,
                    "automation": self.latest_automation_status,
                    "history": self.system_health_history,
                    "realtime": self._realtime_stats_snapshot(),
                }
            })

        @self.app.route('/api/diagnostics/export', methods=['GET'])
        def export_diagnostics():
            """导出结构化诊断报告 (JSON)"""
            report = {
                "exported_at": datetime.now().isoformat(),
                "mavros_state": self._mavros_state,
                "link_recovery": self._link_recovery,
                "bridge_latest": self._bridge_diag,
                "system_health_latest": self.latest_system_health,
                "automation_latest": self.latest_automation_status,
                "realtime": self._realtime_stats_snapshot(),
                "bridge_history": self._diag_history,
                "link_events": self._link_events,
                "config": {
                    "fcu_url": rospy.get_param('/mavros/fcu_url', 'unknown') if ROS_AVAILABLE and not self.standalone else 'standalone',
                    "gcs_url": rospy.get_param('/mavros/gcs_url', '') if ROS_AVAILABLE and not self.standalone else '',
                },
            }
            return Response(
                json.dumps(report, indent=2, ensure_ascii=False),
                mimetype='application/json',
                headers={"Content-Disposition": "attachment; filename=usv_diagnostics_%s.json" %
                         datetime.now().strftime("%Y%m%d_%H%M%S")}
            )

    def _trigger_mission(self, action):
        if action == 'stop':
            self._cancel_pending_web_start()
        if action != 'start':
            return self._trigger_mission_locked(action)
        if not self._web_start_lock.acquire(blocking=False):
            return jsonify(success=False, message='Start transaction already pending'), 409
        try:
            return self._trigger_mission_locked(action)
        finally:
            self._web_start_lock.release()

    def _trigger_mission_locked(self, action):
        """触发任务动作。"""
        if self.standalone:
            msg = "独立模式下无法触发任务 (需要 ROS 集成)"
            self._add_log(msg, "warning")
            return jsonify({"success": False, "message": msg})

        service_map = {
            'start': '/usv/automation_start',
            'stop': '/usv/automation_stop',
            'pause': '/usv/automation_pause',
            'resume': '/usv/automation_resume'
        }

        service_name = service_map.get(action)
        if not service_name:
            msg = f"不支持的任务动作: {action}"
            self._add_log(msg, "warning")
            return jsonify({"success": False, "message": msg}), 400

        started_recording = False
        previous_context = {}
        created_window = None
        created_mission_file = None
        steps_payload = {}
        stopping_window = self.current_sample_window
        stopping_file = self.data_manager.current_mission_file
        with self._web_state_lock:
            stop_generation = self._web_stop_generation
        try:
            request_data = request.get_json(silent=True) or {}

            # 如果是启动，优先使用请求中携带的最新配置
            if action == 'start':
                with self._sample_lifecycle_lock:
                    if self.automation_running or self.automation_paused or self.current_sample_window is not None:
                        return jsonify(success=False, message='Sampling already active'), 409
                    previous_context = dict(self._sampling_context)
                    try:
                        name = recording_name(request_data.get('sample_name'))
                    except ValueError as exc:
                        return jsonify(success=False, message=str(exc)), 400
                    acquisition = {'source': 'web', 'sample_name': name or None}
                    bind_web_context(acquisition, self._latest_real_gps,
                                     rospy.get_param('/mavlink_trigger_node/sampling_max_position_age_s', 2.0))
                    sampling_sequence = request_data.get('sampling_sequence')
                    waypoint_sampling = request_data.get('waypoint_sampling')
                    config_patch = {}
                    if isinstance(sampling_sequence, dict):
                        normalized_sequence = ConfigManager._normalize_sampling_sequence(sampling_sequence)
                        config_patch['sampling_sequence'] = normalized_sequence
                    if isinstance(waypoint_sampling, dict):
                        default_loops = (config_patch.get('sampling_sequence')
                                         or self.config_manager.get().get('sampling_sequence', {})).get('loop_count', 1)
                        config_patch['waypoint_sampling'] = ConfigManager._normalize_waypoint_sampling(
                            waypoint_sampling, default_loop_count=default_loops)
                    if 'pump_settings' in request_data:
                        if not isinstance(request_data['pump_settings'], dict):
                            return jsonify(success=False, message='pump_settings 应为对象'), 400
                        # Merge the partial request before normalizing; injecting
                        # defaults here overwrites unchanged persisted settings.
                        config_patch['pump_settings'] = request_data['pump_settings']
                    if config_patch:
                        if not self.config_manager.update(config_patch):
                            return jsonify(success=False, message='任务配置保存失败'), 500
                    steps_payload = self._publish_steps(transaction_only=True)
                    self._sampling_context = {'source': 'web', 'attempt_id': steps_payload['attempt_id']}
                    self._sampling_context.update(acquisition)
                    steps_payload.update(self._sampling_context)
                    started_recording = not bool(self.data_manager.current_mission_file)
                    self._start_data_recording_if_needed(source="web")
                    if started_recording:
                        created_mission_file = self.data_manager.current_mission_file
                    self._start_sample_window_if_needed()
                    created_window = self.current_sample_window

            # 调用服务
            if action == 'start':
                with self._web_state_lock:
                    cancelled = stop_generation != self._web_stop_generation
                    if not cancelled:
                        self._web_attempt_id = steps_payload['attempt_id']
                if cancelled:
                    self._rollback_web_start(steps_payload, created_window, created_mission_file, previous_context)
                    return jsonify(success=False, message='Start cancelled by stop request')
                ok, message, _ = self._call_control_command('automation_start', steps_payload)
                # The worker can fail before its start-service response reaches Web.
                # Only an observed failure from this attempt may override that response.
                with self._sample_lifecycle_lock:
                    latest = self.latest_automation_status or {}
                    latest_context = latest.get('sampling_context') or {}
                    status = str(latest.get('status', '')).lower()
                    if (ok and latest_context.get('attempt_id') == steps_payload['attempt_id']
                            and any(token in status for token in ('fail', 'error', 'owner_lost'))):
                        ok = False
                        message = str(latest.get('last_error') or
                                      (latest.get('failure') or {}).get('reason') or
                                      'Automation failed during startup')
                with self._web_state_lock:
                    cancelled = stop_generation != self._web_stop_generation
                if cancelled:
                    self._call_control_command('automation_cleanup', {'attempt_id': steps_payload['attempt_id']})
                    ok, message = False, 'Start cancelled by stop request'
                resp = type('StartResult', (), {'success': ok, 'message': message})()
            else:
                rospy.wait_for_service(service_name, timeout=2.0)
                service = rospy.ServiceProxy(service_name, Trigger)
                resp = service()
            if action == 'start' and not resp.success:
                self._rollback_web_start(steps_payload, created_window, created_mission_file, previous_context)
            if action == 'stop':
                # Dispatch the physical stop before waiting for recording I/O.
                with self._sample_lifecycle_lock:
                    if self.current_sample_window is stopping_window and self.data_manager.current_mission_file == stopping_file:
                        self._stop_data_recording_if_active()

            self._add_log(f"任务 {action}: {resp.message}", "success" if resp.success else "error")
            return jsonify({"success": resp.success, "message": resp.message})

        except Exception as e:
            if action == 'start':
                self._rollback_web_start(steps_payload, created_window, created_mission_file, previous_context)
            msg = f"服务调用失败: {str(e)}"
            self._add_log(msg, "error")
            return jsonify({"success": False, "message": msg})

    def _rollback_web_start(self, payload, window, mission_file, previous_context):
        attempt = payload.get('attempt_id') if isinstance(payload, dict) else None
        with self._web_state_lock:
            if attempt and self._web_attempt_id == attempt:
                self._web_attempt_id = None
        with self._sample_lifecycle_lock:
            attempt = payload.get('attempt_id') if isinstance(payload, dict) else None
            owns_context = bool(attempt) and self._sampling_context.get('attempt_id') == attempt
            owns_window = window is not None and self.current_sample_window is window
            if owns_window:
                self._close_sample_window_if_open()
            if (mission_file and owns_context and self.current_sample_window is None
                    and self.data_manager.current_mission_file == mission_file):
                self._stop_data_recording_if_active()
            if owns_context:
                self._sampling_context = previous_context

    def _publish_steps(self, transaction_only=False):
        """发布采样步骤到 ROS。"""
        if self.standalone or not self.steps_pub:
            return

        config = self.config_manager.get()
        lab_config = normalize_lab_config(config.get('lab_mode', {}))
        pid_mode = config.get('pump_settings', {}).get('pid_mode', True)
        if lab_config.get("enabled") and lab_config.get("bypass_pid_wait"):
            pid_mode = False
        steps_data = {
            'source': 'web',
            'attempt_id': uuid.uuid4().hex if transaction_only else None,
            'transaction_only': bool(transaction_only),
            "steps": config.get('sampling_sequence', {}).get('steps', []),
            "loop_count": config.get('sampling_sequence', {}).get('loop_count', 1),
            "pid_mode": pid_mode,
            "pid_precision": config.get('pump_settings', {}).get('pid_precision', 0.1),
            "preflight": normalize_preflight(config.get('pump_settings', {}).get('preflight', {})),
            "injection_pump_policy": ConfigManager._normalize_injection_pump_policy(
                config.get('pump_settings', {}).get('injection_pump_policy', {}),
                default_speed=config.get('pump_settings', {}).get('default_speed', 60),
            ),
            "waypoint_sampling": config.get('waypoint_sampling', {}),
            "lab_mode": bool(lab_config.get("enabled", False)),
            "position_source": lab_config.get("position_source", "lab_sim") if lab_config.get("enabled") else "real",
            "lab_options": {
                "bypass_pid_wait": bool(lab_config.get("bypass_pid_wait", False)),
                "real_propulsion_enabled": bool(lab_config.get("real_propulsion_enabled", False)),
            },
        }
        msg = String()
        msg.data = json.dumps(steps_data)
        self.steps_pub.publish(msg)
        self._add_log("配置已发送到控制节点")
        return steps_data

    def _owner_heartbeat_loop(self):
        """独立线程：持续为当前 web attempt 续约 sampling owner lease。

        与 socket 推送/UI 广播分离，避免 emit 抖动或 GIL 争用导致假 owner_lost。
        不依赖浏览器当前所在页面，也不依赖 HTTP 请求线程。
        """
        while not rospy.is_shutdown():
            try:
                self._publish_web_owner_heartbeat()
            except Exception as exc:  # pragma: no cover - defensive
                rospy.logwarn("Owner heartbeat publish failed: %s", exc)
            threading.Event().wait(0.5)

    def _publish_web_owner_heartbeat(self):
        # Includes a pending start; stop/rollback/terminal clear only their owner.
        with self._web_state_lock:
            if not self.standalone and self._web_attempt_id:
                owner = String()
                owner.data = json.dumps({'attempt_id': self._web_attempt_id})
                self.owner_pub.publish(owner)

    def _data_push_loop(self):
        """后台线程：定时推送实时数据"""
        rate = 2 # Hz
        while not rospy.is_shutdown():
            self._expire_spectrometer_measurement()
            if self.socketio:
                automation = self.latest_automation_status if isinstance(self.latest_automation_status, dict) else {}
                failure = automation.get("failure") if isinstance(automation.get("failure"), dict) else {}
                self.socketio.emit('status', {
                    "pump_connected": self.pump_connected,
                    "automation_running": self.automation_running,
                    "automation_paused": self.automation_paused,
                    "preflight": automation.get('preflight'),
                    "mission_status": self.mission_status,
                    "spectrometer_status": self.spectrometer_status,
                    "automation_step": automation.get("automation_step", 0),
                    "automation_total": automation.get("automation_total", 0),
                    "current_loop": automation.get("current_loop", 0),
                    "total_loops": automation.get("total_loops", 0),
                    # Terminal diagnostics: the Web UI shows why a task ended
                    # without requiring SSH access to the Jetson.
                    "terminal_reason": automation.get("terminal_reason"),
                    "last_error": automation.get("last_error") or failure.get("reason") or "",
                    "controller_fault": automation.get("controller_fault"),
                    "spectrometer_state": automation.get("spectrometer_state"),
                    "spectrometer_config_state": automation.get("spectrometer_config_state"),
                    "spectrometer_txn_phase": automation.get("spectrometer_txn_phase"),
                    "spectrometer_txn_attempt": automation.get("spectrometer_txn_attempt", 0),
                    "spectrometer_retry_errors": automation.get("spectrometer_retry_errors", []),
                    "spectrometer_last_txn_error": automation.get("spectrometer_last_txn_error"),
                    "spectrometer_age_s": automation.get("spectrometer_age_s"),
                    "owner_age_s": automation.get("owner_age_s"),
                    "serial_connected": automation.get("serial_connected"),
                })
                self.latest_angle_telemetry = self._build_angle_telemetry(self.latest_angle_telemetry)
                self.socketio.emit('manual_status', self.manual_status)

            if self.standalone:
                # 独立模式模拟数据变化 (测试用)
                if self.automation_running:
                    for k in self.current_angles:
                        self.current_angles[k] = (self.current_angles[k] + 1) % 360
                    # 模拟电压变化
                    self.current_voltage = (self.current_voltage + 0.1) % 5.0
                    if self.automation_running:
                         self.voltage_history.append({
                            "timestamp": datetime.now().isoformat(),
                            "voltage": self.current_voltage
                        })
                time.sleep(1.0/rate)
            else:
                threading.Event().wait(1.0/rate)

    def _realtime_stats_snapshot(self):
        with self._realtime_lock:
            snapshot = dict(self._realtime_stats)
            snapshot["queue_depth"] = len(self._voltage_realtime_buffer)
        with self._mission_sample_lock:
            snapshot["mission_pending"] = bool(
                self._latest_mission_sample
                and self._latest_mission_sample.get("seq") != self._last_recorded_mission_sequence
            )
        return snapshot

    def _flush_realtime(self, force=False):
        if not self.socketio:
            return
        now = time.monotonic()
        flush_voltage = force or now - self._last_voltage_flush_at >= SOCKET_VOLTAGE_EMIT_INTERVAL_S
        flush_health = now - self._last_realtime_health_flush_at >= SOCKET_HEALTH_EMIT_INTERVAL_S
        with self._realtime_lock:
            samples = self._voltage_realtime_buffer if flush_voltage else []
            if flush_voltage:
                self._voltage_realtime_buffer = []
                self._last_voltage_flush_at = now
            if flush_health:
                self._last_realtime_health_flush_at = now
            angle_snapshot = self._pending_angle_snapshot
            self._pending_angle_snapshot = None
            if samples:
                self._realtime_stats["batched"] += len(samples)
                self._realtime_stats["batches"] += 1
            stats = dict(self._realtime_stats)
            stats["queue_depth"] = len(self._voltage_realtime_buffer)

        if samples:
            batch = {
                "schema_version": 1,
                "first_seq": samples[0]["seq"],
                "last_seq": samples[-1]["seq"],
                "sent_at_ms": int(time.time() * 1000),
                "samples": samples,
                "dropped_for_ui": stats["ui_dropped"],
                "stale_dropped": stats["stale_dropped"],
            }
            self.socketio.emit("voltage_batch", batch)

        if flush_health:
            self.socketio.emit("realtime_health", stats)

        if angle_snapshot:
            self.socketio.emit("angle_snapshot", angle_snapshot)
            self.socketio.emit("pump_angles", angle_snapshot["angles"])
            self.socketio.emit("raw_angles", angle_snapshot["raw_angles"])
            self.socketio.emit("angle_telemetry", angle_snapshot)

    def _realtime_flush_loop(self):
        while not rospy.is_shutdown():
            try:
                self._flush_realtime()
            except Exception as exc:
                rospy.logwarn("Realtime Socket.IO flush failed: %s", str(exc))
            threading.Event().wait(min(SOCKET_VOLTAGE_EMIT_INTERVAL_S, SOCKET_ANGLE_EMIT_INTERVAL_S))

    def run(self):
        """运行服务器。"""
        if not FLASK_AVAILABLE:
            rospy.logerr("Flask/SocketIO not available, cannot start web server")
            if not self.standalone:
                rospy.spin()
            return

        rospy.loginfo("Web server starting at http://%s:%d", self.host, self.port)
        self._add_log("Web 服务器启动中...")

        # 启动数据推送线程
        data_thread = threading.Thread(target=self._data_push_loop)
        data_thread.daemon = True
        data_thread.start()

        # 独立的 owner lease 心跳线程：与 UI 推送解耦，保障自动化不被误停
        owner_thread = threading.Thread(target=self._owner_heartbeat_loop, name='WebOwnerHeartbeat')
        owner_thread.daemon = True
        owner_thread.start()

        realtime_thread = threading.Thread(target=self._realtime_flush_loop)
        realtime_thread.daemon = True
        realtime_thread.start()

        mission_recording_thread = threading.Thread(target=self._mission_recording_loop)
        mission_recording_thread.daemon = True
        mission_recording_thread.start()

        # Socket.IO uses the Flask WSGI app in threading mode. A bounded
        # request loop lets the ROS SIGINT/shutdown handler release the port.
        try:
            if rospy.is_shutdown():
                return
            with make_server(self.host, self.port, self.app, threaded=True) as server:
                self._mission_list_builder = threading.Thread(
                    target=self.data_manager.list_missions, name="MissionListIndex", daemon=True,
                )
                self._mission_list_builder.start()
                server.timeout = 0.5
                while not rospy.is_shutdown():
                    server.handle_request()
        except Exception as e:
            rospy.logerr(f"Server error: {e}")
        except KeyboardInterrupt:
            rospy.loginfo("Server stopped by user")
        finally:
            self.sample_storage.close()

def main():
    """主函数"""
    standalone = not ROS_AVAILABLE

    if not standalone:
        try:
            import socket
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1)
            result = sock.connect_ex(('localhost', 11311))
            sock.close()
            if result != 0:
                print("ROS MASTER 未运行，切换到独立模式")
                standalone = True
        except Exception:
            standalone = True

    try:
        server = WebConfigServer(standalone=standalone)
        server.run()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()

if __name__ == '__main__':
    main()
