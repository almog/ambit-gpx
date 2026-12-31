"""
SDS WebSocket backend — wraps the existing sds_client.py to conform to AmbitBackend.

Requires SDSApplicationServer (from Suuntolink) running on macOS.
"""

from __future__ import annotations

import json
import os

from ambit_gpx.backend import AmbitBackend, DeviceInfo, RouteHeader, RoutePoint
from ambit_gpx.gpx_convert import build_sds_payload
from ambit_gpx.sds_client import SDSClient, connect

CACHE_PATH = os.path.expanduser("~/.ambit-gpx/routes.json")


def _load_cache() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict):
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2)


class SDSBackend:
    """AmbitBackend implementation using SDSApplicationServer WebSocket."""

    def __init__(self):
        self._client: SDSClient | None = None
        self._serial: str | None = None
        self._firmware: str = ""

    def connect(self) -> None:
        client, port = connect(auto_start=True)
        resp = client.get_devices()
        if resp.get("Status") != 200:
            client.close()
            raise RuntimeError("Could not reach connected devices via SDS")
        body = resp.get("Body") or {}
        serials = body.get("Devices", [])
        if not serials:
            client.close()
            raise RuntimeError("No watch connected")
        self._client = client
        self._serial = serials[0]
        device_info = body.get(self._serial, {}).get("DeviceInfo", {})
        self._firmware = device_info.get("SwVersion", "")

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def get_device_info(self) -> DeviceInfo:
        return DeviceInfo(serial=self._serial or "", model="Ambit3 Peak", firmware=self._firmware)

    def list_routes(self) -> list[RouteHeader]:
        import time
        for attempt in range(3):
            resp = self._client.get_route_list(self._serial)
            if resp.get("Status") == 200:
                break
            if resp.get("Status") == 409:
                if attempt < 2:
                    time.sleep(2)
                    continue
                raise RuntimeError(
                    "Watch route list is locked (409 Conflict). "
                    "Quit and reopen Suuntolink to reset the connection, then retry."
                )
            raise RuntimeError(f"Failed to list routes (status {resp.get('Status')})")
        ids = (resp.get("Body") or {}).get("Content", {}).get("ids") or []
        cache = _load_cache().get(self._serial, {})
        headers = []
        for rid in ids:
            r = self._client.get_route(self._serial, rid)
            pts = len((r.get("Body") or {}).get("RoutePoints") or []) if r.get("Status") == 200 else 0
            name = cache.get(str(rid), "")
            headers.append(RouteHeader(Id=rid, Name=name, RoutePointCount=pts))
        return headers

    def get_route(self, route_id: int) -> list[RoutePoint]:
        resp = self._client.get_route(self._serial, route_id)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Route {route_id} not found")
        raw_points = (resp.get("Body") or {}).get("RoutePoints") or []
        return [
            RoutePoint(
                Latitude=p.get("Latitude", p.get("latitude", 0.0)),
                Longitude=p.get("Longitude", p.get("longitude", 0.0)),
                Altitude=p.get("Altitude", p.get("altitude", 0.0)),
                RelativeDistance=p.get("RelativeDistance", p.get("relativeDistance", 0.0)),
                Type=p.get("Type", p.get("type")),
                Name=p.get("Name", p.get("name")),
            )
            for p in raw_points
        ]

    def put_route(self, name: str, points: list[RoutePoint]) -> int:
        if len(name) > 50:
            raise RuntimeError("SDS route names must fit in 50 characters. Use --name.")
        existing_ids = set(
            (self._client.get_route_list(self._serial).get("Body") or {})
            .get("Content", {}).get("ids") or []
        )
        new_id = 1
        while new_id in existing_ids:
            new_id += 1
        if len(existing_ids) >= 50:
            raise RuntimeError("Watch already has 50 routes (maximum)")

        payload = build_sds_payload(name, points, route_id=new_id)
        resp = self._client.put_route(self._serial, payload)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Upload failed (status {resp.get('Status')})")

        cache = _load_cache()
        cache.setdefault(self._serial, {})[str(new_id)] = name
        _save_cache(cache)
        return new_id

    def delete_route(self, route_id: int) -> None:
        existing_ids = set(
            (self._client.get_route_list(self._serial).get("Body") or {})
            .get("Content", {}).get("ids") or []
        )
        if route_id not in existing_ids:
            raise RuntimeError(f"Route {route_id} not found on watch")

        remaining_ids = sorted(i for i in existing_ids if i != route_id)
        remaining_routes = []
        cache = _load_cache()
        serial_cache = cache.setdefault(self._serial, {})

        for rid in remaining_ids:
            r = self._client.get_route(self._serial, rid)
            if r.get("Status") != 200:
                raise RuntimeError(f"Could not fetch route {rid} for delete")
            points = (r.get("Body") or {}).get("RoutePoints") or []
            name = serial_cache.get(str(rid), f"Route {rid}")
            serial_cache[str(rid)] = name
            remaining_routes.append(build_sds_payload(name, points, route_id=rid))

        resp = self._client.post_routes(self._serial, remaining_routes)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Delete failed (status {resp.get('Status')})")
        serial_cache.pop(str(route_id), None)
        _save_cache(cache)

    def delete_all_routes(self) -> None:
        resp = self._client.post_routes(self._serial, [])
        if resp.get("Status") != 200:
            raise RuntimeError(f"Delete all failed (status {resp.get('Status')})")
        cache = _load_cache()
        cache.pop(self._serial, None)
        _save_cache(cache)

    def get_waypoints(self) -> list[dict]:
        resp = self._client.get_waypoints(self._serial)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Failed to get waypoints (status {resp.get('Status')})")
        body = resp.get("Body")
        if isinstance(body, list):
            raw = body
        else:
            body = body or {}
            raw = (
                body.get("POIs")
                or body.get("Waypoints")
                or body.get("Content", {}).get("POIs")
                or body.get("Content", {}).get("Waypoints")
                or []
            )
        return [
            {
                "Name": wp.get("Name", wp.get("name", "")).rstrip(),
                "Latitude": wp.get("Latitude", wp.get("latitude", 0.0)),
                "Longitude": wp.get("Longitude", wp.get("longitude", 0.0)),
                "Altitude": wp.get("Altitude", wp.get("altitude", 0.0)),
                # Preserved internally so put_waypoints can restore the exact
                # creation timestamp (which SDS uses to derive the POI name).
                "_creation": wp.get("creation"),
                "_type": wp.get("type", 0),
            }
            for wp in raw
        ]

    def put_waypoints(self, waypoints: list[dict]) -> None:
        import time
        pois = [
            {
                "creation": wp.get("_creation") or int(time.time()),
                "type": wp.get("_type", 0),
                "latitude": wp["Latitude"],
                "longitude": wp["Longitude"],
                "name": wp["Name"],
            }
            for wp in waypoints
        ]
        resp = self._client.post_waypoints(self._serial, pois)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Failed to write waypoints (status {resp.get('Status')})")

    def sync_gps(self, source: str | None = None, force: bool = False) -> dict:
        """Update assisted GPS/SGEE data through SuuntoLink's SDS API."""
        if source:
            raise RuntimeError("--file is only supported with the usb backend")
        resp = self._client.get_sgee(self._serial, forced=force)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Failed to check GPS data (status {resp.get('Status')})")
        body = resp.get("Body")
        if not isinstance(body, dict):
            raise RuntimeError("Invalid SDS GPS status response")
        flags = [body[k] for k in ("Available", "GPSSGEEUpdateAvailable") if k in body]
        if not flags or any(not isinstance(flag, bool) for flag in flags):
            raise RuntimeError("SDS did not report GPS update availability")
        available = any(flags)
        gps_uri = body.get("GPSSGEEFileURI") or body.get("GpsSGEEFileURI")
        glonass_uri = body.get("GlonassSGEEFileURI")
        if not available and not force:
            return {"status": "up_to_date", "backend": "sds"}
        if not isinstance(gps_uri, str) or not gps_uri.strip():
            raise RuntimeError("SDS did not return a GPS SGEE file URI")

        post = self._client.post_sgee(self._serial, gps_uri, glonass_uri)
        if post.get("Status") != 200:
            raise RuntimeError(f"Failed to start GPS data update (status {post.get('Status')})")
        return {"status": "started", "backend": "sds", "gps_uri": gps_uri}
