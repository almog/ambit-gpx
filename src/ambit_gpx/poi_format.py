"""
SBEM POI binary format for Suunto Ambit3 NSP commands 0x0B24/0x0B25/0x1201.

Format reverse-engineered from USB HID traffic capture of SDSApplicationServer.

Payload structure for 0x0B24 request / 0x0B25 write:
  [0-3]  u32 LE  start_index (always 0)
  [4]    u8      record count

  Per record (46 + len(name) bytes):
    offset 0        u8     flags (1=new/write, 0=existing/read)
    offset 1..10    10s    "SBEM0102U/"
    offset 11..11+N Ns     name bytes (ASCII, no null)
    offset 11+N     u8     0x00 (null terminator 1)
    offset 12+N     u8     0x00 (null terminator 2)
    offset 13+N..   19s    ISO8601 UTC timestamp "YYYY-MM-DDTHH:MM:SS"
    offset 32+N..   4s     0x00 × 4 padding
    offset 36+N..   u16 LE NSP waypoint type (9 = generic POI)
    offset 38+N..   i32 LE latitude  × 10^7
    offset 42+N..   i32 LE longitude × 10^7

Payload for 0x1201 (finalize write), fixed 19 bytes:
  [0-3]   00 00 00 00   index
  [4]     count         number of POIs written
  [5]     00
  [6-13]  "SBEM0102"
  [14-15] ff 35         fixed marker bytes
  [16]    count
  [17-18] 01 00
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone

COORD_SCALE = 10_000_000          # lat/lon stored as i32 × 1e-7
NSP_TYPE_GENERIC = 9              # SDS type 0 → NSP type 9 (generic POI)
_SBEM_MARKER = b"SBEM0102U/"     # 10 bytes, written at start of each record
_SBEM_PREFIX = b"SBEM0102"       # 8 bytes, used in finalize payload


@dataclass
class Poi:
    name: str
    latitude: float
    longitude: float
    nsp_type: int = NSP_TYPE_GENERIC
    timestamp: str = field(default="")   # "YYYY-MM-DDTHH:MM:SS"; auto-filled if empty


# ---------------------------------------------------------------------------
# Encode
# ---------------------------------------------------------------------------

def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


_MIN_NAME_LEN = 12   # watch requires ≥12-char name field (63-byte minimum payload)


def _encode_poi_record(poi: Poi, flags: int = 1) -> bytes:
    """Encode one variable-length POI record (no outer index/count)."""
    name_bytes = poi.name.encode("ascii", errors="replace")[:15]
    if len(name_bytes) < _MIN_NAME_LEN:
        name_bytes = name_bytes.ljust(_MIN_NAME_LEN)  # pad with spaces to meet min
    ts = (poi.timestamp[:19] if poi.timestamp else _utc_timestamp()).encode("ascii")
    assert len(ts) == 19, f"bad timestamp length: {ts!r}"

    rec = bytearray()
    rec.append(flags)
    rec += _SBEM_MARKER                                  # 10 bytes
    rec += name_bytes                                    # N bytes
    rec += b'\x00\x00'                                   # 2 null terminators
    rec += ts                                            # 19 bytes
    rec += b'\x00\x00\x00\x00'                          # 4 null padding
    rec += struct.pack("<H", poi.nsp_type)               # u16 type
    rec += struct.pack("<i", round(poi.latitude  * COORD_SCALE))
    rec += struct.pack("<i", round(poi.longitude * COORD_SCALE))
    return bytes(rec)


def encode_poi_payload(pois: list[Poi], start_index: int = 0) -> bytes:
    """Build the full 0x0B25 write payload (prefix + count + records)."""
    buf = struct.pack("<I", start_index)   # u32 start index
    buf += bytes([len(pois)])              # u8 count
    for poi in pois:
        buf += _encode_poi_record(poi)
    return buf


def encode_finalize_payload(total_count: int) -> bytes:
    """Build the 0x1201 finalize payload (fixed 19 bytes)."""
    buf = bytearray(19)
    buf[4] = total_count
    buf[6:14] = _SBEM_PREFIX
    buf[14] = 0xFF
    buf[15] = 0x35
    buf[16] = total_count
    buf[17] = 0x01
    return bytes(buf)


# ---------------------------------------------------------------------------
# Decode
# ---------------------------------------------------------------------------

def decode_poi_payload(data: bytes) -> list[Poi]:
    """Parse a 0x0B24 response payload into a list of Poi objects."""
    if len(data) < 5:
        return []

    count = data[4]
    pos = 5
    pois: list[Poi] = []

    for _ in range(count):
        if pos >= len(data):
            break

        _flags = data[pos]
        pos += 1

        # Skip 10-byte SBEM marker ("SBEM0102U/" or "SBEM0102U)")
        pos += 10

        # Read name: up to first pair of consecutive null bytes
        name_start = pos
        while pos + 1 < len(data):
            if data[pos] == 0 and data[pos + 1] == 0:
                break
            pos += 1
        name = data[name_start:pos].decode("ascii", errors="replace").rstrip()
        pos += 2  # consume the two null terminators

        # 19-byte ISO8601 timestamp
        ts = ""
        if pos + 19 <= len(data):
            ts = data[pos:pos + 19].decode("ascii", errors="replace")
        pos += 19

        # 4 null padding bytes
        pos += 4

        # u16 NSP type
        nsp_type = NSP_TYPE_GENERIC
        if pos + 2 <= len(data):
            nsp_type = struct.unpack_from("<H", data, pos)[0]
        pos += 2

        # i32 lat, i32 lon
        lat = lon = 0.0
        if pos + 8 <= len(data):
            lat = struct.unpack_from("<i", data, pos)[0] / COORD_SCALE
            lon = struct.unpack_from("<i", data, pos + 4)[0] / COORD_SCALE
        pos += 8

        pois.append(Poi(name=name, latitude=lat, longitude=lon,
                        nsp_type=nsp_type, timestamp=ts))

    return pois
