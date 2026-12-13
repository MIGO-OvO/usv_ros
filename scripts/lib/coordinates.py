"""WGS84 <-> GCJ-02 coordinate transformation utilities for map display."""
from __future__ import annotations

import math
from typing import Final, NamedTuple, Optional, Union

_GCJ_A: Final = 6378245.0
_GCJ_EE: Final = 0.00669342162296594323
_INVERSE_ITERATIONS: Final = 12
_INVERSE_TOLERANCE_DEG: Final = 1e-9

CoordinateScalar = Union[int, float, str]


class CoordinateError(ValueError):
    __slots__ = ("field", "reason")

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(str(self))

    def __str__(self) -> str:
        return f"invalid {self.field}: {self.reason}"


class Coordinate(NamedTuple):
    lat: float
    lng: float
    alt: Optional[float] = None

    def as_dict(self) -> dict[str, Optional[float]]:
        return {"lat": self.lat, "lng": self.lng, "alt": self.alt}


def _finite_float(value: CoordinateScalar, field: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise CoordinateError(field, "must be numeric") from exc
    if not math.isfinite(parsed):
        raise CoordinateError(field, "must be finite")
    return parsed


def parse_coordinate(
    lat: CoordinateScalar,
    lng: CoordinateScalar,
    alt: Optional[CoordinateScalar] = None,
) -> Coordinate:
    parsed_lat = _finite_float(lat, "latitude")
    parsed_lng = _finite_float(lng, "longitude")
    if not -90.0 <= parsed_lat <= 90.0:
        raise CoordinateError("latitude", "must be within [-90, 90]")
    if not -180.0 <= parsed_lng <= 180.0:
        raise CoordinateError("longitude", "must be within [-180, 180]")
    parsed_alt = None if alt is None else _finite_float(alt, "altitude")
    return Coordinate(parsed_lat, parsed_lng, parsed_alt)


def _validated_coordinate(coordinate: Coordinate) -> Coordinate:
    return parse_coordinate(coordinate.lat, coordinate.lng, coordinate.alt)


def _outside_china(coordinate: Coordinate) -> bool:
    return not (
        72.004 <= coordinate.lng <= 137.8347
        and 0.8293 <= coordinate.lat <= 55.8271
    )


def _transform_lat(x: float, y: float) -> float:
    result = (
        -100.0
        + 2.0 * x
        + 3.0 * y
        + 0.2 * y * y
        + 0.1 * x * y
        + 0.2 * math.sqrt(abs(x))
    )
    result += (
        20.0 * math.sin(6.0 * x * math.pi)
        + 20.0 * math.sin(2.0 * x * math.pi)
    ) * 2.0 / 3.0
    result += (
        20.0 * math.sin(y * math.pi)
        + 40.0 * math.sin(y / 3.0 * math.pi)
    ) * 2.0 / 3.0
    result += (
        160.0 * math.sin(y / 12.0 * math.pi)
        + 320.0 * math.sin(y * math.pi / 30.0)
    ) * 2.0 / 3.0
    return result


def _transform_lng(x: float, y: float) -> float:
    result = (
        300.0
        + x
        + 2.0 * y
        + 0.1 * x * x
        + 0.1 * x * y
        + 0.1 * math.sqrt(abs(x))
    )
    result += (
        20.0 * math.sin(6.0 * x * math.pi)
        + 20.0 * math.sin(2.0 * x * math.pi)
    ) * 2.0 / 3.0
    result += (
        20.0 * math.sin(x * math.pi)
        + 40.0 * math.sin(x / 3.0 * math.pi)
    ) * 2.0 / 3.0
    result += (
        150.0 * math.sin(x / 12.0 * math.pi)
        + 300.0 * math.sin(x / 30.0 * math.pi)
    ) * 2.0 / 3.0
    return result


def _raw_wgs84_to_gcj02(coordinate: Coordinate) -> Coordinate:
    if _outside_china(coordinate):
        return coordinate
    x = coordinate.lng - 105.0
    y = coordinate.lat - 35.0
    delta_lat = _transform_lat(x, y)
    delta_lng = _transform_lng(x, y)
    rad_lat = math.radians(coordinate.lat)
    magic = math.sin(rad_lat)
    magic = 1.0 - _GCJ_EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    delta_lat = math.degrees(
        delta_lat * math.pi / ((_GCJ_A * (1.0 - _GCJ_EE)) / (magic * sqrt_magic))
    )
    delta_lng = math.degrees(
        delta_lng * math.pi / (_GCJ_A / sqrt_magic * math.cos(rad_lat))
    )
    return Coordinate(
        coordinate.lat + delta_lat,
        coordinate.lng + delta_lng,
        coordinate.alt,
    )


def wgs84_to_gcj02(coordinate: Coordinate) -> Coordinate:
    return _raw_wgs84_to_gcj02(_validated_coordinate(coordinate))


def gcj02_to_wgs84(coordinate: Coordinate) -> Coordinate:
    gcj02 = _validated_coordinate(coordinate)
    if _outside_china(gcj02):
        return gcj02
    estimate = Coordinate(gcj02.lat, gcj02.lng, gcj02.alt)
    for _ in range(_INVERSE_ITERATIONS):
        projected = _raw_wgs84_to_gcj02(estimate)
        delta_lat = projected.lat - gcj02.lat
        delta_lng = projected.lng - gcj02.lng
        estimate = Coordinate(
            estimate.lat - delta_lat,
            estimate.lng - delta_lng,
            gcj02.alt,
        )
        if (
            abs(delta_lat) <= _INVERSE_TOLERANCE_DEG
            and abs(delta_lng) <= _INVERSE_TOLERANCE_DEG
        ):
            break
    return _validated_coordinate(estimate)
