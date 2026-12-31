import hashlib
import struct
from unittest.mock import MagicMock, Mock, patch

import pytest

from ambit_gpx import ambit_usb as usb
from ambit_gpx.gps_orbit import header_from_orbit_data, load_gps_orbit_data


def orbit(day=15):
    data = bytearray(122 + 42 * 800)
    data[:4] = bytes.fromhex("62123709")
    struct.pack_into(">HBBI", data, 6, 2026, 12, day, 36000)
    struct.pack_into(">42H", data, 34, *([800] * 42))
    return bytes(data)


def test_header_from_orbit_data_swaps_expected_bytes():
    data = bytes(range(32))
    assert header_from_orbit_data(data) == bytes([7, 6, 8, 9, 13, 12, 11, 10])


def test_header_from_short_data_raises():
    with pytest.raises(RuntimeError, match="too short"):
        header_from_orbit_data(b"short")


def test_load_gps_orbit_data_from_file(tmp_path):
    source = tmp_path / "gps.bin"
    payload = orbit()
    source.write_bytes(payload)
    assert load_gps_orbit_data(str(source)) == payload


def test_load_gps_orbit_data_rejects_short_file(tmp_path):
    source = tmp_path / "gps.bin"
    source.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="too short"):
        load_gps_orbit_data(str(source))


def test_load_gps_orbit_data_downloads_when_no_source():
    response = MagicMock()
    response.__enter__.return_value.read.return_value = orbit()
    response.__exit__.return_value = False
    with patch("urllib.request.urlopen", return_value=response):
        data = load_gps_orbit_data()
    assert data == orbit()


def test_load_gps_orbit_data_falls_back_to_curl():
    completed = MagicMock(stdout=orbit())
    with patch("urllib.request.urlopen", side_effect=OSError("ssl")), \
         patch("subprocess.run", return_value=completed) as run:
        data = load_gps_orbit_data()
    assert data == orbit()
    assert run.call_args[0][0][0] == "curl"


def test_load_gps_orbit_data_download_failure_is_runtime_error():
    with patch("urllib.request.urlopen", side_effect=OSError("ssl")), \
         patch("subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(RuntimeError, match="Failed to download"):
            load_gps_orbit_data()


def gps_usb(size=140000):
    u = usb.AmbitUSB()
    area = usb.MemArea("GpsSGEE", usb.GPS_ORBIT_START, size, "")
    u.get_memory_map = Mock(return_value={"GpsSGEE": area})
    u.gps_orbit_header_read = Mock(return_value=header_from_orbit_data(orbit(14)))
    u.send_command = Mock(side_effect=lambda c, *args: (c, 10, b""))
    u.read_flash = Mock(return_value=struct.pack("<I", len(orbit())) + orbit())
    return u


@pytest.mark.parametrize("data", [b"x" * 140000, b"x" * 40000, orbit()[:-1], orbit(0)])
def test_bad_gps_data_never_starts_write(data):
    u = gps_usb()
    with pytest.raises(RuntimeError):
        u.gps_orbit_write(data, force=True)
    u.send_command.assert_not_called()


@pytest.mark.parametrize("problem", ["prefix", "overlap", "unknown", "missing"])
def test_gps_checks_memory_map_even_with_force(problem):
    u = gps_usb()
    mem = u.get_memory_map.return_value
    area = mem["GpsSGEE"]
    if problem == "prefix":
        area.size = len(orbit())
    elif problem == "overlap":
        mem["Apps"] = usb.MemArea("Apps", area.addr + 1000, 5000, "")
    elif problem == "missing":
        mem.clear()
    else:
        area.addr = 0
    with pytest.raises(RuntimeError):
        u.gps_orbit_write(orbit(), force=True)
    u.send_command.assert_not_called()


def test_gps_chunk_bounds_and_finalization():
    u = gps_usb()
    assert u.gps_orbit_write(orbit())["status"] == "updated"
    written = bytearray()
    for c in u.send_command.call_args_list[1:-1]:
        cmd, payload = c.args
        assert cmd == usb.CMD_DATA_WRITE
        assert struct.unpack_from("<II", payload) == (usb.GPS_ORBIT_START + len(written), len(payload) - 8)
        written.extend(payload[8:])
    assert written == u.read_flash.return_value
    assert u.send_command.call_args.args[0] == usb.CMD_DATA_TAIL
    u.send_command.side_effect = lambda c, *args: (c, None if c == usb.CMD_DATA_TAIL else 10, b"")
    with pytest.raises(RuntimeError, match="failed"):
        u.gps_orbit_write(orbit())


def test_freshness_uses_verified_file_for_zero_header():
    u = gps_usb()
    u.gps_orbit_header_read.return_value = bytes(8)
    stored = u.read_flash.return_value
    u.get_memory_map.return_value["GpsSGEE"].checksum = hashlib.sha256(stored).hexdigest().upper()
    u.read_flash.side_effect = lambda addr, size: stored[:size]
    assert u.gps_orbit_write(orbit())["status"] == "up_to_date"
    u.send_command.assert_not_called()


@pytest.mark.parametrize("fault", [
    "empty", "oversize", "short prefix", "changed prefix", "truncated",
    "missing checksum", "checksum", "bad format", "read failure",
])
def test_unknown_freshness_never_starts_write(fault):
    u = gps_usb()
    u.gps_orbit_header_read.return_value = bytes(8)
    area = u.get_memory_map.return_value["GpsSGEE"]
    stored = u.read_flash.return_value
    prefix = stored[:4]
    if fault == "empty":
        prefix = bytes(4)
    elif fault == "oversize":
        prefix = struct.pack("<I", area.size)
    elif fault == "short prefix":
        prefix = prefix[:3]
    elif fault == "changed prefix":
        stored = bytes(4) + stored[4:]
    elif fault == "truncated":
        stored = stored[:-1]
    elif fault == "bad format":
        stored = prefix + bytes(len(stored) - 4)
    area.checksum = hashlib.sha256(stored).hexdigest()
    if fault == "checksum":
        area.checksum = "0" * 64
    elif fault == "missing checksum":
        area.checksum = ""
    u.read_flash.side_effect = [prefix, RuntimeError("read error") if fault == "read failure" else stored]
    with pytest.raises(RuntimeError, match="Cannot verify GPS freshness"):
        u.gps_orbit_write(orbit(14))
    u.send_command.assert_not_called()
    if fault in ("empty", "oversize", "short prefix"):
        u.read_flash.assert_called_once_with(area.addr, 4)
    u.read_flash.side_effect = None
    assert u.gps_orbit_write(orbit(), force=True)["status"] == "updated"


@pytest.mark.parametrize("day", [14, 16])
def test_zero_header_compares_verified_dates(day):
    u = gps_usb()
    u.gps_orbit_header_read.return_value = bytes(8)
    stored = struct.pack("<I", len(orbit(day))) + orbit(day)
    u.get_memory_map.return_value["GpsSGEE"].checksum = hashlib.sha256(stored).hexdigest()
    u.read_flash.side_effect = [stored[:4], stored, u.read_flash.return_value]
    if day == 16:
        with pytest.raises(RuntimeError, match="older"):
            u.gps_orbit_write(orbit())
        u.send_command.assert_not_called()
    else:
        assert u.gps_orbit_write(orbit())["status"] == "updated"


def test_older_gps_requires_explicit_override():
    u = gps_usb()
    u.gps_orbit_header_read.return_value = header_from_orbit_data(orbit(16))
    with pytest.raises(RuntimeError, match="older"):
        u.gps_orbit_write(orbit())
    u.send_command.assert_not_called()
    assert u.gps_orbit_write(orbit(), force=True)["status"] == "updated"
