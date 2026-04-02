#!/usr/bin/env python3
"""
POC: End-to-end route upload to Suunto Ambit3 Peak via SDSApplicationServer.

Prerequisites:
  - Watch connected via USB (triggers Suuntolink auto-start of SDSApplicationServer)
  - OR: start SDSApplicationServer manually:
      /Applications/Suuntolink.app/Contents/Resources/app/SDSApplicationServer 9701

Run:
  .venv/bin/python poc.py

Milestones:
  M1+M2  Connect to SDSApplicationServer, print watch model + firmware
  M3     List existing routes on the watch
  M4     Upload a hardcoded 3-point test route; confirm with watch navigation menu
"""

import json
import sys
import time

from sds_client import connect


# ---------------------------------------------------------------------------
# Hardcoded 3-point test route (Helsinki city centre area)
# ---------------------------------------------------------------------------

TEST_ROUTE_POINTS = [
    {"Latitude": 60.1699, "Longitude": 24.9384, "Altitude": 30.0, "RelativeDistance": 0.0,  "Type": 23,   "Name": "A"},
    {"Latitude": 60.1750, "Longitude": 24.9450, "Altitude": 32.0, "RelativeDistance": 0.5,  "Type": None, "Name": None},
    {"Latitude": 60.1800, "Longitude": 24.9500, "Altitude": 35.0, "RelativeDistance": 1.0,  "Type": 24,   "Name": "B"},
]

_TS = int(time.time())
TEST_ROUTE_PAYLOAD = {
    "Header": {
        "Id": 5,
        "Name": f"POC {_TS % 10000}",
        "ActivityId": 1,
        "Distance": 1000,
        "LastModifiedDate": int(time.time() * 1000),
        "RoutePointCount": len(TEST_ROUTE_POINTS),
    },
    "Data": {"RoutePoints": TEST_ROUTE_POINTS},
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def ok(resp: dict) -> bool:
    return resp.get("Status") == 200


def body(resp: dict) -> dict:
    return resp.get("Body") or {}


def dump(label: str, data):
    text = json.dumps(data, indent=2)
    if len(text) > 800:
        text = text[:800] + "\n  ... (truncated)"
    print(f"  {label}:\n  {text.replace(chr(10), chr(10)+'  ')}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    # ── M1+M2: connect ──────────────────────────────────────────────────────
    print("── M1+M2: Connecting to SDSApplicationServer ──")
    try:
        client, port = connect(auto_start=True)
    except RuntimeError as e:
        print(f"ERROR: {e}")
        sys.exit(1)

    print(f"  Connected on port {port}")

    resp = client.get_devices()
    if not ok(resp):
        print(f"ERROR: get_devices failed (status {resp.get('Status')})")
        print(f"  Response: {resp}")
        client.close()
        sys.exit(1)

    b = body(resp)
    serials = b.get("Devices", [])
    if not serials:
        print("ERROR: No watch connected. Plug in the Ambit3 Peak and try again.")
        client.close()
        sys.exit(1)

    serial = serials[0]
    dev = b.get(serial, {})
    info = dev.get("DeviceInfo", {})
    print(f"  Variant : {info.get('Variant', '?')}")
    print(f"  Serial  : {serial}")
    print(f"  Firmware: {info.get('SwVersionLong', '?')}")
    print("  M1+M2 PASS\n")

    # ── M3: list routes ──────────────────────────────────────────────────────
    print("── M3: Listing routes on watch ──")
    resp = client.get_route_list(serial)
    if ok(resp):
        dump("Route list", body(resp))
        print("  M3 PASS\n")
    else:
        print(f"  WARNING: get_route_list returned status {resp.get('Status')}")
        dump("Response", resp)
        print()

    # ── M4: upload test route ────────────────────────────────────────────────
    print("── M4: Uploading 3-point test route 'POC Test' ──")
    resp = client.put_route(serial, TEST_ROUTE_PAYLOAD)
    dump("Upload response", resp)

    if ok(resp):
        print()
        print("  M4 PASS")
        print()
        print("  ✓ Check the watch navigation menu — 'POC Test' should appear.")
        print("    (Navigate: Start > Navigation > Routes on your Ambit3 Peak)")
    else:
        print()
        print(f"  M4 FAIL — status {resp.get('Status')}")

    # ── Verify: list routes again ────────────────────────────────────────────
    print()
    print("── Verification: listing routes after upload ──")
    resp = client.get_route_list(serial)
    dump("Route list (after)", body(resp))

    client.close()


if __name__ == "__main__":
    main()
