"""
Low-level USB HID transport for Suunto Ambit3 Peak.

Handles:
- HID device open/close (hidapi)
- NSP packet framing (CRC16-CCITT, multi-packet, sequence numbers)
- Legacy mode init (required to enable 0x0B flash commands)
- Flash memory read/write
- Memory map discovery (SBEM 0x0B21)

Derived from proven POC 4/5 code.
"""

from __future__ import annotations

import binascii
import hashlib
import math
import struct
import time
from dataclasses import dataclass

import hid

VID = 0x1493
PID = 0x001B
PKT_SIZE = 64
MP_FIRST = 0x5D
MP_NEXT = 0x5E

# Commands
CMD_DEVICE_INFO = 0x0000
CMD_WAYPOINT_COUNT = 0x0B02
CMD_WAYPOINT_READ = 0x0B03
CMD_NAV_MEMORY_DELETE = 0x0B04
CMD_WAYPOINT_WRITE = 0x0B05
CMD_GPS_ORBIT_HEAD = 0x0B15
CMD_DATA_WRITE = 0x0B16
CMD_LOG_READ = 0x0B17
CMD_DATA_TAIL = 0x0B18
CMD_WRITE_START = 0x0B1B
CMD_COMPACT_SERIAL = 0x0B1E
CMD_MEMORY_MAP = 0x0B21
CMD_NAV_SESSION = 0x0B26   # "start/reset navigation session" — required before 0x0B24/0x0B25
CMD_POI_READ = 0x0B24
CMD_POI_WRITE = 0x0B25
CMD_POI_FINALIZE = 0x1201
GPS_ORBIT_START = 0x000704E0  # validated Ambit3 Peak address
GPS_ORBIT_CHUNK_SIZE = 0x0400
ROUTES_START = 0x0014C080
ROUTES_CAPACITY = 130_000


@dataclass
class MemArea:
    name: str
    addr: int
    size: int
    checksum: str


@dataclass
class DeviceInfo:
    model: str
    serial: str
    firmware: tuple[int, int, int]


def crc16_ccitt_false(data: bytes, init: int = 0xFFFF) -> int:
    return binascii.crc_hqx(data, init)


def _build_packets(cmd: int, data: bytes = b"", seq: int = 0,
                   send_recv: int = 5, fmt: int = 9) -> list[bytes]:
    """Build one or more HID packets for a command."""
    datalen = len(data)
    total_parts = 1
    if datalen > 42:
        total_parts = 1 + ((datalen - 42 + 53) // 54)

    packets = []

    # First packet (0x5D)
    pkt = bytearray(PKT_SIZE)
    chunk_len = min(42, datalen)
    pkt[0] = 0x3F
    pkt[1] = chunk_len + 12 + 8
    pkt[2] = MP_FIRST
    pkt[3] = chunk_len + 12
    struct.pack_into("<H", pkt, 4, total_parts)
    struct.pack_into(">H", pkt, 8, cmd)
    struct.pack_into("<H", pkt, 10, send_recv)
    struct.pack_into("<H", pkt, 12, fmt)
    struct.pack_into("<H", pkt, 14, seq)
    struct.pack_into("<I", pkt, 16, datalen)
    if data:
        pkt[20:20 + chunk_len] = data[:chunk_len]
    hdr_crc = crc16_ccitt_false(bytes(pkt[2:6]))
    struct.pack_into("<H", pkt, 6, hdr_crc)
    ml = chunk_len + 12
    pay_crc = crc16_ccitt_false(bytes(pkt[8:8 + ml]), init=hdr_crc)
    struct.pack_into("<H", pkt, chunk_len + 12 + 8, pay_crc)
    packets.append(bytes(pkt))

    # Continuation packets (0x5E)
    offset = chunk_len
    for i in range(1, total_parts):
        pkt = bytearray(PKT_SIZE)
        remaining = datalen - offset
        chunk_len = min(54, remaining)
        pkt[0] = 0x3F
        pkt[1] = chunk_len + 8
        pkt[2] = MP_NEXT
        pkt[3] = chunk_len
        struct.pack_into("<H", pkt, 4, i)
        hdr_crc = crc16_ccitt_false(bytes(pkt[2:6]))
        struct.pack_into("<H", pkt, 6, hdr_crc)
        pkt[8:8 + chunk_len] = data[offset:offset + chunk_len]
        pay_crc = crc16_ccitt_false(bytes(pkt[8:8 + chunk_len]), init=hdr_crc)
        struct.pack_into("<H", pkt, chunk_len + 8, pay_crc)
        packets.append(bytes(pkt))
        offset += chunk_len

    return packets


def _parse_sbem_tlv(data: bytes) -> list[tuple[int, bytes]]:
    """Parse SBEM TLV entries."""
    entries = []
    pos = 0
    while pos < len(data):
        if len(data) - pos < 2:
            raise RuntimeError("Truncated memory map header")
        tid = data[pos]
        tlen = data[pos + 1]
        pos += 2
        if tlen == 0xFF:
            if pos + 4 > len(data):
                raise RuntimeError("Truncated memory map length")
            tlen = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        if pos + tlen > len(data):
            raise RuntimeError("Truncated memory map record")
        entries.append((tid, data[pos:pos + tlen]))
        pos += tlen
    return entries


class AmbitUSB:
    """Low-level USB HID connection to Suunto Ambit3 Peak."""

    def __init__(self):
        self._dev: hid.device | None = None
        self._seq: int = 0

    def connect(self, vid: int = VID, pid: int = PID) -> DeviceInfo:
        """Open HID without changing which other applications are running."""
        self._dev = hid.device()
        try:
            self._dev.open(vid, pid)
        except OSError as e:
            self._dev = None
            raise RuntimeError(
                f"Could not open the watch over USB ({e}). Check the connection and "
                "USB permissions. Quit Moveslink2, SuuntoLink or other apps using the watch and retry."
            ) from e
        try:
            self._dev.set_nonblocking(0)
            self._seq = 0
            # Legacy device_info enables the flash commands.
            _, sr, data = self._read_command(
                CMD_DEVICE_INFO, b"\x02\x48\x03\x00", send_recv=1, fmt=0,
            )
            if sr != 2 or len(data) < 36:
                raise RuntimeError(f"Legacy init failed: sr={sr}, data={len(data)}B")
            return self._parse_device_info(data)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._dev is not None:
            self._dev.close()
            self._dev = None

    def _receive_packet(self, deadline: float) -> bytes:
        remaining = math.ceil(1000 * (deadline - time.monotonic()))
        if remaining <= 0:
            raise RuntimeError("USB response timed out")
        raw = self._dev.read(PKT_SIZE, timeout_ms=remaining)
        if not raw:
            raise RuntimeError("USB response timed out")
        p = bytes(raw)
        if (len(p) != PKT_SIZE or p[0] != 0x3F or p[2] not in (MP_FIRST, MP_NEXT)
                or p[3] > 54 or p[1] != 8 + p[3] or (p[2] == MP_FIRST and p[3] < 12)):
            raise RuntimeError("Invalid USB packet framing")
        end = 8 + p[3]
        crc = crc16_ccitt_false(p[2:6])
        if (crc != struct.unpack_from("<H", p, 6)[0]
                or crc16_ccitt_false(p[8:end], crc) != struct.unpack_from("<H", p, end)[0]):
            raise RuntimeError("USB packet checksum mismatch")
        return p

    def send_command(self, cmd: int, data: bytes = b"",
                     send_recv: int = 5, fmt: int = 9,
                     timeout_ms: int = 5000) -> tuple[int, int, bytes]:
        """Accept only one complete response to this particular request."""
        seq = self._seq
        self._seq = (seq + 1) & 0xFFFF
        for pkt in _build_packets(cmd, data, seq, send_recv, fmt):
            if self._dev.write(b'\x00' + pkt) < PKT_SIZE:
                raise RuntimeError(f"Short USB write for 0x{cmd:04x}")

        deadline = time.monotonic() + timeout_ms / 1000
        for _ in range(8):
            p = self._receive_packet(deadline)
            if p[2] != MP_FIRST:
                continue  # trailing part of an old response
            echo = struct.unpack_from(">H", p, 8)[0]
            sr, _, reply_seq, length = struct.unpack_from("<HHHI", p, 10)
            if reply_seq != seq or echo != (2 if cmd == CMD_DEVICE_INFO else cmd):
                continue
            count = struct.unpack_from("<H", p, 4)[0]
            if count != 1 + (max(0, length - 42) + 53) // 54:
                raise RuntimeError("Incorrect USB packet count")
            payload = bytearray(p[20:8 + p[3]])
            for index in range(1, count):
                p = self._receive_packet(deadline)
                if p[2] != MP_NEXT or struct.unpack_from("<H", p, 4)[0] != index:
                    raise RuntimeError("Missing or out-of-order USB packet")
                payload.extend(p[8:8 + p[3]])
            if len(payload) != length:
                raise RuntimeError("USB payload length mismatch")
            return echo, sr, bytes(payload)
        raise RuntimeError(f"No matching USB response for 0x{cmd:04x}")

    def _read_command(self, cmd: int, data: bytes = b"", **kwargs) -> tuple[int, int, bytes]:
        """A lost HID frame is recoverable only for idempotent reads."""
        if cmd not in (CMD_DEVICE_INFO, CMD_MEMORY_MAP, CMD_GPS_ORBIT_HEAD,
                       CMD_WAYPOINT_COUNT, CMD_POI_READ):
            raise ValueError("Command cannot be retried")
        for attempt in range(3):
            try:
                return self.send_command(cmd, data, **kwargs)
            except RuntimeError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
                self._drain_stale_packets()

    def _ack(self, cmd: int, data: bytes = b"") -> bytes:
        echo, sr, response = self.send_command(cmd, data)
        if echo != cmd or sr != 10:
            raise RuntimeError(f"USB command 0x{cmd:04x} failed: sr={sr}")
        return response

    def read_flash(self, addr: int, length: int) -> bytes:
        """Read data from flash memory via 0x0B17. Returns raw bytes (no 8-byte echo header)."""
        if length == 0:
            return b""
        chunk_size = 512
        max_retries = 3
        result = b""
        remaining = length
        cur_addr = addr
        # Drain any stale packets left from previous operations
        self._drain_stale_packets()

        while remaining > 0:
            read_len = min(chunk_size, remaining)
            payload = struct.pack("<II", cur_addr, read_len)

            for attempt in range(max_retries):
                if attempt:
                    time.sleep(0.05)
                    self._drain_stale_packets()
                try:
                    data = self._ack(CMD_LOG_READ, payload)
                    if len(data) != read_len + 8 or data[:8] != payload:
                        raise RuntimeError("Flash read address or length mismatch")
                    result += data[8:]
                    break
                except RuntimeError as exc:
                    if attempt == max_retries - 1:
                        raise RuntimeError(f"Flash read failed at 0x{cur_addr:08x}: {exc}") from exc

            cur_addr += read_len
            remaining -= read_len

        return result

    def write_flash(self, addr: int, data: bytes) -> None:
        """Commit a route table, only at the known, mapped route address."""
        area = self.get_memory_map().get("Routes")
        if (area is None or addr != ROUTES_START or addr != area.addr
                or not data or len(data) > min(area.size, ROUTES_CAPACITY)):
            raise RuntimeError("Invalid route flash destination or size")
        self._drain_stale_packets()
        self._ack(CMD_WRITE_START)

        # Write in chunks
        chunk_size = 512
        offset = 0
        while offset < len(data):
            chunk = data[offset:offset + chunk_size]
            payload = struct.pack("<II", addr + offset, len(chunk)) + chunk
            self._ack(CMD_DATA_WRITE, payload)
            offset += len(chunk)

        # Commit: data_tail_len tells the device the write is complete
        tail = struct.pack("<II", addr, len(data))
        self._ack(CMD_DATA_TAIL, tail)
        if self.read_flash(addr, len(data)) != data:
            raise RuntimeError("Route write verification failed")

    def gps_orbit_header_read(self) -> bytes:
        """Read the current 8-byte assisted GPS orbit header from the watch."""
        self._drain_stale_packets()
        _, sr, data = self._read_command(CMD_GPS_ORBIT_HEAD)
        if sr != 10 or len(data) < 9:
            raise RuntimeError(f"GPS orbit header read failed: sr={sr}, data={len(data)}B")
        return data[1:9]

    def _read_stored_orbit(self, area: MemArea) -> bytes:
        """Read the length-prefixed file covered by the GPS area's checksum."""
        from ambit_gpx.gps_orbit import GPS_ORBIT_MAX_SIZE, GPS_ORBIT_MIN_SIZE, validate_orbit_data

        prefix = self.read_flash(area.addr, 4)
        size = int.from_bytes(prefix, "little")
        if len(prefix) != 4 or not GPS_ORBIT_MIN_SIZE <= size <= min(GPS_ORBIT_MAX_SIZE, area.size - 4):
            raise RuntimeError("Invalid stored GPS file size")
        stored = self.read_flash(area.addr, size + 4)
        if len(stored) != size + 4 or stored[:4] != prefix:
            raise RuntimeError("Incomplete or changed stored GPS file")
        if hashlib.sha256(stored).hexdigest() != area.checksum.lower():
            raise RuntimeError("Stored GPS file checksum mismatch")
        validate_orbit_data(stored[4:])
        return stored[4:]

    def gps_orbit_write(self, data: bytes, force: bool = False) -> dict:
        """Write only a complete legacy orbit file in the mapped GPS area."""
        from ambit_gpx.gps_orbit import (
            header_from_orbit_data, orbit_time, validate_orbit_data,
        )

        validate_orbit_data(data)
        mem = self.get_memory_map()
        area = mem.get("GpsSGEE")
        if area is None or area.addr != GPS_ORBIT_START:
            raise RuntimeError("Missing or unsupported GPS memory map")
        blob = struct.pack("<I", len(data)) + data
        if len(blob) > area.size or any(
            a is not area and a.addr < area.addr + len(blob) and a.addr + a.size > area.addr
            for a in mem.values()
        ):
            raise RuntimeError("GPS data does not fit in the mapped GPS area")

        expected_header = header_from_orbit_data(data)
        if not force:
            current = self.gps_orbit_header_read()
            if not any(current):
                # The Peak can return zeros outside a write session even with
                # a valid file. Only trust a bounded, checksum-verified copy.
                try:
                    current = header_from_orbit_data(self._read_stored_orbit(area))
                except RuntimeError as exc:
                    raise RuntimeError(f"Cannot verify GPS freshness: {exc}. "
                                       "Use --force only with a trusted file.") from exc
            if current == expected_header:
                return {"status": "up_to_date", "bytes": len(data), "header": current.hex()}
            if orbit_time(expected_header) < orbit_time(current):
                raise RuntimeError("GPS file is older than the watch data. Use --force to downgrade.")

        self._ack(CMD_WRITE_START)
        for offset in range(0, len(blob), GPS_ORBIT_CHUNK_SIZE):
            chunk = blob[offset:offset + GPS_ORBIT_CHUNK_SIZE]
            self._ack(CMD_DATA_WRITE, struct.pack("<II", area.addr + offset, len(chunk)) + chunk)

        # The GPS commit uses the last chunk length and digest, unlike routes.
        digest = hashlib.sha256(blob).hexdigest().upper().encode("ascii")
        self._ack(CMD_DATA_TAIL, struct.pack("<II", area.addr, len(chunk)) + digest)
        if self.read_flash(area.addr, len(blob)) != blob:
            raise RuntimeError("GPS orbit write verification failed")
        return {"status": "updated", "bytes": len(data), "header": expected_header.hex()}

    def waypoint_count(self) -> int:
        """Get the number of user waypoints (POIs) stored on the watch."""
        self._drain_stale_packets()
        _, sr, data = self._read_command(CMD_WAYPOINT_COUNT)
        if sr != 10 or len(data) < 2:
            raise RuntimeError(f"waypoint_count failed: sr={sr}, data={len(data)}B")
        return struct.unpack_from("<H", data, 0)[0]

    def waypoint_read_raw(self, index: int, record_size: int) -> bytes:
        """Read a single waypoint record by index. Returns the raw packed bytes."""
        # Request payload is a zeroed waypoint record with the target index in the first u16
        req = bytearray(record_size)
        struct.pack_into("<H", req, 0, index)
        self._drain_stale_packets()
        _, sr, data = self.send_command(CMD_WAYPOINT_READ, bytes(req))
        if sr != 10:
            raise RuntimeError(f"waypoint_read({index}) failed: sr={sr}")
        if len(data) < record_size:
            raise RuntimeError(
                f"waypoint_read({index}) short reply: got {len(data)}B, need {record_size}B"
            )
        return data[:record_size]

    def waypoint_write_raw(self, record: bytes) -> None:
        """Write a single waypoint record (raw packed bytes)."""
        self._ack(CMD_WAYPOINT_WRITE, record)

    def nav_memory_delete(self) -> None:
        """Clear the user POIs during a replacement on the Ambit3 Peak."""
        self._ack(CMD_NAV_MEMORY_DELETE)

    def get_memory_map(self) -> dict[str, MemArea]:
        """Read flash memory map via 0x0B21. Returns {name: MemArea}."""
        _, sr, data = self._read_command(CMD_MEMORY_MAP, bytes(4))
        if sr != 10 or not data:
            raise RuntimeError(f"Memory map read failed: sr={sr}")

        sbem_offset = data.find(b'SBEM0102')
        if sbem_offset < 0:
            raise RuntimeError("No SBEM header in memory map response")

        entries = _parse_sbem_tlv(data[sbem_offset + 8:])
        areas = {}
        for tid, tdata in entries:
            if tid == 0x4A:
                try:
                    raw_name, raw_checksum, bounds = tdata.split(bytes(1), 2)
                    name = raw_name.decode("ascii")
                    checksum = raw_checksum.decode("ascii")
                    addr, size = struct.unpack("<II", bounds)
                except (ValueError, struct.error) as exc:
                    raise RuntimeError("Malformed memory map record") from exc
                if not name or name in areas or size == 0 or addr + size > 2**32:
                    raise RuntimeError("Invalid memory map area")
                if any(addr < a.addr + a.size and addr + size > a.addr for a in areas.values()):
                    raise RuntimeError("Overlapping memory map areas")
                areas[name] = MemArea(name=name, addr=addr, size=size, checksum=checksum)

        return areas

    def _hid_reconnect(self) -> None:
        """Close and reopen the HID device and redo the legacy init.

        Required after POI write operations (0x0B04/0x0B25/0x1201) because the
        watch's NSP state machine does not allow a 0x0B24 read in the same
        connection after a write sequence — it returns sr=258 until the HID
        session is reset. Suuntolink always disconnects/reconnects between write
        and subsequent read operations.
        """
        if self._dev:
            self._dev.close()
        # Retry with backoff: the watch occasionally needs more than 300 ms
        # to make the HID device available again after a write sequence.
        for attempt in range(4):
            time.sleep(0.3 * (attempt + 1))
            try:
                self._dev = hid.device()
                self._dev.open(VID, PID)
                break
            except OSError:
                if attempt == 3:
                    raise
        self._dev.set_nonblocking(0)
        self._seq = 0
        _, sr, _ = self._read_command(
            CMD_DEVICE_INFO,
            data=bytes([0x02, 0x48, 0x03, 0x00]),
            send_recv=1, fmt=0,
        )
        if sr != 2:
            raise RuntimeError(f"Legacy re-init after POI write failed: sr={sr}")

    def _nav_session(self) -> None:
        """Send 0x0B26 to reset the watch's navigation session state.

        Required before 0x0B24 (read) and before the 0x0B04+0x0B25+0x1201 write
        sequence.
        """
        self._drain_stale_packets()
        self._ack(CMD_NAV_SESSION)

    def poi_read(self) -> list:
        """Read all user POIs via NSP command 0x0B24. Returns list of Poi objects.

        Sequence mirrors SDS: 0x0B26 (nav session) → 0x0B02 (count) → 0x0B24 (read).
        When there are no POIs the watch returns sr=258 (not an error — means empty).
        """
        from ambit_gpx.poi_format import decode_poi_payload
        self._nav_session()
        count = self.waypoint_count()
        _, sr, data = self._read_command(CMD_POI_READ, bytes(4))
        if sr == 258 and count == 0:
            return []
        if sr != 10:
            raise RuntimeError(f"poi_read failed: sr={sr}")
        pois = decode_poi_payload(data)
        if len(pois) != count:
            raise RuntimeError(f"Expected {count} POIs but received {len(pois)}")
        return pois

    def poi_write(self, pois: list) -> None:
        """Replace all user POIs on the watch.

        Mirrors the full SDS write sequence:
          0x0B26 (nav session) → 0x0B02 + 0x0B24 (required read-init) →
          0x0B04 (delete all) → 0x0B25 × N (write each) → 0x1201 (finalize) →
          HID reconnect (watch rejects 0x0B24 in same session after write).

        The 0x0B02 + 0x0B24 read-init step is required; without it 0x0B25 is
        accepted (sr=10) but silently not committed.
        """
        from collections import Counter
        from pathlib import Path
        from tempfile import NamedTemporaryFile

        from ambit_gpx.gpx_convert import waypoints_to_gpx
        from ambit_gpx.poi_format import (
            decode_poi_payload, encode_poi_payload, encode_finalize_payload,
        )

        finalize = encode_finalize_payload(len(pois))
        records = [encode_poi_payload([poi]) for poi in pois]
        expected = [decode_poi_payload(record)[0] for record in records]
        original = self.poi_read()  # required read-init
        backup = None
        if original:
            for poi in original:
                encode_poi_payload([poi])  # ensure the snapshot can be restored
            gpx = waypoints_to_gpx([
                dict(Name=p.name, Latitude=p.latitude, Longitude=p.longitude,
                     Type=p.nsp_type, Timestamp=p.timestamp)
                for p in original
            ])
            directory = Path.home() / ".ambit-gpx"
            directory.mkdir(mode=0o700, exist_ok=True)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                    prefix="recovery-", suffix=".gpx", delete=False) as f:
                f.write(gpx.to_xml())
                backup = Path(f.name)

        def key(p):
            return p.name, p.latitude, p.longitude, p.nsp_type, p.timestamp

        try:
            self.nav_memory_delete()
            for payload in records:
                self._ack(CMD_POI_WRITE, payload)
            self._ack(CMD_POI_FINALIZE, finalize)
            self._hid_reconnect()
            if Counter(map(key, self.poi_read())) != Counter(map(key, expected)):
                raise RuntimeError("POI write verification failed")
        except (RuntimeError, OSError) as exc:
            if backup is not None:
                raise RuntimeError(f"{exc}. Original waypoints saved to {backup}") from exc
            raise
        if backup is not None:
            backup.unlink()

    def _drain_stale_packets(self) -> int:
        """Drain any stale packets from the HID read buffer. Returns count drained."""
        self._dev.set_nonblocking(1)
        count = 0
        while True:
            pkt = self._dev.read(PKT_SIZE)
            if not pkt:
                break
            count += 1
        self._dev.set_nonblocking(0)
        return count

    def _parse_device_info(self, data: bytes) -> DeviceInfo:
        model = data[:16].split(b'\x00')[0].decode('ascii', errors='replace') if data else ""
        serial = ""
        if len(data) >= 32:
            serial = data[16:32].split(b'\x00')[0].decode('ascii', errors='replace')
        fw = (0, 0, 0)
        if len(data) >= 36:
            fw = (data[32], data[33], data[34])
        return DeviceInfo(model=model, serial=serial, firmware=fw)
