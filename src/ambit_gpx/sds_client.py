"""
Client for Suuntolink's SDSApplicationServer WebSocket API.

SDSApplicationServer is Suuntolink's native backend that owns the USB HID
connection to the watch.  It listens on a WebSocket port in the range
9701-9746 (tries ports sequentially until one is free).  Suuntolink.app
normally spawns it automatically when the watch is plugged in via the
LaunchAgent at ~/Library/LaunchAgents/com.suunto.suuntolink.launcher.ambit3peak.plist.

Message protocol (JSON over WebSocket):
  Request:  {"Type": "Request", "Method": "GET|POST|PUT|DEL",
             "Uri": "suunto://...", "Body": ..., "RequestId": N}
  Response: {"Type": "Response", "Status": 200, "RequestId": N, "Body": ...}
  Event:    {"Uri": "suunto://SDS/EventListener/N", "Body": {...}}
"""

import json
import os
import socket
import subprocess
import time

import websocket  # websocket-client

PORT_RANGE = range(9701, 9747)
REQUEST_TIMEOUT = 30
_SYSTEM_SDS = "/Applications/Suuntolink.app/Contents/Resources/app/SDSApplicationServer"
_VENDOR_SDS = os.path.join(os.path.dirname(__file__), "..", "..", "vendor", "suuntolink", "SDSApplicationServer")

# Use system install if available, otherwise fall back to vendored copy
SDS_BINARY = _SYSTEM_SDS if os.path.exists(_SYSTEM_SDS) else os.path.normpath(_VENDOR_SDS)
SDS_WORKDIR = os.path.dirname(SDS_BINARY)
SUUNTOLINK_CONFIG = "/Applications/Suuntolink.app/Contents/Resources/app/production.json"
DEFAULT_SGEE_SERVER_URL = "https://devices.suunto-operations.com"


def _load_suuntolink_config() -> dict:
    """Return SuuntoLink's public config values when available."""
    try:
        with open(SUUNTOLINK_CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# ---------------------------------------------------------------------------
# Server discovery / startup
# ---------------------------------------------------------------------------

def find_port():
    """Return the port SDSApplicationServer is currently listening on, or None."""
    for port in PORT_RANGE:
        try:
            with socket.create_connection(("localhost", port), timeout=0.2):
                return port
        except OSError:
            continue
    return None


def start_sds(port=9701):
    """
    Spawn SDSApplicationServer and wait up to 5 s for it to accept connections.
    Returns (port, process).
    """
    proc = subprocess.Popen(
        [SDS_BINARY, str(port)],
        cwd=SDS_WORKDIR,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.2):
                return port, proc
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("SDSApplicationServer did not start within 5 seconds")


# ---------------------------------------------------------------------------
# WebSocket client
# ---------------------------------------------------------------------------

class SDSClient:
    """Synchronous JSON-over-WebSocket client for SDSApplicationServer."""

    def __init__(self, port):
        try:
            self._ws = websocket.create_connection(f"ws://localhost:{port}", timeout=REQUEST_TIMEOUT)
        except (OSError, websocket.WebSocketException) as exc:
            raise RuntimeError(f"Cannot connect to SDS: {exc}") from exc
        self._req_id = 255  # matches Suuntolink's starting value (0xff)

    def _send(self, msg: dict) -> dict:
        """
        Assign a RequestId, send the message, and return the matching response.
        Silently discards event frames that arrive before our response.
        """
        self._req_id += 1
        msg["RequestId"] = self._req_id
        deadline = time.monotonic() + REQUEST_TIMEOUT
        try:
            self._ws.settimeout(REQUEST_TIMEOUT)
            self._ws.send(json.dumps(msg))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("SDS request timed out")
                self._ws.settimeout(remaining)
                resp = json.loads(self._ws.recv())
                if not isinstance(resp, dict):
                    raise RuntimeError("Invalid SDS response")
                if resp.get("RequestId") == self._req_id:
                    return resp
        except (OSError, websocket.WebSocketException, ValueError) as exc:
            raise RuntimeError(f"SDS request failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Device
    # ------------------------------------------------------------------

    def get_devices(self) -> dict:
        return self._send({
            "Type": "Request",
            "Method": "GET",
            "Uri": "suunto://SDS/ConnectedDevices",
            "Body": "",
        })

    def get_sgee(self, serial: str, forced: bool = False) -> dict:
        """Ask SDS whether assisted GPS/SGEE data is available."""
        config = _load_suuntolink_config()
        app_key = config.get("appKey") or os.environ.get("AMBIT_SGEE_APP_KEY", "")
        server_url = (
            config.get("serverUrl")
            or os.environ.get("AMBIT_SGEE_SERVER_URL")
            or DEFAULT_SGEE_SERVER_URL
        )
        return self._send({
            "Type": "Request",
            "Method": "GET",
            "Uri": "suunto://SDS/SGEE/Version",
            "Body": {
                "AppKey": app_key,
                "Forced": forced,
                "Serial": serial,
                "ServerUri": server_url,
            },
        })

    def post_sgee(self, serial: str, gps_uri: str, glonass_uri: str | None = None) -> dict:
        """Start an SDS assisted GPS/SGEE update."""
        body = {
            "Serial": serial,
            "GPSSGEEFileURI": gps_uri,
        }
        if glonass_uri:
            body["GlonassSGEEFileURI"] = glonass_uri
        return self._send({
            "Type": "Request",
            "Method": "POST",
            "Uri": "suunto://SDS/SGEE",
            "Body": body,
        })

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    def get_route_list(self, serial: str) -> dict:
        """Return the route list header (names, counts) stored on the watch."""
        return self._send({
            "Type": "Request",
            "Method": "GET",
            "Uri": f"suunto://{serial}/Settings/Navigation/RouteList",
            "Body": {},
        })

    def get_route(self, serial: str, route_id) -> dict:
        """Download full route data for a single route by id."""
        return self._send({
            "Type": "Request",
            "Method": "GET",
            "Uri": f"suunto://SDS/Routes/{serial}/{route_id}",
            "Body": {},
        })

    def post_routes(self, serial: str, routes_array: list) -> dict:
        """
        Replace all routes on the watch with the given array (Suuntolink's sync approach).
        This is how deletion is implemented: POST all routes *except* the deleted one.
        routes_array: list of route dicts in the same format as put_route's payload.
        """
        return self._send({
            "Type": "Request",
            "Method": "POST",
            "Uri": f"suunto://SDS/Routes/{serial}",
            "Body": routes_array,
        })

    def put_route(self, serial: str, route_payload: dict) -> dict:
        """
        Upload a single route to the watch via PUT.

        route_payload expected shape:
        {
          "Header": {
            "Id": int,
            "Name": str,
            "ActivityId": 1,
            "Distance": float,
            "LastModifiedDate": int (ms timestamp),
            "RoutePointCount": int
          },
          "Data": {
            "RoutePoints": [
              {"Latitude": float, "Longitude": float, "Altitude": float,
               "RelativeDistance": float, "Type": int|None, "Name": str|None},
              ...
            ]
          }
        }
        """
        return self._send({
            "Type": "Request",
            "Method": "PUT",
            "Uri": f"suunto://SDS/Routes/{serial}",
            "Body": route_payload,
        })

    def get_waypoints(self, serial: str) -> dict:
        """Return all POI/waypoints stored on the watch."""
        return self._send({
            "Type": "Request",
            "Method": "GET",
            "Uri": f"suunto://SDS/LegacyPOI/{serial}/List",
            "Body": "",
        })

    def post_waypoints(self, serial: str, pois: list) -> dict:
        """Replace all POIs on the watch with the given list."""
        return self._send({
            "Type": "Request",
            "Method": "POST",
            "Uri": f"suunto://SDS/LegacyPOI/{serial}",
            "Body": pois,
        })

    def close(self):
        self._ws.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


# ---------------------------------------------------------------------------
# Convenience: connect (find or start server, return client)
# ---------------------------------------------------------------------------

def connect(auto_start=True) -> tuple["SDSClient", int]:
    """
    Find SDSApplicationServer and return (SDSClient, port).
    If not running and auto_start=True, spawn it first.
    Raises RuntimeError if the server cannot be found or started.
    """
    port = find_port()
    if port is None:
        if not auto_start:
            raise RuntimeError(
                "SDSApplicationServer is not running. "
                "Plug in the watch (Suuntolink auto-starts it) or run: "
                f"{SDS_BINARY} 9701"
            )
        port, _ = start_sds()
    return SDSClient(port), port
