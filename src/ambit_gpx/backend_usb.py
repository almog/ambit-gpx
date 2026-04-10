"""
Direct USB HID backend — implements AmbitBackend via direct USB communication.

Does not require SDSApplicationServer or Suuntolink. Works on any platform
with hidapi support (macOS, Linux, Android via Termux).
"""

from __future__ import annotations

import math

from ambit_gpx.ambit_usb import AmbitUSB, DeviceInfo as USBDeviceInfo
from ambit_gpx.backend import DeviceInfo, RouteHeader, RoutePoint
from ambit_gpx.route_format import (
    Route,
    RoutePoint as FmtRoutePoint,
    decode_routes,
    decode_waypoints,
    encode_routes,
    route_from_backend,
    route_to_backend,
    POINT_TYPE_END,
    POINT_TYPE_REGULAR,
    POINT_TYPE_START,
)


def _haversine_m(lat1, lon1, lat2, lon2):
    R = 6_371_274
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


class USBBackend:
    """AmbitBackend implementation using direct USB HID."""

    def __init__(self, kill_sds: bool = True, restart_sds: bool = True):
        self._usb = AmbitUSB()
        self._kill_sds = kill_sds
        self._restart_sds = restart_sds
        self._info: USBDeviceInfo | None = None
        self._routes_addr: int | None = None
        self._routes_size: int | None = None
        self._waypoints_addr: int | None = None
        self._waypoints_size: int | None = None

    def connect(self) -> None:
        self._info = self._usb.connect(kill_sds=self._kill_sds)
        # Read memory map to find Routes/Waypoints flash addresses
        mem = self._usb.get_memory_map()
        routes_area = mem.get("Routes")
        if routes_area:
            self._routes_addr = routes_area.addr
            self._routes_size = routes_area.size
        wp_area = mem.get("Waypoints")
        if wp_area:
            self._waypoints_addr = wp_area.addr
            self._waypoints_size = wp_area.size

    def close(self) -> None:
        self._usb.close(restart_sds=self._restart_sds)

    def get_device_info(self) -> DeviceInfo:
        if not self._info:
            raise RuntimeError("Not connected")
        return DeviceInfo(
            serial=self._info.serial,
            model=self._info.model,
            firmware=f"{self._info.firmware[0]}.{self._info.firmware[1]}.{self._info.firmware[2]}",
        )

    def _read_routes_flash(self) -> list[Route]:
        """Read and decode all routes from flash.

        Reads info area first (fixed 2632 bytes), then only the needed
        point data — avoids reading the full 130KB flash area.
        """
        if self._routes_addr is None:
            raise RuntimeError("Routes memory area not found in device memory map")
        from ambit_gpx.route_format import (
            ROUTE_INFO_HEAD_SIZE, MAX_ROUTE_SLOTS, ROUTE_INFO_SIZE,
            ROUTE_POINT_SIZE, _decode_route_info_head,
        )
        info_area_size = ROUTE_INFO_HEAD_SIZE + MAX_ROUTE_SLOTS * ROUTE_INFO_SIZE
        info_data = self._usb.read_flash(self._routes_addr, info_area_size)
        route_count, total_points, _ = _decode_route_info_head(info_data)
        if route_count == 0:
            return []
        point_bytes = total_points * ROUTE_POINT_SIZE
        point_data = self._usb.read_flash(
            self._routes_addr + info_area_size, point_bytes
        )
        return decode_routes(info_data + point_data)

    def _write_routes_flash(self, routes: list[Route]) -> None:
        """Encode and write all routes to flash.

        Writes only the encoded data, not the full flash area.
        """
        if self._routes_addr is None:
            raise RuntimeError("Routes memory area not found in device memory map")
        data = encode_routes(routes)
        if len(data) > self._routes_size:
            raise RuntimeError(
                f"Route data ({len(data)} bytes) exceeds flash area ({self._routes_size} bytes)"
            )
        self._usb.write_flash(self._routes_addr, data)

    def list_routes(self) -> list[RouteHeader]:
        routes = self._read_routes_flash()
        headers = []
        for i, route in enumerate(routes):
            headers.append(RouteHeader(
                Id=i + 1,
                Name=route.name,
                RoutePointCount=route.point_count,
            ))
        return headers

    def get_route(self, route_id: int) -> list[RoutePoint]:
        routes = self._read_routes_flash()
        idx = route_id - 1  # 1-based to 0-based
        if idx < 0 or idx >= len(routes):
            raise RuntimeError(f"Route {route_id} not found (have {len(routes)} routes)")
        route = routes[idx]
        _, points = route_to_backend(route, route_id)
        return [RoutePoint(**p) for p in points]

    def put_route(self, name: str, points: list[RoutePoint]) -> int:
        routes = self._read_routes_flash()
        if len(routes) >= 50:
            raise RuntimeError("Watch already has 50 routes (maximum)")

        # Compute total distance
        total_m = 0.0
        for i in range(1, len(points)):
            total_m += _haversine_m(
                points[i-1]["Latitude"], points[i-1]["Longitude"],
                points[i]["Latitude"], points[i]["Longitude"],
            )

        new_route = route_from_backend(name, points, distance_m=total_m)
        routes.append(new_route)
        self._write_routes_flash(routes)
        return len(routes)  # new route ID (1-based)

    def delete_route(self, route_id: int) -> None:
        routes = self._read_routes_flash()
        idx = route_id - 1
        if idx < 0 or idx >= len(routes):
            raise RuntimeError(f"Route {route_id} not found (have {len(routes)} routes)")
        del routes[idx]
        self._write_routes_flash(routes)

    def delete_all_routes(self) -> None:
        self._write_routes_flash([])

    def get_waypoints(self) -> list[dict]:
        if self._waypoints_addr is None:
            raise RuntimeError("Waypoints memory area not found in device memory map")
        from ambit_gpx.route_format import WAYPOINT_HEAD_SIZE, WAYPOINT_RECORD_SIZE
        import struct
        # Read header to determine count, then read only needed bytes
        header = self._usb.read_flash(self._waypoints_addr, WAYPOINT_HEAD_SIZE)
        count = struct.unpack_from('<H', header, 2)[0]
        if count == 0:
            return []
        needed = WAYPOINT_HEAD_SIZE + count * WAYPOINT_RECORD_SIZE
        needed = min(needed, self._waypoints_size)
        raw = self._usb.read_flash(self._waypoints_addr, needed)
        return decode_waypoints(raw)
