"""
Abstract backend protocol for Ambit watch communication.

Two implementations exist:
- backend_sds.py: WebSocket to SDSApplicationServer (macOS, requires Suuntolink)
- backend_usb.py: Direct USB HID (cross-platform, requires hidapi)

The CLI uses this protocol so backends are interchangeable via --backend flag.
"""

from __future__ import annotations

from typing import Protocol, TypedDict


class RoutePoint(TypedDict, total=False):
    Latitude: float
    Longitude: float
    Altitude: float
    RelativeDistance: float
    Type: int | None
    Name: str | None


class RouteHeader(TypedDict):
    Id: int
    Name: str
    RoutePointCount: int


class DeviceInfo(TypedDict):
    serial: str
    model: str
    firmware: str


class AmbitBackend(Protocol):
    """Protocol that all watch backends must implement."""

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def get_device_info(self) -> DeviceInfo: ...
    def list_routes(self) -> list[RouteHeader]: ...
    def get_route(self, route_id: int) -> list[RoutePoint]: ...
    def put_route(self, name: str, points: list[RoutePoint]) -> int: ...
    def delete_route(self, route_id: int) -> None: ...
    def delete_all_routes(self) -> None: ...
    def get_waypoints(self) -> list[dict]: ...
    def put_waypoints(self, waypoints: list[dict]) -> None: ...
    def sync_gps(self, source: str | None = None, force: bool = False) -> dict: ...
