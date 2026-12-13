"""Tests for survey spectrometer autostart, loose wait, auto baseline, and WAITING_STABLE separation."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from measurement_fixtures import prepare_measurement
from test_mission_continuous_injection_and_survey import MissionContinuousInjectionTests


class SurveySpectroAutostartTests(unittest.TestCase):
    def _build_pair(self, ready=False):
        helper = MissionContinuousInjectionTests(
            'test_continuous_survey_uses_loop_count_zero_single_window_and_loop_index'
        )
        pump_mod, pump, trig_mod, trig, sent, _ = helper._build_pump_and_trigger()
        trig._load_config = lambda: {
            'sampling_sequence': {
                'loop_count': 1,
                'steps': [
                    {
                        'name': 'step1',
                        'X': {'enable': 'E', 'direction': 'F', 'speed': '5', 'angle': '90'},
                        'Y': {'enable': 'D'}, 'Z': {'enable': 'D'}, 'A': {'enable': 'D'},
                        'interval': 100,
                    }
                ],
            },
            'pump_settings': {
                'pid_mode': True,
                'pid_precision': 0.1,
                'default_speed': 60,
                'preflight': {'oil_axis': None, 'separation_turns': 0.0, 'separation_rpm': 5.0},
                'injection_pump_policy': {'mode': 'automation', 'speed': 60, 'lead_time_s': 0.0, 'stop_on_finish': True},
            },
            'mapping_profile': {
                'survey_require_valid_spectrometer': True,
                'survey_continuous_mode': True,
            },
            'waypoint_sampling': {},
            'lab_mode': {'enabled': False},
        }
        trig._get_waypoint_sampling_config = lambda cfg, wp: {
            'enabled': True, 'loop_count': 1, 'retry_count': 0,
            'hold_before_sampling_s': 0.0, 'on_fail': 'HOLD',
        }
        trig._survey_gate_defaults = dict(trig_mod.SURVEY_GATE_DEFAULTS)
        trig.latest_spectrometer_payload = {}
        trig._latest_global_position = {
            'lat': 30.1, 'lon': 120.2, 'received_at': time.time(), 'received_monotonic': time.monotonic(),
        }
        trig.steps_pub = SimpleNamespace(publish=lambda m: None)
        trig._mission_states = []
        trig.mission_status_pub = SimpleNamespace(publish=lambda m: trig._mission_states.append(m.data))
        pump.rospy = pump_mod.rospy
        calib = Path(tempfile.mkdtemp()) / 'calibration.json'
        calib.write_text(json.dumps({'offsets': {'X': 0.0}, 'configured_axes': ['X']}), encoding='utf-8')
        pump.calibration_file = str(calib)
        if ready:
            prepare_measurement(pump)
        return pump_mod, pump, trig_mod, trig, sent

    def test_cold_spectrometer_starts_survey_and_enters_surveying_only_after_preflight(self):
        pump_mod, pump, trig_mod, trig, _ = self._build_pair(ready=False)
        captured = []
        orig_exec = pump._execute_control_action

        def capture_exec(action, payload):
            if action == 'automation_start':
                captured.append(dict(payload))
                return True, 'ok', {'attempt_id': payload.get('attempt_id'), 'admission': 'owned'}
            return orig_exec(action, payload)

        pump._execute_control_action = capture_exec
        with patch.object(trig_mod.threading.Thread, 'start'):
            self.assertTrue(trig._start_survey(5))

        self.assertEqual(trig.current_mission_state, trig_mod.MissionState.WAITING_STABLE)
        self.assertIn('mission:WAITING_STABLE:survey_preflight', trig._status_events)

        cfg = trig._load_config()
        res = trig._start_survey_sample_once(cfg, generation=trig._survey_generation, continuous=True)
        self.assertEqual(res, 'started')
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]['spectrometer_autostart'])
        self.assertFalse(any(s.startswith('survey_gate_skipped') for s in trig._status_events))
        self.assertEqual(trig.current_mission_state, trig_mod.MissionState.WAITING_STABLE)

        attempt_id = trig.current_sampling_context['attempt_id']
        trig._automation_status_cb(SimpleNamespace(data=json.dumps({
            'status': 'running',
            'running': True,
            'preflight_phase': 'complete',
            'sampling_context': {'attempt_id': attempt_id, 'source': 'survey'},
        })))
        self.assertEqual(trig.current_mission_state, trig_mod.MissionState.SURVEYING)

    def test_try_auto_baseline_requires_stable_10s_unsaturated_frames(self):
        _, pump, _, _, _ = self._build_pair(ready=False)
        prepare_measurement(pump)
        pump._clear_spectro_reference()
        pump.survey_auto_baseline_window_s = 10.0
        pump.survey_auto_baseline_max_rsd = 0.02
        pump.spectro_config['spectro_output_hz'] = 10
        now = time.monotonic()
        pump._spectro_start_ack_at = now - 15.0

        # Case 1: too few frames / short coverage
        pump._spectro_recent.clear()
        for i in range(10):
            pump._spectro_recent.append((now - 1.0 + i * 0.1, 2.0, False))
        ok, reason = pump._try_auto_baseline()
        self.assertFalse(ok)
        self.assertIn('warming', reason)

        # Case 2: unstable RSD
        pump._spectro_recent.clear()
        for i in range(96):
            t = now - 9.5 + i * 0.1
            v = 1.5 if i % 2 == 0 else 2.5
            pump._spectro_recent.append((t, v, False))
        ok, reason = pump._try_auto_baseline()
        self.assertFalse(ok)
        self.assertIn('unstable', reason)

        # Case 3: saturated frame present
        pump._spectro_recent.clear()
        for i in range(96):
            t = now - 9.5 + i * 0.1
            pump._spectro_recent.append((t, 2.0, i == 50))
        ok, reason = pump._try_auto_baseline()
        self.assertFalse(ok)
        self.assertEqual(reason, 'baseline_saturated')

        # Case 4: 10s stable frames -> sets reference_voltage to mean
        pump._spectro_recent.clear()
        values = []
        for i in range(96):
            t = now - 9.5 + i * 0.1
            v = 2.0 + ((i % 5) - 2) * 0.002
            values.append(v)
            pump._spectro_recent.append((t, v, False))
        expected_mean = sum(values) / len(values)
        ok, reason = pump._try_auto_baseline()
        self.assertTrue(ok, reason)
        self.assertAlmostEqual(pump.spectro_reference_voltage, expected_mean, places=5)
        self.assertTrue(pump._spectro_reference_ready())

    def test_survey_measurement_wait_retries_and_raises_after_exhaustion(self):
        pump_mod, pump, _, _, _ = self._build_pair(ready=False)
        pump.survey_spectro_attempts = 3
        pump.survey_spectro_attempt_timeout_s = 0.05
        pump.survey_spectro_fresh_window_s = 5.0
        pump._controller_fault = None
        pump._terminal_reason = None
        pump._preflight_connection = pump.serial_conn
        pump._preflight_attempt_id = 'att-wait'
        pump.sampling_context = {'attempt_id': 'att-wait'}
        pump._owner_last_seen = time.monotonic()

        prep = pump_mod.AutomationPreflight(
            pump._send_preflight_command,
            pump._check_preflight_active,
            pump._preflight_angles,
            lambda: None,
        )
        pump._preflight = prep
        restarts = []
        clock = [time.monotonic()]
        pump._owner_last_seen = clock[0]

        def fake_restart(reason='retry'):
            restarts.append(reason)
            pump._owner_last_seen = clock[0]
            return False, 'no'

        def fake_wait(_timeout=None):
            clock[0] += 1.0
            pump._owner_last_seen = clock[0]
            return False

        pump._restart_spectrometer_for_survey = fake_restart
        prep.changed.wait = fake_wait

        with patch.object(pump_mod.time, 'monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(pump_mod.PreflightError) as ctx:
                pump._survey_measurement_wait(prep)
        self.assertEqual(ctx.exception.reason, 'spectrometer_not_ready', str(ctx.exception))
        self.assertEqual(len(restarts), 2)

        # Already ready with reference -> returns immediately without restart
        restarts.clear()
        prepare_measurement(pump)
        pump._owner_last_seen = time.monotonic()
        pump._survey_measurement_wait(prep)
        self.assertEqual(restarts, [])

    def test_i2c_error_during_spectro_wait_does_not_latch_fault(self):
        pump_mod, pump, _, _, _ = self._build_pair(ready=False)
        prep = pump_mod.AutomationPreflight(
            pump._send_preflight_command,
            pump._check_preflight_active,
            pump._preflight_angles,
            lambda: None,
        )
        prep.stage('spectro_wait')
        pump._preflight = prep
        pump._on_spectro_received({
            'timestamp_ms': 100,
            'tca_channel': 2,
            'status': pump_mod.SPECTRO_STATUS_I2C_ERROR,
            'raw_code': 0,
            'voltage': 0.0,
            'valid': False,
            'simulated': False,
            'i2c_error': True,
            'not_configured': False,
            'saturated': False,
        })
        self.assertIsNone(pump._controller_fault)
        self.assertIsNone(prep.error)


if __name__ == '__main__':
    unittest.main()
