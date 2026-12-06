"""Build tiny synthetic .FIT files for tests, zipped like Garmin's download.

Real activity files can't be committed (they're personal data), so this writes
the minimum valid FIT binary: a 14-byte header, one definition message and
one data message per lap, and the trailing CRC. fitdecode verifies the CRC, so
a bug here shows up as a FitError rather than silently wrong values.

Only `lap` messages are supported, with the fields sources/garmin.py's
_parse_splits_from_fit reads. Values are given in real units (metres, seconds)
and scaled to FIT's stored integers here.
"""
from __future__ import annotations

import io
import struct
import zipfile

_CRC_TABLE = (
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
)

_LAP_GLOBAL_NUM = 19
_SPORTS = {"running": 1, "cycling": 2}

# name: (field number, struct format, FIT base type, scale)
_LAP_FIELDS = {
    "total_elapsed_time": (7, "I", 0x86, 1000),
    "total_timer_time": (8, "I", 0x86, 1000),
    "total_distance": (9, "I", 0x86, 100),
    "avg_heart_rate": (15, "B", 0x02, 1),
    "max_heart_rate": (16, "B", 0x02, 1),
    # avg_running_cadence when sport is running (strides/min), else RPM.
    "avg_cadence": (17, "B", 0x02, 1),
    "avg_power": (19, "H", 0x84, 1),
    "total_ascent": (21, "H", 0x84, 1),
    "sport": (25, "B", 0x00, 1),
    "avg_stance_time": (79, "H", 0x84, 10),
}


def _crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        for nibble in (byte & 0xF, (byte >> 4) & 0xF):
            tmp = _CRC_TABLE[crc & 0xF]
            crc = (crc >> 4) & 0x0FFF
            crc = crc ^ tmp ^ _CRC_TABLE[nibble]
    return crc


def build_fit(laps: list[dict]) -> bytes:
    """A raw .fit file with one lap message per dict in laps."""
    records = b""
    for lap in laps:
        names = list(lap)
        definition = struct.pack("<BBBHB", 0x40, 0, 0, _LAP_GLOBAL_NUM, len(names))
        values = b"\x00"  # data message header, local type 0
        for name in names:
            number, fmt, base_type, scale = _LAP_FIELDS[name]
            definition += struct.pack("<BBB", number, struct.calcsize(fmt), base_type)
            value = _SPORTS[lap[name]] if name == "sport" else round(lap[name] * scale)
            values += struct.pack("<" + fmt, value)
        records += definition + values

    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(records), b".FIT")
    header += struct.pack("<H", _crc(header))
    body = header + records
    return body + struct.pack("<H", _crc(body))


def zip_fit(fit_bytes: bytes, name: str = "123_ACTIVITY.fit") -> bytes:
    """Wrap fit_bytes the way GET /download-service/files/activity/{id} does."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(name, fit_bytes)
    return buffer.getvalue()
