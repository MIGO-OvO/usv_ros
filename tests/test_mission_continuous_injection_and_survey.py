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
from types import SimpleNamespace
from unittest.mock import patch

from scripts.lib.automation_preflight import AutomationPreflight
from scripts.lib.sample_recording.models import normalize_raw_frame
from scripts.lib.sample_recording.storage import SampleRecordingStorage
from scripts.web_config_server import FLASK_AVAILABLE, MissionDataManager, String as WebString, WebConfigServer
from test_hardware_runtime_sync import _load_script
from test_mavlink_command_compat import _load_script as _load_compat_script
from measurement_fixtures import prepare_measurement


def _ros_str(value):
    msg = WebString()
    msg.data = value
    return msg


class MissionContinuousInjectionTests(unittest.TestCase):
    def _build_pump_and_trigger(self):
        pump_mod, _, _ = _load_script('mission_inj_pump', 'scripts/pump_control_node.py')
        trig_mod = _load_compat_script('mission_inj_trig', 'scripts/mavlink_trigger_node.py')

        with patch.object(pump_mod, 'InjectionPumpWorker', return_value=None):
            pump = pump_mod.PumpControlNode()
        pump_mod.rospy.is_shutdown = lambda: False
        pump.serial_conn = SimpleNamespace(is_open=True)
        sent = []

        def send(command):
            cmd = str(command).strip()
            sent.append(cmd)
            if cmd == 'PIDQUERY':
                pump._on_text_received('PIDPARAM:0.14,0.015,0.06,1,8')
            elif cmd == 'STOPALL':
                pump._on_text_received('STOPALL_OK')
            elif cmd == 'PIDSTOP':
                pump._on_text_received('CMD_OK')
            elif cmd == 'XDFV0J0YDFV0J0ZDFV0J0ADFV0J0':
                pump._on_text_received('CMD_OK')
            elif cmd == 'PUMP:ON':
                pump._on_text_received('PUMP_OK:ON')
            elif cmd == 'PUMP:OFF':
                pump._on_text_received('PUMP_OK:OFF')
            elif cmd.startswith('PUMP:SPD:'):
                pump._on_text_received('PUMP_OK:SPD=' + cmd.split(':', 2)[2])
            elif cmd.startswith('PUMP:SET:'):
                pump._on_text_received('PUMP_OK:SET=' + cmd.split(':', 2)[2])
            elif cmd == 'PUMP:STATUS':
                state = 'ON' if pump.inject_pump_enabled else 'OFF'
                pump._on_text_received('PUMP_STATUS:%s,SPD=%s' % (state, int(pump.inject_pump_speed)))
            return True

        pump.send_command = send
        pump.automation_engine.send_command = send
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
        trig._auto_mission_completed = False
        trig._mission_waypoints = []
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
        trig.status_pub = SimpleNamespace(publish=lambda m: None)
        trig.mission_status_pub = SimpleNamespace(publish=lambda m: None)
        trig.owner_pub = SimpleNamespace(publish=lambda m: None)
        trig.sampling_result_pub = SimpleNamespace(publish=lambda m: None)
        trig.sample_record_pub = SimpleNamespace(publish=lambda m: None)
        trig._load_config = trig._get_default_config
        trig._set_mode_client = lambda **kwargs: SimpleNamespace(mode_sent=True)
        trig._stop_survey = lambda: True

        def call_control_tx(action, payload=None):
            ok, msg, res = pump._execute_control_action(action, payload or {})
            return ok, res

        trig._call_control_transaction = call_control_tx
        trig._call_automation_service = lambda action: pump._execute_control_action(action, {})[0]
        self.addCleanup(pump._auto_stop_callback, None)
        return pump_mod, pump, trig_mod, trig, sent

    def test_auto_mission_injection_lifecycle_preflight_preserve_and_complete(self):
        pump_mod, pump, trig_mod, trig, sent = self._build_pump_and_trigger()

        # Enter AUTO + armed -> auto mission injection session starts (async thread)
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

        # Wait slightly so elapsed > 0 and run AutomationPreflight directly with keep_running=True
        sent.clear()
        sleep_calls = []
        home_done = threading.Event()
        pump.send_command = (
            lambda cmd: (sent.append(str(cmd).strip()) or True)
        )
        # Rebind ACK responder that also records commands
        def ack_send(cmd, before_send=None):
            if before_send:
                before_send()
            s = str(cmd).strip()
            sent.append(s)
            if s == 'PIDQUERY':
                pump._on_text_received('PIDPARAM:0.14,0.015,0.06,1,8')
            elif s == 'PUMP:STATUS':
                pump._on_text_received('PUMP_STATUS:ON,SPD=60')
            elif s == 'PUMP:ON':
                pump._on_text_received('PUMP_OK:ON')
            elif s.startswith('PUMP:SET:'):
                spd = s.split(':', 2)[2]
                pump._on_text_received('PUMP_OK:SET=%s,ON' % spd)
            elif s == 'PUMP:OFF':
                pump._on_text_received('PUMP_OK:OFF')
            elif s == 'PIDSTOP':
                pump._on_text_received('CMD_OK')
            elif s == 'XDFV0J0YDFV0J0ZDFV0J0ADFV0J0':
                pump._on_text_received('CMD_OK')
            elif s == 'STOPALL':
                pump._on_text_received('STOPALL_OK')
            elif 'R' in s and re.match(r'[XYZA]E[FB]R', s):
                for axis, direction, delta, precision in re.findall(r'([XYZA])E([FB])R([\d.]+)P([\d.]+)', s):
                    pump._on_text_received('PID_START:%s,delta=%.1f,dir=%s,prec=%s' % (axis, float(delta), direction, precision))
                    pump._on_text_received('PID_DONE:%s,abs=0.0,err=0.0' % axis)
                pump._on_text_received('CMD_OK')
            else:
                pump._on_text_received('CMD_OK')
            return True

        pump.send_command = ack_send
        preflight = AutomationPreflight(
            send=ack_send,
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
        # Running >= lead_time_s skips lead wait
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
            ack_send('PIDSTOP')
            ack_send('XDFV0J0YDFV0J0ZDFV0J0ADFV0J0')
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

    def test_bridge_forwards_mission_complete_statustext(self):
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
        other = SimpleNamespace(
            get_type=lambda: 'STATUSTEXT',
            get_srcSystem=lambda: 1,
            get_srcComponent=lambda: 1,
            text='Reached waypoint #1',
            severity=6,
        )
        queue = [msg, other, None]
        bridge._conn = SimpleNamespace(recv_match=lambda blocking=False: queue.pop(0) if queue else None)
        bridge._receive_mavlink_messages()
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]['action'], 'mission_complete')

    def test_manual_override_owner_timeout_and_31011_stop_all(self):
        pump_mod, pump, trig_mod, trig, sent = self._build_pump_and_trigger()

        trig._state_cb(SimpleNamespace(connected=True, armed=True, mode='AUTO'))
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
            'injection_pump_policy': {'enabled': True, 'speed': 50},
        })
        if pump._preflight_thread and pump._preflight_thread.is_alive():
            pump._preflight_thread.join(1.0)
        self.assertTrue(ok, msg)
        self.assertFalse(pump.inject_pump_enabled)

        # Clear manual override by restarting session, then test 5s injection heartbeat timeout -> PUMP:OFF
        pump.sampling_context = {}
        pump.automation_engine.is_running = lambda: False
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

    def test_continuous_survey_uses_loop_count_zero_single_window_and_loop_index(self):
        pump_mod, pump, trig_mod, trig, sent = self._build_pump_and_trigger()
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
        # Verify loop_index attached via normalize_raw_frame + storage monotonicity
        frame = normalize_raw_frame({
            'received_at': 100.0,
            'timestamp_ms': 10.0,
            'voltage': 1.5,
            'valid': True,
            'loop_index': 3,
        })
        self.assertEqual(frame['loop_index'], 3)
        self.assertEqual(frame['received_at_ms'], 100000.0)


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


if __name__ == '__main__':
    unittest.main()
