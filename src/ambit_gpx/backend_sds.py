"""
SDS WebSocket backend — wraps the existing sds_client.py to conform to AmbitBackend.

Requires SDSApplicationServer (from Suuntolink) running on macOS.
"""

from __future__ import annotations

import json
import math
import os

from ambit_gpx.backend import AmbitBackend, DeviceInfo, RouteHeader, RoutePoint
from ambit_gpx.gpx_convert import build_sds_payload
from ambit_gpx.poi_format import MAX_POIS, waypoint_type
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


def _marker_count(points: list[RoutePoint]) -> int:
    # Some SDS versions omit the endpoint types.
    return 2 + sum(bool(p.get("Type")) for p in points[1:-1])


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

    def _route_ids(self) -> list[int]:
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
        body = resp.get("Body")
        content = body.get("Content") if isinstance(body, dict) else None
        ids = content.get("ids") if isinstance(content, dict) else None
        if (not isinstance(ids, list) or any(type(i) is not int or i < 1 for i in ids)
                or len(set(ids)) != len(ids)):
            raise RuntimeError("SDS returned an invalid route list")
        return ids

    def list_routes(self) -> list[RouteHeader]:
        ids = self._route_ids()
        cache = _load_cache().get(self._serial, {})
        headers = []
        for rid in ids:
            header, points = self._read_route(rid)
            name = header.get("Name") or cache.get(str(rid), "")
            headers.append(RouteHeader(Id=rid, Name=name, RoutePointCount=len(points)))
        return headers

    def _read_route(self, route_id: int) -> tuple[dict, list[RoutePoint]]:
        resp = self._client.get_route(self._serial, route_id)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Route {route_id} not found (status {resp.get('Status')})")
        body = resp.get("Body")
        if not isinstance(body, dict):
            raise RuntimeError(f"Missing SDS route {route_id}")
        header = body.get("Header", {})
        raw = body.get("RoutePoints")
        if (not isinstance(header, dict) or not isinstance(raw, list) or not raw
                or header.get("Id", route_id) != route_id
                or header.get("RoutePointCount", len(raw)) != len(raw)):
            raise RuntimeError(f"Incomplete SDS route {route_id}")

        points = []
        for p in raw:
            if not isinstance(p, dict):
                raise RuntimeError(f"Invalid point in route {route_id}")
            point = RoutePoint(
                Latitude=p.get("Latitude", p.get("latitude")),
                Longitude=p.get("Longitude", p.get("longitude")),
                Altitude=p.get("Altitude", p.get("altitude", 0.0)),
                RelativeDistance=p.get("RelativeDistance", p.get("relativeDistance")),
                Type=p.get("Type", p.get("type")),
                Name=p.get("Name", p.get("name")),
            )
            if (not all(isinstance(point[k], (int, float)) and math.isfinite(point[k])
                        for k in ("Latitude", "Longitude", "Altitude", "RelativeDistance"))
                    or abs(point["Latitude"]) > 90 or abs(point["Longitude"]) > 180):
                raise RuntimeError(f"Invalid point in route {route_id}")
            points.append(point)
        return header, points

    def get_route(self, route_id: int) -> list[RoutePoint]:
        return self._read_route(route_id)[1]

    def _check_capacity(self, ids: list[int], count: int) -> None:
        markers = sum(_marker_count(self.get_route(rid)) for rid in ids)
        if count + markers > MAX_POIS:
            raise RuntimeError("Too many waypoints including route markers")
        if self._route_ids() != ids:
            raise RuntimeError("SDS route list changed during capacity check")

    def put_route(self, name: str, points: list[RoutePoint]) -> int:
        if len(name) > 50:
            raise RuntimeError("SDS route names must fit in 50 characters. Use --name.")
        existing_ids = self._route_ids()
        new_id = 1
        while new_id in existing_ids:
            new_id += 1
        if len(existing_ids) >= 50:
            raise RuntimeError("Watch already has 50 routes (maximum)")
        self._check_capacity(existing_ids, len(self.get_waypoints()) + _marker_count(points))

        payload = build_sds_payload(name, points, route_id=new_id)
        resp = self._client.put_route(self._serial, payload)
        if resp.get("Status") != 200:
            raise RuntimeError(f"Upload failed (status {resp.get('Status')})")

        cache = _load_cache()
        cache.setdefault(self._serial, {})[str(new_id)] = name
        _save_cache(cache)
        return new_id

    def delete_route(self, route_id: int) -> None:
        existing_ids = self._route_ids()
        if route_id not in existing_ids:
            raise RuntimeError(f"Route {route_id} not found on watch")

        remaining_routes = []
        cache = _load_cache()
        serial_cache = cache.setdefault(self._serial, {})
        for rid in existing_ids:
            if rid == route_id:
                continue
            header, points = self._read_route(rid)
            # Legacy SDS may return only points. A name cache cannot recover
            # the original activity or modification time of a survivor.
            required = ("Id", "Name", "ActivityId", "Distance", "LastModifiedDate", "RoutePointCount")
            if not all(header.get(key) is not None for key in required):
                raise RuntimeError(
                    f"SDS cannot preserve route {rid} metadata. Quit SuuntoLink and use --backend usb."
                )
            serial_cache[str(rid)] = header["Name"]
            remaining_routes.append({"Header": header, "Data": {"RoutePoints": points}})

        if self._route_ids() != existing_ids:
            raise RuntimeError("SDS route list changed during deletion")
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
        if isinstance(body, dict):
            content = body.get("Content", body)
            if isinstance(content, dict):
                body = content.get("POIs", content.get("Waypoints"))
        if not isinstance(body, list):
            raise RuntimeError("SDS returned an invalid waypoint list")
        result = []
        for wp in body:
            if not isinstance(wp, dict):
                raise RuntimeError("SDS returned an invalid waypoint")
            lat = wp.get("Latitude", wp.get("latitude"))
            lon = wp.get("Longitude", wp.get("longitude"))
            if not (isinstance(lat, (float, int)) and -90 <= lat <= 90
                    and isinstance(lon, (float, int)) and -180 <= lon <= 180):
                raise RuntimeError("SDS returned invalid waypoint coordinates")
            result.append({
                "Name": wp.get("Name", wp.get("name", "")).rstrip(),
                "Latitude": lat,
                "Longitude": lon,
                "Altitude": wp.get("Altitude", wp.get("altitude", 0.0)),
                "_creation": wp.get("creation", wp.get("Creation")),
                "_type": wp.get("type", wp.get("Type", 0)),
            })
        return result

    def put_waypoints(self, waypoints: list[dict]) -> None:
        import time

        if len(waypoints) > MAX_POIS or any(
            not (-90 <= p["Latitude"] <= 90 and -180 <= p["Longitude"] <= 180)
            for p in waypoints
        ):
            raise RuntimeError("Invalid waypoint count or coordinates")
        if waypoints:
            self._check_capacity(self._route_ids(), len(waypoints))
        pois = [
            {
                "creation": wp["_creation"] if wp.get("_creation") is not None else int(time.time()),
                "type": waypoint_type(wp, "sds"),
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
