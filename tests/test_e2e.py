"""
End-to-end tests against a real Suunto Ambit3 Peak.

Runs against both the USB and SDS backends. Deselected by default.

    pytest -m e2e           # both backends
    pytest -m e2e -k usb    # USB only
    pytest -m e2e -k sds    # SDS only (requires Suuntolink running)

Add --allow-writes only if your routes and POIs are backed up
or safe to lose. This also allows a normal USB GPS update from Suunto.
An interruption can leave test data behind or lose navigation data.
"""

from contextlib import contextmanager

import pytest

from ambit_gpx.gpx_convert import matches_route_readback

pytestmark = pytest.mark.e2e

TEST_GPX = """\
<?xml version="1.0" encoding="UTF-8"?>
<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1">
  <trk>
    <name>E2E Test</name>
    <trkseg>
      <trkpt lat="32.0853" lon="34.7818"><ele>20</ele></trkpt>
      <trkpt lat="32.0870" lon="34.7850"><ele>22</ele></trkpt>
      <trkpt lat="32.0890" lon="34.7880"><ele>25</ele></trkpt>
      <trkpt lat="32.0910" lon="34.7900"><ele>28</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


@pytest.fixture(params=["usb", "sds"])
def backend(request):
    """Connect to a real watch via the specified backend."""
    if request.param == "usb":
        from ambit_gpx.backend_usb import USBBackend
        b = USBBackend()
    else:
        from ambit_gpx.backend_sds import SDSBackend
        b = SDSBackend()
    try:
        b.connect()
    except Exception as e:
        pytest.exit(f"Backend {request.param!r} not available: {e}", returncode=1)
    try:
        yield b
    finally:
        b.close()


@contextmanager
def temporary_route(backend, name, points):
    headers = backend.list_routes()
    if headers and hasattr(backend, "_client"):
        pytest.skip("SDS cannot reliably restore existing route headers")
    original = {h["Id"]: backend.get_route(h["Id"]) for h in headers}
    new_id = None
    try:
        new_id = backend.put_route(name, points)
        assert new_id not in original
        yield new_id
    finally:
        # A commit can succeed even if the acknowledgement or readback fails.
        current = backend.list_routes()
        if current != headers:
            added = [h for h in current if h["Id"] not in original]
            if (len(added) != 1 or [h for h in current if h["Id"] in original] != headers
                    or any(backend.get_route(rid) != saved for rid, saved in original.items())):
                pytest.fail("Unexpected route list change; refusing automatic cleanup")
            candidate = added[0]
            rid = candidate["Id"]
            saved = backend.get_route(rid)
            if ((new_id is not None and rid != new_id) or candidate["Name"] not in ("", name)
                    or candidate["RoutePointCount"] != len(points)
                    or not matches_route_readback(points, saved)):
                pytest.fail("Cannot identify test route; refusing automatic cleanup")
            backend.delete_route(rid)
        assert backend.list_routes() == headers
        for rid, saved in original.items():
            assert backend.get_route(rid) == saved


class TestListRoutes:
    def test_returns_list(self, backend):
        headers = backend.list_routes()
        assert isinstance(headers, list)

    def test_routes_have_required_fields(self, backend):
        headers = backend.list_routes()
        if not headers:
            pytest.fail("No routes on watch")
        h = headers[0]
        assert "Id" in h
        assert "Name" in h
        assert "RoutePointCount" in h

    def test_route_ids_are_unique(self, backend):
        headers = backend.list_routes()
        ids = [h["Id"] for h in headers]
        assert len(set(ids)) == len(ids)
        assert all(rid >= 1 for rid in ids)


class TestExportRoute:
    def test_get_route_returns_points(self, backend):
        headers = backend.list_routes()
        if not headers:
            pytest.fail("No routes on watch")
        points = backend.get_route(headers[0]["Id"])
        assert isinstance(points, list)
        assert len(points) == headers[0]["RoutePointCount"]

    def test_points_have_coordinates(self, backend):
        headers = backend.list_routes()
        if not headers:
            pytest.fail("No routes on watch")
        points = backend.get_route(headers[0]["Id"])
        for p in points:
            assert -90 <= p["Latitude"] <= 90
            assert -180 <= p["Longitude"] <= 180

    def test_invalid_route_id_raises(self, backend):
        with pytest.raises(RuntimeError, match="not found"):
            backend.get_route(999)


@pytest.mark.usefixtures("allow_writes")
class TestImportDeleteRoundtrip:
    """Import a test route, verify it, then delete it."""

    def test_full_roundtrip(self, backend, tmp_path):
        initial_count = len(backend.list_routes())

        # Write test GPX
        gpx_file = tmp_path / "e2e_test.gpx"
        gpx_file.write_text(TEST_GPX)

        from ambit_gpx.gpx_convert import gpx_to_route_points
        name, points, _ = gpx_to_route_points(str(gpx_file), "E2E Test")

        # Import
        with temporary_route(backend, name, points) as new_id:
            # Verify it shows in list
            headers = backend.list_routes()
            assert len(headers) == initial_count + 1
            new_header = next(h for h in headers if h["Id"] == new_id)
            assert new_header["Name"] == "E2E Test"
            assert new_header["RoutePointCount"] == 4

            # Export back and verify coordinates
            exported = backend.get_route(new_id)
            assert len(exported) == 4
            assert abs(exported[0]["Latitude"] - 32.0853) < 0.001
            assert abs(exported[0]["Longitude"] - 34.7818) < 0.001
            assert abs(exported[3]["Latitude"] - 32.0910) < 0.001
            assert abs(exported[3]["Longitude"] - 34.7900) < 0.001


def check_waypoint_snapshot(backend):
    from ambit_gpx.poi_format import MAX_POIS

    waypoints = backend.get_waypoints()
    assert isinstance(waypoints, list)
    assert len(waypoints) <= MAX_POIS
    if hasattr(backend, "_usb"):
        assert len(waypoints) == backend._usb.waypoint_count()
    else:
        assert len(waypoints) == len(backend.get_waypoints())
    for wp in waypoints:
        assert {"Latitude", "Longitude", "Name"} <= wp.keys()
        assert -90 <= wp["Latitude"] <= 90
        assert -180 <= wp["Longitude"] <= 180
        assert wp["Name"]
    return waypoints


class TestWaypoints:
    def test_waypoint_snapshot(self, backend):
        check_waypoint_snapshot(backend)

    @pytest.mark.usefixtures("allow_writes")
    def test_roundtrip(self, backend):
        """Write a test waypoint, read it back, verify, then restore original POIs."""
        original = backend.get_waypoints()
        if original:
            pytest.skip("Waypoint write test requires an empty POI list")
        test_wp = [{"Name": "E2E_TestPOI", "Latitude": 59.3293, "Longitude": 18.0686}]
        try:
            backend.put_waypoints(test_wp)
            result = check_waypoint_snapshot(backend)
            assert len(result) == 1
            if hasattr(backend, "_client"):
                # SDS LegacyPOI API auto-assigns names from the creation timestamp;
                # custom names cannot be set via this API (watch ignores name field).
                assert result[0]["Name"]  # non-empty
            else:
                assert result[0]["Name"] == "E2E_TestPOI"
            assert abs(result[0]["Latitude"] - 59.3293) < 1e-5
            assert abs(result[0]["Longitude"] - 18.0686) < 1e-5
        finally:
            backend.put_waypoints(original)
            assert backend.get_waypoints() == original


def stored_gps(device):
    from ambit_gpx.ambit_usb import GPS_ORBIT_START

    area = device.get_memory_map()["GpsSGEE"]
    assert area.addr == GPS_ORBIT_START and area.size == 140000
    return device._read_stored_orbit(area)


def check_gps_update(device, data):
    from ambit_gpx.gps_orbit import header_from_orbit_data, orbit_time, validate_orbit_data

    validate_orbit_data(data)
    current = stored_gps(device)
    if orbit_time(header_from_orbit_data(data)) <= orbit_time(header_from_orbit_data(current)):
        pytest.skip("No newer Suunto GPS data; not forcing a flash write")
    result = device.gps_orbit_write(data)
    assert result["status"] == "updated"
    assert stored_gps(device) == data


@pytest.mark.parametrize("backend", ["usb"], indirect=True)
class TestGpsOrbit:
    def test_stored_gps(self, backend):
        from ambit_gpx.gps_orbit import header_from_orbit_data

        current = stored_gps(backend._usb)
        header = backend._usb.gps_orbit_header_read()
        assert header in (bytes(8), header_from_orbit_data(current))

    @pytest.mark.usefixtures("allow_writes")
    def test_newer_official_orbit(self, backend):
        from ambit_gpx.gps_orbit import load_gps_orbit_data

        check_gps_update(backend._usb, load_gps_orbit_data())


class TestDeviceInfo:
    def test_get_device_info(self, backend):
        info = backend.get_device_info()
        assert info["serial"]
        assert info["model"]
        assert info["firmware"]


@pytest.mark.usefixtures("allow_writes")
class TestMetadataPreservation:
    """Verify what metadata survives GPX roundtrip.

    Tests the claim: "timestamps/descriptions on waypoints and routes
    aren't preserved in roundtrip (GPX → watch → GPX loses them)"
    """

    def test_route_elevation_preserved(self, backend, tmp_path):
        """Routes with varying elevation should preserve it on roundtrip."""
        # Create GPX with elevation data
        gpx_content = """\
<?xml version="1.0" encoding="UTF-8"?>
<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1">
  <trk>
    <name>Elevation Test</name>
    <trkseg>
      <trkpt lat="32.0853" lon="34.7818"><ele>20</ele></trkpt>
      <trkpt lat="32.0870" lon="34.7850"><ele>100</ele></trkpt>
      <trkpt lat="32.0890" lon="34.7880"><ele>50</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""
        gpx_file = tmp_path / "elevation_test.gpx"
        gpx_file.write_text(gpx_content)

        from ambit_gpx.gpx_convert import gpx_to_route_points
        name, points, _ = gpx_to_route_points(str(gpx_file), "Elevation Test")

        # Import
        with temporary_route(backend, name, points) as new_id:
            # Export and verify elevation was preserved
            exported = backend.get_route(new_id)
            assert len(exported) == 3
            assert exported[0].get("Altitude") == 20
            assert exported[1].get("Altitude") == 100
            assert exported[2].get("Altitude") == 50

