"""Build tiny synthetic .FIT files for tests, zipped like Garmin's download.

Real activity files can't be committed (they're personal data), so this writes
the minimum valid FIT binary: a 14-byte header, one definition message and
one data message per lap or record, and the trailing CRC. fitdecode verifies the CRC, so
a bug here shows up as a FitError rather than silently wrong values.

Only `lap`, `record`, `sport` and `session` messages are supported, with the fields
sources/garmin.py's FIT parsers read. Values are given in real units (metres, seconds)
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
_RECORD_GLOBAL_NUM = 20
_SPORT_GLOBAL_NUM = 12
_SESSION_GLOBAL_NUM = 18
_SPORTS = {"generic": 0, "running": 1, "cycling": 2, "transition": 3}

# name: (field number, struct format, FIT base type, scale[, offset])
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

_RECORD_FIELDS = {
    "timestamp": (253, "I", 0x86, 1),  # seconds since the FIT epoch
    "heart_rate": (3, "B", 0x02, 1),  # 255 means "no reading"
    "altitude": (2, "H", 0x84, 5, 500),
    "cadence": (4, "B", 0x02, 1),  # strides/min on foot
    "distance": (5, "I", 0x86, 100),
    "speed": (6, "H", 0x84, 1000),
    "power": (7, "H", 0x84, 1),
    "fractional_cadence": (53, "B", 0x02, 128),
    "enhanced_speed": (73, "I", 0x86, 1000),
    "enhanced_altitude": (78, "I", 0x86, 5, 500),
}

_SPORT_FIELDS = {"sport": (0, "B", 0x00, 1)}

_SESSION_FIELDS = {"start_time": (2, "I", 0x86, 1), "sport": (5, "B", 0x00, 1)}


def _crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        for nibble in (byte & 0xF, (byte >> 4) & 0xF):
            tmp = _CRC_TABLE[crc & 0xF]
            crc = (crc >> 4) & 0x0FFF
            crc = crc ^ tmp ^ _CRC_TABLE[nibble]
    return crc


def build_fit(
    laps: list[dict],
    records: list[dict] | None = None,
    sport: str | None = None,
    sessions: list[dict] | None = None,
) -> bytes:
    """A raw .fit file with one message per dict in records, then the rest."""
    body = b""
    messages = [(_RECORD_GLOBAL_NUM, _RECORD_FIELDS, r) for r in records or []]
    messages += [(_LAP_GLOBAL_NUM, _LAP_FIELDS, lap) for lap in laps]
    if sport:
        messages.append((_SPORT_GLOBAL_NUM, _SPORT_FIELDS, {"sport": sport}))
    messages += [(_SESSION_GLOBAL_NUM, _SESSION_FIELDS, s) for s in sessions or []]
    for global_num, fields, message in messages:
        names = list(message)
        definition = struct.pack("<BBBHB", 0x40, 0, 0, global_num, len(names))
        values = b"\x00"  # data message header, local type 0
        for name in names:
            number, fmt, base_type, scale, *offset = fields[name]
            definition += struct.pack("<BBB", number, struct.calcsize(fmt), base_type)
            value = _SPORTS[message[name]] if name == "sport" else round(
                (message[name] + sum(offset)) * scale
            )
            values += struct.pack("<" + fmt, value)
        body += definition + values

    header = struct.pack("<BBHI4s", 14, 0x20, 2132, len(body), b".FIT")
    header += struct.pack("<H", _crc(header))
    body = header + body
    return body + struct.pack("<H", _crc(body))


def zip_fit(fit_bytes: bytes, name: str = "123_ACTIVITY.fit") -> bytes:
    """Wrap fit_bytes the way GET /download-service/files/activity/{id} does."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(name, fit_bytes)
    return buffer.getvalue()
