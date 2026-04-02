# Design: Suunto Ambit3 Peak GPX Route Manager CLI

## Context

Suunto discontinued movescount.com and the Moveslink app, removing the only way to import GPX route files onto the Ambit3 Peak watch. The newer Moveslink2/Suuntolink apps exist on-machine and have been reverse-engineered to expose the USB protocol. The openambit open-source project (https://github.com/openambitproject/openambit) has reverse-engineered most of the protocol, but does not implement route upload (PathSet). This tool implements all four operations: list, export, delete, and import (the missing piece).

---

## Target Hardware

- **Watch:** Suunto Ambit3 Peak
- **USB VID:** `0x1493`, **PID:** `0x001b`
- **Port type:** USB HID (64-byte reports)
- **Limits:** 50 routes max, 1000 points/route, 10 000 total route points, 100 waypoints

---

## Protocol Stack

```
GPX file
    ↓
GPX parser (gpxpy)
    ↓
Route point list (lat/lon/alt/type)
    ↓
NSP payload encoder (PathSet / PathGet)
    ↓
UsbFrame framer (checksum, packet numbering, multi-frame splitting)
    ↓
HID transport (hidapi, 64-byte reports, VID 0x1493 / PID 0x001b)
    ↓
Ambit3 Peak watch
```

The two protocol layers live entirely in the existing Moveslink2 binary. The openambit C project (https://github.com/openambitproject/openambit) has re-implemented both layers and is the primary reference for byte-level detail.

### UsbFrame layer (openambit: `usbframeprotocol.c/h`)

64-byte HID reports. Each report has a small header and a payload chunk; large NSP messages are split across multiple reports. Key fields: packet type (0x00=data, 0x20=ack), sequence counter, total-length, per-packet checksum.

### NSP layer (openambit: `protocol.c`, `nsp.h`)

Command/response protocol wrapped inside UsbFrame payload. Each message carries:
- 1-byte message class ID (e.g. `NSP_MSG_ID_FILE`, `NSP_MSG_ID_SETTINGS`)
- 1-byte sub-ID (specific operation)
- 2-byte payload length
- variable payload

**Route-relevant NSP commands** (confirmed in Moveslink2 binary):
| Command | Direction | Purpose |
|---|---|---|
| `NSP::PathDescriptorGet` | PC→Watch | Query number/names of stored routes |
| `NSP::PathGet` | PC→Watch | Download one route's points |
| `NSP::PathSet` | PC→Watch | Upload one route's points (**not in openambit**) |
| `NSP::PathRequestAck` | Watch→PC | Acknowledge path transfer complete |
| `NSP::GetWaypointAmount` | PC→Watch | Count stored waypoints |
| `NSP::GetWaypoint` / `NSP::SetWaypoint` | both | Individual waypoint CRUD |

---

## Route Point Encoding

Two encodings appear in the codebase:

| Context | Lat/Lon type | Scale | Alt type | Notes |
|---|---|---|---|---|
| Route points (PathGet/Set) | `float32` | degrees | `float32` meters | Default alt 30000 = no alt |
| Waypoints | `int32` | × 0.0000001 degrees | `float32` meters | 7-decimal precision |
| Periodic GPS samples | `int32` | × 0.0000001 degrees | varies | Activity log only |

Route points (the relevant encoding for GPX import): 4+4+4+1 = **13 bytes each** in packed form:
```
[lat: float32 LE][lon: float32 LE][alt: float32 LE][type: uint8]
```
Route data is **zlib-compressed** before being placed in the NSP payload (`CompressedRoutePoints`). The uncompressed form is the JSON-like structure:
```json
{"RoutePoints": [[lat, lon, alt, type], ...]}
```
The exact binary format on the wire (vs JSON) must be confirmed from the openambit `navigate.c` / `route.c` source.

---

## Critical Unknown: PathSet Command Format

openambit does not implement route upload. Two strategies to resolve this before implementing PathSet:

1. **Derive from PathGet** (preferred first attempt): implement PathGet, capture the raw bytes of a known route downloaded from the watch, then mirror that exact encoding for PathSet.
2. **USB traffic capture** (fallback): If Moveslink2 still communicates with the watch (even without movescount.com), use Wireshark's built-in USB capture on macOS to capture a route sync session. This gives ground-truth byte sequences.

---

## Project Structure

```
suunto-ambit-import-gpx/
├── ambit_usb.py          # USB HID open/read/write/close (hidapi)
├── ambit_protocol.py     # UsbFrame framing + NSP packet encode/decode
├── ambit_device.py       # High-level ops: login, route list/get/set/delete
├── gpx_convert.py        # GPX ↔ route-point list (gpxpy)
├── cli.py                # Click CLI: list / export / import / delete
└── requirements.txt
```

---

## Implementation Phases

### Phase 1 — USB + Protocol Layer (`ambit_usb.py`, `ambit_protocol.py`)

Reference: openambit `usbframeprotocol.c`, `protocol.c`.

- Open HID device by VID/PID using `hidapi` (`import hid`)
- Implement UsbFrame: split outgoing NSP payloads into 64-byte reports, reassemble incoming reports into NSP payloads
- Implement NSP: build request packets (class+subid+length+payload), parse response packets
- Implement Login/Logout sequence (required before any command)
- **Verify:** run `python -c "import ambit_device; d=ambit_device.open(); print(d.query_device()); d.close()"` — should print firmware version and serial number

### Phase 2 — Route Listing & Download (`ambit_device.py`)

Reference: openambit `libambit.c` `ambit_routes_read()`.

- `device.list_routes()` → list of `(index, name, point_count)`
- `device.get_route(index)` → list of `RoutePoint(lat, lon, alt, type)`
- Decompress and decode route point payload
- **Verify:** print route names and first/last point of each route stored on watch

### Phase 3 — GPX Conversion (`gpx_convert.py`)

- `gpx_to_route_points(path)` → `List[RoutePoint]`; read `<trkpt>` or `<rtept>`, apply point-simplification if > 1000 points (use Ramer-Douglas-Peucker via `gpxpy`)
- `route_points_to_gpx(name, points)` → GPX string
- **Verify:** round-trip a known GPX file: parse → encode → decode → compare coordinates

### Phase 4 — CLI (`cli.py`)

```
ambit list                           # show routes on watch
ambit export <index> <output.gpx>    # download route N to GPX
ambit export --all <dir/>            # download all routes
ambit import <input.gpx>             # upload GPX as new route
ambit delete <index>                 # delete route N
ambit delete --all                   # delete all routes
```

Built with `click`. Device connection is opened/closed around each command. Human-readable error messages for: watch not found, route index out of range, too many points, duplicate name.

### Phase 5 — Route Upload (PathSet) (`ambit_device.py`)

Using the PathGet byte sequence from Phase 2 as the template:

1. Encode route points to the same binary/compressed format observed in PathGet responses
2. Build a PathSet NSP request with that payload
3. Send and wait for `PathRequestAck`
4. If the first attempt does not work, enable USB packet capture and compare the Moveslink2 bytes to our implementation

**Verify:** import a 3-point test GPX, then run `ambit list` to confirm it appears on the watch; navigate to that route on the watch to visually confirm the waypoints are correct.

---

## Dependencies

```
hidapi>=0.14        # Python HID device access (wraps libhidapi)
gpxpy>=1.5          # GPX parsing and generation
click>=8.0          # CLI framework
```

macOS may require granting USB access or running with `sudo` on first use.

---

## Key Reference Files

| File | Purpose |
|---|---|
| `/Applications/Moveslink2.app/Contents/Resources/Devices.xml` lines ~1341-1502 | Ambit3 Peak USB IDs, protocol stack declaration |
| `/Applications/Moveslink2.app/Contents/Resources/ServiceAdapter.xml` lines ~530-572 | Route/waypoint field types and scales |
| `/Applications/Suuntolink.app/Contents/Resources/app/route.js` | Route limits (50 routes, 1000 pts, 10 000 total) |
| `openambit` repo: `src/libambit/usbframeprotocol.c` | Byte-level USB frame format |
| `openambit` repo: `src/libambit/protocol.c` + `nsp.h` | NSP packet format + command IDs |
| `openambit` repo: `src/libambit/libambit.c` | Route read implementation (`ambit_routes_read`) |

---

## Verification Checklist

- [ ] `ambit list` returns route names without crash
- [ ] `ambit export 0 test.gpx` produces a valid GPX with correct coordinates (compare visually on maps)
- [ ] `ambit import route.gpx` succeeds for a ≤1000-point file; route appears on watch
- [ ] `ambit import large.gpx` simplifies points automatically when >1000 and still imports
- [ ] `ambit delete 0` removes the route; `ambit list` no longer shows it
- [ ] All commands print a clear error when watch is not connected
