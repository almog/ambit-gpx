"""
End-to-end tests against a real Suunto Ambit3 Peak.

Runs against both the USB and SDS backends. Skipped by default.

    pytest -m e2e           # both backends
    pytest -m e2e -k usb    # USB only
    pytest -m e2e -k sds    # SDS only (requires Suuntolink running)

Tests are non-destructive: any data written during testing is deleted in teardown.
"""

import gpxpy
import pytest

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
        b = USBBackend(kill_sds=True, restart_sds=False)
    else:
        from ambit_gpx.backend_sds import SDSBackend
        b = SDSBackend()
    try:
        b.connect()
    except Exception as e:
        pytest.exit(f"Backend {request.param!r} not available: {e}", returncode=1)
    yield b
    b.close()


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

    def test_route_ids_are_sequential(self, backend):
        headers = backend.list_routes()
        ids = [h["Id"] for h in headers]
        assert ids == list(range(1, len(headers) + 1))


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
        new_id = backend.put_route(name, points)
        assert new_id == initial_count + 1

        try:
            # Verify it shows in list
            headers = backend.list_routes()
            assert len(headers) == initial_count + 1
            new_header = headers[-1]
            assert new_header["Name"] == "E2E Test"
            assert new_header["RoutePointCount"] == 4

            # Export back and verify coordinates
            exported = backend.get_route(new_id)
            assert len(exported) == 4
            assert abs(exported[0]["Latitude"] - 32.0853) < 0.001
            assert abs(exported[0]["Longitude"] - 34.7818) < 0.001
            assert abs(exported[3]["Latitude"] - 32.0910) < 0.001
            assert abs(exported[3]["Longitude"] - 34.7900) < 0.001
        finally:
            # Always clean up
            backend.delete_route(new_id)

        # Verify deletion
        headers = backend.list_routes()
        assert len(headers) == initial_count


class TestWaypoints:
    def test_returns_list(self, backend):
        waypoints = backend.get_waypoints()
        assert isinstance(waypoints, list)

    def test_waypoints_have_required_fields(self, backend):
        original = backend.get_waypoints()
        try:
            backend.put_waypoints([{"Name": "FieldTest", "Latitude": 40.7128, "Longitude": -74.0060}])
            waypoints = backend.get_waypoints()
            assert len(waypoints) >= 1
            wp = waypoints[0]
            assert "Latitude" in wp
            assert "Longitude" in wp
            assert "Name" in wp
        finally:
            backend.put_waypoints(original)

    def test_waypoint_coordinates_valid(self, backend):
        waypoints = backend.get_waypoints()
        for wp in waypoints:
            assert -90 <= wp["Latitude"] <= 90
            assert -180 <= wp["Longitude"] <= 180

    def test_waypoint_names_not_empty(self, backend):
        waypoints = backend.get_waypoints()
        for wp in waypoints:
            assert wp["Name"], f"Waypoint at {wp['Latitude']},{wp['Longitude']} has empty name"

    def test_roundtrip(self, backend):
        """Write a test waypoint, read it back, verify, then restore original POIs."""
        from ambit_gpx.backend_sds import SDSBackend

        original = backend.get_waypoints()
        test_wp = [{"Name": "E2E_TestPOI", "Latitude": 59.3293, "Longitude": 18.0686}]
        try:
            backend.put_waypoints(test_wp)
            result = backend.get_waypoints()
            assert len(result) == 1
            if isinstance(backend, SDSBackend):
                # SDS LegacyPOI API auto-assigns names from the creation timestamp;
                # custom names cannot be set via this API (watch ignores name field).
                assert result[0]["Name"]  # non-empty
            else:
                assert result[0]["Name"] == "E2E_TestPOI"
            assert abs(result[0]["Latitude"] - 59.3293) < 1e-5
            assert abs(result[0]["Longitude"] - 18.0686) < 1e-5
        finally:
            # Restore original POIs (may be empty).
            # For SDS: _creation is preserved so the original creation timestamp
            # is sent back, which may preserve watch-assigned names.
            backend.put_waypoints(original)


class TestDeviceInfo:
    def test_get_device_info(self, backend):
        info = backend.get_device_info()
        assert info["serial"]
        assert info["model"]
        assert info["firmware"]


class TestMetadataPreservation:
    """Verify what metadata survives GPX roundtrip.

    Tests the claim: "timestamps/descriptions on waypoints and routes
    aren't preserved in roundtrip (GPX → watch → GPX loses them)"
    """

    def test_route_elevation_preserved(self, backend, tmp_path):
        """Routes with varying elevation should preserve it on roundtrip."""
        initial_count = len(backend.list_routes())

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
        new_id = backend.put_route(name, points)
        try:
            # Export and verify elevation was preserved
            exported = backend.get_route(new_id)
            assert len(exported) == 3
            assert exported[0].get("Altitude") == 20
            assert exported[1].get("Altitude") == 100
            assert exported[2].get("Altitude") == 50
        finally:
            backend.delete_route(new_id)

