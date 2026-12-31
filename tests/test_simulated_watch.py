"""Exercise the real CLI, backend, flash and POI protocols without opening HID."""

import hashlib
import struct

import gpxpy
import pytest
from click.testing import CliRunner

from ambit_gpx import ambit_usb as usb
from ambit_gpx.backend_usb import USBBackend
from ambit_gpx.cli import cli
from ambit_gpx.poi_format import Poi, decode_poi_payload, encode_finalize_payload, encode_poi_payload
from ambit_gpx.route_format import Route, RoutePoint, encode_routes
from tests.test_e2e import TEST_GPX, check_gps_update, check_waypoint_snapshot, temporary_route
from tests.test_gps_orbit import orbit


class SimulatedWatch(usb.AmbitUSB):
    """Model device state below the command API. Never use a real HID handle."""

    def __init__(self):
        super().__init__()
        original = Route("Original", [RoutePoint(31, 35, 12, 0), RoutePoint(31.01, 35.01, 98, 1)],
                         distance_m=1460, info_tail=bytes(range(10)))
        self.flash = {
            usb.ROUTES_START: encode_routes([original]),
            usb.GPS_ORBIT_START: struct.pack("<I", len(orbit())) + orbit(14),
        }
        self.pois = [
            Poi("Summit", 48.1234567, -2.1234567, 5, "2021-09-01T01:02:03"),
            Poi("Shelter", 47.2, 2.1, 12, "2024-01-02T12:34:56"),
        ]
        self.failure = None
        self.commits = []
        self.pending = None
        self.pending_pois = None

    def connect(self):
        return usb.DeviceInfo("Ambit3 Peak", "TEST", (2, 4, 17))

    def close(self):
        self.pending = self.pending_pois = None

    def _drain_stale_packets(self):
        return 0

    def _fail(self, phase):
        if self.failure == phase:
            self.failure = None
            raise OSError(f"Disconnected: {phase}")

    def _hid_reconnect(self):
        self._fail("reconnect")

    def get_memory_map(self):
        return {
            name: usb.MemArea(name, addr, size, hashlib.sha256(self.flash[addr]).hexdigest())
            for name, addr, size in [("Routes", usb.ROUTES_START, usb.ROUTES_CAPACITY),
                                     ("GpsSGEE", usb.GPS_ORBIT_START, 140000)]
        }

    def send_command(self, cmd, data=b"", **kwargs):
        reply = b""
        if cmd == usb.CMD_LOG_READ:
            addr, size = struct.unpack("<II", data)
            area = next(a for a in self.get_memory_map().values()
                        if a.addr <= addr and addr + size <= a.addr + a.size)
            raw = self.flash[area.addr]
            offset = addr - area.addr
            reply = data + raw[offset:offset + size].ljust(size, bytes([255]))
            if self.commits:
                self._fail("readback")
        elif cmd == usb.CMD_GPS_ORBIT_HEAD:
            reply = bytes(9)
        elif cmd == usb.CMD_WRITE_START:
            assert self.pending is None
            self.pending = bytearray()
        elif cmd == usb.CMD_DATA_WRITE:
            addr, length = struct.unpack_from("<II", data)
            if self.pending:
                self._fail("transfer")
            else:
                self.target = addr
            assert addr == self.target + len(self.pending)
            assert len(data) == length + 8
            self.pending.extend(data[8:])
        elif cmd == usb.CMD_DATA_TAIL:
            addr, length = struct.unpack_from("<II", data)
            assert addr == self.target
            if addr == usb.ROUTES_START:
                assert length == len(self.pending) <= usb.ROUTES_CAPACITY
                assert len(data) == 8
            else:
                assert addr == usb.GPS_ORBIT_START and len(self.pending) <= 140000
                assert length == (len(self.pending) - 1) % usb.GPS_ORBIT_CHUNK_SIZE + 1
                assert data[8:] == hashlib.sha256(self.pending).hexdigest().upper().encode()
            self._fail("commit")
            self.flash[addr] = bytes(self.pending)
            self.pending = None
            self.commits.append(addr)
            self._fail("lost ack")
        elif cmd == usb.CMD_NAV_SESSION:
            pass
        elif cmd == usb.CMD_WAYPOINT_COUNT:
            reply = struct.pack("<H", len(self.pois))
        elif cmd == usb.CMD_POI_READ:
            if not self.pois:
                return cmd, 258, b""
            reply = encode_poi_payload(self.pois)
        elif cmd == usb.CMD_NAV_MEMORY_DELETE:
            self._fail("before delete")
            self.pois = []
            self.pending_pois = []
            self._fail("after delete")
        elif cmd == usb.CMD_POI_WRITE:
            if self.pending_pois:
                self._fail("transfer")
            self.pending_pois.extend(decode_poi_payload(data))
        elif cmd == usb.CMD_POI_FINALIZE:
            assert data == encode_finalize_payload(len(self.pending_pois))
            self._fail("commit")
            self.pois = self.pending_pois
            self.pending_pois = None
            self.commits.append("POIs")
            self._fail("lost ack")
        else:
            pytest.fail(f"Unexpected watch command {cmd:#x}")
        return cmd, 10, reply


@pytest.fixture
def watch(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(usb.hid, "device", lambda: pytest.fail("Unexpected HID access"))
    backend = USBBackend()
    backend._usb = SimulatedWatch()
    monkeypatch.setattr("ambit_gpx.cli._create_backend", lambda _: backend)
    backend.connect()
    try:
        yield backend
    finally:
        backend.close()


def command(*args):
    result = CliRunner().invoke(cli, ["--backend", "usb", *map(str, args)])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def test_route_cli_roundtrip_preserves_original_bytes(watch, tmp_path):
    device = watch._usb
    original = device.flash.copy()
    before = device.pois.copy()
    source, exported = tmp_path / "in.gpx", tmp_path / "out.gpx"
    source.write_text(TEST_GPX)
    assert "uploaded as route 2" in command("import", source)
    assert "E2E Test" in command("list")
    command("export", 2, exported)
    track, = gpxpy.parse(exported.read_text()).tracks
    assert track.name == "E2E Test"
    points = track.segments[0].points
    assert [p.elevation for p in points] == [20, 22, 25, 28]
    assert [p.latitude for p in points] == pytest.approx([32.0853, 32.087, 32.089, 32.091], abs=1e-5)
    assert [p.longitude for p in points] == pytest.approx([34.7818, 34.785, 34.788, 34.790], abs=1e-5)
    command("delete", 2)
    assert device.flash == original
    assert device.pois == before
    assert device.commits == [usb.ROUTES_START] * 2


@pytest.mark.parametrize("phase", ["transfer", "commit", "lost ack", "readback", "in test"])
def test_temporary_route_cleans_up_only_committed_uploads(watch, phase):
    device = watch._usb
    original = device.flash.copy()
    device.failure = phase
    with pytest.raises(OSError, match=phase):
        with temporary_route(watch, "E2E Test", watch.get_route(1)):
            assert phase == "in test"
            raise OSError("in test")
    assert device.flash == original
    expected = 0 if phase in ("transfer", "commit") else 2
    assert device.commits == [usb.ROUTES_START] * expected


@pytest.mark.parametrize("change", ["name", "coordinates", "two additions", "lost original"])
def test_temporary_route_refuses_ambiguous_cleanup(watch, change, monkeypatch):
    points = watch.get_route(1)
    upload = watch.put_route
    device = watch._usb

    def interrupted(name, points):
        if change == "lost original":
            watch.delete_route(1)
        if change == "coordinates":
            points = [dict(p, Latitude=10) for p in points]
        upload("Other" if change == "name" else name, points)
        if change == "two additions":
            upload("Other", points)
        raise OSError("interrupted")

    monkeypatch.setattr(watch, "put_route", interrupted)
    with pytest.raises(pytest.fail.Exception, match="refusing automatic cleanup"):
        with temporary_route(watch, "E2E Test", points):
            pytest.fail("unexpected success")
    assert len(device.commits) == (2 if change in ("two additions", "lost original") else 1)


def test_waypoints_cli_roundtrip_restores_populated_watch(watch, tmp_path):
    device = watch._usb
    original = device.pois.copy()
    assert [p["Name"] for p in check_waypoint_snapshot(watch)] == ["Summit", "Shelter"]
    saved = tmp_path / "saved.gpx"
    command("waypoints", saved)
    exported = gpxpy.parse(saved.read_text()).waypoints
    assert [p.type for p in exported] == ["suunto:nsp:5", "suunto:nsp:12"]
    watch.connect()
    watch.put_waypoints([])
    assert check_waypoint_snapshot(watch) == []
    command("import-waypoints", saved)
    assert device.pois == original
    assert device.commits == ["POIs", "POIs"]
    assert not list((tmp_path / ".ambit-gpx").glob("recovery-*"))


def test_empty_snapshot_cannot_hide_populated_watch(watch, monkeypatch):
    monkeypatch.setattr(watch, "get_waypoints", lambda: [])
    with pytest.raises(AssertionError):
        check_waypoint_snapshot(watch)


@pytest.mark.parametrize("phase", [
    "before delete", "after delete", "transfer", "commit", "lost ack", "reconnect",
])
def test_poi_recovery_after_interruption(watch, tmp_path, phase):
    device = watch._usb
    original = device.pois.copy()
    original_flash = device.flash.copy()
    device.failure = phase
    replacement = [dict(Name=name, Latitude=1, Longitude=2) for name in ("New1", "New2")]
    with pytest.raises(RuntimeError, match=phase) as err:
        watch.put_waypoints(replacement)
    backup, = (tmp_path / ".ambit-gpx").glob("recovery-*.gpx")
    assert str(backup) in str(err.value)
    if phase == "before delete":
        assert device.pois == original
    elif phase in ("lost ack", "reconnect"):
        assert [p.name for p in device.pois] == ["New1", "New2"]
    else:
        assert device.pois == []
    watch.close()
    command("import-waypoints", backup)
    assert device.pois == original
    assert device.flash == original_flash
    assert backup.exists()


@pytest.mark.parametrize("phase", ["transfer", "commit", "lost ack", "readback"])
@pytest.mark.parametrize("target", ["gps", "routes"])
def test_interrupted_flash_writes_are_not_retried(watch, phase, target):
    device = watch._usb
    original = device.flash.copy()
    device.failure = phase
    addr = usb.GPS_ORBIT_START if target == "gps" else usb.ROUTES_START
    with pytest.raises(OSError, match=phase):
        if target == "gps":
            device.gps_orbit_write(orbit())
        else:
            watch.put_route("New", watch.get_route(1))
    watch.close()
    watch.connect()
    if phase in ("transfer", "commit"):
        assert not device.commits
    else:
        assert device.commits == [addr]
        if target == "gps":
            assert device.gps_orbit_write(orbit())["status"] == "up_to_date"
            assert device.commits == [addr]
            assert device._read_stored_orbit(device.get_memory_map()["GpsSGEE"]) == orbit()
            original[addr] = struct.pack("<I", len(orbit())) + orbit()
        else:
            assert watch.list_routes()[1]["Name"] == "New"
            watch.delete_route(2)
    assert device.flash == original


@pytest.mark.parametrize("operation", ["import", "delete", "sync-gps", "import-waypoints"])
def test_cli_disconnect_reports_uncertain_outcome_without_repeating_write(watch, tmp_path, operation):
    device = watch._usb
    path = tmp_path / "input"
    if operation == "sync-gps":
        path.write_bytes(orbit())
        args = [operation, "--file", str(path)]
    elif operation == "delete":
        args = [operation, "1"]
    else:
        if operation == "import":
            path.write_text(TEST_GPX)
        else:
            command("waypoints", path)
        args = [operation, str(path)]
    device.failure = "lost ack"
    result = CliRunner().invoke(cli, ["--backend", "usb", *args])
    assert result.exit_code == 1
    assert "Error: Disconnected: lost ack" in result.output
    assert len(device.commits) == 1
    if operation in ("import", "delete"):
        assert "Check the route list before retrying" in result.output
    elif operation == "import-waypoints":
        assert "Original waypoints saved" in result.output


def test_hardware_gps_check_only_writes_strictly_newer_files(watch):
    device = watch._usb
    check_gps_update(device, orbit())
    for day in (14, 15):
        with pytest.raises(pytest.skip.Exception, match="No newer"):
            check_gps_update(device, orbit(day))
    assert device.commits == [usb.GPS_ORBIT_START]


def test_gps_cli_updates_once_and_verifies_flash(watch, tmp_path):
    device = watch._usb
    source = tmp_path / "orbit.bin"
    source.write_bytes(orbit())
    assert "GPS data updated" in command("sync-gps", "--file", source)
    assert "already up to date" in command("sync-gps", "--file", source)
    assert device.flash[usb.GPS_ORBIT_START] == struct.pack("<I", len(orbit())) + orbit()
    assert device.commits == [usb.GPS_ORBIT_START]
