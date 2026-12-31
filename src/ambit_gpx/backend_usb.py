"""
Direct USB HID backend — implements AmbitBackend via direct USB communication.

Does not require SDSApplicationServer or Suuntolink. Works on any platform
with hidapi support (macOS, Linux, Android via Termux).
"""

from __future__ import annotations

import math

from ambit_gpx.ambit_usb import AmbitUSB, DeviceInfo as USBDeviceInfo
from ambit_gpx.backend import DeviceInfo, RouteHeader, RoutePoint
from ambit_gpx.poi_format import MAX_POIS, NSP_TYPE_GENERIC, Poi
from ambit_gpx.route_format import (
    Route,
    RoutePoint as FmtRoutePoint,
    decode_routes,
    encode_routes,
    route_from_backend,
    route_to_backend,
    POINT_TYPE_END,
    POINT_TYPE_REGULAR,
    POINT_TYPE_START,
    POINTS_START,
    ROUTE_POINT_SIZE,
    _decode_route_info_head,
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

    def __init__(self):
        self._usb = AmbitUSB()
        self._info: USBDeviceInfo | None = None
        self._routes_addr: int | None = None
        self._routes_size: int | None = None

    def connect(self) -> None:
        self._info = self._usb.connect()
        try:
            mem = self._usb.get_memory_map()
        except BaseException:
            self.close()
            raise
        routes_area = mem.get("Routes")
        if routes_area:
            self._routes_addr = routes_area.addr
            self._routes_size = routes_area.size

    def close(self) -> None:
        self._usb.close()
        self._info = self._routes_addr = self._routes_size = None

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
        if self._routes_size < POINTS_START:
            raise RuntimeError("Routes memory area too small")
        info = self._usb.read_flash(self._routes_addr, POINTS_START)
        try:
            count, total, _ = _decode_route_info_head(info)
            if count == 0:
                return []
            size = total * ROUTE_POINT_SIZE
            if POINTS_START + size > self._routes_size:
                raise ValueError("Route points exceed the mapped area")
            points = self._usb.read_flash(self._routes_addr + POINTS_START, size)
            return decode_routes(info + points)
        except ValueError as exc:
            raise RuntimeError(f"Invalid watch route data: {exc}") from exc

    def _write_routes_flash(self, routes: list[Route]) -> None:
        """Encode and write all routes to flash.

        Writes only the encoded data, not the full flash area.
        """
        if self._routes_addr is None:
            raise RuntimeError("Routes memory area not found in device memory map")
        try:
            data = encode_routes(routes)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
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
        # USB records expose start and end markers, not one POI per track point.
        if len(self._usb.poi_read()) + 2 * (len(routes) + 1) > MAX_POIS:
            raise RuntimeError("Too many waypoints including the new route markers")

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
        """Read all user POIs from the watch via NSP command 0x0B24."""
        pois = self._usb.poi_read()
        return [
            {
                "Name": p.name,
                "Latitude": p.latitude,
                "Longitude": p.longitude,
                "Type": p.nsp_type,
                "Timestamp": p.timestamp,
            }
            for p in pois
        ]

    def put_waypoints(self, waypoints: list[dict]) -> None:
        """Replace all user POIs on the watch.

        Each dict must have 'Name', 'Latitude', 'Longitude'.
        This replaces ALL existing POIs on the watch.
        """
        # USB routes reserve at least a start and end waypoint each.
        if waypoints and len(waypoints) + 2 * len(self._read_routes_flash()) > MAX_POIS:
            raise RuntimeError("Too many waypoints including existing route markers")
        pois = [
            Poi(
                name=wp["Name"],
                latitude=wp["Latitude"],
                longitude=wp["Longitude"],
                nsp_type=wp.get("Type", NSP_TYPE_GENERIC),
                timestamp=wp.get("Timestamp", ""),
            )
            for wp in waypoints
        ]
        self._usb.poi_write(pois)

    def sync_gps(self, source: str | None = None, force: bool = False) -> dict:
        """Update assisted GPS orbit data over direct USB."""
        from ambit_gpx.gps_orbit import load_gps_orbit_data
        data = load_gps_orbit_data(source)
        result = self._usb.gps_orbit_write(data, force=force)
        result["backend"] = "usb"
        return result
