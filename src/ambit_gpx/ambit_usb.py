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

import struct
import subprocess
import sys
import time
import hashlib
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
GPS_ORBIT_START = 0x000704E0
GPS_ORBIT_CHUNK_SIZE = 0x0400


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
    crc = init
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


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
    while pos < len(data) - 1:
        tid = data[pos]
        tlen = data[pos + 1]
        pos += 2
        if tlen == 0xFF and pos + 4 <= len(data):
            tlen = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        if pos + tlen > len(data):
            break
        entries.append((tid, data[pos:pos + tlen]))
        pos += tlen
    return entries


class AmbitUSB:
    """Low-level USB HID connection to Suunto Ambit3 Peak."""

    def __init__(self):
        self._dev: hid.device | None = None
        self._seq: int = 0

    def connect(self, vid: int = VID, pid: int = PID, kill_sds: bool = True) -> DeviceInfo:
        """Open HID device with legacy mode init. Returns device info."""
        if kill_sds:
            self._kill_sds()

        self._dev = hid.device()
        try:
            self._dev.open(vid, pid)
        except OSError as e:
            self._dev = None
            raise RuntimeError(
                f"Could not open the watch over USB ({e}). Check the connection and "
                "USB permissions. Quit Moveslink2 or any other app using the watch and retry."
            ) from e
        self._dev.set_nonblocking(0)
        self._seq = 0

        # Legacy mode device_info — REQUIRED to enable 0x0B commands
        _, sr, data = self.send_command(
            CMD_DEVICE_INFO,
            data=bytes([0x02, 0x48, 0x03, 0x00]),
            send_recv=1, fmt=0,
        )
        if sr != 2:
            raise RuntimeError(f"Legacy init failed: sr={sr} (expected 2)")

        return self._parse_device_info(data)

    def close(self, restart_sds: bool = True) -> None:
        """Close HID device."""
        if self._dev:
            self._dev.close()
            self._dev = None
        if restart_sds:
            self._restart_sds()

    def send_command(self, cmd: int, data: bytes = b"",
                     send_recv: int = 5, fmt: int = 9,
                     timeout_ms: int = 5000) -> tuple[int | None, int | None, bytes]:
        """Send command, receive full multi-packet response. Returns (cmd_echo, sr, payload).

        Stale/async response packets whose cmd_echo doesn't match are discarded
        so that a delayed watch notification from a previous command can't corrupt
        the response to this command.
        """
        packets = _build_packets(cmd, data, self._seq, send_recv, fmt)
        for pkt in packets:
            self._dev.write(b'\x00' + pkt)
        self._seq += 1

        # Attempt to receive the matching response, discarding stale packets.
        # The outer loop retries the whole receive when a mismatched first-packet
        # is detected; the inner loop collects all parts of a single response.
        max_discards = 8
        for _ in range(max_discards):
            parts_expected = 1
            parts_read = 0
            cmd_echo = None
            sr = None
            payload_len = 0
            first_chunk = b""
            continuation_chunks: dict[int, bytes] = {}

            while parts_read < parts_expected:
                raw = self._dev.read(PKT_SIZE, timeout_ms=timeout_ms)
                if not raw:
                    if parts_read == 0:
                        return None, None, b""
                    break
                rpkt = bytes(raw)
                pkt_type = rpkt[2]

                if pkt_type == MP_FIRST:
                    parts_expected = struct.unpack_from("<H", rpkt, 4)[0]
                    cmd_echo = struct.unpack_from(">H", rpkt, 8)[0]
                    sr = struct.unpack_from("<H", rpkt, 10)[0]
                    payload_len = struct.unpack_from("<I", rpkt, 16)[0]
                    chunk_len = rpkt[3] - 12
                    chunk = min(chunk_len, payload_len)
                    first_chunk = bytes(rpkt[20:20 + chunk])
                    parts_read = 1
                elif pkt_type == MP_NEXT:
                    part_idx = struct.unpack_from("<H", rpkt, 4)[0]
                    chunk_len = rpkt[3]
                    continuation_chunks[part_idx] = bytes(rpkt[8:8 + chunk_len])
                    parts_read += 1

            # Accept this response only if cmd_echo matches what we sent.
            # Legacy init (cmd=0) is exempt — it echoes 0x0002 not 0x0000.
            if cmd == 0x0000 or cmd_echo == cmd:
                break
            # Stale response: discard and wait for the next one.

        # Reassemble in correct order
        all_data = first_chunk
        for idx in sorted(continuation_chunks.keys()):
            all_data += continuation_chunks[idx]
        # Trim to declared payload length
        return cmd_echo, sr, all_data[:payload_len]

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

            chunk_data = None
            for attempt in range(max_retries):
                if attempt > 0:
                    self._drain_stale_packets()
                    time.sleep(0.05)

                cmd_echo, sr, data = self.send_command(CMD_LOG_READ, payload)
                if sr != 10:
                    raise RuntimeError(f"Flash read failed at 0x{cur_addr:08x}: sr={sr}")
                # Response: 8-byte echo header (addr_echo u32 + len_echo u32) + actual data
                if len(data) < 8:
                    continue  # Truncated response, retry
                # Validate echo header matches our request
                echo_addr, echo_len = struct.unpack_from("<II", data, 0)
                if echo_addr != cur_addr or echo_len != read_len:
                    # Stale response from a previous command — drain and retry
                    self._drain_stale_packets()
                    continue
                actual = data[8:]
                if len(actual) == read_len:
                    chunk_data = actual
                    break
                # Short read — retry

            if chunk_data is None:
                raise RuntimeError(
                    f"Flash read at 0x{cur_addr:08x}: expected {read_len} bytes, "
                    f"got {len(data) - 8 if len(data) >= 8 else 0} after {max_retries} attempts"
                )

            result += chunk_data
            cur_addr += read_len
            remaining -= read_len

        return result

    def write_flash(self, addr: int, data: bytes) -> None:
        """Write data to flash memory via 0x0B1B (start) + 0x0B16 (chunks) + 0x0B18 (commit)."""
        self._drain_stale_packets()
        # Send write_start
        _, sr, _ = self.send_command(CMD_WRITE_START)
        if sr is not None and sr != 10:
            raise RuntimeError(f"Write start failed: sr={sr}")

        # Write in chunks
        chunk_size = 512
        offset = 0
        while offset < len(data):
            chunk = data[offset:offset + chunk_size]
            payload = struct.pack("<II", addr + offset, len(chunk)) + chunk
            _, sr, _ = self.send_command(CMD_DATA_WRITE, payload)
            if sr is not None and sr != 10:
                raise RuntimeError(f"Flash write failed at 0x{addr + offset:08x}: sr={sr}")
            offset += len(chunk)

        # Commit: data_tail_len tells the device the write is complete
        tail = struct.pack("<II", addr, len(data))
        self.send_command(CMD_DATA_TAIL, tail)

    def gps_orbit_header_read(self) -> bytes:
        """Read the current 8-byte assisted GPS orbit header from the watch."""
        self._drain_stale_packets()
        _, sr, data = self.send_command(CMD_GPS_ORBIT_HEAD, b"")
        if sr != 10 or len(data) < 9:
            raise RuntimeError(f"GPS orbit header read failed: sr={sr}, data={len(data)}B")
        return data[1:9]

    def gps_orbit_write(self, data: bytes, force: bool = False) -> dict:
        """Write assisted GPS orbit data to Ambit PMEM if it is newer."""
        from ambit_gpx.gps_orbit import header_from_orbit_data

        expected_header = header_from_orbit_data(data)
        self._drain_stale_packets()
        _, sr, _ = self.send_command(CMD_WRITE_START)
        if sr is not None and sr != 10:
            raise RuntimeError(f"GPS orbit write start failed: sr={sr}")

        current_header = self.gps_orbit_header_read()
        if current_header == expected_header and not force:
            return {"status": "up_to_date", "bytes": len(data), "header": current_header.hex()}

        length_header = struct.pack("<I", len(data))
        offset = 0
        address = GPS_ORBIT_START

        first_data_len = min(len(data), GPS_ORBIT_CHUNK_SIZE - len(length_header))
        first_chunk = length_header + data[:first_data_len]
        last_chunk_len = len(first_chunk)
        self._gps_orbit_write_chunk(address, first_chunk)
        offset += first_data_len
        address += GPS_ORBIT_CHUNK_SIZE

        while offset < len(data):
            chunk = data[offset:offset + GPS_ORBIT_CHUNK_SIZE]
            last_chunk_len = len(chunk)
            self._gps_orbit_write_chunk(address, chunk)
            offset += len(chunk)
            address += len(chunk)

        digest = hashlib.sha256(length_header + data).hexdigest().upper().encode("ascii")
        tail = struct.pack("<II", GPS_ORBIT_START, last_chunk_len) + digest
        _, sr, _ = self.send_command(CMD_DATA_TAIL, tail)
        if sr is not None and sr != 10:
            raise RuntimeError(f"GPS orbit finalize failed: sr={sr}")

        return {"status": "updated", "bytes": len(data), "header": expected_header.hex()}

    def _gps_orbit_write_chunk(self, address: int, chunk: bytes) -> None:
        payload = struct.pack("<II", address, len(chunk)) + chunk
        _, sr, _ = self.send_command(CMD_DATA_WRITE, payload)
        if sr is not None and sr != 10:
            raise RuntimeError(f"GPS orbit write failed at 0x{address:08x}: sr={sr}")

    def waypoint_count(self) -> int:
        """Get the number of user waypoints (POIs) stored on the watch."""
        self._drain_stale_packets()
        _, sr, data = self.send_command(CMD_WAYPOINT_COUNT, b"")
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
        _, sr, _ = self.send_command(CMD_WAYPOINT_WRITE, record)
        if sr is not None and sr != 10:
            raise RuntimeError(f"waypoint_write failed: sr={sr}")

    def nav_memory_delete(self) -> None:
        """Delete all navigation data (waypoints + routes) from the watch."""
        _, sr, _ = self.send_command(CMD_NAV_MEMORY_DELETE, b"")
        if sr is not None and sr != 10:
            raise RuntimeError(f"nav_memory_delete failed: sr={sr}")

    def get_memory_map(self) -> dict[str, MemArea]:
        """Read flash memory map via 0x0B21. Returns {name: MemArea}."""
        _, sr, data = self.send_command(CMD_MEMORY_MAP, b'\x00\x00\x00\x00')
        if sr != 10 or not data:
            raise RuntimeError(f"Memory map read failed: sr={sr}")

        sbem_offset = data.find(b'SBEM0102')
        if sbem_offset < 0:
            raise RuntimeError("No SBEM header in memory map response")

        entries = _parse_sbem_tlv(data[sbem_offset + 8:])
        areas = {}
        for tid, tdata in entries:
            if tid == 0x4A:
                null_pos = tdata.index(0)
                name = tdata[:null_pos].decode('utf-8', errors='replace')
                pos = null_pos + 1
                null_pos2 = tdata.index(0, pos)
                checksum = tdata[pos:null_pos2].decode('ascii', errors='replace')
                pos = null_pos2 + 1
                addr = struct.unpack_from("<I", tdata, pos)[0]
                size = struct.unpack_from("<I", tdata, pos + 4)[0]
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
        _, sr, _ = self.send_command(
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
        _, sr, _ = self.send_command(CMD_NAV_SESSION, b"")
        if sr is not None and sr != 10:
            raise RuntimeError(f"nav_session (0x0B26) failed: sr={sr}")

    def poi_read(self) -> list:
        """Read all user POIs via NSP command 0x0B24. Returns list of Poi objects.

        Sequence mirrors SDS: 0x0B26 (nav session) → 0x0B02 (count) → 0x0B24 (read).
        When there are no POIs the watch returns sr=258 (not an error — means empty).
        """
        from ambit_gpx.poi_format import decode_poi_payload
        self._nav_session()
        self.send_command(CMD_WAYPOINT_COUNT, b"")
        _, sr, data = self.send_command(CMD_POI_READ, b'\x00\x00\x00\x00')
        if sr == 258:
            return []   # watch signals "no POIs" with this code
        if sr != 10:
            raise RuntimeError(f"poi_read failed: sr={sr}")
        return decode_poi_payload(data)

    def poi_write(self, pois: list) -> None:
        """Replace all user POIs on the watch.

        Mirrors the full SDS write sequence:
          0x0B26 (nav session) → 0x0B02 + 0x0B24 (required read-init) →
          0x0B04 (delete all) → 0x0B25 × N (write each) → 0x1201 (finalize) →
          HID reconnect (watch rejects 0x0B24 in same session after write).

        The 0x0B02 + 0x0B24 read-init step is required; without it 0x0B25 is
        accepted (sr=10) but silently not committed.
        """
        from ambit_gpx.poi_format import encode_poi_payload, encode_finalize_payload
        self._nav_session()

        # Step 1: read-init (required before write — mirrors SDS protocol)
        self.send_command(CMD_WAYPOINT_COUNT, b"")
        self.send_command(CMD_POI_READ, b'\x00\x00\x00\x00')  # sr=258 if empty, ok

        # Step 2: delete all existing POIs
        _, sr, _ = self.send_command(CMD_NAV_MEMORY_DELETE, b"")
        if sr is not None and sr != 10:
            raise RuntimeError(f"poi_write: delete step failed: sr={sr}")

        # Step 3: write each POI individually
        for poi in pois:
            payload = encode_poi_payload([poi])
            _, sr, _ = self.send_command(CMD_POI_WRITE, payload)
            if sr is not None and sr != 10:
                raise RuntimeError(f"poi_write: write failed for '{poi.name}': sr={sr}")

        # Step 4: finalize
        fin = encode_finalize_payload(len(pois))
        self.send_command(CMD_POI_FINALIZE, fin)

        # Step 5: reset HID session so subsequent 0x0B24 reads work
        self._hid_reconnect()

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

    @staticmethod
    def _kill_sds():
        result = subprocess.run(["pgrep", "-f", "SDSApplicationServer"], capture_output=True)
        if result.returncode == 0:
            pids = result.stdout.decode().strip().split()
            subprocess.run(["kill", "-9"] + pids)
            time.sleep(0.5)

    @staticmethod
    def _restart_sds():
        sds_path = "/Applications/Suuntolink.app/Contents/Resources/app/SDSApplicationServer"
        try:
            subprocess.Popen(
                [sds_path, "9701"],
                cwd="/Applications/Suuntolink.app/Contents/Resources/app",
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass  # Suuntolink not installed, that's fine
