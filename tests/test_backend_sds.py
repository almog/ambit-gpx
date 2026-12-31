"""
Unit tests for SDSBackend response parsing.

SDSClient is mocked — no live watch or SDS server required.
Covers the three classes of bugs found when running SDS e2e tests:
  1. firmware not extracted from connect response
  2. get_route() error message didn't contain "not found"
  3. get_waypoints() body is a list, not a dict
"""

from unittest.mock import MagicMock, patch

import pytest

from ambit_gpx.backend_sds import SDSBackend

SERIAL = "E30D0B511D000B00"

CONNECT_BODY = {
    "Devices": [SERIAL],
    SERIAL: {
        "DeviceInfo": {
            "SwVersion": "2.4.17",
            "Name": "Suunto Ambit3 Peak",
            "ProductId": "Ambit3 Peak",
        }
    },
}


def _make_backend(client_mock: MagicMock) -> SDSBackend:
    """Return a connected SDSBackend with the given client mock."""
    backend = SDSBackend()
    with patch("ambit_gpx.backend_sds.connect", return_value=(client_mock, 9701)):
        client_mock.get_devices.return_value = {"Status": 200, "Body": CONNECT_BODY}
        backend.connect()
    return backend


class TestConnect:
    def test_serial_stored(self):
        client = MagicMock()
        b = _make_backend(client)
        assert b._serial == SERIAL

    def test_firmware_extracted(self):
        client = MagicMock()
        b = _make_backend(client)
        assert b._firmware == "2.4.17"

    def test_firmware_empty_when_missing(self):
        client = MagicMock()
        body = {"Devices": [SERIAL], SERIAL: {"DeviceInfo": {}}}
        backend = SDSBackend()
        with patch("ambit_gpx.backend_sds.connect", return_value=(client, 9701)):
            client.get_devices.return_value = {"Status": 200, "Body": body}
            backend.connect()
        assert backend._firmware == ""

    def test_raises_when_no_devices(self):
        client = MagicMock()
        backend = SDSBackend()
        with patch("ambit_gpx.backend_sds.connect", return_value=(client, 9701)):
            client.get_devices.return_value = {"Status": 200, "Body": {"Devices": []}}
            with pytest.raises(RuntimeError, match="No watch connected"):
                backend.connect()

    def test_raises_on_bad_status(self):
        client = MagicMock()
        backend = SDSBackend()
        with patch("ambit_gpx.backend_sds.connect", return_value=(client, 9701)):
            client.get_devices.return_value = {"Status": 503, "Body": {}}
            with pytest.raises(RuntimeError, match="Could not reach"):
                backend.connect()


class TestListRoutes:
    def test_409_raises_reconnect_message(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_route_list.return_value = {"Status": 409, "Body": None}
        with pytest.raises(RuntimeError, match="Quit and reopen Suuntolink"):
            b.list_routes()

    def test_409_retried_before_raising(self):
        """Transient 409s are retried up to 3 times before giving up."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_route_list.return_value = {"Status": 409, "Body": None}
        with patch("time.sleep"):  # don't actually wait
            with pytest.raises(RuntimeError, match="Quit and reopen Suuntolink"):
                b.list_routes()
        assert client.get_route_list.call_count == 3

    def test_409_clears_on_retry(self):
        """If 409 clears on retry the call succeeds."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_route_list.side_effect = [
            {"Status": 409, "Body": None},
            {"Status": 200, "Body": {"Content": {"ids": []}}},
        ]
        with patch("time.sleep"):
            result = b.list_routes()
        assert result == []


class TestRouteWrites:
    @pytest.mark.parametrize("count", [244, 245, None])
    def test_upload_checks_pois_and_all_route_markers(self, count):
        client = MagicMock()
        client.get_route_list.return_value = {"Status": 200, "Body": {"Content": {"ids": [2]}}}
        client.get_waypoints.return_value = {
            "Status": 200, "Body": [dict(latitude=1, longitude=2)] * count if count else None,
        }
        pts = [dict(Latitude=1, Longitude=2 + i / 1000, RelativeDistance=i / 2,
                    Type=5 if i == 1 else None) for i in range(3)]
        client.get_route.return_value = {"Status": 200, "Body": {"RoutePoints": pts}}
        client.put_route.return_value = {"Status": 200}
        backend = _make_backend(client)
        if count == 244:
            with patch("ambit_gpx.backend_sds._load_cache", return_value={}), patch("ambit_gpx.backend_sds._save_cache"):
                assert backend.put_route("Full", pts) == 1
            client.put_route.assert_called_once()
        else:
            with pytest.raises(RuntimeError, match="waypoint"):
                backend.put_route("Overflow", pts)
            client.put_route.assert_not_called()

    @pytest.mark.parametrize("reply", [
        {"Status": 409}, {"Status": 200, "Body": {}},
        {"Status": 200, "Body": {"Content": {"ids": [1, 1]}}},
    ])
    def test_unknown_list_blocks_upload(self, reply):
        client = MagicMock()
        client.get_route_list.return_value = reply
        with patch("time.sleep"), pytest.raises(RuntimeError):
            _make_backend(client).put_route("Test", [])
        client.put_route.assert_not_called()

    @pytest.mark.parametrize("body", [
        None, {}, {"RoutePoints": []}, {"RoutePoints": [{}]},
        {"RoutePoints": [{"latitude": 0, "longitude": 0, "relativeDistance": 1}]},
    ])
    def test_never_guess_survivor_data(self, body):
        client = MagicMock()
        client.get_route_list.return_value = {"Status": 200, "Body": {"Content": {"ids": [1, 2]}}}
        client.get_route.return_value = {"Status": 200, "Body": body}
        with patch("ambit_gpx.backend_sds._load_cache", return_value={}), pytest.raises(RuntimeError):
            _make_backend(client).delete_route(1)
        client.post_routes.assert_not_called()

    def test_keep_original_header_and_normalize_points(self):
        client = MagicMock()
        client.get_route_list.return_value = {"Status": 200, "Body": {"Content": {"ids": [1, 2]}}}
        header = dict(Id=2, Name="Keep", ActivityId=4, Distance=25, LastModifiedDate=999,
                      RoutePointCount=2, Extra="kept")
        pts = [dict(latitude=1, longitude=2 + i / 1000, relativeDistance=i) for i in (0, 1)]
        client.get_route.return_value = {"Status": 200, "Body": {"Header": header, "RoutePoints": pts}}
        client.post_routes.return_value = {"Status": 200}
        with patch("ambit_gpx.backend_sds._load_cache", return_value={}), patch("ambit_gpx.backend_sds._save_cache"):
            _make_backend(client).delete_route(1)
        survivor, = client.post_routes.call_args.args[1]
        assert survivor["Header"] == header
        assert survivor["Data"]["RoutePoints"][0]["Latitude"] == 1


class TestGetDeviceInfo:
    def test_returns_all_fields(self):
        client = MagicMock()
        b = _make_backend(client)
        info = b.get_device_info()
        assert info["serial"] == SERIAL
        assert info["model"] == "Ambit3 Peak"
        assert info["firmware"] == "2.4.17"


class TestGetRoute:
    def test_returns_points(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_route.return_value = {
            "Status": 200,
            "Body": {
                "RoutePoints": [
                    {"Latitude": 59.3, "Longitude": 18.0, "Altitude": 10.0, "RelativeDistance": 0.0},
                    {"Latitude": 59.4, "Longitude": 18.1, "Altitude": 15.0, "RelativeDistance": 1000.0},
                ]
            },
        }
        pts = b.get_route(1)
        assert len(pts) == 2
        assert pts[0]["Latitude"] == 59.3
        assert pts[1]["Longitude"] == 18.1

    def test_not_found_raises_with_correct_message(self):
        """get_route(999) must raise RuntimeError matching 'not found'."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_route.return_value = {"Status": 404, "Body": None}
        with pytest.raises(RuntimeError, match="not found"):
            b.get_route(999)

    def test_handles_lowercase_keys(self):
        """SDS may return lowercase keys — backend should normalize."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_route.return_value = {
            "Status": 200,
            "Body": {
                "RoutePoints": [
                    {"latitude": 59.3, "longitude": 18.0, "altitude": 10.0, "relativeDistance": 0.0},
                ]
            },
        }
        pts = b.get_route(1)
        assert pts[0]["Latitude"] == 59.3
        assert pts[0]["Longitude"] == 18.0


class TestGetWaypoints:
    @pytest.mark.parametrize("body", [None, {}, {"Content": {}}, [{"name": "Invalid"}]])
    def test_incomplete_waypoint_snapshot_fails(self, body):
        client = MagicMock()
        client.get_waypoints.return_value = {"Status": 200, "Body": body}
        with pytest.raises(RuntimeError, match="waypoint"):
            _make_backend(client).get_waypoints()

    def test_shared_capacity_checked_before_post(self):
        client = MagicMock()
        client.get_route_list.return_value = {"Status": 200, "Body": {"Content": {"ids": [1]}}}
        point = dict(Latitude=1, Longitude=2, RelativeDistance=0, Type=23)
        client.get_route.return_value = {"Status": 200, "Body": {"RoutePoints": [point]}}
        with pytest.raises(RuntimeError, match="route markers"):
            _make_backend(client).put_waypoints([dict(Name="Test", Latitude=1, Longitude=2)] * 249)
        client.post_waypoints.assert_not_called()

    def test_list_body_parsed(self):
        """SDS returns waypoints as a bare list — not wrapped in a dict."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {
            "Status": 200,
            "Body": [
                {"name": "Home        ", "latitude": 32.27, "longitude": 34.88, "altitude": 0.0, "type": 0, "creation": 1776005256},
            ],
        }
        wps = b.get_waypoints()
        assert len(wps) == 1
        assert wps[0]["Name"] == "Home"
        assert wps[0]["Latitude"] == pytest.approx(32.27)
        assert wps[0]["Longitude"] == pytest.approx(34.88)

    def test_trailing_spaces_stripped(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {
            "Status": 200,
            "Body": [{"name": "Work   ", "latitude": 1.0, "longitude": 2.0}],
        }
        wps = b.get_waypoints()
        assert wps[0]["Name"] == "Work"

    def test_dict_body_fallback(self):
        """Older/future SDS versions may wrap waypoints in a dict."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {
            "Status": 200,
            "Body": {
                "POIs": [
                    {"Name": "Summit", "Latitude": 60.0, "Longitude": 25.0},
                ]
            },
        }
        wps = b.get_waypoints()
        assert len(wps) == 1
        assert wps[0]["Name"] == "Summit"

    def test_empty_list(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {"Status": 200, "Body": []}
        assert b.get_waypoints() == []

    def test_error_status_raises(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {"Status": 500, "Body": None}
        with pytest.raises(RuntimeError, match="Failed to get waypoints"):
            b.get_waypoints()

    def test_keys_normalized_to_title_case(self):
        """All returned dicts must use Title Case keys regardless of source casing."""
        client = MagicMock()
        b = _make_backend(client)
        client.get_waypoints.return_value = {
            "Status": 200,
            "Body": [{"name": "POI", "latitude": 1.0, "longitude": 2.0, "altitude": 5.0}],
        }
        wps = b.get_waypoints()
        assert "Name" in wps[0]
        assert "Latitude" in wps[0]
        assert "Longitude" in wps[0]
        assert "Altitude" in wps[0]
        assert "name" not in wps[0]


class TestSyncGps:
    @pytest.mark.parametrize("body", [None, {}, [], {"Available": "false"}, {"Available": None}])
    def test_unknown_availability_is_not_current(self, body):
        client = MagicMock()
        b = _make_backend(client)
        client.get_sgee.return_value = {"Status": 200, "Body": body}
        with pytest.raises(RuntimeError, match="GPS"):
            b.sync_gps()
        client.post_sgee.assert_not_called()

    def test_up_to_date_when_no_sgee_available(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_sgee.return_value = {"Status": 200, "Body": {"Available": False}}
        result = b.sync_gps()
        assert result["status"] == "up_to_date"
        client.post_sgee.assert_not_called()

    def test_starts_sgee_update_when_available(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_sgee.return_value = {
            "Status": 200,
            "Body": {
                "Available": True,
                "GPSSGEEFileURI": "gps.bin",
                "GlonassSGEEFileURI": "glonass.bin",
            },
        }
        client.post_sgee.return_value = {"Status": 200, "Body": {}}
        result = b.sync_gps()
        assert result["status"] == "started"
        client.post_sgee.assert_called_once_with(SERIAL, "gps.bin", "glonass.bin")

    def test_force_starts_update_even_when_not_available(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_sgee.return_value = {
            "Status": 200,
            "Body": {"Available": False, "GPSSGEEFileURI": "gps.bin"},
        }
        client.post_sgee.return_value = {"Status": 200, "Body": {}}
        result = b.sync_gps(force=True)
        assert result["status"] == "started"

    def test_file_source_rejected_for_sds(self):
        client = MagicMock()
        b = _make_backend(client)
        with pytest.raises(RuntimeError, match="--file"):
            b.sync_gps(source="gps.bin")

    def test_missing_uri_raises(self):
        client = MagicMock()
        b = _make_backend(client)
        client.get_sgee.return_value = {"Status": 200, "Body": {"Available": True}}
        with pytest.raises(RuntimeError, match="file URI"):
            b.sync_gps()
