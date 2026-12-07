from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Mapping, Optional

from .models import _finite_float, coerce_received_at_ms, make_window, normalize_gps_payload, normalize_manual_result, safe_id
from .summary import SpectrometerSummaryBuilder
from .downsampling import MinMaxSeries


class SampleRecordingStorage(object):
    def __init__(self, missions_dir: str, fsync_interval_s: float = 1.0) -> None:
        self.missions_dir = os.path.abspath(os.path.expanduser(missions_dir))
        self.raw_root = os.path.join(self.missions_dir, "raw")
        self._builders = {}
        self._fsync_interval_s = max(0.0, float(fsync_interval_s))
        self._last_fsync_at = {}
        self._raw_file_handles = {}
        self._last_raw_received_ms = {}
        self._last_track_received_ms = {}
        self._mission_clock_offset_ms = {}
        self._write_lock = threading.RLock()

    def _resolve_mission_timestamp_ms(
        self,
        mission_key: str,
        payload: Mapping[str, object],
        min_ms: Optional[float] = None,
    ) -> Optional[int]:
        mono_ms = _finite_float(payload.get("monotonic_ms"))
        if mono_ms is not None:
            offset = self._mission_clock_offset_ms.get(mission_key)
            if offset is None:
                wall_ms = coerce_received_at_ms(payload.get("received_at_ms"), payload.get("received_at"))
                if wall_ms is None:
                    wall_ms = int(round(time.time() * 1000.0))
                offset = float(wall_ms) - mono_ms
                self._mission_clock_offset_ms[mission_key] = offset
            anchored = int(round(offset + mono_ms))
            if min_ms is not None and anchored < min_ms:
                anchored = int(round(min_ms))
            return anchored
        return coerce_received_at_ms(
            payload.get("received_at_ms"),
            payload.get("received_at"),
            min_ms=min_ms,
        )

    def anchor_mission_clock(
        self,
        mission_id: object,
        wall_time_ms: Optional[float] = None,
        monotonic_ms: Optional[float] = None,
    ) -> float:
        mission_key = str(mission_id or "")
        with self._write_lock:
            existing = self._mission_clock_offset_ms.get(mission_key)
            if existing is not None:
                return existing
            if wall_time_ms is None or not math.isfinite(float(wall_time_ms)):
                wall_ms = float(round(time.time() * 1000.0))
            else:
                wall_ms = float(wall_time_ms)
            if monotonic_ms is None or not math.isfinite(float(monotonic_ms)):
                mono_ms = time.monotonic() * 1000.0
            else:
                mono_ms = float(monotonic_ms)
            offset = wall_ms - mono_ms
            self._mission_clock_offset_ms[mission_key] = offset
            return offset

    def close(self) -> None:
        """Flush and close any still-open raw files (primarily for orderly service shutdown)."""
        with self._write_lock:
            for path, file_obj in list(self._raw_file_handles.items()):
                try:
                    file_obj.flush()
                    os.fsync(file_obj.fileno())
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        file_obj.close()
                    except OSError:
                        pass
                    self._last_fsync_at.pop(path, None)
            self._raw_file_handles.clear()
            self._last_raw_received_ms.clear()
            self._last_track_received_ms.clear()
            self._mission_clock_offset_ms.clear()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _raw_relpath(self, mission_id: object, sample_id: object) -> str:
        mission = safe_id(mission_id, "mission")
        sample = safe_id(sample_id, "sample")
        if mission != str(mission_id) or sample != str(sample_id):
            raise ValueError("unsafe mission_id or sample_id")
        return os.path.join("raw", mission, sample + ".jsonl").replace(os.sep, "/")

    def _raw_abspath(self, relpath: str) -> str:
        path = os.path.abspath(os.path.join(self.missions_dir, relpath))
        raw_root = os.path.abspath(self.raw_root)
        if path != raw_root and not path.startswith(raw_root + os.sep):
            raise ValueError("raw path escapes missions raw directory")
        return path

    def _raw_read_path(self, mission_id, sample_id):
        path = self._raw_abspath(self._raw_relpath(mission_id, sample_id))
        if os.path.isfile(path):
            return path
        directory = path[:-len('.jsonl')]
        if os.path.isdir(directory):
            files = [name for name in os.listdir(directory) if name.endswith('.jsonl')]
            if len(files) == 1:
                return os.path.join(directory, files[0])
        return path

    @staticmethod
    def _sample_windows(mission_data: dict[str, object]) -> list[dict[str, object]]:
        mission_data["sample_windows_schema_version"] = 1
        windows = mission_data.setdefault("sample_windows", [])
        if not isinstance(windows, list):
            mission_data["sample_windows"] = []
            windows = mission_data["sample_windows"]
        return windows

    @staticmethod
    def _find_window(mission_data: Mapping[str, object], sample_id: object):
        for window in mission_data.get("sample_windows", []) if isinstance(mission_data, Mapping) else []:
            if isinstance(window, dict) and str(window.get("sample_id")) == str(sample_id):
                return window
        return None

    def start_window(
        self,
        mission_data: dict[str, object],
        context: Optional[Mapping[str, object]] = None,
        gps_latest: Optional[Mapping[str, object]] = None,
    ) -> dict[str, object]:
        with self._write_lock:
            mission_id = mission_data.get("mission_id")
            window = make_window(mission_id, context, gps_latest)
            existing = self._find_window(mission_data, window['sample_id'])
            if existing is not None:
                if existing.get('state') == 'open':
                    return existing
                raise ValueError('sample record already closed')
            raw_file = self._raw_relpath(window["mission_id"], window["sample_id"])
            if window.get('file_stem'):
                raw_file = raw_file[:-len('.jsonl')] + '/' + window['file_stem'] + '.jsonl'
            window["spectrometer"] = SpectrometerSummaryBuilder().to_dict(raw_file)
            self._sample_windows(mission_data).append(window)
            self._builders[window["sample_id"]] = SpectrometerSummaryBuilder()
            return window

    def _open_raw_file(self, path: str):
        file_obj = self._raw_file_handles.get(path)
        if file_obj is None or file_obj.closed:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            file_obj = open(path, "a", encoding="utf-8")
            self._raw_file_handles[path] = file_obj
        return file_obj

    def append_raw_frame(self, window: dict[str, object], frame: Mapping[str, object]) -> None:
        sample_id = window.get("sample_id")
        raw_file = window.get("spectrometer", {}).get("raw_file") if isinstance(window.get("spectrometer"), dict) else None
        if not raw_file:
            raise ValueError("sample window has no raw_file")
        path = self._raw_abspath(str(raw_file))
        frame_data = dict(frame)
        with self._write_lock:
            if window.get("state") == "closed":
                raise ValueError("sample record already closed")
            mission_key = str(window.get("mission_id") or "")
            raw_ms = self._resolve_mission_timestamp_ms(
                mission_key,
                frame_data,
                min_ms=self._last_raw_received_ms.get(sample_id),
            )
            if raw_ms is not None:
                self._last_raw_received_ms[sample_id] = raw_ms
                frame_data["received_at_ms"] = int(raw_ms)
            file_obj = self._open_raw_file(path)
            file_obj.write(json.dumps(frame_data, ensure_ascii=False, separators=(",", ":")) + "\n")
            # 让进行中的窗口也能被读取；持久化屏障仍按间隔执行，避免每帧 fsync。
            file_obj.flush()
            now = time.monotonic()
            last_fsync_at = self._last_fsync_at.get(path)
            if last_fsync_at is None or now - last_fsync_at >= self._fsync_interval_s:
                os.fsync(file_obj.fileno())
                self._last_fsync_at[path] = now
            builder = self._builders.setdefault(sample_id, SpectrometerSummaryBuilder())
            builder.add_frame(frame_data)
            measurement = window.get('spectrometer', {}).get('measurement')
            window["spectrometer"] = builder.to_dict(str(raw_file), self._duration_s(window))
            if measurement is not None:
                window['spectrometer']['measurement'] = measurement

    def _force_sync_raw_file(self, raw_file: object) -> None:
        if not raw_file:
            return
        path = self._raw_abspath(str(raw_file))
        with self._write_lock:
            file_obj = self._raw_file_handles.pop(path, None)
            if file_obj is not None:
                try:
                    file_obj.flush()
                    os.fsync(file_obj.fileno())
                finally:
                    file_obj.close()
                    self._last_fsync_at.pop(path, None)
                return
            if not os.path.exists(path):
                return
            with open(path, "a", encoding="utf-8") as file_obj:
                file_obj.flush()
                os.fsync(file_obj.fileno())
            self._last_fsync_at.pop(path, None)

    @staticmethod
    def _duration_s(window: Mapping[str, object]):
        start = window.get("start_time")
        end = window.get("end_time")
        if not start or not end:
            return None
        try:
            return (datetime.fromisoformat(str(end).replace("Z", "")) - datetime.fromisoformat(str(start).replace("Z", ""))).total_seconds()
        except ValueError:
            return None

    def close_window(
        self,
        mission_data: dict[str, object],
        window: dict[str, object],
        gps_latest: Optional[Mapping[str, object]] = None,
    ) -> dict[str, object]:
        with self._write_lock:
            window["state"] = "closed"
            window.setdefault('outcome', 'unknown')
            window["end_time"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"
            window['timestamp_end'] = time.time()
            duration = self._duration_s(window)
            window["duration_s"] = duration
            gps = normalize_gps_payload(gps_latest)
            window["gps_end"] = gps
            window["gps_latest"] = gps or window.get("gps_latest")
            raw_file = window.get("spectrometer", {}).get("raw_file") if isinstance(window.get("spectrometer"), dict) else None
            self._force_sync_raw_file(raw_file)
            self._last_raw_received_ms.pop(window.get("sample_id"), None)
            builder = self._builders.pop(window.get("sample_id"), None)
            if builder is None:
                builder = SpectrometerSummaryBuilder()
                if raw_file:
                    path = self._raw_abspath(str(raw_file))
                    if os.path.exists(path):
                        with open(path, "r", encoding="utf-8") as file_obj:
                            for line in file_obj:
                                if line.strip():
                                    builder.add_frame(json.loads(line))
            measurement = window.get('spectrometer', {}).get('measurement')
            window["spectrometer"] = builder.to_dict(str(raw_file or ""), duration)
            if measurement is not None:
                window['spectrometer']['measurement'] = measurement
            stored = self._find_window(mission_data, window.get("sample_id"))
            if stored is not None and stored is not window:
                stored.update(window)
            return window

    def list_windows(self, mission_data: Mapping[str, object]) -> list[dict[str, object]]:
        return [
            dict(window)
            for window in mission_data.get("sample_windows", [])
            if isinstance(window, dict)
        ]

    def read_raw_frames(self, mission_id: object, sample_id: object, limit: Optional[int] = None, offset: int = 0) -> list[dict[str, object]]:
        limit = 2000 if limit is None else max(0, min(int(limit), 200000))
        offset = max(0, int(offset))
        frames = []
        for index, frame in enumerate(self.iter_raw_frames(mission_id, sample_id)):
            if index < offset:
                continue
            if len(frames) >= limit:
                break
            frames.append(frame)
        return frames

    def _track_relpath(self, mission_id: object) -> str:
        mission = safe_id(mission_id, "mission")
        if mission != str(mission_id):
            raise ValueError("unsafe mission_id")
        return os.path.join("raw", mission, "gnss_track.jsonl").replace(os.sep, "/")

    def track_abspath(self, mission_id: object) -> str:
        return self._raw_abspath(self._track_relpath(mission_id))

    def append_track_points(self, mission_id: object, points: list[Mapping[str, object]]) -> None:
        if not points:
            return
        path = self.track_abspath(mission_id)
        mission_key = str(mission_id)
        with self._write_lock:
            file_obj = self._open_raw_file(path)
            last_ms = self._last_track_received_ms.get(mission_key)
            for point in points:
                point_data = dict(point)
                clamped_ms = self._resolve_mission_timestamp_ms(
                    mission_key,
                    point_data,
                    min_ms=last_ms,
                )
                if clamped_ms is not None:
                    last_ms = clamped_ms
                    point_data["received_at_ms"] = int(clamped_ms)
                file_obj.write(json.dumps(point_data, ensure_ascii=False, separators=(",", ":")) + "\n")
            if last_ms is not None:
                self._last_track_received_ms[mission_key] = last_ms
            file_obj.flush()
            now = time.monotonic()
            last_fsync_at = self._last_fsync_at.get(path)
            if last_fsync_at is None or now - last_fsync_at >= self._fsync_interval_s:
                os.fsync(file_obj.fileno())
                self._last_fsync_at[path] = now

    def append_track_point(self, mission_id: object, point: Mapping[str, object]) -> None:
        self.append_track_points(mission_id, [point])

    def sync_track_file(self, mission_id: object) -> None:
        mission_key = str(mission_id)
        with self._write_lock:
            self._force_sync_raw_file(self._track_relpath(mission_id))
            self._last_track_received_ms.pop(mission_key, None)
            self._mission_clock_offset_ms.pop(mission_key, None)

    def iter_track_points(self, mission_id: object):
        path = self.track_abspath(mission_id)
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8") as file_obj:
            for line in file_obj:
                if line.strip():
                    yield json.loads(line)

    def iter_raw_frames(self, mission_id: object, sample_id: object):
        path = self._raw_read_path(mission_id, sample_id)
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8") as file_obj:
            for line in file_obj:
                if line.strip():
                    yield json.loads(line)

    @staticmethod
    def _frame_time_ms(frame: Mapping[str, object]):
        for key, multiplier in (("received_at_ms", 1.0), ("received_at", 1000.0), ("source_timestamp_ms", 1.0), ("timestamp_ms", 1.0)):
            try:
                value = float(frame.get(key)) * multiplier
                if value == value and value not in (float("inf"), float("-inf")):
                    return value
            except (TypeError, ValueError):
                pass
        return None

    def read_raw_series(
        self,
        mission_id: object,
        sample_id: object,
        from_ms: Optional[float] = None,
        to_ms: Optional[float] = None,
        max_points: int = 2000,
    ) -> dict[str, object]:
        path = self._raw_read_path(mission_id, sample_id)
        max_points = max(4, min(int(max_points), 200000))
        if not os.path.exists(path):
            return {"raw_count": 0, "returned_count": 0, "from_ms": from_ms, "to_ms": to_ms, "covered": True, "samples": []}

        raw_count = 0
        first_time = None
        last_time = None
        reducer = MinMaxSeries(max_points)
        with open(path, "r", encoding="utf-8") as file_obj:
            for line in file_obj:
                if not line.strip():
                    continue
                frame = json.loads(line)
                timestamp = self._frame_time_ms(frame)
                if timestamp is None or (from_ms is not None and timestamp < from_ms) or (to_ms is not None and timestamp > to_ms):
                    continue
                raw_count += 1
                first_time = timestamp if first_time is None else min(first_time, timestamp)
                last_time = timestamp if last_time is None else max(last_time, timestamp)
                reducer.add(frame)

        samples = reducer.samples()

        return {
            "raw_count": raw_count,
            "returned_count": len(samples),
            "from_ms": first_time if from_ms is None else from_ms,
            "to_ms": last_time if to_ms is None else to_ms,
            "covered": len(samples) == raw_count,
            "method": "minmax",
            "samples": samples,
        }

    def update_manual_result(
        self,
        mission_data: dict[str, object],
        sample_id: object,
        payload: Optional[Mapping[str, object]],
    ):
        window = self._find_window(mission_data, sample_id)
        if window is None:
            return None
        window["manual_result"] = normalize_manual_result(payload)
        window['water_quality'] = dict(window['manual_result'])
        return window
