"""
Tests for route_format.py — binary route encoding/decoding.

Validates the Ambit3 binary flash format: 32-byte header, 52-byte route
infos with midpoint-relative coordinates, 12-byte points.
"""

import math
import struct
from unittest.mock import MagicMock, patch

import pytest

from ambit_gpx.route_format import (
    COORD_SCALE,
    MAX_ROUTE_SLOTS,
    METERS_PER_DEGREE,
    POINT_TYPE_END,
    POINT_TYPE_REGULAR,
    POINT_TYPE_START,
    RELDIST_SCALE,
    ROUTE_INFO_HEAD_SIZE,
    ROUTE_INFO_SIZE,
    ROUTE_POINT_SIZE,
    WAYPOINT_HEAD_MAGIC,
    WAYPOINT_HEAD_SIZE,
    WAYPOINT_RECORD_SIZE,
    Route,
    RoutePoint,
    decode_routes,
    decode_waypoints,
    encode_routes,
    route_from_backend,
    route_to_backend,
    _abs_to_rel,
    _decode_coord,
    _decode_name,
    _encode_coord,
    _encode_name,
    _rel_to_abs,
)


# ---------------------------------------------------------------------------
# Coordinate encoding (int32 × 1e-7 for route info midpoints)
# ---------------------------------------------------------------------------

class TestCoordEncoding:
    def test_encode_positive(self):
        assert _encode_coord(31.2623206) == 312623206

    def test_encode_negative(self):
        assert _encode_coord(-33.8688) == -338688000

    def test_decode_roundtrip(self):
        for val in [31.2623206, -33.8688, 0.0, 180.0, -180.0, 60.1699014]:
            encoded = _encode_coord(val)
            decoded = _decode_coord(encoded)
            assert abs(decoded - val) < 1e-7

    def test_zero(self):
        assert _encode_coord(0.0) == 0
        assert _decode_coord(0) == 0.0


# ---------------------------------------------------------------------------
# Name encoding
# ---------------------------------------------------------------------------

class TestNameEncoding:
    def test_encode_short(self):
        result = _encode_name("Test", 16)
        assert len(result) == 16
        assert result[:4] == b"Test"
        assert result[4] == 0

    def test_encode_max_length(self):
        result = _encode_name("A" * 20, 16)
        assert len(result) == 16
        assert result[:15] == b"A" * 15
        assert result[15] == 0

    def test_decode_name(self):
        data = b"Hello\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        assert _decode_name(data) == "Hello"

    def test_roundtrip(self):
        for name in ["Start", "My Route", "a" * 15, ""]:
            encoded = _encode_name(name, 16)
            decoded = _decode_name(encoded)
            assert decoded == name[:15]


# ---------------------------------------------------------------------------
# Relative coordinate conversion
# ---------------------------------------------------------------------------

class TestRelativeCoords:
    def test_abs_to_rel_and_back(self):
        mid_lat, mid_lon = 32.0881500, 34.7859000
        lat, lon = 32.0852972, 34.7817999
        x_rel, y_rel = _abs_to_rel(lat, lon, mid_lat, mid_lon)
        lat2, lon2 = _rel_to_abs(x_rel, y_rel, mid_lat, mid_lon)
        assert abs(lat2 - lat) < 0.0001  # ~11m precision
        assert abs(lon2 - lon) < 0.0001

    def test_zero_offset(self):
        mid_lat, mid_lon = 45.0, 10.0
        x, y = _abs_to_rel(mid_lat, mid_lon, mid_lat, mid_lon)
        assert x == 0
        assert y == 0

    def test_north_positive(self):
        """Points north of midpoint have positive y_rel."""
        x, y = _abs_to_rel(45.001, 10.0, 45.0, 10.0)
        assert y > 0
        assert x == 0

    def test_east_positive(self):
        """Points east of midpoint have positive x_rel."""
        x, y = _abs_to_rel(45.0, 10.001, 45.0, 10.0)
        assert x > 0
        assert y == 0

    def test_known_values(self):
        """Verified against real flash dump: Route 1 P0."""
        mid_lat, mid_lon = 32.0881500, 34.7859000
        x, y = _abs_to_rel(32.0852972, 34.7817999, mid_lat, mid_lon)
        assert x == -386
        assert y == -317


# ---------------------------------------------------------------------------
# Route Point encoding (12 bytes, relative coords)
# ---------------------------------------------------------------------------

class TestRoutePoint:
    def test_size(self):
        from ambit_gpx.route_format import _encode_route_point
        pt = RoutePoint(latitude=31.0, longitude=35.0, altitude=600, rel_distance=0.0)
        assert len(_encode_route_point(pt, 31.0, 35.0)) == ROUTE_POINT_SIZE

    def test_roundtrip(self):
        from ambit_gpx.route_format import _encode_route_point, _decode_route_point
        mid_lat, mid_lon = 31.262, 35.205
        pt = RoutePoint(
            latitude=31.2623206,
            longitude=35.2046743,
            altitude=600,
            rel_distance=0.5,
            point_type=POINT_TYPE_START,
            name="Start",
        )
        encoded = _encode_route_point(pt, mid_lat, mid_lon)
        decoded = _decode_route_point(encoded, mid_lat, mid_lon)
        # Relative encoding has ~1m precision, so tolerance is ~0.00001 degrees
        assert abs(decoded.latitude - pt.latitude) < 0.0001
        assert abs(decoded.longitude - pt.longitude) < 0.0001
        assert decoded.altitude == pt.altitude
        assert abs(decoded.rel_distance - pt.rel_distance) < 0.001


# ---------------------------------------------------------------------------
# Route Info encoding (52 bytes)
# ---------------------------------------------------------------------------

class TestRouteInfo:
    def test_size(self):
        from ambit_gpx.route_format import _encode_route_info
        route = Route(name="Test", points=[
            RoutePoint(31.0, 35.0, 600, 0.0),
            RoutePoint(31.1, 35.1, 500, 1.0),
        ], distance_m=12345.0)
        assert len(_encode_route_info(route, 0)) == ROUTE_INFO_SIZE

    def test_decode_roundtrip(self):
        from ambit_gpx.route_format import _encode_route_info, _decode_route_info
        route = Route(name="My Route", points=[
            RoutePoint(31.0, 35.0, 600, 0.0),
            RoutePoint(31.1, 35.1, 500, 1.0),
        ], distance_m=12345.0)
        encoded = _encode_route_info(route, 42)
        name, start_idx, pt_count, dist_m, mid_lat, mid_lon = _decode_route_info(encoded)
        assert name == "My Route"
        assert start_idx == 42
        assert pt_count == 2
        assert dist_m == 12345
        assert abs(mid_lat - route.mid_lat) < 1e-6
        assert abs(mid_lon - route.mid_lon) < 1e-6


# ---------------------------------------------------------------------------
# Full encode/decode round-trip
# ---------------------------------------------------------------------------

class TestFullRoundtrip:
    def _make_route(self, name, points_data):
        pts = []
        for i, (lat, lon, alt) in enumerate(points_data):
            rel_dist = i / max(1, len(points_data) - 1)
            ptype = POINT_TYPE_START if i == 0 else (
                POINT_TYPE_END if i == len(points_data) - 1 else POINT_TYPE_REGULAR
            )
            pts.append(RoutePoint(lat, lon, alt, rel_dist, ptype))
        return Route(name=name, points=pts, distance_m=1000.0)

    def test_single_route(self):
        route = self._make_route("Test Route", [
            (31.2623206, 35.2046743, 600),
            (31.2625000, 35.2050000, 605),
            (31.2630000, 35.2060000, 610),
        ])
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        assert len(decoded) == 1
        assert decoded[0].name == "Test Route"
        assert decoded[0].point_count == 3
        # Relative encoding has ~1m precision
        assert abs(decoded[0].points[0].latitude - 31.2623206) < 0.0001
        assert abs(decoded[0].points[0].longitude - 35.2046743) < 0.0001
        assert decoded[0].points[0].altitude == 600

    def test_multiple_routes(self):
        routes = [
            self._make_route("Route A", [
                (31.0, 35.0, 100),
                (31.1, 35.1, 200),
            ]),
            self._make_route("Route B", [
                (60.0, 25.0, 30),
                (60.1, 25.1, 35),
                (60.2, 25.2, 40),
            ]),
        ]
        encoded = encode_routes(routes)
        decoded = decode_routes(encoded)
        assert len(decoded) == 2
        assert decoded[0].name == "Route A"
        assert decoded[0].point_count == 2
        assert decoded[1].name == "Route B"
        assert decoded[1].point_count == 3

    def test_empty_routes(self):
        encoded = encode_routes([])
        decoded = decode_routes(encoded)
        assert decoded == []

    def test_start_end_types_inferred(self):
        route = self._make_route("R", [
            (31.0, 35.0, 100),
            (31.1, 35.1, 200),
            (31.2, 35.2, 300),
        ])
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        assert decoded[0].points[0].point_type == POINT_TYPE_START
        assert decoded[0].points[0].name == "Start"
        assert decoded[0].points[1].point_type == POINT_TYPE_REGULAR
        assert decoded[0].points[-1].point_type == POINT_TYPE_END
        assert decoded[0].points[-1].name == "End"

    def test_large_route(self):
        """Test with a route close to the 1000-point limit."""
        pts = [(31.0 + i * 0.001, 35.0 + i * 0.001, 100 + i) for i in range(500)]
        route = self._make_route("Big Route", pts)
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        assert decoded[0].point_count == 500
        assert abs(decoded[0].points[0].latitude - 31.0) < 0.001
        assert abs(decoded[0].points[499].latitude - 31.499) < 0.001

    def test_data_too_short_raises(self):
        with pytest.raises(ValueError, match="too short"):
            decode_routes(b'\x00' * 10)

    def test_binary_size(self):
        route = self._make_route("Test", [
            (31.0, 35.0, 100),
            (31.1, 35.1, 200),
        ])
        encoded = encode_routes([route])
        # header + 50 info slots + 2 points
        expected = ROUTE_INFO_HEAD_SIZE + MAX_ROUTE_SLOTS * ROUTE_INFO_SIZE + 2 * ROUTE_POINT_SIZE
        assert len(encoded) == expected

    def test_distance_preserved(self):
        route = self._make_route("R", [(31.0, 35.0, 100), (31.1, 35.1, 200)])
        route.distance_m = 54321.0
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        assert decoded[0].distance_m == 54321.0

    def test_relative_distance_preserved(self):
        pts = [
            RoutePoint(31.0, 35.0, 100, 0.0),
            RoutePoint(31.05, 35.05, 150, 0.333333),
            RoutePoint(31.1, 35.1, 200, 0.666667),
            RoutePoint(31.15, 35.15, 250, 1.0),
        ]
        route = Route(name="R", points=pts, distance_m=5000.0)
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        for orig, dec in zip(pts, decoded[0].points):
            assert abs(orig.rel_distance - dec.rel_distance) < 0.001

    def test_coordinate_precision(self):
        """Verify that encode→decode preserves coords within ~12m (1 metre int rounding)."""
        route = self._make_route("Precision", [
            (32.0852972, 34.7817999, 20),
            (32.0876500, 34.7838500, 24),
            (32.0910028, 34.7900001, 28),
        ])
        encoded = encode_routes([route])
        decoded = decode_routes(encoded)
        for orig, dec in zip(route.points, decoded[0].points):
            # 1 metre ≈ 0.000009 degrees
            assert abs(orig.latitude - dec.latitude) < 0.0001
            assert abs(orig.longitude - dec.longitude) < 0.0001


# ---------------------------------------------------------------------------
# Conversion helpers
# ---------------------------------------------------------------------------

class TestConversion:
    def test_route_to_backend(self):
        route = Route(
            name="Test",
            points=[
                RoutePoint(31.0, 35.0, 100, 0.0, POINT_TYPE_START, "Start"),
                RoutePoint(31.1, 35.1, 200, 1.0, POINT_TYPE_END, "End"),
            ],
            distance_m=1000.0,
        )
        header, points = route_to_backend(route, 5)
        assert header["Id"] == 5
        assert header["Name"] == "Test"
        assert header["RoutePointCount"] == 2
        assert points[0]["Latitude"] == 31.0
        assert points[0]["Type"] == POINT_TYPE_START
        assert points[0]["Name"] == "Start"
        assert points[1]["Type"] == POINT_TYPE_END

    def test_route_from_backend(self):
        points = [
            {"Latitude": 31.0, "Longitude": 35.0, "Altitude": 100,
             "RelativeDistance": 0.0, "Type": 23, "Name": "Start"},
            {"Latitude": 31.1, "Longitude": 35.1, "Altitude": 200,
             "RelativeDistance": 1.0, "Type": 24, "Name": "End"},
        ]
        route = route_from_backend("My Route", points, distance_m=5000.0)
        assert route.name == "My Route"
        assert route.point_count == 2
        assert route.distance_m == 5000.0
        assert route.points[0].point_type == POINT_TYPE_START
        assert route.points[1].latitude == 31.1

    def test_backend_roundtrip(self):
        points = [
            {"Latitude": 31.2623206, "Longitude": 35.2046743, "Altitude": 600.0,
             "RelativeDistance": 0.0, "Type": 23, "Name": "Start"},
            {"Latitude": 31.2630000, "Longitude": 35.2050000, "Altitude": 610.0,
             "RelativeDistance": 0.5, "Type": None, "Name": None},
            {"Latitude": 31.2891294, "Longitude": 35.1907123, "Altitude": 466.0,
             "RelativeDistance": 1.0, "Type": 24, "Name": "End"},
        ]
        route = route_from_backend("Test", points, 3000.0)
        header, out_points = route_to_backend(route, 1)
        assert len(out_points) == 3
        assert out_points[0]["Latitude"] == 31.2623206
        assert out_points[1]["Type"] is None
        assert out_points[2]["Name"] == "End"


# ---------------------------------------------------------------------------
# USB Backend integration (mocked USB)
# ---------------------------------------------------------------------------

class TestUSBBackend:
    def _make_route_data(self, routes):
        """Encode routes and return as binary flash data."""
        return encode_routes(routes)

    def _make_test_routes(self):
        return [
            Route(
                name="Route 1",
                points=[
                    RoutePoint(31.0, 35.0, 100, 0.0, POINT_TYPE_START, "Start"),
                    RoutePoint(31.05, 35.05, 150, 0.5),
                    RoutePoint(31.1, 35.1, 200, 1.0, POINT_TYPE_END, "End"),
                ],
                distance_m=15000.0,
            ),
            Route(
                name="Route 2",
                points=[
                    RoutePoint(60.0, 25.0, 30, 0.0, POINT_TYPE_START, "Start"),
                    RoutePoint(60.1, 25.1, 35, 1.0, POINT_TYPE_END, "End"),
                ],
                distance_m=8000.0,
            ),
        ]

    def _make_mock_usb(self, routes):
        """Create a mock AmbitUSB that returns encoded route data."""
        flash_data = self._make_route_data(routes)
        # Pad to realistic size
        flash_data = flash_data + b'\xff' * (130000 - len(flash_data))

        mock_usb = MagicMock()
        mock_usb.connect.return_value = MagicMock(
            model="Ambit3 Peak", serial="ABC123", firmware=(2, 4, 17)
        )
        mock_usb.get_memory_map.return_value = {
            "Routes": MagicMock(addr=0x14C080, size=130000),
            "Waypoints": MagicMock(addr=0x5000, size=1024),
        }
        mock_usb.read_flash.return_value = flash_data
        return mock_usb

    def test_list_routes(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000
        backend._waypoints_addr = 0x5000
        backend._waypoints_size = 1024

        headers = backend.list_routes()
        assert len(headers) == 2
        assert headers[0]["Id"] == 1
        assert headers[0]["Name"] == "Route 1"
        assert headers[0]["RoutePointCount"] == 3
        assert headers[1]["Id"] == 2
        assert headers[1]["Name"] == "Route 2"

    def test_get_route(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000

        points = backend.get_route(1)
        assert len(points) == 3
        # Relative encoding has ~1m precision
        assert abs(points[0]["Latitude"] - 31.0) < 0.001
        assert points[0]["Type"] == POINT_TYPE_START

    def test_get_route_not_found(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000

        with pytest.raises(RuntimeError, match="not found"):
            backend.get_route(99)

    def test_delete_route(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000

        backend.delete_route(1)
        mock_usb.write_flash.assert_called_once()
        written_data = mock_usb.write_flash.call_args[0][1]
        remaining = decode_routes(written_data)
        assert len(remaining) == 1
        assert remaining[0].name == "Route 2"

    def test_delete_all_routes(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000

        backend.delete_all_routes()
        mock_usb.write_flash.assert_called_once()
        written_data = mock_usb.write_flash.call_args[0][1]
        remaining = decode_routes(written_data)
        assert len(remaining) == 0

    def test_put_route(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000

        new_points = [
            {"Latitude": 48.0, "Longitude": 2.0, "Altitude": 35.0,
             "RelativeDistance": 0.0, "Type": 23, "Name": "Start"},
            {"Latitude": 48.1, "Longitude": 2.1, "Altitude": 40.0,
             "RelativeDistance": 1.0, "Type": 24, "Name": "End"},
        ]
        new_id = backend.put_route("Paris Route", new_points)
        assert new_id == 3
        mock_usb.write_flash.assert_called_once()
        written_data = mock_usb.write_flash.call_args[0][1]
        all_routes = decode_routes(written_data)
        assert len(all_routes) == 3
        assert all_routes[2].name == "Paris Route"
        assert all_routes[2].point_count == 2

    def test_get_waypoints(self):
        from ambit_gpx.backend_usb import USBBackend
        routes = self._make_test_routes()
        mock_usb = self._make_mock_usb(routes)

        # Build waypoint flash data: two route markers (filtered out) and one user POI
        wp_data = _build_waypoint_flash([
            {"Latitude": 32.0853, "Longitude": 34.7818, "Name": "Start", "RouteName": "Route 1", "Type": 5, "Flag": 0},
            {"Latitude": 32.0910, "Longitude": 34.7900, "Name": "End", "RouteName": "Route 1", "Type": 6, "Flag": 1},
            {"Latitude": 32.1000, "Longitude": 34.8000, "Name": "Home", "RouteName": "", "Type": 0},
        ])
        wp_data += b'\xff' * (1024 - len(wp_data))

        # Make read_flash return different data based on address
        route_data = self._make_route_data(routes)
        route_data += b'\xff' * (130000 - len(route_data))

        def mock_read_flash(addr, size):
            if addr == 0x5000:
                return wp_data
            return route_data

        mock_usb.read_flash.side_effect = mock_read_flash

        backend = USBBackend.__new__(USBBackend)
        backend._usb = mock_usb
        backend._routes_addr = 0x14C080
        backend._routes_size = 130000
        backend._waypoints_addr = 0x5000
        backend._waypoints_size = 1024

        waypoints = backend.get_waypoints()
        assert len(waypoints) == 1
        assert waypoints[0]["Name"] == "Home"
        assert abs(waypoints[0]["Latitude"] - 32.1000) < 1e-6


# ---------------------------------------------------------------------------
# Validation against real flash dump (if available)
# ---------------------------------------------------------------------------

class TestRealFlashValidation:
    """Validate encoding against real flash dump data."""

    def test_known_route1_point0(self):
        """Route 1 P0 from real flash: x=-386, y=-317, alt=20, rdist=0."""
        mid_lat, mid_lon = 32.0881500, 34.7859000
        pt = RoutePoint(32.0852972, 34.7817999, 20, 0.0)
        from ambit_gpx.route_format import _encode_route_point
        encoded = _encode_route_point(pt, mid_lat, mid_lon)
        x_rel, y_rel, alt, rdist = struct.unpack('<iihH', encoded)
        assert x_rel == -386
        assert y_rel == -317
        assert alt == 20
        assert rdist == 0

    def test_known_route1_point3(self):
        """Route 1 P3 from real flash: x=386, y=317, alt=28, rdist=65535."""
        mid_lat, mid_lon = 32.0881500, 34.7859000
        pt = RoutePoint(32.0910028, 34.7900001, 28, 1.0)
        from ambit_gpx.route_format import _encode_route_point
        encoded = _encode_route_point(pt, mid_lat, mid_lon)
        x_rel, y_rel, alt, rdist = struct.unpack('<iihH', encoded)
        assert x_rel == 386
        assert y_rel == 317
        assert alt == 28
        assert rdist == 65535

    def test_route_info_size_is_52(self):
        assert ROUTE_INFO_SIZE == 52

    def test_route_point_size_is_12(self):
        assert ROUTE_POINT_SIZE == 12

    def test_max_slots_is_50(self):
        assert MAX_ROUTE_SLOTS == 50


# ---------------------------------------------------------------------------
# Waypoint decoding
# ---------------------------------------------------------------------------

def _build_waypoint_flash(waypoints: list[dict]) -> bytes:
    """Build a minimal waypoints flash blob for testing.

    Each waypoint dict may include a ``Type`` key (defaults to 0). Types 5 and 6
    are interpreted by the watch as route start/end markers.
    """
    header = struct.pack('<HH', WAYPOINT_HEAD_MAGIC, len(waypoints))
    header += b'\xff' * (WAYPOINT_HEAD_SIZE - len(header))

    records = bytearray()
    for wp in waypoints:
        lat_raw = int(round(wp["Latitude"] * COORD_SCALE))
        lon_raw = int(round(wp["Longitude"] * COORD_SCALE))
        name = wp.get("Name", "")
        route_name = wp.get("RouteName", "")
        wp_type = wp.get("Type", 0)
        flag = wp.get("Flag", 0)
        name_bytes = name.encode('utf-8')[:15] + b'\x00' * (16 - min(len(name.encode('utf-8')), 15))
        route_bytes = route_name.encode('utf-8')[:15] + b'\x00' * (16 - min(len(route_name.encode('utf-8')), 15))
        rec = struct.pack('<ii', lat_raw, lon_raw)
        rec += name_bytes[:16]
        rec += route_bytes[:16]
        # timestamp (7 bytes: year H + month/day/hour/min/sec B) + flag B + type H + extra H
        rec += struct.pack('<HBBBBBBHH', 2012, 1, 1, 0, 0, 0, flag, wp_type, 0)
        records.extend(rec)

    return header + bytes(records)


class TestWaypointDecode:
    def test_empty_waypoints(self):
        header = struct.pack('<HH', WAYPOINT_HEAD_MAGIC, 0)
        header += b'\xff' * (WAYPOINT_HEAD_SIZE - len(header))
        result = decode_waypoints(header)
        assert result == []

    def test_decode_single_user_poi(self):
        wps = [{"Latitude": 32.0853, "Longitude": 34.7818, "Name": "Home", "RouteName": "", "Type": 0}]
        data = _build_waypoint_flash(wps)
        result = decode_waypoints(data)
        assert len(result) == 1
        assert abs(result[0]["Latitude"] - 32.0853) < 1e-6
        assert abs(result[0]["Longitude"] - 34.7818) < 1e-6
        assert result[0]["Name"] == "Home"
        assert result[0]["Type"] == 0

    def test_route_markers_filtered_by_default(self):
        """Type 5 (route start) and type 6 (route end) are filtered by default."""
        wps = [
            {"Latitude": 32.0853, "Longitude": 34.7818, "Name": "Start", "RouteName": "Route 1", "Type": 5, "Flag": 0},
            {"Latitude": 32.0910, "Longitude": 34.7900, "Name": "End", "RouteName": "Route 1", "Type": 6, "Flag": 1},
            {"Latitude": 30.5359, "Longitude": 34.7902, "Name": "Camp", "RouteName": "", "Type": 0},
        ]
        data = _build_waypoint_flash(wps)
        result = decode_waypoints(data)
        assert len(result) == 1
        assert result[0]["Name"] == "Camp"

    def test_include_route_markers(self):
        """Passing include_route_markers=True returns every record."""
        wps = [
            {"Latitude": 32.0853, "Longitude": 34.7818, "Name": "Start", "RouteName": "Route 1", "Type": 5},
            {"Latitude": 32.0910, "Longitude": 34.7900, "Name": "End", "RouteName": "Route 1", "Type": 6},
            {"Latitude": 30.5359, "Longitude": 34.7902, "Name": "Camp", "RouteName": "", "Type": 0},
        ]
        data = _build_waypoint_flash(wps)
        result = decode_waypoints(data, include_route_markers=True)
        assert len(result) == 3
        assert [w["Type"] for w in result] == [5, 6, 0]

    def test_all_route_markers_returns_empty(self):
        """If the flash area only has route markers, nothing is returned by default."""
        wps = [
            {"Latitude": 32.0, "Longitude": 34.0, "Name": "Start", "RouteName": "R1", "Type": 5},
            {"Latitude": 33.0, "Longitude": 35.0, "Name": "End", "RouteName": "R1", "Type": 6},
        ]
        data = _build_waypoint_flash(wps)
        result = decode_waypoints(data)
        assert result == []

    def test_data_too_short_raises(self):
        with pytest.raises(ValueError, match="too short"):
            decode_waypoints(b'\x00' * 10)

    def test_count_exceeds_data_raises(self):
        header = struct.pack('<HH', WAYPOINT_HEAD_MAGIC, 100)
        header += b'\xff' * (WAYPOINT_HEAD_SIZE - len(header))
        with pytest.raises(ValueError, match="too short"):
            decode_waypoints(header)

    def test_record_count_limits_decoding(self):
        """Header count controls how many records are decoded, ignoring trailing data."""
        wps = [
            {"Latitude": 32.0, "Longitude": 34.0, "Name": "A", "RouteName": "", "Type": 0},
            {"Latitude": 33.0, "Longitude": 35.0, "Name": "B", "RouteName": "", "Type": 0},
        ]
        data = _build_waypoint_flash(wps)
        # Append extra record data beyond the count
        extra_rec = b'\x00' * WAYPOINT_RECORD_SIZE
        data += extra_rec
        result = decode_waypoints(data)
        assert len(result) == 2

    def test_record_size_is_52(self):
        assert WAYPOINT_RECORD_SIZE == 52

    def test_header_size_is_32(self):
        assert WAYPOINT_HEAD_SIZE == 32
