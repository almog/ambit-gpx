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
SDS_TYPE_GENERIC = 0
MAX_POIS = 250
_SBEM_MARKER = b"SBEM0102U/"     # 10 bytes, written at start of each record
_SBEM_PREFIX = b"SBEM0102"       # 8 bytes, used in finalize payload


def waypoint_type(wp: dict, backend: str) -> int:
    """Only the generic category has a verified mapping between protocols."""
    if backend == "usb":
        native, foreign, source = "Type", "_type", "sds"
        generic, foreign_generic = NSP_TYPE_GENERIC, SDS_TYPE_GENERIC
    elif backend == "sds":
        native, foreign, source = "_type", "Type", "usb"
        generic, foreign_generic = SDS_TYPE_GENERIC, NSP_TYPE_GENERIC
    else:
        raise ValueError(f"Unknown waypoint backend: {backend}")

    if native in wp:
        return wp[native]
    if foreign in wp and wp[foreign] != foreign_generic:
        raise RuntimeError(
            f"Cannot preserve the icon for '{wp['Name']}' with --backend {backend}. "
            f"Use --backend {source} to restore this waypoint."
        )
    return generic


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
    if not (-90 <= poi.latitude <= 90 and -180 <= poi.longitude <= 180):
        raise RuntimeError("Invalid waypoint coordinates")
    if not isinstance(poi.nsp_type, int) or not 0 <= poi.nsp_type <= 65535:
        raise RuntimeError("Invalid waypoint type")
    if not poi.name.isascii() or not poi.name.isprintable() or not 1 <= len(poi.name) <= 15:
        raise RuntimeError("USB waypoint names require 1 to 15 printable ASCII characters")
    name_bytes = poi.name.encode("ascii")
    if len(name_bytes) < _MIN_NAME_LEN:
        name_bytes = name_bytes.ljust(_MIN_NAME_LEN)  # pad with spaces to meet min
    timestamp = poi.timestamp or _utc_timestamp()
    try:
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise RuntimeError("Invalid waypoint timestamp") from exc
    if len(timestamp) != 19 or not timestamp.isascii():
        raise RuntimeError("Invalid waypoint timestamp")
    ts = timestamp.encode("ascii")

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
    if not 0 <= total_count <= MAX_POIS:
        raise RuntimeError(f"Watch supports at most {MAX_POIS} waypoints")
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
    if len(data) < 5 or data[:4] != bytes(4):
        raise RuntimeError("Invalid POI response header")

    pos = 5
    pois = []
    for _ in range(data[4]):
        if data[pos + 1:pos + 11] not in (_SBEM_MARKER, b"SBEM0102U)"):
            raise RuntimeError("Missing POI record marker")
        pos += 11
        end = data.find(b"\x00\x00", pos)
        if end < pos or end - pos > 15 or end + 35 > len(data):
            raise RuntimeError("Invalid or truncated POI record")
        try:
            name = data[pos:end].decode("ascii").rstrip()
            ts = data[end + 2:end + 21].decode("ascii")
        except UnicodeDecodeError as exc:
            raise RuntimeError("Invalid POI name or timestamp") from exc
        kind, lat, lon = struct.unpack_from("<Hii", data, end + 25)
        if abs(lat) > 90 * COORD_SCALE or abs(lon) > 180 * COORD_SCALE:
            raise RuntimeError("Invalid POI coordinates")
        pois.append(Poi(name, lat / COORD_SCALE, lon / COORD_SCALE, kind, ts))
        pos = end + 35
    if pos != len(data):
        raise RuntimeError("Unexpected trailing POI data")
    return pois
