"""
Direct USB HID backend — implements AmbitBackend via direct USB communication.

Does not require SDSApplicationServer or Suuntolink. Works on any platform
with hidapi support (macOS, Linux, Android via Termux).
"""

from __future__ import annotations

from ambit_gpx.ambit_usb import AmbitUSB, DeviceInfo as USBDeviceInfo
from ambit_gpx.backend import DeviceInfo, RouteHeader, RoutePoint


class USBBackend:
    """AmbitBackend implementation using direct USB HID."""

    def __init__(self, kill_sds: bool = True, restart_sds: bool = True):
        self._usb = AmbitUSB()
        self._kill_sds = kill_sds
        self._restart_sds = restart_sds
        self._info: USBDeviceInfo | None = None

    def connect(self) -> None:
        self._info = self._usb.connect(kill_sds=self._kill_sds)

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

    def list_routes(self) -> list[RouteHeader]:
        # TODO: Implement after Phase 2 (route binary format RE)
        raise NotImplementedError("USB route listing requires binary format parser (Phase 2)")

    def get_route(self, route_id: int) -> list[RoutePoint]:
        # TODO: Implement after Phase 2
        raise NotImplementedError("USB route reading requires binary format parser (Phase 2)")

    def put_route(self, name: str, points: list[RoutePoint]) -> int:
        # TODO: Implement after Phase 2
        raise NotImplementedError("USB route writing requires binary format parser (Phase 2)")

    def delete_route(self, route_id: int) -> None:
        # TODO: Implement after Phase 2
        raise NotImplementedError("USB route deletion requires binary format parser (Phase 2)")

    def delete_all_routes(self) -> None:
        # TODO: Implement after Phase 2
        raise NotImplementedError("USB route deletion requires binary format parser (Phase 2)")

    def get_waypoints(self) -> list[dict]:
        # TODO: Implement after Phase 2
        raise NotImplementedError("USB waypoint reading requires binary format parser (Phase 2)")
