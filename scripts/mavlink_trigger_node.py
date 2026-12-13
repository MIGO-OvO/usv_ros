#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
"""
MAVLink Trigger Node (MAVLink 指令触发节点)
============================================
监听 MAVLink 自定义指令，触发采样任务。

功能:
  - 监听 MAVROS 的 COMMAND_LONG 消息
  - 接收自定义指令 (如 MAV_CMD 31010) 触发采样
  - 监听航点到达事件自动触发
  - 控制航行模式 (LOITER/AUTO/HOLD)

Target: Jetson Nano
ROS: Noetic
Python: 3.8

MAVLink 指令:
  - 31010: 开始采样任务
  - 31011: 停止采样任务
  - 31012: 暂停采样
  - 31013: 恢复采样

QGC 发送自定义指令:
  在 QGC 中使用 MAVLink Inspector 或自定义按钮发送 COMMAND_LONG
"""

from __future__ import print_function

import json
import math
import os
import struct
import sys
import threading
import queue
import time
import uuid
from types import SimpleNamespace
import copy
from collections import deque

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import rospy
from geometry_msgs.msg import TwistStamped
from sensor_msgs.msg import Imu, NavSatFix
from std_msgs.msg import String, Float32MultiArray
from std_srvs.srv import Trigger, TriggerResponse
from mavros_msgs.msg import State, WaypointReached, Mavlink
try:
    from mavros_msgs.msg import WaypointList
except ImportError:
    WaypointList = None
from mavros_msgs.srv import SetMode, SetModeRequest
from scripts.lib.lab_sim.coordinates import Coordinate
from scripts.lib.sample_recording.record import (
    bind_context, freeze_position, navsat_position, sample_record,
)
from scripts.lib.sample_recording.naming import recording_name, sample_name_from_token
from scripts.lib.payload_protocol import RequestLedger, SAFETY_COMMANDS, request_context
from scripts.lib.automation_preflight import normalize_calibration_axes, decode_calibration_axes_param
from scripts.lib.lab_sim.model_config import (
    Analyte,
    LabConfigV2,
    PollutionSource,
    RouteSnapshot,
    WaterSnapshot,
)
from scripts.lib.lab_sim.model_primitives import CoordinatePairRef, GeoPoint
from scripts.lib.lab_sim.sampling_service import (
    SurveySamplingContext,
    WaypointSamplingContext,
    generate_sampling_event,
)

try:
    from usv_ros.srv import ControlCommand
except ImportError:
    ControlCommand = object

# 自定义 MAVLink 指令 ID
CMD_START_SAMPLING = 31010
CMD_STOP_SAMPLING = 31011
CMD_PAUSE_SAMPLING = 31012
CMD_RESUME_SAMPLING = 31013
CMD_CALIBRATE = 31014
CMD_START_SURVEY = 31015
CMD_STOP_SURVEY = 31016
CMD_SET_BASELINE = 31017
CMD_SPECTROMETER_START = 31018
CMD_SPECTROMETER_STOP = 31019

# MAVLink 协议常量
MAVLINK_MSG_ID_COMMAND_LONG = 76

# MAV_RESULT enum
MAV_RESULT_ACCEPTED = 0
MAV_RESULT_TEMPORARILY_REJECTED = 1
MAV_RESULT_FAILED = 4
MAV_RESULT_IN_PROGRESS = 5

CONFIG_FILE = os.path.expanduser("~/usv_ws/config/sampling_config.json")

SURVEY_GATE_DEFAULTS = {
    "survey_interval_s": 5.0,
    "survey_min_distance_m": 0.0,
    "survey_min_speed_mps": 0.0,
    "survey_max_speed_mps": 0.0,
    "survey_require_valid_spectrometer": False,
    "survey_max_position_age_s": 2.0,
    "survey_continuous_mode": True,
    "survey_reaction_lag_s": 0.0,
    "survey_tail_flush_margin_s": 5.0,
    "survey_tail_flush_rpm": 0.0,
}


def _float_or_none(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _float_or_default(value, default):
    result = _float_or_none(value)
    return default if result is None else result


def _bool_or_default(value, default=False):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


class MissionState(object):
    IDLE = "IDLE"
    NAVIGATING = "NAVIGATING"
    WAYPOINT_REACHED = "WAYPOINT_REACHED"
    HOLDING = "HOLDING"
    WAITING_STABLE = "WAITING_STABLE"
    SAMPLING = "SAMPLING"
    SAMPLING_DONE = "SAMPLING_DONE"
    RESUMING_AUTO = "RESUMING_AUTO"
    HOLD_NO_MISSION = "HOLD_NO_MISSION"
    FAILED = "FAILED"
    PAUSED = "PAUSED"
    ABORTED = "ABORTED"
    SURVEYING = "SURVEYING"


class WaypointSamplingState(object):
    IDLE = "IDLE"
    ARRIVED = "ARRIVED"
    HOLDING = "HOLDING"
    WAITING_STABLE = "WAITING_STABLE"
    SAMPLING = "SAMPLING"
    DONE = "DONE"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class MAVLinkTriggerNode(object):
    """
    MAVLink 指令触发节点。
    监听 MAVLink 指令和航点事件，触发采样任务。
    """

    def __init__(self):
        rospy.init_node('mavlink_trigger_node', anonymous=False)

        self._source_system_id = int(rospy.get_param('~source_system_id', rospy.get_param('/mavros/target_system_id', 1)))
        self._source_component_id = int(rospy.get_param('~source_component_id', 191))
        self._enable_mavros_command_long_fallback = bool(rospy.get_param('~enable_mavros_command_long_fallback', False))

        # 参数
        self.mavros_timeout = rospy.get_param('~mavros_timeout', 30.0)
        self.hold_settle_time = float(rospy.get_param('~hold_settle_time', 3.0))
        self.stable_check_timeout = float(rospy.get_param('~stable_check_timeout', 20.0))
        self.stable_speed_threshold = float(rospy.get_param('~stable_speed_threshold', 0.15))
        self.stable_yaw_rate_threshold = float(rospy.get_param('~stable_yaw_rate_threshold', 0.08))
        self.default_retry_count = int(rospy.get_param('~sampling_retry_count', 0))
        self.default_on_fail = str(rospy.get_param('~sampling_on_fail', 'HOLD')).strip().upper()
        self.auto_trigger_on_waypoint = bool(rospy.get_param('~auto_trigger_on_waypoint', False))
        self.spectrometer_service_timeout = float(rospy.get_param('~spectrometer_service_timeout', 3.0))
        self.sampling_max_position_age_s = float(rospy.get_param('~sampling_max_position_age_s', 2.0))
        self._survey_gate_defaults = {
            "survey_interval_s": max(1.0, _float_or_default(
                rospy.get_param('~survey_interval_s', SURVEY_GATE_DEFAULTS["survey_interval_s"]),
                SURVEY_GATE_DEFAULTS["survey_interval_s"],
            )),
            "survey_min_distance_m": max(0.0, _float_or_default(
                rospy.get_param('~survey_min_distance_m', SURVEY_GATE_DEFAULTS["survey_min_distance_m"]),
                SURVEY_GATE_DEFAULTS["survey_min_distance_m"],
            )),
            "survey_min_speed_mps": max(0.0, _float_or_default(
                rospy.get_param('~survey_min_speed_mps', SURVEY_GATE_DEFAULTS["survey_min_speed_mps"]),
                SURVEY_GATE_DEFAULTS["survey_min_speed_mps"],
            )),
            "survey_max_speed_mps": max(0.0, _float_or_default(
                rospy.get_param('~survey_max_speed_mps', SURVEY_GATE_DEFAULTS["survey_max_speed_mps"]),
                SURVEY_GATE_DEFAULTS["survey_max_speed_mps"],
            )),
            "survey_require_valid_spectrometer": _bool_or_default(
                rospy.get_param(
                    '~survey_require_valid_spectrometer',
                    SURVEY_GATE_DEFAULTS["survey_require_valid_spectrometer"],
                ),
                SURVEY_GATE_DEFAULTS["survey_require_valid_spectrometer"],
            ),
            "survey_max_position_age_s": max(0.0, _float_or_default(
                rospy.get_param('~survey_max_position_age_s', SURVEY_GATE_DEFAULTS["survey_max_position_age_s"]),
                SURVEY_GATE_DEFAULTS["survey_max_position_age_s"],
            )),
            "survey_continuous_mode": _bool_or_default(
                rospy.get_param('~survey_continuous_mode', SURVEY_GATE_DEFAULTS["survey_continuous_mode"]),
                SURVEY_GATE_DEFAULTS["survey_continuous_mode"],
            ),
            "survey_reaction_lag_s": max(0.0, min(600.0, _float_or_default(
                rospy.get_param('~survey_reaction_lag_s', SURVEY_GATE_DEFAULTS["survey_reaction_lag_s"]),
                SURVEY_GATE_DEFAULTS["survey_reaction_lag_s"],
            ))),
            "survey_tail_flush_margin_s": max(0.0, min(120.0, _float_or_default(
                rospy.get_param('~survey_tail_flush_margin_s', SURVEY_GATE_DEFAULTS["survey_tail_flush_margin_s"]),
                SURVEY_GATE_DEFAULTS["survey_tail_flush_margin_s"],
            ))),
            "survey_tail_flush_rpm": max(0.0, _float_or_default(
                rospy.get_param('~survey_tail_flush_rpm', SURVEY_GATE_DEFAULTS["survey_tail_flush_rpm"]),
                SURVEY_GATE_DEFAULTS["survey_tail_flush_rpm"],
            )),
        }
        if self._survey_gate_defaults["survey_tail_flush_rpm"] > 0.0:
            self._survey_gate_defaults["survey_tail_flush_rpm"] = max(
                0.1, min(20.0, self._survey_gate_defaults["survey_tail_flush_rpm"])
            )

        # 状态
        self.mavros_state = State()
        self.mavros_connected = False
        self._state_received_at = None
        self.is_sampling = False
        self._sampling_finishing = False
        self.current_waypoint = 0
        self.current_mission_state = MissionState.IDLE
        self.current_sampling_context = None
        self._prepared_automation_payload = None
        self.latest_spectrometer_payload = {}
        self.last_linear_speed = 0.0
        self.last_yaw_rate = 0.0
        self._latest_global_position = None
        self._latest_lab_position = None
        self._last_survey_sample_position = None
        self.waypoint_states = {}
        self.state_lock = threading.Lock()
        # Serialize launch RPCs and STOP through their final state publication.
        # Keep state_lock free so telemetry/owner callbacks can still run.
        self._sampling_control_lock = threading.RLock()
        self._command_dispatch_lock = threading.Lock()
        self._command_generation = 0
        self._command_lanes = {
            safety: {'queue': queue.Queue(maxsize=4 if safety else 1),
                     'thread': None, 'busy': 0, 'command': None}
            for safety in (False, True)
        }
        self._command_context = threading.local()
        # Request correlation lives in memory. The journal is a diagnostic
        # trace: it is written after a result exists and can never admit,
        # reject or delay a command.
        self._request_ledger = None
        self._ledger_path = os.path.expanduser(rospy.get_param(
            '~command_ledger', '~/.ros/usv_payload_requests.jsonl'))
        self._request_ledger_lock = threading.Lock()
        self._event_pub = rospy.Publisher('/usv/payload_event', String, queue_size=32)
        self._protocol_pub = rospy.Publisher('/usv/payload_protocol', String, queue_size=1)
        self._executor_id = uuid.uuid4().hex
        self._mavlink_tcp_session = 0
        self._fcu_request = None
        self._mavlink_calibration_active = False
        rospy.Subscriber('/usv/mavlink_session', Float32MultiArray, self._mavlink_session_cb)
        self._sample_record_lock = threading.Lock()

        # 走航采样状态
        self._survey_active = False
        self._survey_sample_active = False
        self._survey_draining = False
        self._survey_drain_reason = None
        self._survey_interval = 5.0
        self._survey_thread = None
        self._survey_owner_attempt_id = None
        self._survey_generation = None
        self._survey_started_in_auto = False
        self._survey_entered_auto = False

        # 任务级进样泵常开会话
        self._mission_injection_session_id = None
        self._mission_injection_source = None
        self._auto_mission_completed = False
        self._mission_injection_halted = False
        self._mission_injection_in_flight = False
        self._mission_injection_epoch = 0
        self._mission_injection_retry_after = 0.0
        self._mission_injection_backoff_s = 2.0
        self._mission_injection_lock = threading.Lock()
        self._mission_waypoints = []
        self._mission_waypoints_sig = None

        # 服务客户端
        self.set_mode_client = None

        # Publishers
        self.status_pub = rospy.Publisher('/usv/trigger_status', String, queue_size=10)
        self.sampling_result_pub = rospy.Publisher('/usv/sampling_result', String, queue_size=10)
        self.owner_pub = rospy.Publisher('/usv/sampling_owner', String, queue_size=1)
        self.mission_status_pub = rospy.Publisher('/usv/mission_status', String, queue_size=10)
        self.steps_pub = rospy.Publisher('/usv/automation_steps', String, queue_size=1)
        self.pump_command_pub = rospy.Publisher('/usv/pump_command', String, queue_size=10)
        self.spectrometer_command_pub = rospy.Publisher('/usv/spectrometer_command', String, queue_size=10)
        self.sample_event_pub = rospy.Publisher('/usv/lab_sim/sample_event', String, queue_size=10)
        self.sample_record_pub = rospy.Publisher('/usv/sample_record', String, queue_size=20)
        self.spectrometer_voltage_pub = rospy.Publisher('/usv/spectrometer_voltage', String, queue_size=10)
        self.lab_command_pub = rospy.Publisher('/usv/lab_sim/command', String, queue_size=5)
        self.cmd_ack_pub = rospy.Publisher('/usv/mavlink_cmd_ack', Float32MultiArray, queue_size=10)

        # Subscribers
        self.state_sub = rospy.Subscriber('/mavros/state', State, self._state_cb)
        self.waypoint_sub = rospy.Subscriber('/mavros/mission/reached', WaypointReached, self._waypoint_cb)
        # C2: 实验模式下虚拟船到点事件 (独立话题, 仅 lab_mode 生效)
        self.lab_reached_sub = rospy.Subscriber('/usv/lab_sim/waypoint_reached', String, self._lab_waypoint_cb, queue_size=10)
        self.lab_position_sub = rospy.Subscriber('/usv/lab_sim/status', String, self._lab_position_cb, queue_size=10)
        self.pump_status_sub = rospy.Subscriber('/usv/pump_status', String, self._pump_status_cb)
        self.automation_status_sub = rospy.Subscriber('/usv/automation_status', String, self._automation_status_cb)
        self.spectrometer_voltage_sub = rospy.Subscriber('/usv/spectrometer_voltage', String, self._spectrometer_voltage_cb)
        self.velocity_sub = rospy.Subscriber('/mavros/local_position/velocity_local', TwistStamped, self._velocity_cb, queue_size=10)
        self.global_position_sub = rospy.Subscriber('/mavros/global_position/global', NavSatFix, self._global_position_cb, queue_size=10)
        self.imu_sub = rospy.Subscriber('/mavros/imu/data', Imu, self._imu_cb, queue_size=10)
        self.mavlink_cmd_sub = rospy.Subscriber('/usv/mavlink_cmd_rx', Float32MultiArray, self._mavlink_cmd_rx_cb, queue_size=20)
        self.payload_command_sub = rospy.Subscriber('/usv/payload_command', String, self._payload_command_cb, queue_size=20)
        self.fcu_sampling_sub = rospy.Subscriber('/usv/fcu_sampling', String, self._fcu_sampling_cb, queue_size=10)
        self.mavlink_sub = None
        if self._enable_mavros_command_long_fallback:
            self.mavlink_sub = rospy.Subscriber('/mavros/mavlink/from', Mavlink, self._mavlink_from_cb, queue_size=20)
        self.waypoints_sub = (
            rospy.Subscriber('/mavros/mission/waypoints', WaypointList, self._waypoints_cb, queue_size=5)
            if WaypointList is not None else None
        )

        rospy.loginfo("MAVLink Trigger Node initialized")
        rospy.loginfo("  Auto trigger on waypoint: %s", self.auto_trigger_on_waypoint)
        rospy.loginfo("  COMMAND_LONG primary input: /usv/mavlink_cmd_rx")
        rospy.loginfo("  MAVROS COMMAND_LONG fallback: %s", self._enable_mavros_command_long_fallback)
        rospy.loginfo("  MAVLink source IDs: sysid=%d compid=%d", self._source_system_id, self._source_component_id)
        rospy.loginfo("  Stable check: hold_settle_time=%.1fs timeout=%.1fs speed<=%.3f yaw_rate<=%.3f",
                      self.hold_settle_time, self.stable_check_timeout,
                      self.stable_speed_threshold, self.stable_yaw_rate_threshold)

    def _state_cb(self, msg):
        """MAVROS 状态回调。"""
        connected = bool(getattr(msg, 'connected', False))
        armed = bool(getattr(msg, 'armed', False))
        mode = str(getattr(msg, 'mode', '') or '').upper()
        with self.state_lock:
            self.mavros_state = msg
            self.mavros_connected = msg.connected
            self._state_received_at = time.monotonic()
            context = self.current_sampling_context
            cancel = (self.is_sampling and (context or {}).get('source') == 'fcu'
                      and not context.get('cancel_reason')
                      and (not connected or not armed or mode != 'AUTO'))
            if cancel:
                # Claim cancellation before a queued terminal callback can win.
                context['cancel_reason'] = (
                    'fcu_disconnected' if not connected else ('fcu_disarmed' if not armed else 'fcu_mode_changed')
                )
                context.setdefault('terminal_reason', context['cancel_reason'])
            if self._survey_active and connected and armed and mode == 'AUTO':
                self._survey_entered_auto = True
            survey_auto_tracked = bool(
                getattr(self, '_survey_started_in_auto', False)
                or getattr(self, '_survey_entered_auto', False)
            )
            if getattr(self, '_survey_draining', False):
                stop_auto_survey = bool(self._survey_active and survey_auto_tracked and not connected)
            else:
                stop_auto_survey = bool(
                    self._survey_active and survey_auto_tracked
                    and (not connected or not armed or mode != 'AUTO')
                )
        if cancel:
            # A cancelled/failed FCU script must not leave the detector running.
            threading.Thread(target=self._stop_sampling_sequence, kwargs={
                'expected_context': context, 'request_hold': not connected,
            }, daemon=True).start()
        target_sid = None
        if not connected or not armed or mode != 'AUTO':
            with self._ensure_mission_injection_lock():
                self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
                if getattr(self, '_mission_injection_source', None) == 'auto_mission':
                    target_sid = getattr(self, '_mission_injection_session_id', None)
        if stop_auto_survey:
            def _stop_auto_survey_and_injection(sid=target_sid):
                self._stop_survey(reason='auto_inactive')
                self._stop_mission_injection_session(
                    reason='auto_inactive',
                    expected_source='auto_mission',
                    target_session_id=sid,
                )
            threading.Thread(target=_stop_auto_survey_and_injection, daemon=True).start()
        self._sync_auto_mission_injection(connected, armed, mode, skip_stop=stop_auto_survey)

    def _mavros_state_snapshot(self):
        state = getattr(self, 'mavros_state', None)
        return (
            bool(getattr(state, 'connected', False)),
            bool(getattr(state, 'armed', False)),
            str(getattr(state, 'mode', '') or '').upper(),
        )

    @staticmethod
    def _waypoints_signature(waypoints):
        mission_items = list(waypoints or [])[1:]
        if not mission_items:
            return None
        return tuple(
            (
                getattr(wp, 'command', None),
                getattr(wp, 'frame', None),
                round(float(getattr(wp, 'x_lat', 0.0) or 0.0), 7),
                round(float(getattr(wp, 'y_long', 0.0) or 0.0), 7),
                round(float(getattr(wp, 'param1', 0.0) or 0.0), 3),
            )
            for wp in mission_items
        )

    def _ensure_mission_injection_lock(self):
        lock = getattr(self, '_mission_injection_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._mission_injection_lock = lock
        return lock

    def _waypoints_cb(self, msg):
        waypoints = list(getattr(msg, 'waypoints', []) or [])
        sig = self._waypoints_signature(waypoints) if waypoints else None
        with self.state_lock:
            connected, armed, mode = self._mavros_state_snapshot()
        with self._ensure_mission_injection_lock():
            self._mission_waypoints = waypoints
            prev_sig = getattr(self, '_mission_waypoints_sig', None)
            changed = bool(sig is not None and prev_sig is not None and sig != prev_sig)
            if sig is not None:
                self._mission_waypoints_sig = sig
            if changed:
                self._auto_mission_completed = False
                if mode != 'AUTO' or not armed:
                    self._mission_injection_halted = False
                self._mission_injection_retry_after = 0.0
                self._mission_injection_backoff_s = 2.0
        if connected and armed and mode == 'AUTO':
            self._sync_auto_mission_injection(connected, armed, mode)

    def _handle_auto_mission_complete(self):
        with self.state_lock:
            _, _, mode = self._mavros_state_snapshot()
            stop_survey = bool(
                getattr(self, '_survey_active', False)
                and (mode == 'AUTO' or getattr(self, '_survey_entered_auto', False))
            )
        with self._ensure_mission_injection_lock():
            self._auto_mission_completed = True
            self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
            need_stop = (getattr(self, '_mission_injection_source', None) == 'auto_mission'
                         and (bool(getattr(self, '_mission_injection_session_id', None))
                              or bool(getattr(self, '_mission_injection_in_flight', False))))
        if stop_survey or need_stop:
            def _finish_complete():
                if stop_survey:
                    self._stop_survey(reason='mission_complete')
                with self.state_lock:
                    draining = bool(getattr(self, '_survey_draining', False))
                if need_stop and not draining:
                    self._stop_mission_injection_session(reason='mission_complete', expected_source='auto_mission')
            threading.Thread(target=_finish_complete, daemon=True).start()

    def _sync_auto_mission_injection(self, connected, armed, mode, skip_stop=False):
        with self.state_lock:
            _ = self._survey_active  # keep canonical lock order state_lock -> _mission_injection_lock
            survey_draining = bool(getattr(self, '_survey_draining', False))
        with self._ensure_mission_injection_lock():
            if not connected or not armed or mode != 'AUTO':
                if getattr(self, '_mission_injection_in_flight', False):
                    self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
            if mode != 'AUTO' or not armed:
                self._auto_mission_completed = False
                self._mission_injection_halted = False
                self._mission_injection_retry_after = 0.0
                self._mission_injection_backoff_s = 2.0
            active_auto = bool(
                connected and armed and mode == 'AUTO'
                and not getattr(self, '_auto_mission_completed', False)
                and not getattr(self, '_mission_injection_halted', False)
            )
            session_id = getattr(self, '_mission_injection_session_id', None)
            source = getattr(self, '_mission_injection_source', None)
            in_flight = bool(getattr(self, '_mission_injection_in_flight', False))
            retry_after = float(getattr(self, '_mission_injection_retry_after', 0.0) or 0.0)
            now = time.monotonic()
        if active_auto and not session_id and not in_flight and now >= retry_after:
            threading.Thread(
                target=self._start_mission_injection_session,
                kwargs={'source': 'auto_mission'},
                daemon=True,
            ).start()
        elif (not skip_stop
              and not (survey_draining and connected)
              and (not connected or not armed or mode != 'AUTO')
              and source == 'auto_mission' and session_id):
            threading.Thread(
                target=self._stop_mission_injection_session,
                kwargs={'reason': 'auto_inactive', 'expected_source': 'auto_mission', 'target_session_id': session_id},
                daemon=True,
            ).start()

    def _start_mission_injection_session(self, source='auto_mission', speed=None):
        with self.state_lock:
            connected, armed, mode = self._mavros_state_snapshot()
        with self._ensure_mission_injection_lock():
            if getattr(self, '_mission_injection_session_id', None):
                if getattr(self, '_mission_injection_source', None) == source:
                    return True
                return False
            if getattr(self, '_mission_injection_in_flight', False):
                return False
            if source == 'auto_mission':
                if (not (connected and armed and mode == 'AUTO')
                        or getattr(self, '_auto_mission_completed', False)
                        or getattr(self, '_mission_injection_halted', False)):
                    return False
                if time.monotonic() < float(getattr(self, '_mission_injection_retry_after', 0.0) or 0.0):
                    return False
            self._mission_injection_in_flight = True
            start_epoch = getattr(self, '_mission_injection_epoch', 0)
            session_id = uuid.uuid4().hex
        ok = False
        need_compensate = False
        try:
            config = self._load_config() or self._get_default_config()
            if speed is None:
                policy = self._sampling_injection_policy(config, source=source)
                speed = policy.get('speed') or self._default_injection_speed(config)
            ok, _ = self._call_control_transaction('mission_injection_start', {
                'session_id': session_id,
                'source': source,
                'speed': int(speed),
                '_issued_monotonic': time.monotonic(),
            })
            with self.state_lock:
                connected, armed, mode = self._mavros_state_snapshot()
            with self._ensure_mission_injection_lock():
                self._mission_injection_in_flight = False
                still_valid = (
                    getattr(self, '_mission_injection_epoch', 0) == start_epoch
                    and getattr(self, '_mission_injection_session_id', None) is None
                    and (
                        source != 'auto_mission'
                        or (connected and armed and mode == 'AUTO'
                            and not getattr(self, '_auto_mission_completed', False)
                            and not getattr(self, '_mission_injection_halted', False))
                    )
                )
                if ok and still_valid:
                    self._mission_injection_session_id = session_id
                    self._mission_injection_source = source
                    self._mission_injection_backoff_s = 2.0
                    self._mission_injection_retry_after = 0.0
                    return True
                if ok and not still_valid:
                    need_compensate = True
                elif not ok:
                    backoff = float(getattr(self, '_mission_injection_backoff_s', 2.0) or 2.0)
                    self._mission_injection_retry_after = time.monotonic() + backoff
                    self._mission_injection_backoff_s = min(15.0, backoff * 2.0)
            if need_compensate:
                self._call_control_transaction('mission_injection_stop', {
                    'session_id': session_id,
                    'reason': 'start_superseded',
                })
            return False
        except Exception:
            with self._ensure_mission_injection_lock():
                self._mission_injection_in_flight = False
            raise

    def _stop_mission_injection_session(self, reason='mission_end', expected_source=None, target_session_id=None):
        with self._ensure_mission_injection_lock():
            self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
            session_id = getattr(self, '_mission_injection_session_id', None)
            source = getattr(self, '_mission_injection_source', None)
            if not session_id or (expected_source and source != expected_source):
                return True
            if target_session_id is not None and session_id != target_session_id:
                return True
            self._mission_injection_session_id = None
            self._mission_injection_source = None
        ok, _ = self._call_control_transaction('mission_injection_stop', {
            'session_id': session_id,
            'reason': str(reason),
        })
        return ok


    def _velocity_cb(self, msg):
        """速度回调。"""
        twist = msg.twist
        self.last_linear_speed = math.sqrt(
            twist.linear.x * twist.linear.x +
            twist.linear.y * twist.linear.y +
            twist.linear.z * twist.linear.z
        )

    def _global_position_cb(self, msg):
        # Store invalid fixes too: a lost fix must invalidate the previous good one.
        position = navsat_position(msg)
        with self.state_lock:
            self._latest_global_position = position

    def _bind_sample_position(self, context, position=None, simulated=False):
        try:
            if position is None:
                position = self._survey_state_snapshot()['position']
            max_age_s = getattr(self, 'sampling_max_position_age_s', 2.0)
            bind_context(context, position, max_age_s, simulated)
            return True
        except ValueError as exc:
            self._publish_status('sampling_rejected:' + str(exc))
            return False

    def _lab_position_cb(self, msg):
        try:
            data = json.loads(msg.data)
            position = {'lat': data.get('lat'), 'lon': data.get('lng'),
                        'received_at': time.time(), 'received_monotonic': time.monotonic(),
                        'position_source': 'lab_sim'}
        except (ValueError, TypeError, AttributeError):
            return
        with self.state_lock:
            self._latest_lab_position = position

    def _imu_cb(self, msg):
        """IMU 回调。"""
        self.last_yaw_rate = abs(msg.angular_velocity.z)

    def _set_mission_state(self, state, detail=""):
        """设置并发布任务阶段状态。"""
        self.current_mission_state = state
        payload = state if not detail else "{}:{}".format(state, detail)
        self._mission_payload = payload
        msg = String()
        msg.data = payload
        self.mission_status_pub.publish(msg)
        self._publish_status("mission:{}".format(payload))

    def _get_waypoint_state(self, wp_seq):
        return self.waypoint_states.get(int(wp_seq), WaypointSamplingState.IDLE)

    def _set_waypoint_state(self, wp_seq, state):
        self.waypoint_states[int(wp_seq)] = state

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

    def _load_config(self):
        """加载配置文件。"""
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                if isinstance(config, dict):
                    global_loops = config.get('sampling_sequence', {}).get('loop_count', 1)
                    wp_cfg = config.get('waypoint_sampling')
                    if (isinstance(global_loops, int) and not isinstance(global_loops, bool)
                            and global_loops >= 0 and global_loops != 1
                            and isinstance(wp_cfg, dict) and wp_cfg
                            and all(self._is_unmodified_default_waypoint_item(item) for item in wp_cfg.values())):
                        for item in wp_cfg.values():
                            item['loop_count'] = global_loops
                return config
        except Exception as e:
            rospy.logwarn("Failed to load config: %s", str(e))
        return None

    def _get_default_config(self):
        return {
            "sampling_sequence": {"steps": [], "loop_count": 1},
            "pump_settings": {"pid_mode": True, "pid_precision": 0.1},
            "waypoint_sampling": {}
        }

    def _get_waypoint_sampling_config(self, config, waypoint_seq):
        """获取指定航点采样配置。"""
        config = config or {}
        wp_cfg = config.get('waypoint_sampling', {}) or {}
        seq_key = str(int(waypoint_seq))
        waypoint_config = dict(wp_cfg.get(seq_key, {}) or {})

        global_loops = config.get('sampling_sequence', {}).get('loop_count', 1)
        raw_wp_loops = waypoint_config.get('loop_count')
        try:
            raw_value = global_loops if raw_wp_loops in (None, '') else raw_wp_loops
            loop_count = int(raw_value if raw_value not in (None, '') else 1)
        except (TypeError, ValueError):
            try:
                loop_count = int(global_loops if global_loops not in (None, '') else 1)
            except (TypeError, ValueError):
                loop_count = 1

        try:
            retry_count = int(waypoint_config.get('retry_count', self.default_retry_count) or 0)
        except (TypeError, ValueError):
            retry_count = self.default_retry_count

        try:
            settle_time = float(waypoint_config.get('hold_before_sampling_s', self.hold_settle_time))
        except (TypeError, ValueError):
            settle_time = self.hold_settle_time

        on_fail = str(waypoint_config.get('on_fail', self.default_on_fail) or self.default_on_fail).strip().upper()
        enabled = waypoint_config.get('enabled', True)
        return {
            'enabled': bool(enabled),
            'loop_count': max(0, loop_count),
            'retry_count': max(0, retry_count),
            'hold_before_sampling_s': max(0.0, settle_time),
            'on_fail': on_fail if on_fail in ('LOITER', 'HOLD', 'SKIP', 'ABORT') else 'HOLD',
        }

    def _steps_without_legacy_pump(self, steps):
        cleaned = []
        for raw_step in steps if isinstance(steps, list) else []:
            step = dict(raw_step or {})
            step.pop('pump', None)
            cleaned.append(step)
        return cleaned

    def _build_steps_payload(self, config, waypoint_seq, waypoint_index=None):
        sampling_sequence = dict((config or {}).get('sampling_sequence', {}) or {})
        waypoint_cfg = self._get_waypoint_sampling_config(
            config, waypoint_seq if waypoint_index is None else waypoint_index)
        return {
            'steps': self._steps_without_legacy_pump(sampling_sequence.get('steps', [])),
            'loop_count': waypoint_cfg['loop_count'],
            'pid_mode': (config or {}).get('pump_settings', {}).get('pid_mode', True),
            'pid_precision': (config or {}).get('pump_settings', {}).get('pid_precision', 0.1),
            'preflight': (config or {}).get('pump_settings', {}).get('preflight', {}),
            'injection_pump_policy': self._sampling_injection_policy(config),
            'waypoint_seq': int(waypoint_seq),
            'retry_count': waypoint_cfg['retry_count'],
            'on_fail': waypoint_cfg['on_fail'],
        }

    def _build_manual_steps_payload(self, config):
        """Build a manual sampling payload from global Web sampling_sequence only."""
        config = config or {}
        sampling_sequence = dict(config.get('sampling_sequence', {}) or {})
        lab_cfg = config.get('lab_mode', {}) if isinstance(config.get('lab_mode', {}), dict) else {}
        lab_enabled = bool(lab_cfg.get('enabled', False))
        lab_bypass_pid = bool(lab_cfg.get('bypass_pid_wait', True))
        pid_mode = config.get('pump_settings', {}).get('pid_mode', True)
        if lab_enabled and lab_bypass_pid:
            pid_mode = False
        try:
            loop_count = int(sampling_sequence.get('loop_count', 1))
        except (TypeError, ValueError):
            loop_count = 1
        return {
            'steps': self._steps_without_legacy_pump(sampling_sequence.get('steps', [])),
            'loop_count': max(0, loop_count),
            'pid_mode': pid_mode,
            'pid_precision': config.get('pump_settings', {}).get('pid_precision', 0.1),
            'preflight': config.get('pump_settings', {}).get('preflight', {}),
            'injection_pump_policy': self._sampling_injection_policy(config),
            'lab_mode': lab_enabled,
            'position_source': str(lab_cfg.get('position_source', 'lab_sim' if lab_enabled else 'real') or 'real'),
            'lab_options': {
                'bypass_pid_wait': lab_bypass_pid,
                'real_propulsion_enabled': bool(lab_cfg.get('real_propulsion_enabled', False)),
            },
        }

    def _wait_until_stable(self, settle_time):
        """轻量稳定判定：速度/角速度持续低于阈值。"""
        self._set_mission_state(MissionState.WAITING_STABLE, str(self.current_waypoint))
        stable_since = None
        deadline = time.time() + self.stable_check_timeout
        rate = rospy.Rate(5)
        while not rospy.is_shutdown() and time.time() < deadline:
            if self.mavros_state.mode and self.mavros_state.mode.upper() != 'LOITER':
                rospy.logwarn("Vehicle left LOITER during stable wait: %s", self.mavros_state.mode)
                return False, 'mode_left_loiter'

            linear_ok = self.last_linear_speed <= self.stable_speed_threshold
            yaw_ok = self.last_yaw_rate <= self.stable_yaw_rate_threshold
            if linear_ok and yaw_ok:
                if stable_since is None:
                    stable_since = time.time()
                if time.time() - stable_since >= settle_time:
                    return True, 'stable'
            else:
                stable_since = None
            rate.sleep()
        return False, 'stable_timeout'

    def _waypoint_cb(self, msg):
        """航点到达回调 — 仅记录状态，采样由飞控 mission 原生触发。"""
        self.current_waypoint = msg.wp_seq
        rospy.loginfo("Waypoint %d reached", msg.wp_seq)
        self._set_mission_state(MissionState.WAYPOINT_REACHED, str(msg.wp_seq))
        self._publish_status("waypoint_reached:{}".format(msg.wp_seq))

    def _lab_config(self):
        """读取实验模式配置 (lab_mode 段)。"""
        cfg = self._load_config() or self._get_default_config()
        lab = cfg.get('lab_mode', {})
        return lab if isinstance(lab, dict) else {}

    def _lab_waypoint_cb(self, msg):
        """C2: 虚拟船到达回调。仅 lab_mode 启用时驱动采样状态机。

        真实任务由飞控原生 mission 触发采样; 实验模式无飞控, 由本回调主动启动。
        实验采样跳过 set_mode/稳定等待 (无飞控), 数据源按配置走真实设备或模拟生成。
        """
        lab = self._lab_config()
        if not lab.get('enabled', False):
            return
        try:
            data = json.loads(msg.data)
            seq = int(data.get('seq', 0))
        except (ValueError, TypeError):
            return
        lat = data.get('lat')
        lng = data.get('lng')
        rospy.loginfo("Lab virtual waypoint %d reached", seq)
        self.current_waypoint = seq
        self._set_mission_state(MissionState.WAYPOINT_REACHED, str(seq))
        self._publish_status("waypoint_reached:{}".format(seq))
        # 后台执行实验采样, 避免阻塞回调
        threading.Thread(
            target=self._run_lab_sampling,
            args=(seq, lat, lng, lab), daemon=True).start()

    @staticmethod
    def _lab_coord_ref(raw, fallback_lat=None, fallback_lng=None):
        if isinstance(raw, dict) and isinstance(raw.get("wgs84"), dict) and isinstance(raw.get("gcj02"), dict):
            return CoordinatePairRef.from_dict({"wgs84": raw["wgs84"], "gcj02": raw["gcj02"]}, "$.coordinate")
        if isinstance(raw, dict) and raw.get("lat") is not None and raw.get("lng") is not None:
            lat = float(raw["lat"])
            lng = float(raw["lng"])
            point = GeoPoint(lat=lat, lng=lng)
            return CoordinatePairRef(wgs84=point, gcj02=point)
        if fallback_lat is not None and fallback_lng is not None:
            point = GeoPoint(lat=float(fallback_lat), lng=float(fallback_lng))
            return CoordinatePairRef(wgs84=point, gcj02=point)
        point = GeoPoint(lat=0.0, lng=0.0)
        return CoordinatePairRef(wgs84=point, gcj02=point)

    @staticmethod
    def _bounded_droplet_count(lab):
        raw = lab.get("droplet_count", 12) if isinstance(lab, dict) else 12
        try:
            count = int(raw)
        except (TypeError, ValueError):
            count = 12
        return max(3, min(64, count))

    @classmethod
    def _lab_domain_config(cls, lab, lat, lng):
        pollution = lab.get('pollution', {}) if isinstance(lab.get('pollution'), dict) else {}
        mission = lab.get('mission', {}) if isinstance(lab.get('mission'), dict) else {}
        water_area = lab.get('water_area', {}) if isinstance(lab.get('water_area'), dict) else {}
        origin = cls._lab_coord_ref(None, lat, lng)
        source_raw = pollution.get("source") if str(pollution.get('mode', 'center')) == 'manual' else mission.get("center")
        source = cls._lab_coord_ref(source_raw, lat, lng)
        waypoints = []
        for waypoint in mission.get("waypoints", []) or []:
            waypoints.append(cls._lab_coord_ref(waypoint, lat, lng))
        if not waypoints:
            waypoints = [origin]
        polygon = []
        for point in water_area.get("polygon", []) or []:
            polygon.append(cls._lab_coord_ref(point, lat, lng))
        if len(polygon) < 3:
            base = origin.wgs84
            polygon = [
                cls._lab_coord_ref(None, base.lat, base.lng),
                cls._lab_coord_ref(None, base.lat + 0.0001, base.lng),
                cls._lab_coord_ref(None, base.lat, base.lng + 0.0001),
            ]
        value_min = _float_or_default(pollution.get('value_min', 0.0), 0.0)
        value_max = _float_or_default(pollution.get('value_max', 1.0), 1.0)
        strength = min(1.0, max(0.0, _float_or_default(pollution.get('strength', 1.0), 1.0)))
        concentration = value_min + (value_max - value_min) * strength
        analyte_id = str(pollution.get("analyte_id", "sim") or "sim")
        return LabConfigV2(
            schema_version=2,
            coordinate_schema_version=2,
            droplet_count=cls._bounded_droplet_count(lab),
            analytes=(Analyte(analyte_id=analyte_id, name=str(pollution.get("name", analyte_id)), unit=str(pollution.get("unit", ""))),),
            sources=(PollutionSource(source_id="lab-source", position=source, concentrations=((analyte_id, concentration),)),),
            route=RouteSnapshot(route_id=str(mission.get("route_id", "lab-route")), kind="manual_route", waypoints=tuple(waypoints)),
            water=WaterSnapshot(snapshot_id=str(water_area.get("snapshot_id", "lab-water")), polygon=tuple(polygon)),
        )

    @staticmethod
    def _event_mean(droplets, key):
        values = [float(item[key]) for item in droplets if item.get("valid") and item.get(key) is not None]
        if not values:
            values = [float(item[key]) for item in droplets if item.get(key) is not None]
        if not values:
            return 0.0
        return sum(values) / len(values)

    def _publish_lab_sampling_event(self, seq, lat, lng, lab, context):
        config = self._lab_domain_config(lab, lat, lng)
        event = generate_sampling_event(
            Coordinate(float(lat), float(lng)),
            config,
            context=context,
            seed=int(seq),
        )
        event_payload = event.to_dict()
        droplets = event_payload.get("droplets", [])
        truth_value = self._event_mean(droplets, "truth_concentration")
        payload = {
            "voltage": round(self._event_mean(droplets, "voltage"), 4),
            "absorbance": round(self._event_mean(droplets, "absorbance"), 4),
            "value": round(truth_value, 6),
            "concentration": event_payload["mean"],
            "status": "ok" if event.valid else "invalid",
            "waypoint_seq": seq,
            "lab_mode": True,
            "simulated": True,
            "valid": event.valid,
            "sample_event_id": event.event_id,
            "sample_event_mode": event.mode,
            "droplet_count": len(droplets),
            "valid_count": event.valid_count,
            "quality_flags": list(event.quality_flags),
            "timestamp": time.time(),
        }
        acquisition = self.current_sampling_context or {}
        if acquisition.get('record_id'):
            record = sample_record(acquisition, payload,
                                   {'concentration': event_payload['mean'], 'unit': config.analytes[0].unit},
                                   time.time())
            event_payload['sample_record'] = record
            payload['sample_record'] = record
            acquisition['spectrometer'] = copy.deepcopy(record['spectrometer'])
            acquisition['water_quality'] = copy.deepcopy(record['water_quality'])
            # Same publisher as started/stopped: no cross-topic ordering assumption.
            self._publish_status('sampling_measurement:' + json.dumps(record))
            self._emit_sample_record(acquisition, 'succeeded', 'simulated')
        self.sample_event_pub.publish(String(json.dumps(event_payload)))
        self.spectrometer_voltage_pub.publish(String(json.dumps(payload)))
        return event_payload, payload

    def _run_lab_sampling(self, seq, lat, lng, lab):
        """实验模式采样: 真实数据源走 automation 服务; 模拟数据源生成有限液滴事件。"""
        if self.is_sampling or getattr(self, '_sampling_finishing', False):
            rospy.logwarn("Lab sampling already in progress, skip wp %d", seq)
            return
        data_source = str(lab.get('data_source', 'simulated')).strip().lower()
        self._set_mission_state(MissionState.SAMPLING, str(seq))
        if data_source == 'real':
            # 真实采样设备: 复用泵/光谱仪自动化流程
            self.is_sampling = True
            self.current_sampling_context = {'waypoint_seq': seq, 'source': 'lab_real'}
            self._bind_sample_position(self.current_sampling_context)
            config = self._load_config() or self._get_default_config()
            steps_data = self._build_manual_steps_payload(config)
            steps_data['waypoint_seq'] = seq
            self._prepare_automation_steps(steps_data)
            context = self.current_sampling_context
            if not self._start_prepared_automation():
                reason = context.get('terminal_reason') or 'lab_real_start_failed'
                self._cleanup_sampling_attempt(context, reason)
                self._emit_sample_record(context, 'failed', reason)
                self._publish_sampling_result(context, 'failed', reason)
                self.is_sampling = False
                self._set_mission_state(MissionState.FAILED, "%d:%s" % (seq, reason))
                self._publish_status("sampling_stopped")
            return
        # 模拟数据源: 生成有限液滴事件, 详情走专用话题, 兼容通路只发一次聚合值。
        self.current_sampling_context = {'waypoint_seq': seq, 'source': 'lab_sim'}
        if not self._bind_sample_position(self.current_sampling_context, {'lat': lat, 'lon': lng}, True):
            return
        self.is_sampling = True
        self._publish_status("sampling_started")
        sim_cfg = lab.get('sim', {}) if isinstance(lab.get('sim'), dict) else {}
        dwell_s = max(0.0, _float_or_default(sim_cfg.get('sample_dwell_s', 3.0), 3.0))
        rospy.sleep(dwell_s)
        _, payload = self._publish_lab_sampling_event(
            seq,
            lat,
            lng,
            lab,
            WaypointSamplingContext(waypoint_index=int(seq)),
        )
        rospy.loginfo(
            "Lab simulated sample wp %d: V=%.3f A=%.3f value=%.3f",
            seq,
            payload["voltage"],
            payload["absorbance"],
            payload["value"],
        )
        self._set_mission_state(MissionState.SAMPLING_DONE, str(seq))
        self._publish_status("sampling_stopped")
        self.current_sampling_context = None
        self.is_sampling = False
        if hasattr(self, "lab_command_pub"):
            command = {"cmd": "mission_complete", "waypoint_seq": int(seq)}
            self.lab_command_pub.publish(String(json.dumps(command)))

    def _handle_completion(self, success=True, reason='finished', expected_context=None, cancelled=False):
        with self.state_lock:
            if not self.is_sampling or getattr(self, '_sampling_finishing', False):
                return
            if expected_context is not None and self.current_sampling_context is not expected_context:
                return  # callback queued for a previous sampling attempt
            was_survey_sample = getattr(self, "_survey_sample_active", False)
            if was_survey_sample:
                self._survey_sample_active = False
            sampling_context = dict(getattr(self, "current_sampling_context", {}) or {})
            if sampling_context.get('cancel_reason'):
                cancelled = True
                reason = sampling_context.get('terminal_reason') or sampling_context['cancel_reason']
                if reason not in ('operator_stop', 'fcu_disconnected', 'fcu_disarmed', 'fcu_mode_changed', 'cancelled', 'stopped'):
                    success, cancelled = False, False
            self._sampling_finishing = True
            source = str(sampling_context.get("source", "waypoint") or "waypoint")
            if was_survey_sample and (cancelled or not success):
                # Stop the scheduler before it can observe is_sampling=False.
                self._survey_active = False
                self._survey_draining = False
                self._survey_drain_reason = None
                self._survey_entered_auto = False
                self._survey_started_in_auto = False
                self.current_sampling_context = None
            self.is_sampling = False
            if source == 'fcu':
                self.current_sampling_context = None
        try:
            self._finish_sampling_context(sampling_context, was_survey_sample, success, reason, cancelled)
        finally:
            with self.state_lock:
                self._sampling_finishing = False

    def _finish_sampling_context(self, sampling_context, was_survey_sample, success, reason, cancelled):
        reason = sampling_context.get('terminal_reason') or reason
        source = str(sampling_context.get('source', 'waypoint') or 'waypoint')
        is_manual_sample = source == 'manual'
        rospy.loginfo("Handling sampling completion: success=%s reason=%s", success, reason)
        wp_seq = sampling_context.get('waypoint_seq', self.current_waypoint)
        drain_reason = sampling_context.get('drain_reason') if was_survey_sample else None
        is_survey_drain_done = bool(was_survey_sample and success and not cancelled and drain_reason)
        if is_survey_drain_done:
            reason = 'mission_complete' if drain_reason == 'mission_complete' else 'survey_completed'
        if not (was_survey_sample and success and not cancelled) or is_survey_drain_done:
            preserve_injection = False
            if success and not cancelled and not was_survey_sample:
                with self.state_lock:
                    connected, armed, mode = self._mavros_state_snapshot()
                with self._ensure_mission_injection_lock():
                    preserve_injection = bool(
                        connected and armed and mode == 'AUTO'
                        and getattr(self, '_mission_injection_session_id', None)
                        and not getattr(self, '_auto_mission_completed', False)
                        and not getattr(self, '_mission_injection_halted', False)
                    )
            if preserve_injection:
                cleaned, superseded = self._cleanup_sampling_attempt(
                    sampling_context, reason, preserve_injection=True)
            else:
                cleaned, superseded = self._cleanup_sampling_attempt(
                    sampling_context, reason)
            if is_survey_drain_done:
                self._stop_mission_injection_session(reason=reason, expected_source='auto_mission')
            if superseded:
                # A newer owner is authoritative. Do not stop it or change mode.
                if not sampling_context.get('started') and sampling_context.get('start_admission'):
                    self._emit_sample_record(sampling_context, 'failed', reason)
                    self._publish_sampling_result(sampling_context, 'failed', reason)
                else:
                    self._publish_sampling_result(sampling_context, 'cancelled', 'cleanup_superseded')
                self._publish_status('sampling_stopped')
                return
            if not cleaned:
                sampling_context['cleanup_failed'] = True
                if success:
                    reason = 'control_stop_failed'
                success, cancelled = False, False
                sampling_context['on_fail'] = 'HOLD'
            elif source == 'fcu':
                cancellation_reason = self._fcu_cancellation_reason()
                if cancellation_reason:
                    cancelled, reason = True, cancellation_reason
        if cancelled:
            if was_survey_sample:
                with self.state_lock:
                    self._survey_draining = False
                    self._survey_drain_reason = None
                    self._survey_entered_auto = False
                    self._survey_started_in_auto = False
            self._emit_sample_record(sampling_context, 'cancelled', reason)
            self._publish_sampling_result(sampling_context, 'cancelled', reason)
            self._publish_status("sampling_stopped")
            if was_survey_sample:
                self._publish_status('survey_stopped')
            self._set_mission_state(MissionState.HOLD_NO_MISSION if source == 'fcu' else MissionState.IDLE)
            if source == 'fcu' and not sampling_context.get('fcu_token'):
                self._request_fcu_hold()
            return
        if success:
            self._emit_sample_record(sampling_context, 'succeeded', reason)
            self._publish_sampling_result(sampling_context, 'succeeded', reason)
            self._set_waypoint_state(wp_seq, WaypointSamplingState.DONE)
            if is_manual_sample:
                self.current_sampling_context = None
                self._set_mission_state(MissionState.IDLE, "manual_finished")
                self._publish_status("sampling_stopped")
                return
            if was_survey_sample:
                if is_survey_drain_done:
                    with self.state_lock:
                        self._survey_active = False
                        self._survey_draining = False
                        self._survey_drain_reason = None
                        self._survey_entered_auto = False
                        self._survey_started_in_auto = False
                        self._survey_generation = None
                        self._survey_owner_attempt_id = None
                        self.current_sampling_context = None
                    self._set_mission_state(MissionState.IDLE)
                    self._publish_status("sampling_stopped")
                    self._publish_status("survey_stopped")
                    return
                if getattr(self, "_survey_active", False):
                    self._set_mission_state(MissionState.SURVEYING, "{:.1f}".format(getattr(self, "_survey_interval", 5.0)))
                    self._publish_status("survey_sample_done")
                else:
                    self._set_mission_state(MissionState.IDLE)
                    self._publish_status("survey_stopped")
                return
            self._set_mission_state(MissionState.SAMPLING_DONE, str(wp_seq))
            self._publish_status("sampling_stopped")
            if source == 'fcu':
                return  # mode transitions belong to the FCU, not a delayed ROS callback
            rospy.sleep(1.0)
            self._resume_auto_if_mission_exists()
        else:
            self._emit_sample_record(sampling_context, 'failed', reason)
            if source != 'fcu':
                self._publish_sampling_result(sampling_context, 'failed', reason)
            self._set_waypoint_state(wp_seq, WaypointSamplingState.FAILED)
            self._set_mission_state(MissionState.FAILED, "{}:{}".format(wp_seq, reason))
            if was_survey_sample:
                self._survey_active = False
                self._publish_status("survey_stopped")
                return
            self._publish_status("sampling_stopped")
            if source == 'fcu':
                self._handle_failure_action(reason, context=sampling_context)
            else:
                self._handle_failure_action(reason)

    def _pump_status_cb(self, msg):
        with self.state_lock:
            if (self.current_sampling_context or {}).get('attempt_id'):
                # Plain text is diagnostic only for correlated transactions.
                return
        data = (msg.data or '').lower()
        if data.strip() == 'automation: stopped':
            with self.state_lock:
                if self.is_sampling:
                    threading.Thread(target=self._handle_completion, kwargs={
                        'success': False, 'reason': 'automation_stopped', 'cancelled': True,
                        'expected_context': self.current_sampling_context}, daemon=True).start()
            return
        if data.strip() == 'automation: finished':
            with self.state_lock:
                context = self.current_sampling_context or {}
                if self.is_sampling and (context.get('source') != 'fcu' or context.get('started', False)):
                    threading.Thread(target=self._handle_completion, kwargs={
                        'success': True, 'reason': 'finished',
                        'expected_context': self.current_sampling_context}, daemon=True).start()
            return
        if 'automation:' in data and ('error' in data or 'fail' in data or 'timeout' in data):
            with self.state_lock:
                if self.is_sampling:
                    threading.Thread(target=self._handle_completion, kwargs={
                        'success': False, 'reason': data[:80],
                        'expected_context': self.current_sampling_context}, daemon=True).start()

    def _automation_status_cb(self, msg):
        """Accept terminal events only from the current pump transaction."""
        try:
            data = json.loads(msg.data)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        calibration = data.get('calibration')
        with self.state_lock:
            self._mavlink_calibration_active = bool(
                isinstance(calibration, dict) and calibration.get('mavlink_request')
                and (calibration.get('active') or calibration.get('stopping')))
        status_str = str(data.get('status') or '').strip().lower()
        reason_str = str(data.get('terminal_reason') or '').strip().lower()
        with self._ensure_mission_injection_lock():
            if reason_str == 'operator_stop':
                self._mission_injection_halted = True
                self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
                self._mission_injection_session_id = None
                self._mission_injection_source = None
            elif 'mission_injection_session_id' in data and not data.get('mission_injection_session_id'):
                if (not getattr(self, '_mission_injection_in_flight', False)
                        and getattr(self, '_mission_injection_session_id', None) is not None):
                    self._mission_injection_session_id = None
                    self._mission_injection_source = None
                    if status_str in ('stopped', 'cancelled', 'owner_lost'):
                        self._mission_injection_halted = True
        if isinstance(calibration, dict) and calibration.get('attempt_id'):
            active = bool(calibration.get('active') or calibration.get('stopping'))
            self._emit_request_event(calibration.get('mavlink_request'),
                'progress' if active else 'terminal',
                '' if active else calibration.get('outcome', ''), calibration.get('reason', ''),
                attempt_id=calibration['attempt_id'], state='calibrating',
                preflight_phase=calibration.get('phase', ''), cleanup_failed=bool(calibration.get('cleanup_failed')))
            if not active and calibration.get('outcome') == 'failed' and calibration.get('error'):
                attempt_id = calibration.get('attempt_id')
                if getattr(self, '_reported_calibration_error_attempt', None) != attempt_id:
                    self._reported_calibration_error_attempt = attempt_id
                    self._publish_status('calibration_failed:' + str(calibration['error'])[:80])
        reported = data.get('sampling_context')
        if not isinstance(reported, dict):
            return
        enter_surveying = False
        if (bool(data.get('running'))
                and str(data.get('preflight_phase') or '').strip().lower() in ('', 'idle', 'complete')):
            with self.state_lock:
                ctx = self.current_sampling_context
                if (isinstance(ctx, dict) and reported.get('attempt_id')
                        and ctx.get('attempt_id') == reported.get('attempt_id')):
                    was_started = bool(ctx.get('measurement_started'))
                    ctx['measurement_started'] = True
                    if not was_started and ctx.get('source') == 'survey' and self._survey_active:
                        enter_surveying = True
        if enter_surveying:
            self._set_mission_state(
                MissionState.SURVEYING,
                "{:.1f}".format(getattr(self, "_survey_interval", 5.0)),
            )
        self._emit_request_event(reported.get('mavlink_request'), 'progress',
                                 reason=data.get('terminal_reason') or '',
                                 attempt_id=reported.get('attempt_id'),
                                 preflight_phase=data.get('preflight_phase') or '',
                                 state=str(data.get('status', ''))[:40])
        status = str(data.get('status', '')).strip().lower()
        if status == 'finished':
            terminal = {'success': True, 'reason': 'finished'}
        elif status in ('stopped', 'cancelled', 'owner_lost'):
            terminal = {'success': False, 'reason': status, 'cancelled': True}
        elif any(word in status for word in ('error', 'fail', 'timeout')):
            terminal = {'success': False, 'reason': status[:80]}
        else:
            return
        if data.get('terminal_reason'):
            terminal['reason'] = str(data['terminal_reason'])[:80]
            if terminal['reason'] not in ('completed', 'operator_stop'):
                terminal['success'] = False
                terminal['cancelled'] = False
        if data.get('cleanup_failed'):
            terminal['success'] = False
            terminal['cancelled'] = False
        with self.state_lock:
            context = self.current_sampling_context
            survey_cancel = (isinstance(context, dict) and context.get('source') == 'survey'
                             and self._survey_active and terminal.get('cancelled', False))
            if ((not self.is_sampling and not survey_cancel) or not isinstance(context, dict)
                    or not context.get('attempt_id')
                    or reported.get('attempt_id') != context['attempt_id']
                    or reported.get('source') != context.get('source')
                    or (context.get('source') == 'fcu'
                        and reported.get('sample_id') != context.get('sample_id'))):
                return
            context.setdefault('terminal_reason', terminal['reason'])
            terminal['reason'] = context['terminal_reason']
            for field in ('preflight_phase', 'terminal_reason_at', 'cleanup_failed', 'spectrometer_age_s', 'owner_age_s'):
                if field in data:
                    context[field] = data[field]
            if survey_cancel:
                context['cancel_reason'] = status
                self._survey_active = False
                if not self.is_sampling:
                    # STOPALL can arrive during the gap between survey samples.
                    threading.Thread(target=self._stop_sampling_sequence, kwargs={
                        'expected_context': context, 'request_hold': False,
                    }, daemon=True).start()
                    return
            if not context.get('started', False):
                # A fast worker may finish before the synchronous start returns.
                # Start rejection wins; success drains this after started.
                pending = context.get('_pending_terminal')
                if pending is None or not terminal['success']:
                    context['_pending_terminal'] = terminal
                return
        self._queue_automation_terminal(context, terminal)

    def _queue_automation_terminal(self, context, terminal):
        kwargs = dict(terminal, expected_context=context)
        threading.Thread(target=self._handle_completion, kwargs=kwargs, daemon=True).start()

    def _spectrometer_voltage_cb(self, msg):
        try:
            payload = json.loads(msg.data)
        except (TypeError, ValueError):
            payload = {}
        with self.state_lock:
            self.latest_spectrometer_payload = payload if isinstance(payload, dict) else {}
            context = self.current_sampling_context
            if self.is_sampling and isinstance(context, dict) and context.get('record_id'):
                measurement = self.latest_spectrometer_payload
                status = measurement.get('status')
                stress = isinstance(status, int) and bool(status & 0x10)
                if not stress and bool(measurement.get('simulated', False)) == bool(context.get('simulated', False)):
                    context['spectrometer'] = copy.deepcopy(measurement)
                    context['water_quality'] = {
                        'concentration': measurement.get('concentration') if measurement.get('valid') else None,
                        'unit': measurement.get('concentration_unit'),
                    }

    def _start_sampling_sequence(self, waypoint_seq=None, retry_count_override=None, on_fail_override=None):
        """启动采样序列。"""
        waypoint_seq = self.current_waypoint if waypoint_seq is None else int(waypoint_seq)
        if self.is_sampling or (getattr(self, '_sampling_finishing', False) and retry_count_override is None):
            rospy.logwarn("Sampling already in progress")
            return False

        config = self._load_config() or self._get_default_config()
        waypoint_cfg = self._get_waypoint_sampling_config(config, waypoint_seq)
        if retry_count_override is not None:
            try:
                waypoint_cfg['retry_count'] = max(0, int(retry_count_override))
            except (TypeError, ValueError):
                waypoint_cfg['retry_count'] = 0
        if on_fail_override is not None:
            on_fail = str(on_fail_override).strip().upper()
            waypoint_cfg['on_fail'] = on_fail if on_fail in ('LOITER', 'HOLD', 'SKIP', 'ABORT') else self.default_on_fail
        if not waypoint_cfg['enabled']:
            rospy.loginfo("Waypoint %d sampling disabled, skip and resume AUTO", waypoint_seq)
            self._set_waypoint_state(waypoint_seq, WaypointSamplingState.SKIPPED)
            self._resume_auto_if_mission_exists()
            return True

        self.current_waypoint = waypoint_seq
        self.current_sampling_context = {
            'waypoint_seq': waypoint_seq,
            'retry_count': waypoint_cfg['retry_count'],
            'on_fail': waypoint_cfg['on_fail'],
            'source': 'waypoint',
            'attempt_id': uuid.uuid4().hex,
        }
        context = self.current_sampling_context
        self._set_waypoint_state(waypoint_seq, WaypointSamplingState.HOLDING)
        self._set_mission_state(MissionState.HOLDING, str(waypoint_seq))
        rospy.loginfo("Starting sampling sequence at waypoint %d", waypoint_seq)

        if not self.set_mode('LOITER'):
            self._set_waypoint_state(waypoint_seq, WaypointSamplingState.FAILED)
            self._set_mission_state(MissionState.FAILED, "{}:set_loiter_failed".format(waypoint_seq))
            self._handle_failure_action('set_loiter_failed')
            return False

        self._set_waypoint_state(waypoint_seq, WaypointSamplingState.WAITING_STABLE)
        stable_ok, stable_reason = self._wait_until_stable(waypoint_cfg['hold_before_sampling_s'])
        if not stable_ok:
            self._set_waypoint_state(waypoint_seq, WaypointSamplingState.FAILED)
            self._set_mission_state(MissionState.FAILED, "{}:{}".format(waypoint_seq, stable_reason))
            self._handle_failure_action(stable_reason)
            return False

        steps_data = self._build_steps_payload(config, waypoint_seq)
        steps_data['retry_count'] = waypoint_cfg['retry_count']
        steps_data['on_fail'] = waypoint_cfg['on_fail']
        self._bind_sample_position(context)
        self._prepare_automation_steps(steps_data)

        self._set_waypoint_state(waypoint_seq, WaypointSamplingState.SAMPLING)
        self._set_mission_state(MissionState.SAMPLING, str(waypoint_seq))
        self.is_sampling = True
        if not self._start_prepared_automation():
            reason = context.get('terminal_reason') or 'automation_start_failed'
            cleaned, superseded = self._cleanup_sampling_attempt(context, reason)
            self._emit_sample_record(context, 'failed', reason)
            self.is_sampling = False
            if superseded:
                return False
            if not cleaned:
                context.update(on_fail='HOLD', retry_count=0)
            self._set_waypoint_state(waypoint_seq, WaypointSamplingState.FAILED)
            self._set_mission_state(MissionState.FAILED, "{}:{}".format(waypoint_seq, reason))
            self._handle_failure_action(reason)
            return False

        return True

    def _stop_sampling_sequence(self, expected_context=None, request_hold=True):
        # A start RPC owns this lock until its reply. Send the physical stop
        # before joining that transaction, then finish bookkeeping without a
        # second delayed global stop which could hit a newer Web owner.
        reason = getattr(self._command_context, 'cancel_reason', '') or 'operator_stop'
        if expected_context is None:
            with self._ensure_mission_injection_lock():
                self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
                self._mission_injection_halted = True
                self._mission_injection_session_id = None
                self._mission_injection_source = None
        if not self._sampling_control_lock.acquire(blocking=False):
            with self.state_lock:
                context = self.current_sampling_context
                if expected_context is not None and context is not expected_context:
                    return True
                if isinstance(context, dict):
                    context.setdefault('cancel_reason', reason)
                stopped_context = dict(context or {})
                if self._survey_active:
                    stopped_context['source'] = 'survey'
            if expected_context is None:
                stop_result = self._call_automation_service('stop')
            else:
                stopped, superseded = self._cleanup_sampling_attempt(context, context.get('cancel_reason') or reason)
                stop_result = stopped or superseded
            with self._sampling_control_lock:
                return self._stop_sampling_sequence_locked(expected_context, request_hold, stop_result, stopped_context)
        try:
            return self._stop_sampling_sequence_locked(expected_context, request_hold)
        finally:
            self._sampling_control_lock.release()

    def _stop_sampling_sequence_locked(self, expected_context=None, request_hold=True, stop_result=None, stopped_context=None):
        """停止采样序列。"""
        rospy.loginfo("Stopping sampling sequence...")
        with self.state_lock:
            if expected_context is not None and self.current_sampling_context is not expected_context:
                return True
            already_finishing = getattr(self, '_sampling_finishing', False)
            self._sampling_finishing = True
            sampling_context = dict(stopped_context if stopped_context is not None else
                                    (getattr(self, "current_sampling_context", {}) or {}))
            sampling_context.setdefault('cancel_reason', getattr(self._command_context, 'cancel_reason', '') or 'operator_stop')
            was_survey = getattr(self, '_survey_active', False) or sampling_context.get('source') == 'survey'
            if was_survey:
                self._survey_active = False
                self._survey_sample_active = False
                self._survey_draining = False
                self._survey_drain_reason = None
                self._survey_started_in_auto = False
                self._survey_entered_auto = False
                self._survey_generation = None
                self._survey_owner_attempt_id = None
            if expected_context is None:
                with self._ensure_mission_injection_lock():
                    self._mission_injection_epoch = getattr(self, '_mission_injection_epoch', 0) + 1
                    self._mission_injection_halted = True
                    self._mission_injection_session_id = None
                    self._mission_injection_source = None
            # Claim cancellation before a stop-service callback can report Finished.
            self.is_sampling = False
            self.current_sampling_context = None
            self._prepared_automation_payload = None
        try:
            return self._stop_sampling_context(sampling_context, was_survey, request_hold, expected_context is not None, stop_result)
        finally:
            with self.state_lock:
                self._sampling_finishing = already_finishing

    def _stop_sampling_context(self, sampling_context, was_survey, request_hold, scoped, stop_result=None):
        source = str(sampling_context.get("source", "waypoint") or "waypoint")
        if stop_result is not None:
            stop_ok = stop_result
        elif scoped:
            stop_ok, superseded = self._cleanup_sampling_attempt(sampling_context, '{}_stop'.format(source))
            if superseded:
                self._publish_sampling_result(sampling_context, 'cancelled', 'cleanup_superseded')
                self._publish_status('sampling_stopped')
                return True
        else:
            # Explicit operator stop remains global, but is a single pump RPC.
            stop_ok = self._call_automation_service('stop')
        reason = (sampling_context.get('terminal_reason') or sampling_context.get('cancel_reason')
                  or ('operator_stop' if stop_ok else 'control_stop_failed'))
        if not stop_ok:
            sampling_context['cleanup_failed'] = True
        self._emit_sample_record(sampling_context, 'cancelled' if stop_ok else 'failed', reason)
        self._publish_sampling_result(sampling_context, 'cancelled' if stop_ok else 'failed', reason)
        if sampling_context.get("source") == "manual":
            self.current_sampling_context = None
            self._set_mission_state(MissionState.IDLE if stop_ok else MissionState.FAILED,
                                    "manual_stopped" if stop_ok else reason)
            self._publish_status("sampling_stopped")
            return stop_ok
        self._set_mission_state((MissionState.IDLE if was_survey else MissionState.HOLD_NO_MISSION)
                                if stop_ok else MissionState.FAILED,
                                str(self.current_waypoint))
        self._publish_status("sampling_stopped")
        if was_survey:
            self._publish_status('survey_stopped')
        if source == 'fcu' and not sampling_context.get('fcu_token') and (request_hold or not stop_ok):
            self._request_fcu_hold()
        return stop_ok

    def _fcu_cancellation_reason(self):
        with self.state_lock:
            if self._state_received_at is None:
                return None
            if not self.mavros_state.connected:
                return 'fcu_disconnected'
            if not getattr(self.mavros_state, 'armed', False):
                return 'fcu_disarmed'
            if self.mavros_state.mode != 'AUTO':
                return 'fcu_mode_changed'
        return None

    def _request_fcu_hold(self):
        with self.state_lock:
            mode = self.mavros_state.mode
        # An operator's newer mode selection has priority over a late result.
        if mode and mode != 'AUTO':
            return True
        return self.set_mode('HOLD')

    def _handle_failure_action(self, reason, context=None):
        ctx = context if context is not None else (self.current_sampling_context or {})
        retries_left = int(ctx.get('retry_count', 0) or 0)
        on_fail = str(ctx.get('on_fail', self.default_on_fail) or self.default_on_fail).upper()
        waypoint_seq = int(ctx.get('waypoint_seq', self.current_waypoint) or self.current_waypoint)

        if ctx.get('source') == 'fcu':
            # FCU attempts have no legacy waypoint retry context. Never retry them
            # through _start_sampling_sequence(), which loses the script ID.
            if on_fail == 'SKIP':
                self._set_waypoint_state(waypoint_seq, WaypointSamplingState.SKIPPED)
                self._publish_sampling_result(ctx, 'skipped', reason)
            else:
                self._publish_sampling_result(ctx, 'failed', reason)
                if on_fail == 'ABORT':
                    self._set_mission_state(MissionState.ABORTED, str(waypoint_seq))
                if not ctx.get('fcu_token') and not self._request_fcu_hold():
                    rospy.logerr("FCU sampling failed; HOLD request failed, operator intervention required")
            return

        if retries_left > 0:
            ctx['retry_count'] = retries_left - 1
            self.current_sampling_context = ctx
            rospy.logwarn("Sampling failed at waypoint %d, retry left=%d reason=%s", waypoint_seq, ctx['retry_count'], reason)
            threading.Thread(
                target=self._start_sampling_sequence,
                args=(waypoint_seq,),
                kwargs={
                    'retry_count_override': ctx['retry_count'],
                    'on_fail_override': on_fail,
                },
                daemon=True,
            ).start()
            return

        if on_fail == 'SKIP':
            rospy.logwarn("Sampling failed at waypoint %d, skip and resume AUTO: %s", waypoint_seq, reason)
            self._set_waypoint_state(waypoint_seq, WaypointSamplingState.SKIPPED)
            self._resume_auto_if_mission_exists()
            return
        if on_fail == 'ABORT':
            rospy.logerr("Sampling failed at waypoint %d, abort mission: %s", waypoint_seq, reason)
            self._set_mission_state(MissionState.ABORTED, str(waypoint_seq))
            self.set_mode('HOLD')
            return

        mode = 'LOITER' if on_fail == 'LOITER' else 'HOLD'
        rospy.logwarn("Sampling failed at waypoint %d, using %s: %s", waypoint_seq, mode, reason)
        if not self.set_mode(mode) and mode == 'LOITER':
            self.set_mode('HOLD')

    def _mavlink_from_cb(self, msg):
        """
        MAVROS 原始 MAVLink 入站消息回调。

        mavros_msgs/Mavlink 消息结构:
          - msgid: uint32     MAVLink 消息 ID
          - payload64: uint64[]  载荷数据 (8 字节对齐的 little-endian 块)
          - sysid: uint8      发送方系统 ID
          - compid: uint8     发送方组件 ID
        """
        # 只处理 COMMAND_LONG (msgid=76)
        if msg.msgid != MAVLINK_MSG_ID_COMMAND_LONG:
            return

        self._handle_command_long_payload(msg)

    def _payload_command_cb(self, msg):
        try:
            data = json.loads(msg.data)
            self._mavlink_cmd_rx_cb(SimpleNamespace(data=data['values'], executor=data['executor'],
                                                   recover_only=data.get('recover_only', False)))
        except (ValueError, TypeError, KeyError):
            rospy.logwarn('Invalid payload command envelope')

    def _fcu_sampling_cb(self, msg):
        try:
            command = json.loads(msg.data)
            if isinstance(command, dict) and command.get('action') == 'mission_complete':
                self._handle_auto_mission_complete()
                return
            if isinstance(command, dict) and command.get('action') == 'mission_restarted':
                with self._ensure_mission_injection_lock():
                    self._auto_mission_completed = False
                    self._mission_injection_retry_after = 0.0
                    self._mission_injection_backoff_s = 2.0
                with self.state_lock:
                    connected, armed, mode = self._mavros_state_snapshot()
                self._sync_auto_mission_injection(connected, armed, mode)
                return
            action, sample_id = command['action'], command['sample_id']
            token = command.get('fcu_token')
        except (ValueError, TypeError, AttributeError, KeyError):
            return
        if action == 'start' and token:
            with self.state_lock:
                if (self._fcu_request or {}).get('fcu_token') == token:
                    return
                self._fcu_request = command
            self._enqueue_command_long(CMD_START_SAMPLING, 0, sample_id, 0, 0,
                                       'FCU waypoint sampling', fcu=command)
        elif action == 'cancel':
            self._cancel_fcu_sample(sample_id, token, command.get('reason') or 'fcu_cancelled')

    def _cancel_fcu_sample(self, sample_id, token, reason):
        with self.state_lock:
            for context in (self.current_sampling_context, self._fcu_request if token else None):
                if (context and context.get('source') == 'fcu' and context.get('sample_id') == sample_id
                        and context.get('fcu_token') == token):
                    if context.get('cancel_reason'):
                        return
                    context['cancel_reason'] = reason
                    context.setdefault('terminal_reason', reason)
                    if context is not self.current_sampling_context:
                        return
                    break
            else:
                return
        threading.Thread(target=self._stop_sampling_sequence, kwargs={
            'expected_context': context, 'request_hold': False,
        }, daemon=True).start()

    def _mavlink_cmd_rx_cb(self, msg):
        """兼容旧内部总线 /usv/mavlink_cmd_rx。"""
        try:
            if len(msg.data) < 7:
                return

            command = int(msg.data[0])
            param1 = float(msg.data[1])
            param2 = float(msg.data[2])
            target_system = int(msg.data[3])
            target_component = int(msg.data[4])
            sender_system = int(msg.data[5])
            sender_component = int(msg.data[6])
            received_session = int(msg.data[9]) if len(msg.data) == 10 else self._mavlink_tcp_session
            if received_session != self._mavlink_tcp_session:
                return

            if target_system != 0 and target_system != self._source_system_id:
                return
            if target_component != 0 and target_component != self._source_component_id:
                return

            request = None
            if len(msg.data) == 10 and (msg.data[7] or msg.data[8]):
                request = request_context(msg.data[7], msg.data[8], msg.data[9], command,
                                          sender_system, sender_component)
                if getattr(msg, 'executor', None) != self._executor_id:
                    self._emit_request_event(request, 'request', 'failed', 'executor_restarted')
                    self._send_command_ack(command, MAV_RESULT_FAILED, sender_system, sender_component, received_session)
                    return
                if getattr(msg, 'recover_only', False):
                    previous = self._ledger().recover(request, param1, param2)
                    self._replay_request(request, previous, command, sender_system, sender_component, received_session)
                    return
            elif len(msg.data) not in (7, 10):
                return
            # Legacy FCU mission triggers have source 0; legacy remote clients
            # retain safety commands but cannot claim strong action confirmation.
            if sender_system and request is None and command not in SAFETY_COMMANDS:
                self._send_command_ack(command, MAV_RESULT_FAILED, sender_system, sender_component)
                return
            self._enqueue_command_long(
                command,
                param1,
                param2,
                sender_system,
                sender_component,
                log_prefix="Received forwarded COMMAND_LONG",
                request=request,
            )
        except Exception as e:
            rospy.logerr("Error handling forwarded COMMAND_LONG payload: %s", str(e))

    def _ledger(self):
        with self._request_ledger_lock:
            if self._request_ledger is None:
                self._request_ledger = RequestLedger(self._ledger_path)
            return self._request_ledger

    def _emit_request_event(self, context, phase, outcome='', reason='', **details):
        if not isinstance(context, dict):
            return
        ledger = self._ledger()
        with ledger.lock:
            record = ledger.records.get(ledger.key(context), {})
            previous_seq = (record.get('event') or {}).get('seq', 0)
            event = ledger.event(context, phase, outcome, reason, **details)
            # Publish transitions once; explicit retries use _replay_request.
            if event is None or event['seq'] <= previous_seq:
                return
        message = String()
        message.data = json.dumps(event)
        self._event_pub.publish(message)

    def _mavlink_session_cb(self, msg):
        if len(msg.data) != 1:
            return
        session = int(msg.data[0])
        if session == self._mavlink_tcp_session:
            return
        previous = self._mavlink_tcp_session
        self._mavlink_tcp_session = session
        if previous:
            # Retire in-flight remote work. The independent STOP lane reaches
            # pump cancellation before waiting on any old ordinary service.
            with self.state_lock:
                context = self.current_sampling_context
                fcu = self._fcu_request
                active = ((self.is_sampling and not (context or {}).get('fcu_token'))
                          or self._survey_active or self._mavlink_calibration_active)
                if active and isinstance(context, dict):
                    context.setdefault('cancel_reason', 'transport_session_lost')
                    context.setdefault('terminal_reason', 'transport_session_lost')
            for candidate in (context, fcu):
                if candidate and candidate.get('fcu_token'):
                    self._cancel_fcu_sample(candidate['sample_id'], candidate['fcu_token'], 'transport_session_lost')
            with self._command_dispatch_lock:
                if self._command_lanes[False]['busy'] and not self._command_lanes[False].get('fcu'):
                    self._command_lanes[False]['cancel_reason'] = 'transport_session_lost'
                    active = True
            # A Web manual pump or Web automation has no trigger-owned work.
            # Retiring an idle radio/router session must not issue a global STOP.
            if active:
                self._enqueue_command_long(CMD_STOP_SAMPLING, 0, 0, 0, 0, 'TCP session retired',
                                           cancel_reason='transport_session_lost')

    @staticmethod
    def _ack_for_event(event):
        if event.get('phase') == 'progress':
            return MAV_RESULT_IN_PROGRESS
        if event.get('phase') == 'terminal' and event.get('outcome') == 'succeeded':
            return MAV_RESULT_ACCEPTED
        if event.get('phase') == 'request':
            return {'accepted': MAV_RESULT_ACCEPTED,
                    'rejected': MAV_RESULT_TEMPORARILY_REJECTED}.get(event.get('outcome'), MAV_RESULT_FAILED)
        return MAV_RESULT_FAILED

    def _replay_request(self, request, previous, command, sender_system, sender_component, ack_session):
        """Answer a repeated identity with its stored answer, never with a second action."""
        if previous is not None:
            message = String()
            message.data = json.dumps(previous)
            self._event_pub.publish(message)
            self._send_command_ack(command, self._ack_for_event(previous),
                                   sender_system, sender_component, ack_session)
            return
        # The first copy is still being processed: say so instead of staying
        # silent, so the requester stops waiting for an answer that will not
        # arrive on this path.
        self._send_command_ack(command, MAV_RESULT_IN_PROGRESS, sender_system, sender_component, ack_session)

    def _enqueue_command_long(self, command, param1, param2, sender_system, sender_component, log_prefix, request=None,
                              cancel_reason='', fcu=None):
        """Two bounded lanes: a blocked ordinary RPC cannot occupy STOP admission."""
        if not CMD_START_SAMPLING <= command <= CMD_SPECTROMETER_STOP:
            return
        if not all(math.isfinite(value) for value in (param1, param2)):
            return
        safety = command in SAFETY_COMMANDS
        ack_session = request['tcp_session'] if request else self._mavlink_tcp_session
        if request is not None:
            try:
                if request['tcp_session'] != self._mavlink_tcp_session:
                    raise ValueError('Retired TCP session')
                admitted, previous = self._ledger().reserve(request, param1, param2)
                if not admitted:
                    self._replay_request(request, previous, command,
                                         sender_system, sender_component, ack_session)
                    return  # Never repeat physical work, including a STOP.
            except ValueError as exc:
                rospy.logerr('Payload request rejected: %s', exc)
                self._send_command_ack(command, MAV_RESULT_FAILED, sender_system, sender_component, ack_session)
                return
        rejected = False
        with self._command_dispatch_lock:
            lane = self._command_lanes[safety]
            if safety:
                # Distinct STOP scopes queue behind the running one. Only a
                # full safety queue refuses admission, without cancellation.
                cancels = (command != CMD_STOP_SURVEY or self._survey_active
                           or self._command_lanes[False]['command'] == CMD_START_SURVEY)
                generation = self._command_generation + int(cancels)
                try:
                    lane['queue'].put_nowait((generation, time.monotonic(), request, ack_session, (
                        command, param1, param2, sender_system, sender_component, log_prefix, cancel_reason)))
                except queue.Full:
                    rejected = True
                else:
                    # Bump only for an admitted stop: a refused one must not
                    # cancel the ordinary command that is still running.
                    self._command_generation = generation
                    lane['busy'] += 1
            elif lane['busy'] or self._command_lanes[True]['busy']:
                rejected = True
            else:
                lane['busy'] += 1
                lane['command'] = command
                lane['fcu'] = fcu
                lane['cancel_reason'] = ''
                lane['queue'].put_nowait((self._command_generation, time.monotonic(), request, ack_session, (
                    command, param1, param2, sender_system, sender_component, log_prefix, cancel_reason, fcu)))
            if lane['thread'] is None and lane['busy']:
                lane['thread'] = threading.Thread(
                    target=self._command_loop, args=(safety,), daemon=True,
                    name='PayloadStop' if safety else 'PayloadCommand')
                lane['thread'].start()
        if rejected:
            # No physical work was admitted. Answer on the existing publish
            # path so a retry replays this rejection instead of executing: the
            # rejection is a real correlated result, not a leftover reservation.
            self._emit_request_event(request, 'request', 'rejected', 'command_lane_busy')
            if fcu is not None:
                self._publish_sampling_result(fcu, 'failed', 'command_lane_busy')
            else:
                if request is None and not sender_system and command == CMD_START_SAMPLING and param2 > 0:
                    self._publish_sampling_result({'source': 'fcu', 'sample_id': int(param2)},
                                                  'failed', 'command_lane_busy')
                self._send_command_ack(command, MAV_RESULT_TEMPORARILY_REJECTED,
                                       sender_system, sender_component, ack_session)

    def _command_loop(self, safety):
        lane = self._command_lanes[safety]
        while True:
            try:
                generation, issued_at, request, ack_session, args = lane['queue'].get(timeout=0.5)
            except queue.Empty:
                with self._command_dispatch_lock:
                    if not lane['busy']:
                        lane['thread'] = None
                        return
                continue
            self._command_context.generation = generation
            self._command_context.issued_at = issued_at
            self._command_context.request = request
            self._command_context.ack_session = ack_session
            self._command_context.last_reason = ''
            self._command_context.cancel_reason = args[6]
            fcu = args[7] if len(args) > 7 else None
            try:
                if fcu is not None:
                    if generation == self._command_generation:
                        self._do_fcu_sample(fcu['sample_id'], fcu)
                    else:
                        self._publish_sampling_result(fcu, 'cancelled', 'superseded_by_stop')
                elif safety or generation == self._command_generation:
                    self._dispatch_command_long(*args[:6])
                else:
                    self._emit_request_event(request, 'request', 'cancelled',
                                             lane.get('cancel_reason') or 'superseded_by_stop')
                    self._send_command_ack(args[0], MAV_RESULT_FAILED, args[3], args[4])
            except Exception as exc:
                rospy.logerr('Payload command worker failed: %s', exc)
                if fcu is not None:
                    if self.current_sampling_context is fcu:
                        self._handle_completion(False, 'command_exception', expected_context=fcu)
                    else:
                        self._publish_sampling_result(fcu, 'failed', 'command_exception')
                self._emit_request_event(request, 'request', 'failed', 'command_exception')
                self._send_command_ack(args[0], MAV_RESULT_FAILED, args[3], args[4])
            finally:
                self._command_context.generation = None
                self._command_context.issued_at = None
                self._command_context.request = None
                self._command_context.ack_session = None
                self._command_context.cancel_reason = ''
                with self._command_dispatch_lock:
                    lane['busy'] -= 1
                    if not safety:
                        lane['command'] = None
                        lane['fcu'] = None
                lane['queue'].task_done()

    def _dispatch_command_long(self, command, param1, param2, sender_system, sender_component, log_prefix):
        """处理并确认自定义 COMMAND_LONG。"""
        if command < CMD_START_SAMPLING or command > CMD_SPECTROMETER_STOP:
            return

        rospy.loginfo(
            "%s from sysid=%d compid=%d: cmd=%d param1=%.1f param2=%.1f",
            log_prefix, sender_system, sender_component, command, param1, param2
        )

        success = self.handle_mavlink_command(command, param1, param2)
        context = getattr(self, '_command_context', None)
        generation = getattr(context, 'generation', None)
        if (generation is not None and generation != self._command_generation
                and command not in SAFETY_COMMANDS):
            success = False  # A late ordinary RPC response cannot undo STOP.

        if success:
            ack_result = MAV_RESULT_ACCEPTED
        elif command == CMD_START_SAMPLING and self.is_sampling:
            ack_result = MAV_RESULT_TEMPORARILY_REJECTED
        else:
            ack_result = MAV_RESULT_FAILED

        self._send_command_ack(command, ack_result, sender_system, sender_component)
        failure_reason = '' if success else (
            getattr(context, 'last_reason', '') or 'command_rejected_or_cancelled')
        self._emit_request_event(getattr(context, 'request', None), 'request',
                                 'accepted' if success else 'failed', failure_reason)

    def _handle_command_long_payload(self, msg):
        """
        解析 COMMAND_LONG 的 payload64 并分发命令。

        COMMAND_LONG 载荷格式 (33 bytes, little-endian):
          offset 0:  param1  float32
          offset 4:  param2  float32
          offset 8:  param3  float32
          offset 12: param4  float32
          offset 16: param5  float32
          offset 20: param6  float32
          offset 24: param7  float32
          offset 28: command uint16
          offset 30: target_system    uint8
          offset 31: target_component uint8
          offset 32: confirmation     uint8
        """
        try:
            # 将 payload64 (uint64 数组) 还原为连续字节流
            payload_bytes = b''
            for val in msg.payload64:
                payload_bytes += struct.pack('<Q', val)

            # COMMAND_LONG 载荷至少 33 字节
            if len(payload_bytes) < 33:
                return

            # 解析关键字段
            param1 = struct.unpack_from('<f', payload_bytes, 0)[0]
            param2 = struct.unpack_from('<f', payload_bytes, 4)[0]
            command = struct.unpack_from('<H', payload_bytes, 28)[0]
            target_system = payload_bytes[30]
            target_component = payload_bytes[31]

            if target_system != 0 and target_system != self._source_system_id:
                return
            if target_component != 0 and target_component != self._source_component_id:
                return

            request = None
            request_id, session = struct.unpack_from('<ff', payload_bytes, 8)
            if request_id or session:
                request = request_context(request_id, session, self._mavlink_tcp_session,
                                          command, msg.sysid, msg.compid)
            if request is None and command not in SAFETY_COMMANDS:
                self._send_command_ack(command, MAV_RESULT_FAILED, msg.sysid, msg.compid)
                return
            self._enqueue_command_long(
                command,
                param1,
                param2,
                msg.sysid,
                msg.compid,
                log_prefix="Received COMMAND_LONG",
                request=request,
            )

        except Exception as e:
            rospy.logerr("Error parsing COMMAND_LONG payload: %s", str(e))

    def _init_services(self):
        """初始化 MAVROS 服务。"""
        rospy.loginfo("Waiting for MAVROS services...")
        try:
            rospy.wait_for_service('/mavros/set_mode', timeout=self.mavros_timeout)
            self.set_mode_client = rospy.ServiceProxy('/mavros/set_mode', SetMode)
            rospy.loginfo("MAVROS services connected")
            return True
        except rospy.ROSException as e:
            rospy.logerr("MAVROS service timeout: %s", str(e))
            return False

    def wait_for_mavros(self):
        """等待 MAVROS 连接。"""
        rospy.loginfo("Waiting for MAVROS connection...")
        rate = rospy.Rate(1)
        start_time = rospy.Time.now()

        while not rospy.is_shutdown():
            with self.state_lock:
                connected = self.mavros_connected

            if connected:
                rospy.loginfo("MAVROS connected")
                return True

            elapsed = (rospy.Time.now() - start_time).to_sec()
            if elapsed > self.mavros_timeout:
                rospy.logwarn("MAVROS connection timeout, continuing without MAVROS")
                return False

            rate.sleep()

        return False

    def set_mode(self, mode):
        """设置飞行模式。"""
        if not self.set_mode_client:
            rospy.logwarn("Set mode service not available")
            return False

        try:
            req = SetModeRequest()
            req.custom_mode = mode
            resp = self.set_mode_client(req)

            if resp.mode_sent:
                deadline = time.monotonic() + 3.0
                while True:
                    with self.state_lock:
                        confirmed = self.mavros_state.connected and self.mavros_state.mode == mode
                    if confirmed:
                        self._publish_status("mode_changed:{}".format(mode))
                        return True
                    if rospy.is_shutdown() or time.monotonic() >= deadline:
                        rospy.logerr('Mode request sent but %s was not observed', mode)
                        return False
                    time.sleep(0.05)
            else:
                rospy.logwarn("Failed to set mode: %s", mode)
                return False

        except rospy.ServiceException as e:
            rospy.logerr("Set mode error: %s", str(e))
            return False


    def _pause_sampling(self):
        """暂停采样。"""
        context = self.current_sampling_context
        if not self._call_automation_service('pause'):
            return False
        with self.state_lock:
            if not self.is_sampling or self.current_sampling_context is not context or (context or {}).get('cancel_reason'):
                return False
            self._set_mission_state(MissionState.PAUSED, str(self.current_waypoint))
            self._publish_status("sampling_paused")
        return True

    def _resume_sampling(self):
        """恢复采样。"""
        context = self.current_sampling_context
        if not self._call_automation_service('resume'):
            return False
        with self.state_lock:
            if not self.is_sampling or self.current_sampling_context is not context or (context or {}).get('cancel_reason'):
                return False
            self._set_mission_state(MissionState.SAMPLING, str(self.current_waypoint))
            self._publish_status("sampling_resumed")
        return True

    def _resume_auto_if_mission_exists(self):
        """采样完成后的模式处理。

        飞控原生 mission 模式下（NAV_SCRIPT_TIME）：飞控自行恢复 AUTO，
        ROS 只负责通过 USV_DONE 通知飞控采样完成。
        手动采样模式下：维持当前模式不变。
        """
        self._set_mission_state(MissionState.SAMPLING_DONE, str(self.current_waypoint))
        rospy.loginfo("Sampling done at waypoint %d, FCU manages mode transition", self.current_waypoint)

    def _start_prepared_automation(self):
        with self._sampling_control_lock:
            return self._start_prepared_automation_locked()

    def _start_prepared_automation_locked(self):
        with self.state_lock:
            context = self.current_sampling_context
            if (not self.is_sampling or not isinstance(context, dict)
                    or context.get('cancel_reason')):
                return False
        self._bind_sample_position(context)
        if isinstance(self._prepared_automation_payload, dict):
            self._prepared_automation_payload.update(context)
        if not self._call_automation_service('start'):
            return False
        with self.state_lock:
            accepted = (self.is_sampling and self.current_sampling_context is context
                        and not context.get('cancel_reason'))
            if accepted:
                context['started'] = True
                terminal = context.pop('_pending_terminal', None)
                # Keep lifecycle order even when the worker finishes before ACK.
                self._publish_status('sampling_started')
        if not accepted:
            self._cleanup_sampling_attempt(context, 'start_cancelled')
            return False
        if terminal:
            self._queue_automation_terminal(context, terminal)
        return True

    def _call_automation_service(self, action):
        """调用自动化服务。"""
        if action == 'stop':
            return self._call_control_command('manual_stop_all', {'confirm_stop': True})
        if action == 'start':
            payload = getattr(self, '_prepared_automation_payload', None)
            self._prepared_automation_payload = None
            if not isinstance(payload, dict):
                rospy.logerr('Automation start rejected: no prepared configuration')
                return False
            context = self.current_sampling_context
            success, result = self._call_control_transaction('automation_start', payload)
            if isinstance(context, dict) and context.get('attempt_id') == payload.get('attempt_id'):
                context['start_admission'] = (result.get('admission', 'unknown')
                                              if result.get('attempt_id') == payload.get('attempt_id') else 'unknown')
                if not success:
                    context.setdefault('terminal_reason', context.get('cancel_reason') or getattr(self._command_context, 'last_reason', '')
                                       or 'automation_start_failed')
            return success
        if action in ('pause', 'resume'):
            context = self.current_sampling_context or {}
            return self._call_control_command('automation_' + action, {'attempt_id': context.get('attempt_id')})
        return False

    def _call_control_command(self, action, payload=None):
        success, _ = self._call_control_transaction(action, payload)
        return success

    def _call_control_transaction(self, action, payload=None):
        """Call the pump control transaction service."""
        payload = dict(payload) if isinstance(payload, dict) else {}
        request = getattr(self._command_context, 'request', None)
        if request:
            payload.setdefault('mavlink_request', request)
        payload.setdefault('_issued_monotonic', getattr(self._command_context, 'issued_at', None)
                           or time.monotonic())
        try:
            rospy.wait_for_service('/usv/control_command', timeout=2.0)
            service = rospy.ServiceProxy('/usv/control_command', ControlCommand)
            resp = service(
                command_id="mavlink-trigger-{}".format(action),
                source="mavlink_trigger",
                action=action,
                payload_json=json.dumps(payload),
            )
            rospy.loginfo("Control command %s: %s", action, getattr(resp, "message", ""))
            message = str(getattr(resp, 'message', '') or '')
            if not getattr(resp, "success", False) and action != 'automation_cleanup':
                # Keep the backend's own wording: a flat "rejected" leaves the
                # operator unable to tell a stale detector from a busy lane.
                self._record_command_reason(message)
            result = json.loads(getattr(resp, 'result_json', '') or '{}')
            result = result if isinstance(result, dict) else {}
            if not getattr(resp, 'success', False):
                result.setdefault('reason', message)
            return bool(getattr(resp, "success", False)), result
        except Exception as e:
            rospy.logerr("Control command error: %s", str(e))
            if action != 'automation_cleanup':
                self._record_command_reason(str(e))
            return False, {'reason': str(e)}

    def _record_command_reason(self, message):
        reason = str(message or '').strip()
        if reason and not getattr(self._command_context, 'last_reason', ''):
            self._command_context.last_reason = reason[:80]

    def _cleanup_sampling_attempt(self, context, reason, preserve_injection=False):
        attempt = (context or {}).get('attempt_id')
        if not attempt:
            return False, False
        with self.state_lock:
            already_finishing = getattr(self, '_sampling_finishing', False)
            self._sampling_finishing = True
        try:
            payload = {
                'attempt_id': attempt, 'reason': str(reason), 'confirm_stop': True,
            }
            if preserve_injection:
                payload['preserve_injection'] = True
            if context.get('start_admission') == 'rejected':
                payload['admission'] = 'rejected'
            success, result = self._call_control_transaction('automation_cleanup', payload)
        finally:
            with self.state_lock:
                self._sampling_finishing = already_finishing
        context['cleanup_result'] = dict(result)
        rospy.loginfo('Sampling cleanup: attempt_id=%s first_reason=%s result=%s',
                      attempt, context.get('terminal_reason') or reason, result)
        if result.get('attempt_id') != attempt:
            context['cleanup_failed'] = True
            return False, False
        if result.get('cleanup') not in ('stopped', 'not_admitted', 'not_owned', 'superseded'):
            context['cleanup_failed'] = True
        return (bool(success and result.get('cleanup') in ('stopped', 'not_admitted', 'not_owned')),
                result.get('cleanup') == 'superseded')

    def _default_injection_speed(self, config):
        pump_settings = (config or {}).get('pump_settings', {})
        try:
            speed = int(float(pump_settings.get('default_speed', 60)))
        except (TypeError, ValueError):
            speed = 60
        return max(0, min(100, speed))

    def _sampling_injection_policy(self, config, source=None):
        """Preserve trigger pre-start settings, execute them after pump preparation."""
        configured = (config or {}).get('pump_settings', {}).get('injection_pump_policy', {})
        speed = self._default_injection_speed(config)
        mode = str(configured.get('mode', '')).lower()
        if mode in ('automation', 'auto', 'sample', 'sampling', 'task') or (source == 'survey' and mode == 'survey'):
            configured_speed = _float_or_none(configured.get('speed'))
            if configured_speed is not None:
                speed = max(0, min(100, int(configured_speed)))
        return {'mode': 'automation', 'speed': speed,
                'lead_time_s': configured.get('lead_time_s', 0.0), 'stop_on_finish': True}

    def _start_injection_session(self, source, config=None):
        payload = {
            "source": source,
            "speed": self._default_injection_speed(config),
        }
        context = self.current_sampling_context or {}
        if context.get('source') == source:
            payload.update({key: context.get(key) for key in ('attempt_id', 'sample_id', 'waypoint_seq')})
        return self._call_control_command("injection_on", payload)

    def _stop_injection_session(self, source, reason=""):
        payload = {
            "source": source,
            "reason": reason,
        }
        return self._call_control_command("injection_off", payload)

    def _publish_status(self, status):
        """发布状态。"""
        if status == 'sampling_started':
            context = dict(getattr(self, 'current_sampling_context', None) or {})
            if getattr(self, '_survey_sample_active', False):
                context['source'] = 'survey'
            context_msg = String()
            context_msg.data = 'sampling_context:' + json.dumps(context)
            self.status_pub.publish(context_msg)
        msg = String()
        msg.data = status
        self.status_pub.publish(msg)

    def _prepare_automation_steps(self, steps, source=None):
        self._command_context.last_reason = ''
        context = dict(getattr(self, 'current_sampling_context', None) or {})
        context['source'] = source or context.get('source', 'unknown')
        context['attempt_id'] = context.get('attempt_id') or uuid.uuid4().hex
        request = getattr(getattr(self, '_command_context', None), 'request', None)
        if request is None and context['source'] == 'survey':
            request = getattr(self, '_survey_request', None)
        if request is not None:
            context['mavlink_request'] = request
        if context['source'] == 'survey':
            self._survey_owner_attempt_id = context['attempt_id']
        context['started'] = False
        context['measurement_started'] = False
        if isinstance(getattr(self, 'current_sampling_context', None), dict):
            self.current_sampling_context.update(context)
        payload = dict(steps)
        payload['_issued_monotonic'] = (getattr(getattr(self, '_command_context', None), 'issued_at', None)
                                        or time.monotonic())
        payload.update(context)
        with self._ensure_mission_injection_lock():
            inj_session_id = getattr(self, '_mission_injection_session_id', None)
        if inj_session_id:
            payload['injection_session_id'] = inj_session_id
        payload['transaction_only'] = True
        self._prepared_automation_payload = payload
        # Compatibility observers can inspect this; pump only loads it in the
        # synchronous start transaction, never from this asynchronous topic.
        msg = String()
        msg.data = json.dumps(payload)
        self.steps_pub.publish(msg)

    def _publish_sampling_result(self, context, outcome, reason):
        """Separate the FCU result contract from uncorrelated recording lifecycle."""
        if outcome != 'accepted':
            self._emit_request_event(context.get('mavlink_request'), 'terminal', outcome, reason,
                                     attempt_id=context.get('attempt_id'),
                                     preflight_phase=context.get('preflight_phase'),
                                     cleanup_failed=bool(context.get('cleanup_failed')))
        msg = String()
        msg.data = json.dumps({
            'source': context.get('source', 'unknown'), 'sample_id': context.get('sample_id'),
            'fcu_token': context.get('fcu_token'),
            'loiter': outcome == 'failed' and context.get('on_fail') == 'LOITER'
                      and not context.get('cleanup_failed'),
            'attempt_id': context.get('attempt_id'),
            'outcome': outcome, 'reason': str(reason),
            'preflight_phase': context.get('preflight_phase'),
            'terminal_reason_at': context.get('terminal_reason_at'),
            'cleanup_failed': context.get('cleanup_failed', False),
            'start_admission': context.get('start_admission'),
            'cleanup_result': context.get('cleanup_result'),
            'sample_record': (context.get('_terminal_record') or sample_record(
                              context, context.get('spectrometer'), context.get('water_quality'), time.time())
                              if context.get('record_id') else None),
        })
        self.sampling_result_pub.publish(msg)

    def _emit_sample_record(self, context, outcome, reason):
        lock = getattr(self, '_sample_record_lock', None)
        if lock is None:
            lock = self._sample_record_lock = threading.Lock()
        with lock:
            return self._emit_sample_record_locked(context, outcome, reason)

    def _emit_sample_record_locked(self, context, outcome, reason):
        if not context.get('record_id') or context.get('_record_emitted'):
            return
        emitted = getattr(self, '_emitted_sample_ids', None)
        if emitted is None:
            emitted = self._emitted_sample_ids = deque(maxlen=512)
        if context['record_id'] in emitted:
            return
        record = sample_record(context, context.get('spectrometer'), context.get('water_quality'), time.time())
        record.update(outcome=outcome, reason=str(reason))
        for field in ('attempt_id', 'preflight_phase', 'terminal_reason_at', 'cleanup_failed',
                      'spectrometer_age_s', 'owner_age_s', 'start_admission', 'cleanup_result'):
            if field in context:
                record[field] = context[field]
        context['_terminal_record'] = record
        publisher = getattr(self, 'sample_record_pub', None)
        if publisher is not None:
            msg = String()
            msg.data = json.dumps(record)
            publisher.publish(msg)
        context['_record_emitted'] = True
        emitted.append(context['record_id'])

    def _send_command_ack(self, command, result, target_system, target_component, tcp_session=None):
        """发布 COMMAND_ACK 请求，由 usv_mavlink_router_bridge.py 统一封装发送。"""
        msg = Float32MultiArray()
        msg.data = [float(command), float(result), float(target_system), float(target_component)]
        if tcp_session is None:
            tcp_session = getattr(getattr(self, '_command_context', None), 'ack_session', None)
        if tcp_session is None:
            tcp_session = self._mavlink_tcp_session
        msg.data.append(float(tcp_session))
        self.cmd_ack_pub.publish(msg)
        rospy.loginfo("Queued COMMAND_ACK: cmd=%d result=%d target=%d/%d",
                      command, result, target_system, target_component)

    def handle_mavlink_command(self, cmd_id, param1=0, param2=0):
        """
        处理 MAVLink 自定义指令。

        31010: param2 > 0 表示飞控 NAV_SCRIPT_TIME 原生触发(不切模式)，
               param2 == 0 表示 QGC 手动按钮触发。
        31011~31014: 停止/暂停/恢复/校准
        31015/31016: 走航采样开启/停止
        31017: 设置分光 baseline；param1=0 使用最新有效电压，param1>0 使用显式电压
        """
        rospy.loginfo("Processing MAVLink command: %d param1=%.1f param2=%.1f", cmd_id, param1, param2)

        if cmd_id == CMD_START_SAMPLING:
            if param2 > 0:
                # 旧版飞控 NAV_SCRIPT_TIME 通知。
                return self._do_fcu_sample(int(param2))
            else:
                # QGC 手动按钮或 Web 触发
                return self._do_manual_sample(param1)
        elif cmd_id == CMD_STOP_SAMPLING:
            return self._stop_sampling_sequence()
        elif cmd_id == CMD_PAUSE_SAMPLING:
            return self._pause_sampling()
        elif cmd_id == CMD_RESUME_SAMPLING:
            return self._resume_sampling()
        elif cmd_id == CMD_CALIBRATE:
            if self.is_sampling:
                rospy.logwarn("Cannot calibrate while sampling is active")
                return False
            try:
                axes = decode_calibration_axes_param(param1)
            except ValueError as exc:
                rospy.logwarn("Invalid calibration axis mask %r: %s", param1, exc)
                self._record_command_reason('invalid_calibration_axes')
                return False
            if axes is None:
                config = self._load_config() or self._get_default_config()
                configured_axes = (config.get('pump_settings') or {}).get('calibration_axes')
                try:
                    axes = ''.join(normalize_calibration_axes(configured_axes))
                except ValueError as exc:
                    rospy.logwarn("Invalid configured calibration_axes %r: %s", configured_axes, exc)
                    self._record_command_reason('invalid_calibration_axes')
                    return False
            accepted = self._call_control_command('calibration_start', {'axes': axes})
            if accepted:
                self._publish_status("calibrate_started")
            return accepted
        elif cmd_id == CMD_START_SURVEY:
            return self._start_survey(param1)
        elif cmd_id == CMD_STOP_SURVEY:
            return self._stop_survey()
        elif cmd_id == CMD_SET_BASELINE:
            return self._set_spectrometer_baseline(param1)
        elif cmd_id == CMD_SPECTROMETER_START:
            return self._call_spectrometer_service('start')
        elif cmd_id == CMD_SPECTROMETER_STOP:
            return self._call_spectrometer_service('stop')
        else:
            rospy.logwarn("Unknown command: %d", cmd_id)
            return False

    def _call_spectrometer_service(self, action):
        if action not in ('start', 'stop'):
            return False
        return self._call_control_command('spectrometer_' + action)

    def _publish_spectrometer_command(self, command):
        msg = String()
        msg.data = json.dumps({"cmd": command})
        self.spectrometer_command_pub.publish(msg)
        rospy.loginfo("Published spectrometer command: %s", command)
        return True


    def _set_spectrometer_baseline(self, reference_voltage=0.0):
        try:
            voltage = float(reference_voltage or 0.0)
        except (TypeError, ValueError):
            voltage = 0.0

        if voltage <= 0.0:
            state_lock = getattr(self, "state_lock", None)
            if state_lock is not None:
                with state_lock:
                    payload = dict(getattr(self, "latest_spectrometer_payload", {}) or {})
            else:
                payload = dict(getattr(self, "latest_spectrometer_payload", {}) or {})
            received_at = payload.get('received_at')
            fresh = received_at is None or 0.0 <= time.time() - float(received_at) <= 2.0
            if not payload.get("valid", False) or not fresh or payload.get('stale') or payload.get('simulated'):
                rospy.logwarn("Cannot set spectrometer baseline: no valid voltage sample")
                return False
            try:
                voltage = float(payload.get("voltage", payload.get("sample_voltage", 0.0)) or 0.0)
            except (TypeError, ValueError):
                voltage = 0.0

        if voltage <= 0.0:
            rospy.logwarn("Cannot set spectrometer baseline: reference voltage %.6f invalid", voltage)
            return False

        return self._call_control_command('spectrometer_baseline', {'reference_voltage': voltage})

    def _do_manual_sample(self, name_token=0):
        """手动采样：不切模式，不判稳定，直接执行当前配置的采样序列。"""
        if self.is_sampling or getattr(self, '_sampling_finishing', False):
            rospy.logwarn("Sampling already in progress")
            self._record_command_reason('Sampling already running: stop current task first')
            return False

        config = self._load_config() or self._get_default_config()
        try:
            name = sample_name_from_token(config, name_token)
        except (TypeError, ValueError) as exc:
            self._record_command_reason(str(exc))
            return False
        steps_data = self._build_manual_steps_payload(config)
        context = {'waypoint_seq': int(self.current_waypoint), 'source': 'manual',
                   'sample_name': name or None,
                   'attempt_id': uuid.uuid4().hex,
                   'mavlink_request': getattr(self._command_context, 'request', None)}
        with self.state_lock:
            self.current_sampling_context = context
            self.is_sampling = True
            self._set_mission_state(MissionState.SAMPLING, str(self.current_waypoint))
        self._bind_sample_position(context)
        self._prepare_automation_steps(steps_data)
        if not self._start_prepared_automation():
            reason = context.get('terminal_reason') or context.get('cancel_reason') or getattr(self._command_context, 'last_reason', '') or 'automation_start_failed'
            context.setdefault('terminal_reason', reason)
            self._cleanup_sampling_attempt(context, reason)
            outcome = 'cancelled' if reason == context.get('cancel_reason') else 'failed'
            self._emit_sample_record(context, outcome, reason)
            self._publish_sampling_result(context, outcome, reason)
            if self.current_sampling_context is context:
                self.is_sampling = False
                self.current_sampling_context = None
                self._set_mission_state(MissionState.IDLE, "manual_start_rejected")
            if getattr(self, 'status_pub', None) is not None:
                self._publish_status("manual_start_rejected")
            return False

        rospy.loginfo("Manual sampling started (no HOLD, no stable wait)")
        return True

    def _do_fcu_sample(self, sample_id, fcu=None):
        """Execute once after the flight controller has settled at the waypoint."""
        context = fcu if fcu is not None else {'source': 'fcu', 'sample_id': sample_id}
        if self.is_sampling or getattr(self, '_sampling_finishing', False):
            rospy.logwarn("Sampling already in progress")
            self._publish_sampling_result(context, 'failed', 'sampling_busy')
            return False
        if fcu is not None:
            reason = fcu.get('cancel_reason') or self._fcu_cancellation_reason()
            if reason:
                self._publish_sampling_result(fcu, 'cancelled', reason)
                return False

        config = self._load_config() or self._get_default_config()
        try:
            name = recording_name(config.get('recording', {}).get('mission_name'))
        except (TypeError, ValueError) as exc:
            self._record_command_reason(str(exc))
            self._publish_sampling_result(context, 'failed', str(exc))
            return False
        waypoint_seq = context.get('waypoint_seq', int(self.current_waypoint))
        index = context.get('waypoint_index')
        settings = self._get_waypoint_sampling_config(config, waypoint_seq if index is None else index)
        if fcu is not None and not settings['enabled']:
            self._publish_sampling_result(context, 'skipped', 'waypoint_disabled')
            return True
        steps_data = (self._build_steps_payload(config, waypoint_seq) if index is None
                      else self._build_steps_payload(config, waypoint_seq, index))
        context.update({
            'waypoint_seq': waypoint_seq,
            'mission_name': name or None,
            'on_fail': self.default_on_fail if fcu is None else settings['on_fail'], 'started': False,
            'attempt_id': uuid.uuid4().hex,
            'mavlink_request': getattr(self._command_context, 'request', None),
        })
        with self.state_lock:
            cancelled = context.get('cancel_reason')
            busy = self.is_sampling or self._sampling_finishing
            if not cancelled and not busy:
                self.current_sampling_context = context
                self.is_sampling = True
                self._set_mission_state(MissionState.SAMPLING, str(waypoint_seq))
        if cancelled or busy:
            self._publish_sampling_result(context, 'cancelled' if cancelled else 'failed',
                                          cancelled or 'sampling_busy')
            return False
        self._bind_sample_position(context)
        with self._sampling_control_lock:
            if self.current_sampling_context is not context:
                return False
            self._prepare_automation_steps(steps_data)
            started = self._start_prepared_automation()

        if not started:
            self._handle_completion(False, 'fcu_sample_start_failed', expected_context=context)
            return False
        rospy.loginfo("FCU-triggered sampling started id=%d waypoint=%d", sample_id, waypoint_seq)
        if fcu is not None:
            self._publish_sampling_result(context, 'accepted', '')
        return True

    def _survey_gate_config(self, config=None):
        defaults = dict(getattr(self, "_survey_gate_defaults", SURVEY_GATE_DEFAULTS))
        config = config if isinstance(config, dict) else {}
        raw = {}
        for section_name in ("survey_sampling", "mapping_profile"):
            section = config.get(section_name)
            if isinstance(section, dict):
                raw.update(section)

        tail_rpm = max(0.0, _float_or_default(
            raw.get("survey_tail_flush_rpm", defaults.get("survey_tail_flush_rpm", 0.0)),
            defaults.get("survey_tail_flush_rpm", 0.0),
        ))
        if tail_rpm > 0.0:
            tail_rpm = max(0.1, min(20.0, tail_rpm))
        else:
            tail_rpm = 0.0

        return {
            "survey_interval_s": max(1.0, _float_or_default(
                raw.get("survey_interval_s", defaults["survey_interval_s"]),
                defaults["survey_interval_s"],
            )),
            "survey_min_distance_m": max(0.0, _float_or_default(
                raw.get("survey_min_distance_m", defaults["survey_min_distance_m"]),
                defaults["survey_min_distance_m"],
            )),
            "survey_min_speed_mps": max(0.0, _float_or_default(
                raw.get("survey_min_speed_mps", defaults["survey_min_speed_mps"]),
                defaults["survey_min_speed_mps"],
            )),
            "survey_max_speed_mps": max(0.0, _float_or_default(
                raw.get("survey_max_speed_mps", defaults["survey_max_speed_mps"]),
                defaults["survey_max_speed_mps"],
            )),
            "survey_require_valid_spectrometer": _bool_or_default(  # 已废弃，保留兼容解析但不再作为门禁使用
                raw.get("survey_require_valid_spectrometer", defaults["survey_require_valid_spectrometer"]),
                defaults["survey_require_valid_spectrometer"],
            ),
            "survey_max_position_age_s": max(0.0, _float_or_default(
                raw.get("survey_max_position_age_s", defaults["survey_max_position_age_s"]),
                defaults["survey_max_position_age_s"],
            )),
            "survey_continuous_mode": _bool_or_default(
                raw.get("survey_continuous_mode", defaults.get("survey_continuous_mode", True)),
                defaults.get("survey_continuous_mode", True),
            ),
            "survey_reaction_lag_s": max(0.0, min(600.0, _float_or_default(
                raw.get("survey_reaction_lag_s", defaults.get("survey_reaction_lag_s", 0.0)),
                defaults.get("survey_reaction_lag_s", 0.0),
            ))),
            "survey_tail_flush_margin_s": max(0.0, min(120.0, _float_or_default(
                raw.get("survey_tail_flush_margin_s", defaults.get("survey_tail_flush_margin_s", 5.0)),
                defaults.get("survey_tail_flush_margin_s", 5.0),
            ))),
            "survey_tail_flush_rpm": tail_rpm,
        }

    @staticmethod
    def _haversine_m(lat1, lon1, lat2, lon2):
        radius_m = 6371000.0
        lat1_rad = math.radians(float(lat1))
        lat2_rad = math.radians(float(lat2))
        d_lat = lat2_rad - lat1_rad
        d_lon = math.radians(float(lon2) - float(lon1))
        a = (
            math.sin(d_lat / 2.0) * math.sin(d_lat / 2.0)
            + math.cos(lat1_rad) * math.cos(lat2_rad)
            * math.sin(d_lon / 2.0) * math.sin(d_lon / 2.0)
        )
        return radius_m * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))

    def _survey_state_snapshot(self):
        state_lock = getattr(self, "state_lock", None)
        if state_lock is not None:
            with state_lock:
                return {
                    "position": dict(getattr(self, "_latest_global_position", {}) or {}),
                    "last_position": dict(getattr(self, "_last_survey_sample_position", {}) or {}),
                    "spectrometer": dict(getattr(self, "latest_spectrometer_payload", {}) or {}),
                    "speed": float(getattr(self, "last_linear_speed", 0.0) or 0.0),
                }
        return {
            "position": dict(getattr(self, "_latest_global_position", {}) or {}),
            "last_position": dict(getattr(self, "_last_survey_sample_position", {}) or {}),
            "spectrometer": dict(getattr(self, "latest_spectrometer_payload", {}) or {}),
            "speed": float(getattr(self, "last_linear_speed", 0.0) or 0.0),
        }

    def _survey_gate_status(self, config=None, continuous=False):
        gate = self._survey_gate_config(config)
        snapshot = self._survey_state_snapshot()
        position = snapshot["position"]
        lab = (config or {}).get('lab_mode') or {}
        simulated = lab.get('enabled') and lab.get('data_source', 'simulated') == 'simulated'
        if simulated:
            position = dict(getattr(self, '_latest_lab_position', None) or position)
        last_position = snapshot["last_position"]
        speed = snapshot["speed"]

        # 已废弃的分光门禁已移除：走航改为预准备阶段自动启动分光并校验。
        if continuous:
            return True, ""

        # Distance is optional when no usable position is available. The
        # interval scheduler still runs; invalid coordinates never become an anchor.
        max_age = _float_or_default(getattr(self, 'sampling_max_position_age_s', 2.0), 2.0)
        max_age = max_age if max_age > 0 else 2.0
        if gate["survey_max_position_age_s"] > 0:
            max_age = min(max_age, gate["survey_max_position_age_s"])
        try:
            position = freeze_position(position, max_age, simulated)
        except ValueError:
            position = {}

        if gate["survey_min_speed_mps"] > 0.0 and speed < gate["survey_min_speed_mps"]:
            return False, "speed_too_low"
        if gate["survey_max_speed_mps"] > 0.0 and speed > gate["survey_max_speed_mps"]:
            return False, "speed_too_high"

        if (gate["survey_min_distance_m"] > 0.0 and position and last_position
                and all(_float_or_none(last_position.get(key)) is not None for key in ('lat', 'lon'))):
            distance_m = self._haversine_m(
                last_position["lat"],
                last_position["lon"],
                position["lat"],
                position["lon"],
            )
            if distance_m < gate["survey_min_distance_m"]:
                return False, "distance_too_short"
        return True, ""

    def _remember_survey_sample_position(self):
        state_lock = getattr(self, "state_lock", None)
        if state_lock is not None:
            with state_lock:
                position = dict((self.current_sampling_context or {}).get('gps_snapshot') or {})
                self._last_survey_sample_position = position if 'lat' in position and 'lon' in position else None
            return
        position = dict((self.current_sampling_context or {}).get('gps_snapshot') or {})
        self._last_survey_sample_position = position if 'lat' in position and 'lon' in position else None

    def _set_survey_sampling_flags(self, active):
        state_lock = getattr(self, "state_lock", None)
        if state_lock is not None:
            with state_lock:
                if active and not self._survey_active:
                    return False
                self.is_sampling = bool(active)
                self._survey_sample_active = bool(active)
                self.current_sampling_context = {
                    "waypoint_seq": int(self.current_waypoint),
                    "source": "survey",
                } if active else None
            return True
        if active and not self._survey_active:
            return False
        self.is_sampling = bool(active)
        self._survey_sample_active = bool(active)
        self.current_sampling_context = {
            "waypoint_seq": int(self.current_waypoint),
            "source": "survey",
        } if active else None
        return True

    def _start_survey_sample_once(self, config, generation=None, continuous=False):
        with self._sampling_control_lock:
            if generation is not None and generation != self._survey_generation:
                return 'skipped'
            return self._start_survey_sample_once_locked(config, continuous=continuous)

    def _start_survey_sample_once_locked(self, config, continuous=False):
        if not self._survey_active or getattr(self, '_sampling_finishing', False):
            return 'skipped'
        gate_ok, gate_reason = self._survey_gate_status(config, continuous=continuous)
        if not gate_ok:
            self._publish_status("survey_gate_skipped:{}".format(gate_reason))
            return "skipped"

        lab = config.get('lab_mode', {}) if isinstance(config.get('lab_mode', {}), dict) else {}
        if lab.get('enabled', False) and str(lab.get('data_source', 'simulated')).strip().lower() == 'simulated':
            position = dict(getattr(self, '_latest_lab_position', None) or self._survey_state_snapshot()["position"])
            lat = position.get("lat")
            lng = position.get("lon", position.get("lng"))
            if lat is None or lng is None:
                self._publish_status("survey_gate_skipped:no_gps")
                return "skipped"
            if not self._set_survey_sampling_flags(True):
                return 'skipped'
            if not self._bind_sample_position(self.current_sampling_context, position, True):
                self._set_survey_sampling_flags(False)
                return 'skipped'
            self._publish_status("sampling_started")
            self._publish_lab_sampling_event(
                int(self.current_waypoint),
                lat,
                lng,
                lab,
                SurveySamplingContext(segment_index=int(self.current_waypoint)),
            )
            self._remember_survey_sample_position()
            self._set_survey_sampling_flags(False)
            self._set_mission_state(MissionState.SURVEYING, "{:.1f}".format(getattr(self, "_survey_interval", 5.0)))
            self._publish_status("sampling_stopped")
            return "started"

        steps_data = self._build_steps_payload(config, self.current_waypoint)
        steps_data['loop_count'] = 0 if continuous else 1
        steps_data['spectrometer_autostart'] = True
        policy = self._sampling_injection_policy(config, source='survey')
        if continuous:
            policy = dict(policy, stop_on_finish=False)
        steps_data['injection_pump_policy'] = policy

        if not self._set_survey_sampling_flags(True):
            return 'skipped'
        if continuous and isinstance(self.current_sampling_context, dict):
            self.current_sampling_context['continuous_survey'] = True
        self._bind_sample_position(self.current_sampling_context)
        self._prepare_automation_steps(steps_data, source='survey')
        context = self.current_sampling_context
        if self._start_prepared_automation():
            self._remember_survey_sample_position()
            return "started"

        if not self._survey_active or self.current_sampling_context is not context:
            return 'skipped'  # STOP already owns terminal status and cleanup.

        reason = context.get('terminal_reason') or 'survey_sample_start_failed'
        self._cleanup_sampling_attempt(context, reason)
        self._emit_sample_record(context, 'failed', reason)
        self._publish_sampling_result(context, 'failed', reason)
        self._set_survey_sampling_flags(False)
        self._survey_active = False
        self._set_mission_state(MissionState.FAILED, reason)
        self._publish_status("survey_stopped")
        return "failed"

    def _start_survey(self, interval=0):
        with self._sampling_control_lock:
            return self._start_survey_locked(interval)

    def _start_survey_locked(self, interval=0):
        """启动走航采样：边走边测，不切 HOLD。"""
        if self._survey_active:
            rospy.logwarn("Survey already active")
            return False
        if self.is_sampling or getattr(self, '_sampling_finishing', False):
            rospy.logwarn("Cannot start survey while point sampling is active")
            return False

        config = self._load_config() or self._get_default_config()
        gate = self._survey_gate_config(config)
        # STOP admission and activation share this short critical section:
        # either STOP cancels the pending START, or it observes an active survey.
        with self._command_dispatch_lock:
            generation = getattr(self._command_context, 'generation', None)
            if generation is not None and generation != self._command_generation:
                self._record_command_reason('superseded_by_stop')
                return False
            # The scheduler gets an attempt/lease only when dispatching a sample.
            self.current_sampling_context = None
            self._survey_owner_attempt_id = None
            self._survey_generation = uuid.uuid4().hex
            self._survey_request = getattr(self._command_context, 'request', None)
            self._survey_interval = max(1.0, float(interval) if interval > 0 else gate["survey_interval_s"])
            with self.state_lock:
                connected, armed, mode = self._mavros_state_snapshot()
                self._survey_started_in_auto = bool(connected and armed and mode == 'AUTO')
                self._survey_entered_auto = self._survey_started_in_auto
                self._survey_draining = False
                self._survey_drain_reason = None
            self._survey_active = True
            self._survey_thread = threading.Thread(target=self._survey_loop, args=(self._survey_generation,), daemon=True)
            rospy.loginfo("Survey started, interval=%.1fs", self._survey_interval)
            self._set_mission_state(MissionState.WAITING_STABLE, "survey_preflight")
            self._publish_status("survey_started")
            self._survey_thread.start()
        return True

    def _request_survey_loiter(self):
        """走航收到停止指令时在后台请求原地切 LOITER，失败时回退 HOLD。"""
        if getattr(self, 'set_mode_client', None) is None:
            return False
        if not self.set_mode('LOITER'):
            return self.set_mode('HOLD')
        return True

    def _stop_survey(self, reason='survey_stop'):
        # State is claimed under state_lock and cleanup is attempt-scoped.
        # Never queue this behind a start RPC holding _sampling_control_lock.
        return self._stop_survey_locked(reason=reason)

    def _stop_survey_locked(self, reason='survey_stop'):
        """停止走航采样。"""
        drain_payload = None
        pre_cleaned_in_preflight = None
        with self.state_lock:
            if not self._survey_active:
                rospy.logwarn("Survey not active")
                return True
            connected, armed, mode = self._mavros_state_snapshot()
            if getattr(self, '_survey_draining', False):
                if reason in ('survey_stop', 'mission_complete'):
                    rospy.loginfo("Survey already draining (reason=%s), ignoring duplicate %s",
                                  self._survey_drain_reason, reason)
                    return True
            context_ref = self.current_sampling_context
            can_drain = bool(
                reason in ('survey_stop', 'mission_complete')
                and self.is_sampling
                and isinstance(context_ref, dict)
                and context_ref.get('continuous_survey')
                and context_ref.get('measurement_started')
                and context_ref.get('attempt_id')
            )
            if can_drain:
                self._survey_draining = True
                self._survey_drain_reason = reason
                context_ref['drain_reason'] = reason
                drain_payload = {
                    'attempt_id': context_ref['attempt_id'],
                    'reason': str(reason),
                    'stop_injection_on_flush': True,
                }
            else:
                self._survey_active = False
                self._survey_sample_active = False
                self._survey_draining = False
                self._survey_drain_reason = None
                self._survey_started_in_auto = False
                self._survey_entered_auto = False
                self._survey_generation = None
                prev_attempt_id = getattr(self, '_survey_owner_attempt_id', None)
                self._survey_owner_attempt_id = None
                survey_request = getattr(self, '_survey_request', None)
                self._survey_request = None
                self._last_survey_sample_position = None
                was_sampling = self.is_sampling
                context = dict(self.current_sampling_context or {})
                self.is_sampling = False
                self.current_sampling_context = None
                self._prepared_automation_payload = None

        if drain_payload is not None:
            config = self._load_config() or self._get_default_config()
            gate = self._survey_gate_config(config)
            preflight_cfg = (config.get('pump_settings') or {}).get('preflight') or {}
            drain_payload.update({
                'oil_axis': preflight_cfg.get('oil_axis'),
                'reaction_lag_s': gate.get('survey_reaction_lag_s', 0.0),
                'tail_flush_margin_s': gate.get('survey_tail_flush_margin_s', 5.0),
                'tail_flush_rpm': gate.get('survey_tail_flush_rpm', 0.0),
            })
            ok, res = self._call_control_transaction('automation_drain', drain_payload)
            drain_state = res.get('drain') if isinstance(res, dict) else None
            if ok and drain_state == 'draining':
                if reason == 'survey_stop' and connected and armed and mode == 'AUTO':
                    threading.Thread(
                        target=self._request_survey_loiter,
                        name='SurveyStopLoiter',
                        daemon=True,
                    ).start()
                self._publish_status('survey_draining')
                return True

            # Fallback: preflight already stopped, engine already exited, or drain RPC failed.
            with self.state_lock:
                self._survey_draining = False
                self._survey_drain_reason = None
                if not self._survey_active:
                    return True
                self._survey_active = False
                self._survey_sample_active = False
                self._survey_started_in_auto = False
                self._survey_entered_auto = False
                self._survey_generation = None
                prev_attempt_id = getattr(self, '_survey_owner_attempt_id', None)
                self._survey_owner_attempt_id = None
                survey_request = getattr(self, '_survey_request', None)
                self._survey_request = None
                self._last_survey_sample_position = None
                was_sampling = self.is_sampling
                context = dict(self.current_sampling_context or {})
                self.is_sampling = False
                self.current_sampling_context = None
                self._prepared_automation_payload = None
                connected, armed, mode = self._mavros_state_snapshot()
            if drain_state == 'stopped_in_preflight':
                pre_cleaned_in_preflight = bool(ok)

        if reason == 'survey_stop' and connected and armed and mode == 'AUTO':
            threading.Thread(
                target=self._request_survey_loiter,
                name='SurveyStopLoiter',
                daemon=True,
            ).start()

        # Pump cleanup owns both step motors and injection, scoped to the last
        # acquisition. A late Survey stop must never switch off a newer owner.
        owned = bool(context.get('attempt_id'))
        with self._ensure_mission_injection_lock():
            preserve_mission_injection = bool(
                reason == 'survey_stop'
                and connected and armed and mode == 'AUTO'
                and getattr(self, '_mission_injection_session_id', None)
                and getattr(self, '_mission_injection_source', None) == 'auto_mission'
                and not getattr(self, '_auto_mission_completed', False)
                and not getattr(self, '_mission_injection_halted', False)
            )
        if pre_cleaned_in_preflight is not None:
            cleaned, superseded = pre_cleaned_in_preflight, False
        elif owned:
            if preserve_mission_injection:
                cleaned, superseded = self._cleanup_sampling_attempt(
                    context, reason, preserve_injection=True)
            else:
                cleaned, superseded = self._cleanup_sampling_attempt(context, reason)
        else:
            cleaned, superseded = True, False
        if was_sampling:
            if superseded:
                outcome, result_reason = 'cancelled', 'cleanup_superseded'
            elif not cleaned:
                outcome, result_reason = 'failed', 'control_stop_failed'
            elif pre_cleaned_in_preflight is not None:
                outcome, result_reason = 'cancelled', ('mission_complete' if reason == 'mission_complete' else 'operator_stop')
            elif context.get('continuous_survey') and context.get('measurement_started'):
                outcome = 'succeeded'
                result_reason = 'mission_complete' if reason == 'mission_complete' else 'survey_completed'
            elif reason == 'mission_complete':
                outcome, result_reason = 'cancelled', 'mission_complete'
            elif reason == 'auto_inactive':
                outcome, result_reason = 'cancelled', 'auto_inactive'
            else:
                outcome, result_reason = 'cancelled', 'operator_stop'
            self._emit_sample_record(context, outcome, result_reason)
            self._publish_sampling_result(context, outcome, result_reason)
            self._publish_status('sampling_stopped')
        elif reason in ('mission_complete', 'auto_inactive') and not superseded:
            survey_ctx = dict(context) if context else {}
            survey_ctx.setdefault('source', 'survey')
            if prev_attempt_id and not survey_ctx.get('attempt_id'):
                survey_ctx['attempt_id'] = prev_attempt_id
            survey_ctx.setdefault('attempt_id', uuid.uuid4().hex)
            if survey_request is not None and survey_ctx.get('mavlink_request') is None:
                survey_ctx['mavlink_request'] = survey_request
            outcome = 'succeeded' if reason == 'mission_complete' else 'cancelled'
            self._publish_sampling_result(survey_ctx, outcome, reason)
            self._publish_status('sampling_stopped')
        rospy.loginfo("Survey stopped")
        if not superseded:
            self._set_mission_state(MissionState.IDLE if cleaned else MissionState.FAILED)
        self._publish_status("survey_stopped")
        return cleaned or superseded

    def _survey_loop(self, generation=None):
        """走航采样循环线程：连续模式下单次 Preflight 后无限循环采集，兼容旧间隔调度。"""
        rospy.loginfo("Survey loop thread started, interval=%.1fs", self._survey_interval)
        generation = generation or getattr(self, '_survey_generation', None)
        def active():
            return self._survey_active and generation == getattr(self, '_survey_generation', None)
        try:
            while active() and not rospy.is_shutdown():
                if not self.is_sampling and not getattr(self, '_survey_draining', False):
                    config = self._load_config() or self._get_default_config()
                    gate = self._survey_gate_config(config)
                    lab = config.get('lab_mode', {}) if isinstance(config.get('lab_mode', {}), dict) else {}
                    is_sim = bool(lab.get('enabled', False)
                                  and str(lab.get('data_source', 'simulated')).strip().lower() == 'simulated')
                    continuous = bool(not is_sim and gate.get('survey_continuous_mode', True))
                    result = self._start_survey_sample_once(config, generation=generation, continuous=continuous)
                    if result == "failed":
                        break
                    if result == "started":
                        while self.is_sampling and active() and not rospy.is_shutdown():
                            rospy.sleep(0.2)
                        if continuous:
                            break
                # 采样完成后等待间隔（或 gate skip 后重试等待）
                wait_end = time.time() + self._survey_interval
                while active() and not rospy.is_shutdown() and time.time() < wait_end:
                    rospy.sleep(0.2)
        except Exception as exc:
            rospy.logerr("Survey loop error: %s", str(exc))

        with self._sampling_control_lock:
            if (generation == getattr(self, '_survey_generation', None)
                    and not getattr(self, '_survey_draining', False)):
                self._survey_active = False
        rospy.loginfo("Survey loop thread exited")

    def _trigger_srv_cb(self, req):
        """
        ROS 服务回调: 手动触发采样。
        可通过 rosservice call /usv/trigger_sampling 或其他 ROS 节点调用。
        """
        success = self._start_sampling_sequence(self.current_waypoint)
        return TriggerResponse(
            success=success,
            message="Sampling triggered" if success else "Sampling already in progress"
        )

    def _current_lab_mode_code(self):
        config = self._load_config() or self._get_default_config()
        lab = config.get('lab_mode', {}) if isinstance(config.get('lab_mode'), dict) else {}
        if not lab.get('enabled', False):
            return 0
        data_source = str(lab.get('data_source', 'simulated') or 'simulated').strip().lower()
        return 1 if data_source == 'real' else 2

    def run(self):
        """主循环。"""
        self._trigger_srv = rospy.Service('/usv/trigger_sampling', Trigger, self._trigger_srv_cb)
        # Manual payload control and owner renewals do not require MAVROS.
        # Waiting here could expire an early QGC attempt's 5s owner lease and
        # then overwrite its live mission state with IDLE.
        threading.Thread(target=self._init_services, name='MAVROSServiceInit', daemon=True).start()
        rospy.loginfo("MAVLink Trigger Node ready (MAVROS services initialize separately)")

        rate = rospy.Rate(1)
        prev_connected = False
        prev_mode = ""
        while not rospy.is_shutdown():
            with self.state_lock:
                connected = self.mavros_connected
                mode = self.mavros_state.mode
                armed = self.mavros_state.armed
                context_ref = self.current_sampling_context
                context = dict(self.current_sampling_context or {})
                sampling = self.is_sampling
                survey_active = self._survey_active
                owner_attempt = context.get('attempt_id') or (
                    getattr(self, '_survey_owner_attempt_id', None) if survey_active else None)

            with self._ensure_mission_injection_lock():
                injection_session_id = getattr(self, '_mission_injection_session_id', None)
                injection_source = getattr(self, '_mission_injection_source', None)
            if ((sampling or survey_active) and owner_attempt) or injection_session_id:
                mavros_stale = self._state_received_at is None or time.monotonic() - self._state_received_at > 3.0
                if mavros_stale:
                    stopped_stale = False
                    if sampling and context.get('source') == 'fcu':
                        self._stop_sampling_sequence(expected_context=context_ref)
                        stopped_stale = True
                    if survey_active and (
                            getattr(self, '_survey_started_in_auto', False)
                            or getattr(self, '_survey_entered_auto', False)):
                        self._stop_survey(reason='auto_inactive')
                        stopped_stale = True
                    if injection_session_id and injection_source == 'auto_mission':
                        self._stop_mission_injection_session(
                            reason='auto_inactive',
                            expected_source='auto_mission',
                            target_session_id=injection_session_id,
                        )
                        stopped_stale = True
                    if stopped_stale:
                        rate.sleep()
                        continue
                owner_payload = {}
                if (sampling or survey_active) and owner_attempt:
                    owner_payload['attempt_id'] = owner_attempt
                if injection_session_id:
                    owner_payload['injection_session_id'] = injection_session_id
                owner = String()
                owner.data = json.dumps(owner_payload)
                self.owner_pub.publish(owner)

            if prev_connected and not connected:
                rospy.logwarn("MAVROS connection lost")
                self._publish_status("mavros_disconnected")
            elif not prev_connected and connected:
                rospy.loginfo("MAVROS connection restored")
                self._publish_status("mavros_connected")
            prev_connected = connected

            if mode != prev_mode and not self.is_sampling:
                if mode == 'AUTO':
                    self._set_mission_state(MissionState.NAVIGATING, str(self.current_waypoint))
                elif mode == 'HOLD' and self.current_mission_state == MissionState.IDLE:
                    self._set_mission_state(MissionState.HOLD_NO_MISSION, str(self.current_waypoint))
            prev_mode = mode

            message = String()
            message.data = getattr(self, '_mission_payload', self.current_mission_state)
            self.mission_status_pub.publish(message)
            capability = String()
            # Request correlation is always available in memory; the journal is
            # optional diagnostics and cannot withdraw this capability.
            capability.data = json.dumps({
                'version': 1,
                'executor': self._executor_id,
                'tcp_session': self._mavlink_tcp_session,
                'source_monotonic': time.monotonic(),
                'lab_mode': self._current_lab_mode_code(),
            })
            self._protocol_pub.publish(capability)

            rospy.logdebug_throttle(10, "Mode: %s, Armed: %s, Sampling: %s, Connected: %s, v=%.3f, yaw=%.3f",
                                    mode, armed, self.is_sampling, connected,
                                    self.last_linear_speed, self.last_yaw_rate)
            rate.sleep()


def main():
    try:
        node = MAVLinkTriggerNode()
        node.run()
    except rospy.ROSInterruptException:
        pass
    except Exception as e:
        rospy.logerr("MAVLink Trigger Node error: %s", str(e))


if __name__ == '__main__':
    main()
