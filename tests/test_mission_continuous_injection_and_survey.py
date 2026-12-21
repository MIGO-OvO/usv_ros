"""Tests for mission-scoped continuous injection pump and continuous underway survey."""
import csv
import io
import json
import re
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.lib.automation_preflight import AutomationPreflight
from scripts.lib.sample_recording.models import normalize_raw_frame
from scripts.lib.sample_recording.storage import SampleRecordingStorage
from scripts.web_config_server import (
    FLASK_AVAILABLE,
    MissionDataManager,
    String as WebString,
    WebConfigServer,
    normalize_mapping_profile_config,
)
from test_hardware_runtime_sync import _load_script
from test_mavlink_command_compat import _load_script as _load_compat_script
from measurement_fixtures import prepare_measurement


def _ros_str(value):
    msg = WebString()
    msg.data = value
    return msg


class _FakeSerial:
    """Thread-safe serial mock emitting exact DetFirmware responses via _on_text_received."""

    def __init__(self, pump, sent):
        self._pump = pump
        self._sent = sent
        self.is_open = True
        self.pump_enabled = False
        self.pump_speed = 60

    def _emit(self, *lines):
        def _deliver():
            for line in lines:
                self._pump._on_text_received(line)

        threading.Thread(target=_deliver, daemon=True).start()

    def write(self, data):
        raw = data.decode('utf-8') if isinstance(data, (bytes, bytearray)) else str(data)
        cmd = raw.strip()
        self._sent.append(cmd)
        if cmd == 'PIDQUERY':
            self._emit('PIDPARAM:0.14,0.015,0.06,1,8')
        elif cmd == 'STOPALL':
            self.pump_enabled = False
            self._emit('STOPALL_OK')
        elif cmd == 'PIDSTOP':
            # Real DetFirmware responds PID_STOP:ALL (not CMD_OK).
            self._emit('PID_STOP:ALL')
        elif cmd == 'XDFV0J0YDFV0J0ZDFV0J0ADFV0J0':
            self._emit('CMD_OK')
        elif cmd == 'PUMP:ON':
            self.pump_enabled = True
            self._emit('PUMP_OK:ON')
        elif cmd == 'PUMP:OFF':
            self.pump_enabled = False
            self._emit('PUMP_OK:OFF')
        elif cmd.startswith('PUMP:SPD:'):
            self.pump_speed = int(cmd.split(':', 2)[2])
            self._emit('PUMP_OK:SPD=%d' % self.pump_speed)
        elif cmd.startswith('PUMP:SET:'):
            spd = int(cmd.split(':', 2)[2])
            self.pump_speed = spd
            self.pump_enabled = spd > 0
            self._emit('PUMP_OK:SET=%d,%s' % (spd, 'ON' if self.pump_enabled else 'OFF'))
        elif cmd == 'PUMP:STATUS':
            state = 'ON' if self.pump_enabled else 'OFF'
            self._emit('PUMP_STATUS:%s,SPD=%d' % (state, int(self.pump_speed)))
        elif 'R' in cmd and re.match(r'[XYZA]E[FB]R', cmd):
            replies = []
            for axis, direction, delta, precision in re.findall(r'([XYZA])E([FB])R([\d.]+)P([\d.]+)', cmd):
                replies.append('PID_START:%s,delta=%.1f,dir=%s,prec=%s' % (axis, float(delta), direction, precision))
                replies.append('PID_DONE:%s,abs=0.0,err=0.0' % axis)
            replies.append('CMD_OK')
            self._emit(*replies)
        else:
            self._emit('CMD_OK')
        return len(data)


class MissionContinuousInjectionTests(unittest.TestCase):
    def _build_pump_and_trigger(self):
        pump_mod, _, _ = _load_script('mission_inj_pump', 'scripts/pump_control_node.py')
        trig_mod = _load_compat_script('mission_inj_trig', 'scripts/mavlink_trigger_node.py')

        with patch.object(pump_mod, 'InjectionPumpWorker', return_value=None):
            pump = pump_mod.PumpControlNode()
        pump_mod.rospy.is_shutdown = lambda: False
        sent = []
        fake_serial = _FakeSerial(pump, sent)
        pump.serial_conn = fake_serial
        # Keep real PumpControlNode.send_command so _stop_requested safety gates are exercised.
        pump.automation_engine.send_command = pump.send_command
        pump.automation_engine.on_step_command = lambda step: True

        trig = trig_mod.MAVLinkTriggerNode.__new__(trig_mod.MAVLinkTriggerNode)
        trig.state_lock = threading.Lock()
        trig._sampling_control_lock = threading.RLock()
        trig._command_dispatch_lock = threading.Lock()
        trig._mission_injection_lock = threading.Lock()
        trig._command_context = threading.local()
        trig._command_generation = 0
        trig._survey_active = False
        trig._survey_sample_active = False
        trig._survey_generation = None
        trig._survey_owner_attempt_id = None
        trig._mission_injection_session_id = None
        trig._mission_injection_source = None
        trig._mission_injection_halted = False
        trig._mission_injection_in_flight = False
        trig._mission_injection_epoch = 0
        trig._mission_injection_retry_after = 0.0
        trig._mission_injection_backoff_s = 2.0
        trig._auto_mission_completed = False
        trig._survey_started_in_auto = False
        trig._mission_waypoints = []
        trig._mission_waypoints_sig = None
        trig.is_sampling = False
        trig._sampling_finishing = False
        trig.current_waypoint = 1
        trig.default_retry_count = 0
        trig.hold_settle_time = 0.0
        trig.default_on_fail = 'HOLD'
        trig.sampling_max_position_age_s = 2.0
        trig.last_linear_speed = 1.0
        trig.latest_spectrometer_payload = {'valid': True}
        trig.current_sampling_context = None
        trig.mavros_connected = True
        trig.mavros_state = SimpleNamespace(connected=True, armed=False, mode='HOLD')
        trig._state_received_at = time.monotonic()
        trig.current_mission_state = trig_mod.MissionState.IDLE
        trig.waypoint_states = {}
        trig._status_events = []
        trig._sampling_results = []
        trig._sample_records = []
        trig.status_pub = SimpleNamespace(publish=lambda m: trig._status_events.append(m.data))
        trig.mission_status_pub = SimpleNamespace(publish=lambda m: None)
        trig.owner_pub = SimpleNamespace(publish=lambda m: None)
        trig.sampling_result_pub = SimpleNamespace(
            publish=lambda m: trig._sampling_results.append(json.loads(m.data))
        )
        trig.sample_record_pub = SimpleNamespace(
            publish=lambda m: trig._sample_records.append(json.loads(m.data))
        )
        trig._load_config = trig._get_default_config
        trig._set_mode_client = lambda **kwargs: SimpleNamespace(mode_sent=True)

        def call_control_tx(action, payload=None):
            ok, msg, res = pump._execute_control_action(action, payload or {})
            return ok, res

        trig._call_control_transaction = call_control_tx
        self.addCleanup(pump._auto_stop_callback, None)
        return pump_mod, pump, trig_mod, trig, sent, fake_serial

    def _wait_injection_started(self, trig, pump, timeout=1.0):
        deadline = time.monotonic() + timeout
        while not (trig._mission_injection_session_id and pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_auto_mission_injection_lifecycle_preflight_preserve_and_complete(self):
        pump_mod, pump, trig_mod, trig, sent, _ = self._build_pump_and_trigger()

        # Enter AUTO + armed -> auto mission injection session starts
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        deadline = time.monotonic() + 1.0
        while not (trig._mission_injection_session_id and pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        session_id = trig._mission_injection_session_id
        self.assertIsNotNone(session_id)
        self.assertEqual(trig._mission_injection_source, 'auto_mission')
        self.assertTrue(pump.inject_pump_enabled)
        self.assertTrue(any(c.startswith('PUMP:SET:') or c == 'PUMP:ON' for c in sent), sent)
        self.assertIsNotNone(pump._mission_injection_session)
        self.assertFalse(pump._mission_injection_session['manual_override'])

        # AutomationPreflight with keep_running=True uses real pump.send_command -> _FakeSerial
        sent.clear()
        preflight = AutomationPreflight(
            send=pump.send_command,
            check_active=lambda require_measurement=False: True,
            angles=lambda motors, require_health=False: {m: 0.0 for m in motors},
            publish=lambda: None,
        )
        pump._preflight = preflight
        t0 = time.monotonic()
        preflight.run(
            motors=['X'],
            zeros={'X': 0.0},
            policy={'oil_axis': 'A', 'separation_turns': 0.0},
            precision=0.1,
            injection=(60, 2.0, True, 2.5),
        )
        elapsed_skip = time.monotonic() - t0
        self.assertIn('PUMP:STATUS', sent)
        self.assertNotIn('PUMP:OFF', sent)
        self.assertLess(elapsed_skip, 0.35)

        t1 = time.monotonic()
        preflight.run(
            motors=['X'],
            zeros={'X': 0.0},
            policy={'oil_axis': 'A', 'separation_turns': 0.0},
            precision=0.1,
            injection=(60, 0.25, True, 0.10),
        )
        elapsed_rem = time.monotonic() - t1
        self.assertGreaterEqual(elapsed_rem, 0.10)
        self.assertLess(elapsed_rem, 0.50)
        pump._preflight = None

        # Waypoint sample normal completion preserves continuous injection pump and stops steppers only
        sent.clear()
        prepare_measurement(pump)
        running_flag = [True]
        pump.automation_engine.is_running = lambda: running_flag[0]

        def stop_steppers():
            running_flag[0] = False
            pump.send_command('PIDSTOP')
            pump.send_command('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0')
            return True

        pump.automation_engine.stop = stop_steppers
        trig.is_sampling = True
        ctx = {
            'source': 'fcu', 'waypoint_seq': 2, 'attempt_id': 'wp-2',
            'injection_session_id': session_id, 'started': True,
        }
        trig.current_sampling_context = ctx
        pump.sampling_context = dict(ctx)
        trig._handle_completion(True, 'finished', expected_context=ctx)

        self.assertIn('PIDSTOP', sent)
        self.assertIn('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0', sent)
        self.assertNotIn('STOPALL', sent)
        self.assertNotIn('PUMP:OFF', sent)
        self.assertFalse(ctx.get('cleanup_failed', False))
        self.assertTrue(pump.inject_pump_enabled)
        self.assertIsNotNone(trig._mission_injection_session_id)

        # FCU STATUSTEXT Mission Complete stops continuous injection pump
        sent.clear()
        trig._fcu_sampling_cb(_ros_str(json.dumps({'action': 'mission_complete', 'text': 'Mission Complete'})))
        deadline = time.monotonic() + 1.0
        while (trig._mission_injection_session_id is not None or pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertIn('PUMP:OFF', sent)

        # Staying in AUTO after Mission Complete does NOT restart pump until exit/disarm
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        time.sleep(0.05)
        self.assertIsNone(trig._mission_injection_session_id)

        # Leave AUTO -> clears _auto_mission_completed -> re-enter AUTO armed -> starts new session -> leave AUTO stops it
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='HOLD'))
        time.sleep(0.02)
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        deadline = time.monotonic() + 1.0
        while not (trig._mission_injection_session_id and pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(trig._mission_injection_session_id)
        self.assertTrue(pump.inject_pump_enabled)
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='HOLD'))
        deadline = time.monotonic() + 1.0
        while (trig._mission_injection_session_id is not None or pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)

    def test_preflight_keep_running_restarts_off_pump_and_waits_full_lead_time(self):
        _, pump, _, _, sent, fake_serial = self._build_pump_and_trigger()
        fake_serial.pump_enabled = False
        fake_serial.pump_speed = 60

        preflight = AutomationPreflight(
            send=pump.send_command,
            check_active=lambda require_measurement=False: True,
            angles=lambda motors, require_health=False: {m: 0.0 for m in motors},
            publish=lambda: None,
        )
        pump._preflight = preflight
        try:
            t0 = time.monotonic()
            preflight.run(
                motors=['X'],
                zeros={'X': 0.0},
                policy={'oil_axis': 'A', 'separation_turns': 0.0},
                precision=0.1,
                # Caller passes already_running_s=5.0, but hardware reports OFF:
                # Preflight must restart via PUMP:SET:60 and wait the full lead_time_s (0.25s).
                injection=(60, 0.25, True, 5.0),
            )
            elapsed = time.monotonic() - t0
        finally:
            pump._preflight = None

        self.assertIn('PUMP:STATUS', sent)
        self.assertIn('PUMP:SET:60', sent)
        self.assertNotIn('PUMP:OFF', sent)
        self.assertTrue(fake_serial.pump_enabled)
        self.assertGreaterEqual(elapsed, 0.22)

    def test_bridge_forwards_only_exact_mission_complete_statustext(self):
        bridge_mod = _load_compat_script('mission_inj_bridge', 'scripts/usv_mavlink_router_bridge.py')
        bridge = bridge_mod.USVMavlinkRouterBridge.__new__(bridge_mod.USVMavlinkRouterBridge)
        bridge._sys_id = 1
        bridge._lock = threading.Lock()
        bridge._diag_pub_errors = 0
        published = []
        bridge._fcu_sampling_pub = SimpleNamespace(publish=lambda msg: published.append(json.loads(msg.data)))

        msg = SimpleNamespace(
            get_type=lambda: 'STATUSTEXT',
            get_srcSystem=lambda: 1,
            get_srcComponent=lambda: 1,
            text='  Mission Complete \x00\x00',
            severity=5,
        )
        spoofed = SimpleNamespace(
            get_type=lambda: 'STATUSTEXT',
            get_srcSystem=lambda: 1,
            get_srcComponent=lambda: 1,
            text='USVE1: Mission Complete',
            severity=5,
        )
        substring_other = SimpleNamespace(
            get_type=lambda: 'STATUSTEXT',
            get_srcSystem=lambda: 1,
            get_srcComponent=lambda: 1,
            text='Pre-mission complete check failed',
            severity=6,
        )
        queue = [msg, spoofed, substring_other, None]
        bridge._conn = SimpleNamespace(recv_match=lambda blocking=False: queue.pop(0) if queue else None)
        bridge._receive_mavlink_messages()
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]['action'], 'mission_complete')

    def test_31011_halts_auto_mission_injection_and_duplicate_waypoints_do_not_restart(self):
        _, pump, trig_mod, trig, sent, _ = self._build_pump_and_trigger()
        self.assertFalse(hasattr(trig_mod.MAVLinkTriggerNode, '_statustext_cb'))
        home_wp = SimpleNamespace(command=16, x_lat=30.0, y_long=120.0, param1=0)
        mission_wp1 = SimpleNamespace(command=16, x_lat=30.1, y_long=120.2, param1=0)
        wp_msg = SimpleNamespace(waypoints=[home_wp, mission_wp1])

        trig._waypoints_cb(wp_msg)
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        deadline = time.monotonic() + 1.0
        while not (trig._mission_injection_session_id and pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(trig._mission_injection_session_id)
        self.assertTrue(pump.inject_pump_enabled)

        # Operator 31011 emergency stop while still AUTO + armed
        sent.clear()
        trig._stop_sampling_sequence(expected_context=None, request_hold=False)
        self.assertTrue(trig._mission_injection_halted)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertIn('STOPALL', sent)

        # 1 Hz MAVROS state tick + identical WaypointList echo + Home-only update MUST NOT restart halted injection
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        trig._waypoints_cb(wp_msg)
        home_moved_wp = SimpleNamespace(command=16, x_lat=30.05, y_long=120.05, param1=0)
        trig._waypoints_cb(SimpleNamespace(waypoints=[home_moved_wp, mission_wp1]))
        time.sleep(0.05)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)

        # First WaypointList after halt (when prev_sig is None) only seeds baseline without clearing halt
        trig._mission_waypoints_sig = None
        trig._waypoints_cb(SimpleNamespace(waypoints=[home_moved_wp, mission_wp1]))
        self.assertTrue(trig._mission_injection_halted)

        # Identical WaypointList after _auto_mission_completed stays completed until mission changes or exit AUTO
        trig._auto_mission_completed = True
        trig._waypoints_cb(SimpleNamespace(waypoints=[home_moved_wp, mission_wp1]))
        self.assertTrue(trig._auto_mission_completed)
        self.assertTrue(trig._mission_injection_halted)

        # Changing mission waypoints[1:] clears completion flag while AUTO+armed,
        # but keeps _mission_injection_halted latched until leaving AUTO or disarming.
        mission_wp2 = SimpleNamespace(command=16, x_lat=30.2, y_long=120.3, param1=0)
        new_wp_msg = SimpleNamespace(waypoints=[home_moved_wp, mission_wp2])
        trig._waypoints_cb(new_wp_msg)
        self.assertFalse(trig._auto_mission_completed)
        self.assertTrue(trig._mission_injection_halted)
        self.assertIsNone(trig._mission_injection_session_id)

        # Disarming clears _mission_injection_halted, and re-arming in AUTO restarts session.
        trig._state_cb(SimpleNamespace(connected=True, armed=False, mode='AUTO'))
        self.assertFalse(trig._mission_injection_halted)
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        self.assertIsNotNone(trig._mission_injection_session_id)

    def test_manual_override_owner_timeout_and_31011_stop_all(self):
        pump_mod, pump, trig_mod, trig, sent, _ = self._build_pump_and_trigger()

        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        session_id = trig._mission_injection_session_id
        self.assertTrue(pump.inject_pump_enabled)

        # Operator manually turns off injection pump -> override latched
        ok, msg, _ = pump._execute_control_action('injection_off', {'source': 'web'})
        self.assertTrue(ok, msg)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertTrue(pump._mission_injection_session['manual_override'])

        # Advance past _stop_cutoff tick before next control admission
        time.sleep(0.02)
        prepare_measurement(pump)
        pump._run_preflight = lambda *args, **kwargs: (True, 'ok')
        pump.automation_engine.start = lambda payload: True
        ok, msg, _ = pump._execute_control_action('automation_start', {
            'attempt_id': 'wp-manual-ov',
            'injection_session_id': session_id,
            'source': 'fcu',
            'sample_id': 7,
            'steps': [{'X': {'enable': 'E'}, 'Y': {'enable': 'D'}}],
            'loop_count': 1,
            'pid_mode': False,
            'injection_pump_policy': {'mode': 'automation', 'speed': 50},
        })
        if pump._preflight_thread and pump._preflight_thread.is_alive():
            pump._preflight_thread.join(1.0)
        self.assertTrue(ok, msg)
        self.assertFalse(pump.inject_pump_enabled)

        # Finish active attempt cleanly (releasing attempt lease via scoped cleanup) then test 5s injection heartbeat timeout -> PUMP:OFF
        pump.automation_engine.is_running = lambda: False
        pump._execute_control_action('automation_cleanup', {'attempt_id': 'wp-manual-ov'})
        pump._controller_fault = None
        trig._stop_mission_injection_session(reason='reset')
        trig._start_mission_injection_session(source='auto_mission')
        self.assertTrue(pump.inject_pump_enabled)
        pump._mission_injection_session['last_seen'] = time.monotonic() - 10.0
        sent.clear()
        pump._check_sampling_owner()
        self.assertIn('PUMP:OFF', sent)
        self.assertEqual(pump._controller_fault, 'owner_lost')
        self.assertFalse(pump.inject_pump_enabled)
        self.assertIsNone(pump._mission_injection_session)

        # Emergency manual_stop_all clears session and runs STOPALL
        pump._controller_fault = None
        time.sleep(0.02)
        trig._start_mission_injection_session(source='auto_mission')
        sent.clear()
        ok, msg, _ = pump._execute_control_action('manual_stop_all', {'source': '31011'})
        self.assertTrue(ok, msg)
        self.assertIn('STOPALL', sent)
        self.assertIsNone(pump._mission_injection_session)
        self.assertFalse(pump.inject_pump_enabled)

    def test_survey_stop_31016_preserves_injection_and_closes_web_window_both_orders(self):
        pump_mod, pump, trig_mod, trig, sent, fake_serial = self._build_pump_and_trigger()

        # Enter AUTO + armed -> start mission injection
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        session_id = trig._mission_injection_session_id
        self.assertTrue(pump.inject_pump_enabled)

        # Start continuous survey attempt owned by survey
        prepare_measurement(pump)
        running_flag = [False]
        pump.automation_engine.is_running = lambda: running_flag[0]

        def start_steppers():
            running_flag[0] = True
            return True

        def stop_steppers():
            running_flag[0] = False
            pump.send_command('PIDSTOP')
            pump.send_command('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0')
            return True

        pump.automation_engine.start = start_steppers
        pump.automation_engine.stop = stop_steppers
        with patch.object(pump_mod, 'load_zero_offsets', return_value={'X': 0.0}), \
                patch.object(pump_mod.AutomationPreflight, 'run', return_value=None):
            ok, msg, _ = pump._execute_control_action('automation_start', {
                'attempt_id': 'survey-31015-1',
                'injection_session_id': session_id,
                'source': 'survey',
                'steps': [{'X': {'enable': 'E'}, 'Y': {'enable': 'D'}}],
                'loop_count': 0,
                'pid_mode': False,
                'injection_pump_policy': {'mode': 'manual', 'speed': 60, 'stop_on_finish': False},
            })
            self.assertTrue(ok, msg)
            if pump._preflight_thread and pump._preflight_thread.is_alive():
                pump._preflight_thread.join(1.0)
        self.assertTrue(running_flag[0])
        trig._survey_active = True
        trig._survey_sample_active = True
        trig._survey_generation = 'gen-surv'
        trig._survey_owner_attempt_id = 'survey-31015-1'
        trig.is_sampling = True
        trig.current_sampling_context = {
            'source': 'survey',
            'attempt_id': 'survey-31015-1',
            'record_id': 'rec-survey-1',
            'timestamp_start': time.time(),
            'injection_session_id': session_id,
            'continuous_survey': True,
            'started': True,
        }
        trig._automation_status_cb(_ros_str(json.dumps({
            'running': True,
            'preflight_phase': 'complete',
            'status': 'running',
            'sampling_context': {'attempt_id': 'survey-31015-1', 'source': 'survey'},
        })))

        sent.clear()
        self.assertTrue(trig._stop_survey(reason='survey_stop'))
        self.assertIn('PIDSTOP', sent)
        self.assertIn('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0', sent)
        self.assertIn('PUMP:STATUS', sent)
        self.assertNotIn('PUMP:OFF', sent)
        self.assertNotIn('STOPALL', sent)
        self.assertNotIn('PUMP:SET:60', sent[-3:])
        self.assertTrue(fake_serial.pump_enabled)
        self.assertTrue(pump.inject_pump_enabled)
        self.assertIsNotNone(trig._mission_injection_session_id)
        self.assertFalse(trig._sampling_results[-1]['cleanup_failed'])
        self.assertEqual(trig._sampling_results[-1]['outcome'], 'succeeded')
        self.assertEqual(trig._sample_records[-1]['outcome'], 'succeeded')
        self.assertFalse(pump._cleanup_failed)

        # Verify WebConfigServer sample_window outcome=='succeeded' for BOTH topic orders
        if FLASK_AVAILABLE:
            for order in ('result_first', 'survey_stopped_first'):
                with tempfile.TemporaryDirectory() as tmp:
                    server = WebConfigServer(standalone=True)
                    server.data_manager = MissionDataManager(tmp)
                    server.sample_storage = SampleRecordingStorage(tmp)
                    server.current_position = {'wgs84': {'lat': 30.0, 'lng': 120.0}, 'received_at': time.time()}
                    server.latest_spectrometer_payload = {'absorbance': 0.2, 'baseline_set': True}

                    try:
                        server._trigger_status_cb(_ros_str('survey_started'))
                        server._trigger_status_cb(_ros_str('sampling_context:' + json.dumps({
                            'source': 'survey',
                            'attempt_id': 'survey-31015-1',
                        })))
                        server._trigger_status_cb(_ros_str('sampling_started'))
                        mission_id = server.data_manager.current_mission_data['mission_id']
                        result_payload = _ros_str(json.dumps({
                            'source': 'survey',
                            'attempt_id': 'survey-31015-1',
                            'outcome': 'succeeded',
                            'reason': 'survey_completed',
                        }))
                        if order == 'result_first':
                            server._sampling_result_cb(result_payload)
                            server._trigger_status_cb(_ros_str('sampling_stopped'))
                            server._trigger_status_cb(_ros_str('survey_stopped'))
                        else:
                            server._trigger_status_cb(_ros_str('survey_stopped'))
                            server._sampling_result_cb(result_payload)

                        mission = server.data_manager.get_mission(mission_id)
                        windows = server.sample_storage.list_windows(mission)
                        self.assertEqual(len(windows), 1, order)
                        self.assertEqual(windows[0]['state'], 'closed', order)
                        self.assertEqual(windows[0]['outcome'], 'succeeded', order)
                        self.assertIsNotNone(windows[0]['timestamp_end'], order)
                    finally:
                        server.sample_storage.close()

    def test_mission_complete_stops_both_auto_mission_injection_and_active_auto_survey(self):
        pump_mod, pump, trig_mod, trig, sent, fake_serial = self._build_pump_and_trigger()

        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        session_id = trig._mission_injection_session_id
        self.assertTrue(pump.inject_pump_enabled)

        prepare_measurement(pump)
        running_flag = [False]
        pump.automation_engine.is_running = lambda: running_flag[0]
        pump.automation_engine.start = lambda: (running_flag.__setitem__(0, True) or True)

        def stop_steppers():
            running_flag[0] = False
            pump.send_command('PIDSTOP')
            pump.send_command('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0')
            return True

        pump.automation_engine.stop = stop_steppers
        with patch.object(pump_mod, 'load_zero_offsets', return_value={'X': 0.0}), \
                patch.object(pump_mod.AutomationPreflight, 'run', return_value=None):
            ok, msg, _ = pump._execute_control_action('automation_start', {
                'attempt_id': 'survey-auto-end',
                'injection_session_id': session_id,
                'source': 'survey',
                'steps': [{'X': {'enable': 'E'}, 'Y': {'enable': 'D'}}],
                'loop_count': 0,
                'pid_mode': False,
                'injection_pump_policy': {'mode': 'manual', 'speed': 60, 'stop_on_finish': False},
            })
            self.assertTrue(ok, msg)
            if pump._preflight_thread and pump._preflight_thread.is_alive():
                pump._preflight_thread.join(1.0)
        self.assertTrue(running_flag[0])
        trig._survey_active = True
        trig._survey_sample_active = True
        trig._survey_generation = 'gen-auto-end'
        trig._survey_owner_attempt_id = 'survey-auto-end'
        trig.is_sampling = True
        trig.current_sampling_context = {
            'source': 'survey',
            'attempt_id': 'survey-auto-end',
            'record_id': 'rec-auto-end',
            'timestamp_start': time.time(),
            'injection_session_id': session_id,
            'continuous_survey': True,
            'started': True,
        }
        trig._automation_status_cb(_ros_str(json.dumps({
            'running': True,
            'preflight_phase': 'complete',
            'status': 'running',
            'sampling_context': {'attempt_id': 'survey-auto-end', 'source': 'survey'},
        })))

        sent.clear()
        trig._handle_auto_mission_complete()
        deadline = time.monotonic() + 1.5
        while (not trig._sampling_results or trig._survey_active or trig._mission_injection_session_id is not None or pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertFalse(trig._survey_active)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertFalse(fake_serial.pump_enabled)
        self.assertIn('PUMP:OFF', sent)
        self.assertEqual(trig._sampling_results[-1]['outcome'], 'succeeded')
        self.assertEqual(trig._sampling_results[-1]['reason'], 'mission_complete')

    def test_continuous_survey_uses_loop_count_zero_single_window_and_loop_index(self):
        pump_mod, pump, trig_mod, trig, sent, _ = self._build_pump_and_trigger()
        published_steps = []
        trig.steps_pub = SimpleNamespace(publish=lambda msg: published_steps.append(json.loads(msg.data)))
        trig.latest_spectrometer_payload = {'valid': True}
        trig._latest_global_position = {'lat': 30.1, 'lon': 120.2, 'received_at': time.time(), 'received_monotonic': time.monotonic()}
        trig._survey_active = True
        trig._survey_generation = 'gen-1'
        prepare_measurement(pump)
        started_payloads = []
        pump.automation_engine.start = lambda payload: (started_payloads.append(payload) or True)

        def _fake_prepare(payload, source='waypoint'):
            trig._prepared_automation_payload = payload

        def _fake_start():
            payload = dict(trig._prepared_automation_payload)
            published_steps.append(payload)
            return pump._execute_control_action('automation_start', {
                'attempt_id': 'survey-cont-1',
                'source': 'survey',
                'steps': [{'X': {'enable': 'E'}, 'Y': {'enable': 'D'}}],
                'loop_count': payload['loop_count'],
                'pid_mode': False,
                'injection_pump_policy': payload['injection_pump_policy'],
            })[0]

        trig._prepare_automation_steps = _fake_prepare
        trig._start_prepared_automation = _fake_start

        config = trig._get_default_config()
        config['sampling_sequence'] = {'steps': [{'X': {'enable': 'E'}, 'Y': {'enable': 'D'}}], 'loop_count': 1}
        trig._load_config = lambda: config
        result = trig._start_survey_sample_once(config, generation='gen-1', continuous=True)
        self.assertEqual(result, 'started')
        self.assertEqual(published_steps[0]['loop_count'], 0)
        self.assertFalse(published_steps[0]['injection_pump_policy']['stop_on_finish'])
        self.assertTrue(trig.current_sampling_context.get('continuous_survey'))

        # Verify loop_index attached via PumpControlNode._receive_current_spectro
        raw_published = []
        pump.spectro_raw_pub = SimpleNamespace(publish=lambda msg: raw_published.append(json.loads(msg.data)))
        pump.automation_engine.is_running = lambda: True
        pump.automation_engine._current_loop = 3
        pump._receive_current_spectro({'valid': True, 'voltage': 1.5, 'absorbance': 0.2, 'timestamp_ms': 42})
        self.assertEqual(raw_published[-1]['loop_index'], 3)
        # Verify loop_index attached via normalize_raw_frame
        frame = normalize_raw_frame({
            'received_at': 100.0,
            'timestamp_ms': 10.0,
            'voltage': 1.5,
            'valid': True,
            'loop_index': 3,
        })
        self.assertEqual(frame['loop_index'], 3)
        self.assertEqual(frame['received_at_ms'], 100000)
        self.assertIsInstance(frame['received_at_ms'], int)

    def test_b99_01_preserve_injection_releases_attempt_lease_without_false_owner_lost(self):
        _, pump, _, trig, sent, _ = self._build_pump_and_trigger()
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        session_id = trig._mission_injection_session_id
        self.assertTrue(pump.inject_pump_enabled)

        prepare_measurement(pump)
        running_flag = [True]
        pump.automation_engine.is_running = lambda: running_flag[0]
        pump.automation_engine.stop = lambda: (running_flag.__setitem__(0, False) or pump.send_command('PIDSTOP') or pump.send_command('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0') or True)
        trig.is_sampling = True
        ctx = {
            'source': 'fcu', 'waypoint_seq': 1, 'attempt_id': 'wp-lease',
            'injection_session_id': session_id, 'started': True,
        }
        trig.current_sampling_context = ctx
        pump.sampling_context = dict(ctx)
        pump._attempt_lease_active = True
        trig._handle_completion(True, 'finished', expected_context=ctx)

        self.assertFalse(pump._attempt_lease_active)
        self.assertEqual(pump.sampling_context.get('attempt_id'), 'wp-lease')
        # Simulate stale old attempt heartbeat (>5s) while mission injection session keeps renewing.
        pump._owner_last_seen = time.monotonic() - 10.0
        pump._owner_heartbeat_cb(_ros_str(json.dumps({
            'injection_session_id': session_id,
            'timestamp': time.time(),
        })))
        sent.clear()
        pump._check_sampling_owner()
        self.assertIsNone(pump._controller_fault)
        self.assertTrue(pump.inject_pump_enabled)
        self.assertNotIn('PUMP:OFF', sent)

    def test_b99_02_start_backoff_and_compensating_stop_when_halted_in_flight(self):
        _, pump, _, trig, _, _ = self._build_pump_and_trigger()
        calls = []
        entered = threading.Event()
        release = threading.Event()

        def scripted_call(action, payload=None):
            calls.append((action, dict(payload or {})))
            if action == 'mission_injection_start' and len(calls) == 1:
                return False, {}
            ok, _, res = pump._execute_control_action(action, payload or {})
            if action == 'mission_injection_start':
                entered.set()
                release.wait(2.0)
            return ok, res

        trig._call_control_transaction = scripted_call
        trig.mavros_state = SimpleNamespace(connected=True, armed=True, mode='AUTO')
        # Failed attempt sets backoff so repeated 1 Hz ticks do not spawn start storms.
        self.assertFalse(trig._start_mission_injection_session(source='auto_mission'))
        self.assertGreater(trig._mission_injection_retry_after, time.monotonic())
        before_count = len(calls)
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        time.sleep(0.05)
        self.assertEqual(len(calls), before_count)

        # Reset backoff and halt (31011) while start RPC is in flight -> compensating stop runs.
        trig._mission_injection_retry_after = 0.0
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self.assertTrue(entered.wait(1.0))
        trig._stop_sampling_sequence(expected_context=None, request_hold=False)
        release.set()
        deadline = time.monotonic() + 1.5
        while (trig._mission_injection_in_flight or pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn('mission_injection_stop', [c[0] for c in calls])
        self.assertFalse(pump.inject_pump_enabled)
        self.assertIsNone(trig._mission_injection_session_id)

    def test_b99_03_b99_04_deferred_stop_calibration_isolation_and_exit_auto_stops_survey(self):
        _, pump, _, trig, sent, fake_serial = self._build_pump_and_trigger()
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        session_id = trig._mission_injection_session_id

        # B-99-03a: mission_injection_stop during active automation defers stop & upgrades cleanup to STOPALL + PUMP:OFF.
        running_flag = [True]
        pump.automation_engine.is_running = lambda: running_flag[0]
        pump.automation_engine.stop = lambda: (running_flag.__setitem__(0, False) or True)
        ok, msg, _ = pump._execute_control_action('mission_injection_stop', {'session_id': session_id})
        self.assertTrue(ok, msg)
        self.assertTrue(pump._pending_injection_stop)
        self.assertTrue(pump.inject_pump_enabled)
        sent.clear()
        running_flag[0] = False
        pump._on_automation_status('finished')
        self.assertFalse(pump._pending_injection_stop)
        self.assertIn('STOPALL', sent)
        self.assertIn('PUMP:OFF', sent)
        self.assertFalse(pump.inject_pump_enabled)

        # B-99-04: _confirm_injection_pump_stopped during active calibration must NOT abort calibration or set _action_cancel.
        trig._stop_mission_injection_session(reason='reset')
        trig.mavros_state = SimpleNamespace(connected=True, armed=True, mode='AUTO')
        trig._mission_injection_retry_after = 0.0
        self.assertTrue(trig._start_mission_injection_session(source='auto_mission'))
        self.assertTrue(pump.inject_pump_enabled)
        token = pump._action_cancel
        pump._calibration = {'active': True, 'attempt_id': 'cal-1'}
        sent.clear()
        ok, msg, _ = pump._execute_control_action('mission_injection_stop', {'session_id': trig._mission_injection_session_id})
        self.assertTrue(ok, msg)
        self.assertIn('PUMP:OFF', sent)
        self.assertNotIn('STOPALL', sent)
        self.assertFalse(token.is_set())
        self.assertFalse(pump._stop_requested)
        self.assertTrue(pump._calibration['active'])
        self.assertFalse(fake_serial.pump_enabled)
        pump._calibration = {'active': False}

        # B-99-03b: leaving AUTO stops BOTH AUTO-started survey and mission injection serially.
        trig._stop_mission_injection_session(reason='reset')
        trig.mavros_state = SimpleNamespace(connected=True, armed=True, mode='AUTO')
        trig._mission_injection_retry_after = 0.0
        self.assertTrue(trig._start_mission_injection_session(source='auto_mission'))
        self.assertTrue(pump.inject_pump_enabled)
        trig._survey_active = True
        trig._survey_started_in_auto = True
        trig._survey_generation = 'gen-leave-auto'
        trig.is_sampling = True
        trig.current_sampling_context = {
            'source': 'survey', 'attempt_id': 'surv-leave', 'started': True,
            'measurement_started': True, 'timestamp_start': time.time(),
        }
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='HOLD'))
        deadline = time.monotonic() + 1.5
        while (trig._survey_active or trig._mission_injection_session_id is not None or pump.inject_pump_enabled) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(trig._survey_active)
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertFalse(pump.inject_pump_enabled)

    def test_b99_06_preflight_cancel_before_measurement_started_is_cancelled(self):
        _, _, _, trig, _, _ = self._build_pump_and_trigger()
        trig.mavros_state = SimpleNamespace(connected=True, armed=True, mode='AUTO')
        for stop_fn, stop_reason in (
            (lambda: trig._stop_survey(reason='survey_stop'), 'survey_stop'),
            (lambda: trig._stop_survey(reason='mission_complete'), 'mission_complete'),
        ):
            trig._survey_active = True
            trig._survey_started_in_auto = True
            trig._survey_generation = 'gen-preflight-' + stop_reason
            trig.is_sampling = True
            trig.current_sampling_context = {
                'source': 'survey',
                'attempt_id': 'attempt-' + stop_reason,
                'record_id': 'rec-' + stop_reason,
                'timestamp_start': time.time(),
                'continuous_survey': True,
                'started': True,
                'measurement_started': False,
            }
            self.assertTrue(stop_fn())
            self.assertEqual(trig._sampling_results[-1]['outcome'], 'cancelled')

    def test_m99_01_02_03_and_b99_09_contracts(self):
        # M-99-02: PUMP:STATUS without SPD= must return False.
        self.assertFalse(AutomationPreflight._pump_status_matches('PUMP_STATUS:ON', 60))
        self.assertTrue(AutomationPreflight._pump_status_matches('PUMP_STATUS:ON,SPD=60', 60))

        # B-99-09: mapping profile and launch expose survey_continuous_mode.
        profile = normalize_mapping_profile_config({'survey_continuous_mode': False})
        self.assertFalse(profile['survey_continuous_mode'])
        launch_text = (Path(__file__).resolve().parents[1] / 'launch' / 'usv_bringup.launch').read_text(encoding='utf-8')
        self.assertIn('survey_continuous_mode', launch_text)

        # M-99-01: injection_off during active automation must not resurrect a concurrently cleared session.
        _, pump, _, trig, _, _ = self._build_pump_and_trigger()
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        self._wait_injection_started(trig, pump)
        running_flag = [True]
        pump.automation_engine.is_running = lambda: running_flag[0]
        pump._mission_injection_session_gen += 1

        def stop_and_bump_gen():
            running_flag[0] = False
            pump._clear_mission_injection_session_locked()
            pump._mission_injection_session_gen += 1
            return pump_mod.TriggerResponse(success=True, message='stopped')

        pump_mod = __import__(pump.__class__.__module__)
        with patch.object(pump, '_auto_stop_callback', side_effect=lambda req, **kw: stop_and_bump_gen()):
            ok, _, _ = pump._execute_control_action('injection_off', {})
        self.assertTrue(ok)
        self.assertIsNone(pump._mission_injection_session)

        # M-99-03: bridge MISSION_CURRENT (state=5 complete -> state=3/seq rewind restart -> clears _auto_mission_completed).
        bridge_mod = _load_compat_script('mission_inj_bridge_mc', 'scripts/usv_mavlink_router_bridge.py')
        bridge = bridge_mod.USVMavlinkRouterBridge.__new__(bridge_mod.USVMavlinkRouterBridge)
        bridge._sys_id = 1
        bridge._lock = threading.Lock()
        bridge._diag_pub_errors = 0
        published = []
        bridge._fcu_sampling_pub = SimpleNamespace(publish=lambda msg: published.append(json.loads(msg.data)))
        mc_complete = SimpleNamespace(
            get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1,
            mission_state=5, seq=3,
        )
        mc_restart = SimpleNamespace(
            get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1,
            mission_state=3, seq=0,
        )
        queue = [mc_complete, mc_restart, None]
        bridge._conn = SimpleNamespace(recv_match=lambda blocking=False: queue.pop(0) if queue else None)
        bridge._receive_mavlink_messages()
        self.assertEqual([e['action'] for e in published], ['mission_complete', 'mission_restarted'])
        trig._auto_mission_completed = True
        trig._fcu_sampling_cb(_ros_str(json.dumps(published[1])))
        self.assertFalse(trig._auto_mission_completed)


@unittest.skipUnless(FLASK_AVAILABLE, "Flask is not installed")
class UnderwayPrerollTrackAndArchiveTests(unittest.TestCase):
    def test_preroll_untruncated_gnss_track_csv_and_zip_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = WebConfigServer(standalone=True)
            server.data_manager = MissionDataManager(tmp)
            server.sample_storage = SampleRecordingStorage(tmp)

            now = time.time()
            # Push 5 preroll points within the 10-min pre-roll window and 1 ancient point (>700s old)
            server._record_gnss_track_point({
                'wgs84_lat': 29.0, 'wgs84_lng': 119.0,
                'received_at': now - 750.0, 'position_source': 'real',
            }, valid=True)
            for idx in range(5):
                server._record_gnss_track_point({
                    'wgs84_lat': 30.0 + idx * 0.0001, 'wgs84_lng': 120.0 + idx * 0.0001,
                    'received_at': now - 30.0 + idx * 2.0, 'position_source': 'real',
                }, valid=True)

            server.current_position = {'wgs84': {'lat': 30.001, 'lng': 120.001, 'alt': 2.0}, 'received_at': now}
            server.latest_spectrometer_payload = {'absorbance': 0.25, 'baseline_set': True}
            server._trigger_status_cb(_ros_str('sampling_started'))
            mission_id = server.data_manager.current_mission_data['mission_id']

            # Append 1250 track points during mission (> MAX_LIVE_TRACK_POINTS=1000)
            for idx in range(1250):
                server._record_gnss_track_point({
                    'wgs84_lat': 30.001 + idx * 0.00001, 'wgs84_lng': 120.001 + idx * 0.00001,
                    'received_at': now + 0.1 * idx, 'position_source': 'real',
                }, valid=True)

            # Simulate GPS loss marker
            server._gps_diagnostics_cb(_ros_str(json.dumps({'records': {'gps': {'healthy': False}}})))

            # Emit raw frames including out-of-order received_at_ms to test monotonic clamping + loop_index
            for idx, rec_ms in enumerate([1000.0, 999.0, 1020.0]):
                server._spectrometer_raw_cb(_ros_str(json.dumps({
                    'received_at': (now + idx * 0.01),
                    'received_at_ms': rec_ms,
                    'timestamp_ms': idx * 10,
                    'voltage': 1.2 + idx * 0.1,
                    'valid': True,
                    'loop_index': idx + 1,
                })))
            server._trigger_status_cb(_ros_str('sampling_stopped'))

            stored_points = list(server.sample_storage.iter_track_points(mission_id))
            # 5 valid preroll + 1250 live (no truncation at 1000; old >700s excluded from preroll flush)
            self.assertGreaterEqual(len(stored_points), 1255)
            prerolls = [pt for pt in stored_points if pt.get('preroll')]
            self.assertEqual(len(prerolls), 5)

            client = server.app.test_client()
            track_resp = client.get('/api/data/mission/%s/track.csv' % mission_id)
            self.assertEqual(track_resp.status_code, 200)
            track_rows = list(csv.DictReader(io.StringIO(track_resp.get_data(as_text=True))))
            self.assertEqual(len(track_rows), len(stored_points))

            raw_resp = client.get('/api/data/mission/%s/raw.csv' % mission_id)
            raw_rows = list(csv.DictReader(io.StringIO(raw_resp.get_data(as_text=True))))
            self.assertEqual([r['loop_index'] for r in raw_rows], ['1', '2', '3'])
            rec_vals = [float(r['received_at_ms']) for r in raw_rows]
            self.assertEqual(rec_vals, [1000.0, 1000.0, 1020.0])

            archive_resp = client.get('/api/data/mission/%s/archive' % mission_id)
            self.assertEqual(archive_resp.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(archive_resp.data)) as zf:
                root = 'mission_%s' % mission_id
                names = set(zf.namelist())
                self.assertIn(root + '/raw.csv', names)
                self.assertIn(root + '/track.csv', names)
                self.assertIn(root + '/raw/gnss_track.jsonl', names)

    def test_b99_07_08_m99_05_06_ntp_jump_track_fallback_invalid_gps_and_lab_real(self):
        # B-99-07 + N-99-01: backward NTP wall-clock jump keeps integer monotonic received_at_ms across raw & track.
        with tempfile.TemporaryDirectory() as tmp:
            storage = SampleRecordingStorage(tmp)
            try:
                win_dict = storage.start_window({'mission_id': 'm-ntp'}, {'sample_id': 'w-1'})
                storage.append_raw_frame(win_dict, {
                    'received_at': 1000.0, 'monotonic_ms': 10_000.0, 'voltage': 1.1, 'valid': True, 'loop_index': 1,
                })
                # Simulated -200s NTP step backward while monotonic_ms moved +2500ms forward.
                storage.append_track_point('m-ntp', {
                    'received_at': 800.0, 'monotonic_ms': 12_500.0,
                    'wgs84_lat': 30.1, 'wgs84_lng': 120.2, 'valid': True, 'position_source': 'real',
                })
                raw_row = next(storage.iter_raw_frames('m-ntp', 'w-1'))
                track_row = next(storage.iter_track_points('m-ntp'))
                self.assertIsInstance(raw_row['received_at_ms'], int)
                self.assertIsInstance(track_row['received_at_ms'], int)
                self.assertEqual(track_row['received_at_ms'] - raw_row['received_at_ms'], 2500)
            finally:
                storage.close()

        # B-99-07 + B-99-08 + M-99-07 + M-99-05 + M-99-06 via WebConfigServer
        with tempfile.TemporaryDirectory() as tmp:
            server = WebConfigServer(standalone=True)
            server.data_manager = MissionDataManager(tmp)
            server.sample_storage = SampleRecordingStorage(tmp)
            try:
                # M-99-07: out-of-range coordinates invalidate track point record.
                oob = server._normalize_track_point_record({'wgs84_lat': 95.0, 'wgs84_lng': 120.0, 'received_at': 100.0})
                self.assertFalse(oob['valid'])
                self.assertIsNone(oob['wgs84_lat'])

                # M-99-05: _gps_cb with status=-1 records gps_lost without touching live_track_points.
                from gps_fixtures import gps_evidence, gps_message
                server._gps_evidence = gps_evidence()
                clock = SimpleNamespace(Time=SimpleNamespace(now=lambda: SimpleNamespace(to_sec=time.time)))
                with patch('scripts.web_config_server.rospy', clock):
                    server._gps_cb(gps_message(lat=30.123, lon=120.456, status=0))
                    live_before = len(server.live_track_points)
                    server._trigger_status_cb(_ros_str('sampling_started'))
                    mid = server.data_manager.current_mission_data['mission_id']
                    server._gps_cb(gps_message(lat=30.123, lon=120.456, status=-1))
                self.assertEqual(len(server.live_track_points), live_before)
                pts = list(server.sample_storage.iter_track_points(mid))
                self.assertTrue(any(p.get('valid') is False and p.get('position_source') == 'gps_lost' for p in pts))
                server._trigger_status_cb(_ros_str('sampling_stopped'))

                # B-99-08: _iter_mission_track_csv_chunks falls back to mission['track_points'] when jsonl absent.
                mission_fb = {
                    'mission_id': 'm-fallback',
                    'track_points': [{'wgs84': {'lat': 30.2, 'lng': 120.3}, 'received_at': 123.0, 'received_at_ms': 123000}],
                }
                csv_text = ''.join(server._iter_mission_track_csv_chunks(mission_fb))
                rows = list(csv.DictReader(io.StringIO(csv_text)))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['received_at_ms'], '123000')
            finally:
                server.sample_storage.close()

    def test_cross_audit_phase3_fixes_and_regressions(self):
        # 1. DO_JUMP (seq rewind in state=3) does NOT emit mission_restarted; reconnect resets flags; STATUSTEXT settles >=2s.
        bridge_mod = _load_compat_script('mission_inj_bridge_p3', 'scripts/usv_mavlink_router_bridge.py')
        bridge = object.__new__(bridge_mod.USVMavlinkRouterBridge)
        bridge._sys_id = 1
        bridge._comp_id = 191
        bridge._router_url = 'tcp:127.0.0.1:5760'
        bridge._heartbeat_interval = 1.0
        bridge._last_heartbeat = time.monotonic()
        bridge._diag_last_report = time.monotonic()
        bridge._boot_monotonic = time.monotonic()
        bridge._router_connected_at = time.monotonic()
        bridge._last_reconnect_attempt = 0.0
        bridge._fcu_probe = None
        bridge._last_fcu_roundtrip_at = None
        bridge._fcu_seen = False
        bridge._mission_state_complete = False
        bridge._last_mission_seq = None
        bridge._last_mission_state = None
        bridge._last_mission_complete_statustext_at = None
        bridge._ros_radio = None
        bridge._transport = None
        bridge._state_read_count = 0
        bridge._diag_pub_errors = 0
        bridge._lock = threading.Lock()
        bridge._gps_cache = SimpleNamespace(ingest=lambda m: None, records={})
        bridge._publish_diagnostics = lambda: None
        bridge._request_fcu_probe = lambda now: None
        published = []
        bridge._publish_fcu_command = lambda action, params, label: published.append(action)

        mono_clock = [100.0]
        batch1 = [
            # Active mission DO_JUMP: seq 5 -> seq 2 in state 3 must NOT emit mission_restarted
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=5, mission_state=3),
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=2, mission_state=3),
            # Completion state=5 -> active state=3 emits mission_complete then mission_restarted
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=2, mission_state=5),
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=0, mission_state=3),
            # STATUSTEXT Mission Complete followed immediately (<2s) by state=3 stays latched
            SimpleNamespace(get_type=lambda: 'STATUSTEXT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, text='Mission Complete'),
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=3, mission_state=3),
        ]
        batch2 = [
            SimpleNamespace(get_type=lambda: 'MISSION_CURRENT', get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, seq=0, mission_state=3),
        ]
        queue = list(batch1)

        def next_msg(**kw):
            return queue.pop(0) if queue else None

        bridge._conn = SimpleNamespace(recv_match=next_msg)
        with patch.object(bridge_mod.time, 'monotonic', side_effect=lambda: mono_clock[0]):
            bridge._receive_mavlink_messages()
            mono_clock[0] = 102.5
            queue.extend(batch2)
            bridge._receive_mavlink_messages()
        self.assertEqual(published, ['mission_complete', 'mission_restarted', 'mission_complete', 'mission_restarted'])

        # 2. AutomationPreflight keep_running_check=False cancels keep_running optimization and sends PUMP:OFF.
        sent_cmds = []

        def fake_send(cmd, before_send=None):
            if before_send:
                before_send()
            sent_cmds.append(cmd)
            if cmd == 'PIDQUERY':
                preflight.notify_text('PIDPARAM:1,1,1,1,6')
            elif cmd == 'PUMP:OFF':
                preflight.notify_text('PUMP_OK:OFF')
            elif cmd.startswith('PUMP:SET:'):
                preflight.notify_text('PUMP_OK:SET=%s,ON' % cmd.split(':')[2])
            return True

        preflight = AutomationPreflight(
            fake_send,
            lambda req=True: None,
            lambda axes, require_health=False: {},
            lambda: None,
        )
        preflight.run([], {}, {'oil_axis': None, 'separation_turns': 0.0, 'separation_rpm': 5.0}, 0.1, (60, 0.0, True, 1.0), keep_running_check=lambda: False)
        self.assertIn('PUMP:OFF', sent_cmds)

        # 3. _automation_status_cb syncs cleared mission_injection_session_id & latches halt on operator_stop;
        # _fcu_cancellation_reason reports fcu_disarmed; continuous gate skips distance/speed;
        # _stop_survey_locked emits terminal when was_sampling=False.
        pump_mod, pump, trig_mod, trig, _, _ = MissionContinuousInjectionTests._build_pump_and_trigger(self)
        trig._mission_injection_session_id = 'sess-active'
        trig._mission_injection_source = 'auto_mission'
        trig._mission_injection_in_flight = False
        trig._automation_status_cb(_ros_str(json.dumps({
            'status': 'stopped', 'terminal_reason': 'operator_stop', 'mission_injection_session_id': None,
        })))
        self.assertIsNone(trig._mission_injection_session_id)
        self.assertTrue(trig._mission_injection_halted)

        trig.mavros_state = SimpleNamespace(connected=True, armed=False, mode='AUTO')
        trig._state_received_at = time.monotonic()
        self.assertEqual(trig._fcu_cancellation_reason(), 'fcu_disarmed')

        trig._last_survey_sample_position = {'lat': 30.0, 'lon': 120.0}
        trig.last_linear_speed = 0.0
        trig.latest_spectrometer_payload = {'valid': True, 'received_at': time.monotonic()}
        ok_non_cont, reason_non_cont = trig._survey_gate_status(
            {'mapping_profile': {'survey_min_speed_mps': 0.5, 'survey_min_distance_m': 10.0, 'survey_require_valid_spectrometer': True}},
            continuous=False,
        )
        self.assertFalse(ok_non_cont)
        self.assertEqual(reason_non_cont, 'speed_too_low')
        ok_cont, _ = trig._survey_gate_status(
            {'mapping_profile': {'survey_min_speed_mps': 0.5, 'survey_min_distance_m': 10.0, 'survey_require_valid_spectrometer': True}},
            continuous=True,
        )
        self.assertTrue(ok_cont)

        trig._survey_active = True
        trig.is_sampling = False
        trig._survey_owner_attempt_id = 'att-survey-gap'
        trig._survey_request = {'command': 31015, 'session': 1, 'request': 2, 'sender_system': 255, 'sender_component': 190}
        emitted_results = []
        trig._publish_sampling_result = lambda ctx, outcome, rsn: emitted_results.append((ctx.get('attempt_id'), outcome, rsn))
        trig._cleanup_sampling_attempt = lambda ctx, rsn, preserve_injection=False: (True, False)
        trig._stop_survey_locked(reason='mission_complete')
        self.assertEqual(emitted_results, [('att-survey-gap', 'succeeded', 'mission_complete')])
        self.assertIsNone(trig._last_survey_sample_position)

        # 4. PumpControlNode: speed fallback 60, owner_lost session clear, mission_injection_session_id in status,
        # keep_running_check validity.
        pump.inject_pump_speed = 0
        pump.sampling_context = {'attempt_id': 'att-1'}
        pump._owner_last_seen = time.monotonic() - 10.0
        pump._attempt_lease_active = True
        ok_start, _, status_start = pump._execute_control_action('mission_injection_start', {'session_id': 's60'})
        self.assertTrue(ok_start)
        self.assertEqual(pump._mission_injection_session['speed'], 60)
        self.assertEqual(status_start['mission_injection_session_id'], 's60')
        self.assertTrue(pump._is_mission_injection_keep_running_valid('s60', pump._mission_injection_session_gen))

        pub_status = []
        pump._last_automation_status_at = 0.0
        pump.automation_status_pub = SimpleNamespace(publish=lambda m: pub_status.append(json.loads(m.data)))
        pump._publish_automation_status('running')
        self.assertEqual(pub_status[-1]['mission_injection_session_id'], 's60')

        pump._execute_control_action = lambda act, pl: (True, 'ok', {})
        pump._check_sampling_owner()
        self.assertIsNone(pump._mission_injection_session)
        self.assertFalse(pump._is_mission_injection_keep_running_valid('s60'))

        # 5. Closed window guard, WebConfigServer NTP jump via _spectrometer_raw_cb + _gps_cb,
        # legacy gps_valid normalization, and Settings.tsx survey_continuous_mode.
        with tempfile.TemporaryDirectory() as tmp:
            storage = SampleRecordingStorage(tmp)
            win = storage.start_window({'mission_id': 'm-closed'}, {'sample_id': 'w-closed'})
            storage.close_window({'mission_id': 'm-closed', 'sample_windows': [win]}, win)
            with self.assertRaises(ValueError):
                storage.append_raw_frame(win, {'voltage': 1.0, 'valid': True})
            storage.close()

        with tempfile.TemporaryDirectory() as tmp:
            server = WebConfigServer(standalone=True)
            server.data_manager = MissionDataManager(tmp)
            server.sample_storage = SampleRecordingStorage(tmp)
            try:
                from gps_fixtures import gps_evidence, gps_message
                server._gps_evidence = gps_evidence()
                legacy_lost = server._normalize_track_point_record({'gps_valid': False, 'wgs84_lat': 30.0, 'wgs84_lng': 120.0, 'received_at': 100.0})
                self.assertFalse(legacy_lost['valid'])

                t_mono = [10.0]
                t_wall = [1000.0]
                with patch('scripts.web_config_server.time.monotonic', side_effect=lambda: t_mono[0]), \
                     patch('scripts.web_config_server.time.time', side_effect=lambda: t_wall[0]), \
                     patch('scripts.web_config_server.rospy', SimpleNamespace(
                         Time=SimpleNamespace(now=lambda: SimpleNamespace(to_sec=lambda: t_wall[0])),
                         loginfo=lambda *a, **kw: None, logwarn=lambda *a, **kw: None,
                         get_param=lambda *a, **kw: a[1] if len(a) > 1 else None,
                     )):
                    server._trigger_status_cb(_ros_str('sampling_started'))
                    mid = server.data_manager.current_mission_data['mission_id']
                    server._spectrometer_raw_cb(_ros_str(json.dumps({
                        'received_at': t_wall[0], 'monotonic_ms': t_mono[0] * 1000.0 + 500.0,
                        'voltage': 1.5, 'valid': True, 'loop_index': 1,
                    })))
                    t_mono[0] = 12.0
                    t_wall[0] = 700.0
                    server._gps_cb(gps_message(lat=30.2, lon=120.3, status=0))
                    raw_frames = list(server.sample_storage.iter_raw_frames(mid, server.current_sample_window['sample_id']))
                    track_pts = list(server.sample_storage.iter_track_points(mid))
                    self.assertEqual(track_pts[-1]['received_at_ms'] - raw_frames[-1]['received_at_ms'], 1500)
                    server._trigger_status_cb(_ros_str('sampling_stopped'))
            finally:
                server.sample_storage.close()

        settings_tsx = (Path(__file__).resolve().parents[1] / 'frontend' / 'src' / 'pages' / 'Settings.tsx').read_text(encoding='utf-8')
        self.assertIn('survey_continuous_mode', settings_tsx)
        self.assertIn('survey_reaction_lag_s', settings_tsx)


class SurveyGracefulDrainTests(unittest.TestCase):
    def _build_real_engine_pair(self):
        pump_mod, pump, trig_mod, trig, sent, fake_serial = MissionContinuousInjectionTests._build_pump_and_trigger(self)
        # Restore real AutomationEngine step hooks (wait quickly in test)
        step_events = []
        pump.automation_engine.on_step_command = pump._send_automation_step

        def fast_step_wait(step):
            step_events.append(step.get('name'))
            time.sleep(0.06)
            return pump.automation_engine.is_running()

        pump.automation_engine.on_step_wait = fast_step_wait
        pump._real_measurement_ready = lambda allow_recovery=False: True
        pump._latest_spectro_received_at = time.monotonic()

        # Wire pump automation_status_pub -> trig._automation_status_cb
        pump.automation_status_pub = SimpleNamespace(
            publish=lambda msg: trig._automation_status_cb(msg)
        )
        # Keep owner heartbeat alive automatically when engine checks it
        orig_owner_pub = trig.owner_pub
        trig.owner_pub = SimpleNamespace(
            publish=lambda msg: (
                pump._owner_heartbeat_cb(msg),
                orig_owner_pub.publish(msg),
            )
        )

        # Configure real steps + oil_axis + reaction lag
        config = trig._get_default_config()
        config['pump_settings'] = {
            'pid_mode': False,
            'pid_precision': 0.1,
            'default_speed': 60,
            'preflight': {'oil_axis': 'A', 'separation_turns': 0.0, 'separation_rpm': 5.0},
            'injection_pump_policy': {'mode': 'manual', 'lead_time_s': 0.0, 'stop_on_finish': True},
        }
        config['sampling_sequence'] = {
            'loop_count': 0,
            'steps': [
                {'name': 'step1', 'X': {'enable': 'E', 'direction': 'F', 'speed': '60', 'angle': '10'}, 'interval': 30},
                {'name': 'step2', 'Y': {'enable': 'E', 'direction': 'F', 'speed': '60', 'angle': '10'}, 'interval': 30},
            ],
        }
        config['mapping_profile'] = {
            'survey_continuous_mode': True,
            'survey_reaction_lag_s': 0.15,
            'survey_tail_flush_margin_s': 0.10,
            'survey_tail_flush_rpm': 8.0,
        }
        trig._load_config = lambda: config
        return pump_mod, pump, trig_mod, trig, sent, fake_serial, step_events, config

    def _start_real_survey(self, pump_mod, pump, trig, config):
        # Start in AUTO + armed with mission injection active
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        MissionContinuousInjectionTests._wait_injection_started(self, trig, pump)

        pump.automation_engine.is_running()
        trig._survey_active = True
        trig._survey_sample_active = True
        trig._survey_generation = 'gen-real'
        trig._survey_started_in_auto = True
        trig._survey_entered_auto = True
        trig._survey_draining = False
        trig._survey_drain_reason = None
        ctx = {
            'source': 'survey',
            'attempt_id': 'survey-drain-1',
            'record_id': 'rec-drain-1',
            'timestamp_start': time.time(),
            'injection_session_id': trig._mission_injection_session_id,
            'continuous_survey': True,
            'started': True,
            'measurement_started': True,
        }
        trig.is_sampling = True
        trig.current_sampling_context = ctx
        trig._survey_owner_attempt_id = ctx['attempt_id']

        with patch.object(pump_mod, 'load_zero_offsets', return_value={'X': 0.0, 'Y': 0.0}), \
                patch.object(pump_mod.AutomationPreflight, 'run', return_value=None):
            ok, msg, _ = pump._execute_control_action('automation_start', {
                'attempt_id': ctx['attempt_id'],
                'injection_session_id': trig._mission_injection_session_id,
                'source': 'survey',
                'steps': config['sampling_sequence']['steps'],
                'loop_count': 0,
                'pid_mode': False,
                'preflight': config['pump_settings']['preflight'],
                'injection_pump_policy': {'mode': 'manual', 'speed': 60, 'stop_on_finish': False},
            })
            self.assertTrue(ok, msg)
            if pump._preflight_thread and pump._preflight_thread.is_alive():
                pump._preflight_thread.join(1.0)
        return ctx

    def test_late_completion_and_loiter_fallback_do_not_override_new_owner_or_manual_mode(self):
        _, _, _, trig, _, _, _, _ = self._build_real_engine_pair()
        trig._survey_active = True
        trig._survey_generation = 'new'
        trig.set_mode_client = object()
        calls = []
        trig.mavros_state = SimpleNamespace(connected=True, armed=True, mode='AUTO')
        def takeover(mode):
            calls.append(mode)
            trig.mavros_state.mode = 'MANUAL'
            return False
        trig.set_mode = takeover
        self.assertFalse(trig._stop_survey_locked('mission_complete', expected_generation='old'))
        self.assertTrue(trig._survey_active)
        self.assertFalse(trig._request_survey_loiter('old'))
        self.assertFalse(trig._request_survey_loiter('new'))
        self.assertEqual(calls, ['LOITER'])

    def test_survey_stop_31016_drains_current_loop_switches_loiter_and_flushes_oil(self):
        pump_mod, pump, trig_mod, trig, sent, fake_serial, step_events, config = self._build_real_engine_pair()
        mode_requests = []
        trig.set_mode_client = object()
        trig.set_mode = lambda m: (mode_requests.append(m), trig._state_cb(SimpleNamespace(connected=True, armed=True, mode=m)), True)[-1]

        self._start_real_survey(pump_mod, pump, trig, config)
        # Wait until step1 is running in loop 1
        deadline = time.monotonic() + 1.0
        while not step_events and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(step_events)

        # 31016 returns immediately without blocking on loop or oil flush
        t0 = time.monotonic()
        self.assertTrue(trig._stop_survey(reason='survey_stop'))
        self.assertLess(time.monotonic() - t0, 0.25)
        self.assertTrue(trig._survey_draining)
        self.assertTrue(trig._survey_active)
        self.assertTrue(trig.is_sampling)
        self.assertEqual(trig._sampling_results, [])

        # LOITER was requested asynchronously, and switching to LOITER did NOT kill the drain
        deadline = time.monotonic() + 1.0
        while not mode_requests and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(mode_requests, ['LOITER'])
        self.assertTrue(trig._survey_draining)
        self.assertTrue(pump.inject_pump_enabled)

        # Wait for full graceful drain completion (step2 finishes + oil flush 0.25s + cleanup)
        deadline = time.monotonic() + 3.0
        while (trig._survey_active or not trig._sampling_results) and time.monotonic() < deadline:
            pump._owner_last_seen = time.monotonic()
            time.sleep(0.02)

        self.assertFalse(trig._survey_active)
        self.assertFalse(trig._survey_draining)
        self.assertFalse(trig.is_sampling)
        self.assertIn('step2', step_events)
        self.assertIn('AEFV8JG', sent)
        self.assertIn('PUMP:OFF', sent)
        self.assertFalse(fake_serial.pump_enabled)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertEqual(trig._sampling_results[-1]['outcome'], 'succeeded')
        self.assertEqual(trig._sampling_results[-1]['reason'], 'survey_completed')
        self.assertEqual(trig._sample_records[-1]['outcome'], 'succeeded')
        # Ensure PUMP:OFF was sent before AEFV8JG and STOPALL after AEFV8JG
        idx_pump_off = sent.index('PUMP:OFF')
        idx_flush = sent.index('AEFV8JG')
        self.assertLess(idx_pump_off, idx_flush)
        self.assertIn('STOPALL', sent[idx_flush + 1:])

    def test_mission_complete_from_hold_then_auto_drains_and_reuses_separation_rpm(self):
        pump_mod, pump, trig_mod, trig, sent, fake_serial, step_events, config = self._build_real_engine_pair()
        mode_requests = []
        trig.set_mode_client = object()
        def switch(mode):
            mode_requests.append(mode)
            trig._state_cb(SimpleNamespace(connected=True, armed=True, mode=mode))
            return True
        trig.set_mode = switch
        progress = []
        trig._emit_request_event = lambda ctx, phase, *args, **data: progress.append(data) if phase == 'progress' else None
        config['mapping_profile']['survey_tail_flush_rpm'] = 0.0  # fallback to separation_rpm=5.0

        # Start survey in HOLD first (pre-AUTO preflight workflow), then enter AUTO
        trig._state_cb(SimpleNamespace(connected=True, armed=False, mode='HOLD'))
        trig._survey_active = True
        trig._survey_sample_active = True
        trig._survey_generation = 'gen-hold-first'
        trig._survey_started_in_auto = False
        trig._survey_entered_auto = False

        # Transition to AUTO + armed -> _survey_entered_auto must flip True and start auto_mission injection
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        MissionContinuousInjectionTests._wait_injection_started(self, trig, pump)
        self.assertTrue(trig._survey_entered_auto)

        ctx = {
            'source': 'survey',
            'attempt_id': 'survey-hold-auto',
            'record_id': 'rec-hold-auto',
            'timestamp_start': time.time(),
            'injection_session_id': trig._mission_injection_session_id,
            'continuous_survey': True,
            'started': True,
            'measurement_started': True,
        }
        trig.is_sampling = True
        trig.current_sampling_context = ctx
        trig._survey_owner_attempt_id = ctx['attempt_id']

        with patch.object(pump_mod, 'load_zero_offsets', return_value={'X': 0.0, 'Y': 0.0}), \
                patch.object(pump_mod.AutomationPreflight, 'run', return_value=None):
            ok, msg, _ = pump._execute_control_action('automation_start', {
                'attempt_id': ctx['attempt_id'],
                'injection_session_id': trig._mission_injection_session_id,
                'source': 'survey',
                'steps': config['sampling_sequence']['steps'],
                'loop_count': 0,
                'pid_mode': False,
                'preflight': config['pump_settings']['preflight'],
                'injection_pump_policy': {'mode': 'manual', 'speed': 60, 'stop_on_finish': False},
            })
            self.assertTrue(ok, msg)
            if pump._preflight_thread and pump._preflight_thread.is_alive():
                pump._preflight_thread.join(1.0)

        deadline = time.monotonic() + 1.0
        while not step_events and time.monotonic() < deadline:
            time.sleep(0.01)

        trig._handle_auto_mission_complete()
        deadline = time.monotonic() + 1.0
        while not trig._survey_draining and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(trig._survey_draining)
        # During stage 1 (draining_loop), injection pump stays running
        self.assertTrue(pump.inject_pump_enabled)

        deadline = time.monotonic() + 3.0
        while (trig._survey_active or not trig._sampling_results) and time.monotonic() < deadline:
            pump._owner_last_seen = time.monotonic()
            time.sleep(0.02)

        self.assertFalse(trig._survey_active)
        self.assertFalse(pump.inject_pump_enabled)
        self.assertEqual(mode_requests, ['LOITER'])
        self.assertTrue(any(e.get('drain_phase') == 'flushing_oil' and e.get('flush_remaining_s') == 1 for e in progress), progress)
        self.assertIn('AEFV5JG', sent)
        self.assertEqual(trig._sampling_results[-1]['outcome'], 'succeeded')
        self.assertEqual(trig._sampling_results[-1]['reason'], 'mission_complete')

    def test_survey_stop_in_preflight_stops_immediately_without_flush(self):
        pump_mod, pump, _, trig, sent, _, _, config = self._build_real_engine_pair()
        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
        MissionContinuousInjectionTests._wait_injection_started(self, trig, pump)

        preflight_started = threading.Event()
        preflight_release = threading.Event()

        def blocking_preflight(self_pf, *args, **kwargs):
            preflight_started.set()
            while not self_pf.cancelled.is_set() and not preflight_release.is_set():
                time.sleep(0.01)
            if self_pf.cancelled.is_set():
                raise pump_mod.PreflightCancelled()

        trig._survey_active = True
        trig._survey_sample_active = True
        trig._survey_generation = 'gen-pf'
        ctx = {
            'source': 'survey',
            'attempt_id': 'survey-pf-stop',
            'record_id': 'rec-pf-stop',
            'timestamp_start': time.time(),
            'injection_session_id': trig._mission_injection_session_id,
            'continuous_survey': True,
            'started': True,
            'measurement_started': False,
        }
        trig.is_sampling = True
        trig.current_sampling_context = ctx

        with patch.object(pump_mod, 'load_zero_offsets', return_value={'X': 0.0, 'Y': 0.0}), \
                patch.object(pump_mod.AutomationPreflight, 'run', blocking_preflight):
            ok, _, _ = pump._execute_control_action('automation_start', {
                'attempt_id': ctx['attempt_id'],
                'injection_session_id': trig._mission_injection_session_id,
                'source': 'survey',
                'steps': config['sampling_sequence']['steps'],
                'loop_count': 0,
                'pid_mode': False,
                'preflight': config['pump_settings']['preflight'],
                'injection_pump_policy': {'mode': 'manual', 'speed': 60, 'stop_on_finish': False},
            })
            self.assertTrue(ok)
            self.assertTrue(preflight_started.wait(1.0))
            try:
                self.assertTrue(trig._stop_survey(reason='survey_stop'))
                self.assertFalse(trig._survey_active)
                self.assertFalse(trig._survey_draining)
                self.assertNotIn('AEFV8JG', sent)
                self.assertEqual(trig._sampling_results[-1]['outcome'], 'cancelled')
            finally:
                preflight_release.set()

    def test_duplicate_31016_idempotent_and_31011_interrupts_oil_flush(self):
        pump_mod, pump, _, trig, sent, fake_serial, step_events, config = self._build_real_engine_pair()
        config['mapping_profile']['survey_reaction_lag_s'] = 2.0  # long flush so we can interrupt it
        self._start_real_survey(pump_mod, pump, trig, config)

        deadline = time.monotonic() + 1.0
        while not step_events and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertTrue(trig._stop_survey(reason='survey_stop'))
        # Duplicate 31016 during drain is idempotent and does not abort drain
        self.assertTrue(trig._stop_survey(reason='survey_stop'))
        self.assertTrue(trig._survey_draining)

        # Wait until oil flush actually starts
        deadline = time.monotonic() + 2.0
        while 'AEFV8JG' not in sent and time.monotonic() < deadline:
            pump._owner_last_seen = time.monotonic()
            time.sleep(0.01)
        self.assertIn('AEFV8JG', sent)

        # 31011 emergency stop immediately interrupts oil flush and sends STOPALL
        sent.clear()
        self.assertTrue(trig._stop_sampling_sequence())
        self.assertFalse(trig._survey_active)
        self.assertFalse(trig._survey_draining)
        self.assertFalse(trig.is_sampling)
        self.assertIn('STOPALL', sent)
        self.assertFalse(fake_serial.pump_enabled)
        self.assertEqual(trig._sampling_results[-1]['outcome'], 'cancelled')

    def test_mapping_profile_reaction_lag_normalization(self):
        profile = normalize_mapping_profile_config({
            'survey_reaction_lag_s': 999.0,
            'survey_tail_flush_margin_s': -3.0,
            'survey_tail_flush_rpm': 0.02,
        })
        self.assertEqual(profile['survey_reaction_lag_s'], 600.0)
        self.assertEqual(profile['survey_tail_flush_margin_s'], 0.0)
        self.assertEqual(profile['survey_tail_flush_rpm'], 0.1)

        default_profile = normalize_mapping_profile_config({})
        self.assertEqual(default_profile['survey_reaction_lag_s'], 0.0)
        self.assertEqual(default_profile['survey_tail_flush_margin_s'], 5.0)
        self.assertEqual(default_profile['survey_tail_flush_rpm'], 0.0)


if __name__ == '__main__':
    unittest.main()
