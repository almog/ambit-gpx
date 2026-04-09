"""
Binary route format for Suunto Ambit3 Peak flash memory.

The Ambit3 stores routes in a dedicated flash memory area ("Routes")
whose address is discovered via the 0x0B21 memory map command.

Format hypothesis (derived from openambit's libambit.h and packed structs):

  [Route Info Header]    32 bytes — route/point counts, checksum, flags
  [Route Info × N]       64 bytes each — name, point range, distance, bounds
  [Route Points × M]    16 bytes each — lat, lon, altitude, distance

Coordinate encoding: int32 × 1e-7 degrees (standard for GPS, confirmed by openambit)
Altitude: int32 metres
Distance: uint32 relative (0 = start, 1000000 = end)

NOTE: This format is a hypothesis based on the original Ambit's packed format.
The Ambit3 may differ. Run poc7_format_discovery.py to validate against real
flash data and update this module accordingly.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from ambit_gpx.ambit_usb import crc16_ccitt_false


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COORD_SCALE = 10_000_000          # lat/lon stored as int32 × 1e-7
DISTANCE_SCALE = 1_000_000        # RelativeDistance 0.0–1.0 → 0–1000000
ROUTE_NAME_LEN = 16               # null-terminated, max 15 chars
ROUTE_INFO_HEAD_SIZE = 32
ROUTE_INFO_SIZE = 64
ROUTE_POINT_SIZE = 16

# Magic value from openambit's route_init (htole16(12296) = 0x3008)
ROUTE_HEAD_MAGIC = 12296

# Route point types (from SDS JSON)
POINT_TYPE_START = 23
POINT_TYPE_END = 24
POINT_TYPE_REGULAR = 0


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class RoutePoint:
    """A single point in a route."""
    latitude: float       # degrees
    longitude: float      # degrees
    altitude: int         # metres
    rel_distance: float   # 0.0 to 1.0
    point_type: int = POINT_TYPE_REGULAR   # 0=regular, 23=start, 24=end
    name: str | None = None


@dataclass
class Route:
    """A complete route with header info and points."""
    name: str
    points: list[RoutePoint] = field(default_factory=list)
    distance_m: float = 0.0   # total distance in metres

    @property
    def point_count(self) -> int:
        return len(self.points)

    @property
    def start_lat(self) -> float:
        return self.points[0].latitude if self.points else 0.0

    @property
    def start_lon(self) -> float:
        return self.points[0].longitude if self.points else 0.0

    @property
    def end_lat(self) -> float:
        return self.points[-1].latitude if self.points else 0.0

    @property
    def end_lon(self) -> float:
        return self.points[-1].longitude if self.points else 0.0

    @property
    def mid_lat(self) -> float:
        if not self.points:
            return 0.0
        lats = [p.latitude for p in self.points]
        return (min(lats) + max(lats)) / 2

    @property
    def mid_lon(self) -> float:
        if not self.points:
            return 0.0
        lons = [p.longitude for p in self.points]
        return (min(lons) + max(lons)) / 2


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------

def _encode_coord(degrees: float) -> int:
    """Encode a coordinate as int32 × 1e-7."""
    return int(round(degrees * COORD_SCALE))


def _decode_coord(raw: int) -> float:
    """Decode int32 × 1e-7 to float degrees."""
    return raw / COORD_SCALE


def _encode_name(name: str, length: int = ROUTE_NAME_LEN) -> bytes:
    """Encode a name as null-terminated fixed-length bytes."""
    encoded = name.encode('utf-8', errors='replace')[:length - 1]
    return encoded + b'\x00' * (length - len(encoded))


def _decode_name(data: bytes) -> str:
    """Decode a null-terminated name from fixed-length bytes."""
    null = data.find(b'\x00')
    if null >= 0:
        data = data[:null]
    return data.decode('utf-8', errors='replace')


# ---------------------------------------------------------------------------
# Route Info Header (32 bytes)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       2     magic (12296 = 0x3008)
# 2       1     unknown2 (0)
# 3       1     unknown3 (1)
# 4       2     route_count
# 6       4     total_routepoint_count
# 10      2     checksum (CRC16-CCITT over route_info + routepoint data)
# 12      20    reserved (zeros)
# ---------------------------------------------------------------------------

_ROUTE_INFO_HEAD_FMT = '<HBBHIH10H'  # 32 bytes


def _encode_route_info_head(route_count: int, total_points: int, checksum: int) -> bytes:
    return struct.pack(
        _ROUTE_INFO_HEAD_FMT,
        ROUTE_HEAD_MAGIC,   # magic
        0,                  # unknown2
        1,                  # unknown3
        route_count,
        total_points,
        checksum & 0xFFFF,
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0,  # reserved
    )


def _decode_route_info_head(data: bytes) -> tuple[int, int, int]:
    """Returns (route_count, total_point_count, checksum)."""
    vals = struct.unpack_from(_ROUTE_INFO_HEAD_FMT, data, 0)
    route_count = vals[3]
    total_points = vals[4]
    checksum = vals[5]
    return route_count, total_points, checksum


# ---------------------------------------------------------------------------
# Route Info (64 bytes per route)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       16    name (null-terminated)
# 16      4     routepoint_start_index
# 20      4     routepoint_count
# 24      4     distance (metres, uint32)
# 28      4     mid_latitude (int32 × 1e-7)
# 32      4     mid_longitude (int32 × 1e-7)
# 36      4     max_x (east bound relative, int32)
# 40      4     max_y (north bound relative, int32)
# 44      2     unknown1
# 46      2     unknown2
# 48      2     unknown3
# 50      14    reserved
# ---------------------------------------------------------------------------

_ROUTE_INFO_FMT = '<16sIIIiiiiHHH7H'  # 64 bytes


def _encode_route_info(route: Route, start_index: int) -> bytes:
    name_bytes = _encode_name(route.name, ROUTE_NAME_LEN)
    mid_lat = _encode_coord(route.mid_lat)
    mid_lon = _encode_coord(route.mid_lon)

    # Compute bounding box as relative offsets from midpoint
    if route.points:
        lats = [_encode_coord(p.latitude) for p in route.points]
        lons = [_encode_coord(p.longitude) for p in route.points]
        max_x = max(lons) - mid_lon  # easternmost offset
        max_y = max(lats) - mid_lat  # northernmost offset
    else:
        max_x = 0
        max_y = 0

    return struct.pack(
        _ROUTE_INFO_FMT,
        name_bytes,
        start_index,
        route.point_count,
        int(route.distance_m),
        mid_lat,
        mid_lon,
        max_x,
        max_y,
        0, 0, 0,           # unknowns
        0, 0, 0, 0, 0, 0, 0,  # reserved
    )


def _decode_route_info(data: bytes) -> tuple[str, int, int, int, float, float]:
    """Returns (name, start_index, point_count, distance_m, mid_lat, mid_lon)."""
    vals = struct.unpack_from(_ROUTE_INFO_FMT, data, 0)
    name = _decode_name(vals[0])
    start_index = vals[1]
    point_count = vals[2]
    distance_m = vals[3]
    mid_lat = _decode_coord(vals[4])
    mid_lon = _decode_coord(vals[5])
    return name, start_index, point_count, distance_m, mid_lat, mid_lon


# ---------------------------------------------------------------------------
# Route Point (16 bytes)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       4     latitude (int32 × 1e-7)
# 4       4     longitude (int32 × 1e-7)
# 8       4     altitude (int32, metres)
# 12      4     relative_distance (uint32, 0–1000000)
# ---------------------------------------------------------------------------

_ROUTE_POINT_FMT = '<iiIi'  # 16 bytes: lat(i32), lon(i32), alt(i32), dist(i32)


def _encode_route_point(pt: RoutePoint) -> bytes:
    return struct.pack(
        _ROUTE_POINT_FMT,
        _encode_coord(pt.latitude),
        _encode_coord(pt.longitude),
        int(pt.altitude),
        int(round(pt.rel_distance * DISTANCE_SCALE)),
    )


def _decode_route_point(data: bytes) -> RoutePoint:
    lat_raw, lon_raw, alt_raw, dist_raw = struct.unpack_from(_ROUTE_POINT_FMT, data, 0)
    return RoutePoint(
        latitude=_decode_coord(lat_raw),
        longitude=_decode_coord(lon_raw),
        altitude=alt_raw,
        rel_distance=dist_raw / DISTANCE_SCALE,
    )


# ---------------------------------------------------------------------------
# Full encode / decode
# ---------------------------------------------------------------------------

def encode_routes(routes: list[Route]) -> bytes:
    """
    Encode a list of Route objects into the binary flash format.

    Returns bytes suitable for writing to the Routes flash area.
    """
    if not routes:
        # Empty: just a header with zero counts
        return _encode_route_info_head(0, 0, 0)

    total_points = sum(r.point_count for r in routes)

    # Build route info and point arrays
    info_data = bytearray()
    point_data = bytearray()
    start_index = 0

    for route in routes:
        info_data.extend(_encode_route_info(route, start_index))
        for pt in route.points:
            point_data.extend(_encode_route_point(pt))
        start_index += route.point_count

    # Checksum over info + points
    combined = bytes(info_data) + bytes(point_data)
    checksum = crc16_ccitt_false(combined)

    # Build header
    header = _encode_route_info_head(len(routes), total_points, checksum)

    return header + bytes(info_data) + bytes(point_data)


def decode_routes(data: bytes) -> list[Route]:
    """
    Decode binary flash data into a list of Route objects.

    Raises ValueError if the data is too short or corrupt.
    """
    if len(data) < ROUTE_INFO_HEAD_SIZE:
        raise ValueError(f"Data too short for header: {len(data)} bytes")

    route_count, total_points, stored_checksum = _decode_route_info_head(data)

    if route_count == 0:
        return []

    # Validate sizes
    expected_min = (ROUTE_INFO_HEAD_SIZE
                    + route_count * ROUTE_INFO_SIZE
                    + total_points * ROUTE_POINT_SIZE)
    if len(data) < expected_min:
        raise ValueError(
            f"Data too short: {len(data)} bytes, need at least {expected_min} "
            f"for {route_count} routes and {total_points} points"
        )

    # Parse route infos
    routes = []
    info_start = ROUTE_INFO_HEAD_SIZE
    points_start = info_start + route_count * ROUTE_INFO_SIZE

    for i in range(route_count):
        offset = info_start + i * ROUTE_INFO_SIZE
        name, start_idx, pt_count, dist_m, mid_lat, mid_lon = _decode_route_info(
            data[offset:offset + ROUTE_INFO_SIZE]
        )

        # Parse this route's points
        pts = []
        for j in range(pt_count):
            pt_offset = points_start + (start_idx + j) * ROUTE_POINT_SIZE
            pt = _decode_route_point(data[pt_offset:pt_offset + ROUTE_POINT_SIZE])
            # Infer type from position
            if j == 0:
                pt.point_type = POINT_TYPE_START
                pt.name = "Start"
            elif j == pt_count - 1:
                pt.point_type = POINT_TYPE_END
                pt.name = "End"
            pts.append(pt)

        routes.append(Route(name=name, points=pts, distance_m=float(dist_m)))

    return routes


# ---------------------------------------------------------------------------
# Conversion: Route ↔ backend types
# ---------------------------------------------------------------------------

def route_to_backend(route: Route, route_id: int) -> tuple[dict, list[dict]]:
    """Convert Route to backend-compatible (RouteHeader, RoutePoints) format."""
    header = {
        "Id": route_id,
        "Name": route.name,
        "RoutePointCount": route.point_count,
    }
    points = []
    for pt in route.points:
        points.append({
            "Latitude": pt.latitude,
            "Longitude": pt.longitude,
            "Altitude": float(pt.altitude),
            "RelativeDistance": pt.rel_distance,
            "Type": pt.point_type if pt.point_type != POINT_TYPE_REGULAR else None,
            "Name": pt.name,
        })
    return header, points


def route_from_backend(name: str, points: list[dict], distance_m: float = 0.0) -> Route:
    """Convert backend-format points to a Route object."""
    route_points = []
    for i, pt in enumerate(points):
        ptype = pt.get("Type") or POINT_TYPE_REGULAR
        pname = pt.get("Name")
        route_points.append(RoutePoint(
            latitude=pt["Latitude"],
            longitude=pt["Longitude"],
            altitude=int(pt.get("Altitude", 0)),
            rel_distance=pt.get("RelativeDistance", 0.0),
            point_type=ptype,
            name=pname,
        ))
    return Route(name=name, points=route_points, distance_m=distance_m)
