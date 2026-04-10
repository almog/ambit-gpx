"""
Binary route format for Suunto Ambit3 Peak flash memory.

The Ambit3 stores routes in a dedicated flash memory area ("Routes")
whose address is discovered via the 0x0B21 memory map command.

Validated format (derived from real flash dump analysis + SDS reference data):

  [Route Info Header]    32 bytes — magic, route/point counts, checksum
  [Route Info Slots]     50 × 52 bytes — pre-allocated, only route_count used
  [Route Points × M]    12 bytes each — x_rel, y_rel, altitude, rel_distance

Coordinates are stored as signed int32 metre offsets from each route's
midpoint (mid_lat, mid_lon).  Conversion uses 111120 m/degree (same
constant as openambit).

Checksum: CRC16-CCITT-FALSE over used route infos + point data.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field

from ambit_gpx.ambit_usb import crc16_ccitt_false


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COORD_SCALE = 10_000_000          # lat/lon stored as int32 × 1e-7 in route info
METERS_PER_DEGREE = 111_120       # metres per degree of latitude (openambit)
RELDIST_SCALE = 65_535            # RelativeDistance 0.0–1.0 → u16 0–65535
ROUTE_NAME_LEN = 16               # null-terminated, max 15 chars
ROUTE_INFO_HEAD_SIZE = 32
ROUTE_INFO_SIZE = 52
ROUTE_POINT_SIZE = 12
MAX_ROUTE_SLOTS = 50              # pre-allocated route info slots in flash

# Header magic (0x340C)
ROUTE_HEAD_MAGIC = 0x340C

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


def _abs_to_rel(lat: float, lon: float, mid_lat: float, mid_lon: float) -> tuple[int, int]:
    """Convert absolute lat/lon to relative (x_rel, y_rel) in metres."""
    y_rel = round((lat - mid_lat) * METERS_PER_DEGREE)
    x_rel = round((lon - mid_lon) * METERS_PER_DEGREE * math.cos(math.radians(mid_lat)))
    return x_rel, y_rel


def _rel_to_abs(x_rel: int, y_rel: int, mid_lat: float, mid_lon: float) -> tuple[float, float]:
    """Convert relative (x_rel, y_rel) metres to absolute lat/lon."""
    lat = mid_lat + y_rel / METERS_PER_DEGREE
    lon = mid_lon + x_rel / (METERS_PER_DEGREE * math.cos(math.radians(mid_lat)))
    return lat, lon


# ---------------------------------------------------------------------------
# Route Info Header (32 bytes)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       2     magic (0x340C)
# 2       1     unknown (0)
# 3       1     unknown (1)
# 4       2     route_count
# 6       2     reserved (0)
# 8       4     total_routepoint_count
# 12      2     checksum (CRC16-CCITT-FALSE over used route infos + point data)
# 14      2     unknown (1)
# 16      16    reserved (zeros)
# ---------------------------------------------------------------------------

_ROUTE_INFO_HEAD_FMT = '<HBBHHIHH4I'  # 32 bytes


def _encode_route_info_head(route_count: int, total_points: int, checksum: int) -> bytes:
    return struct.pack(
        _ROUTE_INFO_HEAD_FMT,
        ROUTE_HEAD_MAGIC,   # magic
        0,                  # unknown
        1,                  # unknown
        route_count,
        0,                  # reserved
        total_points,
        checksum & 0xFFFF,
        1,                  # unknown
        0, 0, 0, 0,        # reserved (16 bytes)
    )


def _decode_route_info_head(data: bytes) -> tuple[int, int, int]:
    """Returns (route_count, total_point_count, checksum)."""
    vals = struct.unpack_from(_ROUTE_INFO_HEAD_FMT, data, 0)
    route_count = vals[3]     # index 3 = route_count
    total_points = vals[5]    # index 5 = total_routepoint_count
    checksum = vals[6]        # index 6 = checksum
    return route_count, total_points, checksum


# ---------------------------------------------------------------------------
# Route Info (52 bytes per route)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       16    name (null-terminated)
# 16      4     routepoint_start_index (u32)
# 20      2     routepoint_count (u16)
# 22      4     distance (metres, u32)
# 26      4     mid_latitude (int32 × 1e-7)
# 30      4     mid_longitude (int32 × 1e-7)
# 34      4     max_x (east bound, metres from midpoint, i32)
# 38      4     max_y (north bound, metres from midpoint, i32)
# 42      2     unknown1 (5)
# 44      2     unknown2 (6)
# 46      6     reserved (zeros)
# ---------------------------------------------------------------------------

_ROUTE_INFO_FMT = '<16sIHIiiiiHH6s'  # 52 bytes


def _encode_route_info(route: Route, start_index: int) -> bytes:
    name_bytes = _encode_name(route.name, ROUTE_NAME_LEN)
    mid_lat_raw = _encode_coord(route.mid_lat)
    mid_lon_raw = _encode_coord(route.mid_lon)

    # Compute bounding box: max relative offsets in metres
    if route.points:
        max_x = 0
        max_y = 0
        for p in route.points:
            x_rel, y_rel = _abs_to_rel(p.latitude, p.longitude, route.mid_lat, route.mid_lon)
            max_x = max(max_x, x_rel)
            max_y = max(max_y, y_rel)
    else:
        max_x = 0
        max_y = 0

    return struct.pack(
        _ROUTE_INFO_FMT,
        name_bytes,
        start_index,
        route.point_count,
        int(route.distance_m),
        mid_lat_raw,
        mid_lon_raw,
        max_x,
        max_y,
        5,                  # unknown1
        6,                  # unknown2
        b'\x00' * 6,        # reserved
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
# Route Point (12 bytes)
# ---------------------------------------------------------------------------
#
# Offset  Size  Field
# 0       4     x_rel (int32, metres east of route midpoint)
# 4       4     y_rel (int32, metres north of route midpoint)
# 8       2     altitude (int16, metres)
# 10      2     relative_distance (uint16, 0–65535 mapping to 0.0–1.0)
# ---------------------------------------------------------------------------

_ROUTE_POINT_FMT = '<iihH'  # 12 bytes


def _encode_route_point(pt: RoutePoint, mid_lat: float, mid_lon: float) -> bytes:
    x_rel, y_rel = _abs_to_rel(pt.latitude, pt.longitude, mid_lat, mid_lon)
    return struct.pack(
        _ROUTE_POINT_FMT,
        x_rel,
        y_rel,
        int(pt.altitude),
        int(round(pt.rel_distance * RELDIST_SCALE)),
    )


def _decode_route_point(data: bytes, mid_lat: float, mid_lon: float) -> RoutePoint:
    x_rel, y_rel, alt, rel_dist_raw = struct.unpack_from(_ROUTE_POINT_FMT, data, 0)
    lat, lon = _rel_to_abs(x_rel, y_rel, mid_lat, mid_lon)
    return RoutePoint(
        latitude=lat,
        longitude=lon,
        altitude=alt,
        rel_distance=rel_dist_raw / RELDIST_SCALE,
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
        return _encode_route_info_head(0, 0, 0)

    total_points = sum(r.point_count for r in routes)

    # Build route info and point arrays
    info_data = bytearray()
    point_data = bytearray()
    start_index = 0

    for route in routes:
        info_data.extend(_encode_route_info(route, start_index))
        mid_lat = route.mid_lat
        mid_lon = route.mid_lon
        for pt in route.points:
            point_data.extend(_encode_route_point(pt, mid_lat, mid_lon))
        start_index += route.point_count

    # Checksum over used route infos + point data
    combined = bytes(info_data) + bytes(point_data)
    checksum = crc16_ccitt_false(combined)

    # Build header
    header = _encode_route_info_head(len(routes), total_points, checksum)

    # Pad route info area to MAX_ROUTE_SLOTS
    padding_slots = MAX_ROUTE_SLOTS - len(routes)
    slot_padding = b'\x00' * (padding_slots * ROUTE_INFO_SIZE)

    return header + bytes(info_data) + slot_padding + bytes(point_data)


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

    # Point data starts after MAX_ROUTE_SLOTS info entries
    info_start = ROUTE_INFO_HEAD_SIZE
    points_start = ROUTE_INFO_HEAD_SIZE + MAX_ROUTE_SLOTS * ROUTE_INFO_SIZE

    # Validate sizes
    expected_min = points_start + total_points * ROUTE_POINT_SIZE
    if len(data) < expected_min:
        raise ValueError(
            f"Data too short: {len(data)} bytes, need at least {expected_min} "
            f"for {route_count} routes and {total_points} points"
        )

    # Parse route infos
    routes = []
    for i in range(route_count):
        offset = info_start + i * ROUTE_INFO_SIZE
        name, start_idx, pt_count, dist_m, mid_lat, mid_lon = _decode_route_info(
            data[offset:offset + ROUTE_INFO_SIZE]
        )

        # Parse this route's points
        pts = []
        for j in range(pt_count):
            pt_offset = points_start + (start_idx + j) * ROUTE_POINT_SIZE
            pt = _decode_route_point(
                data[pt_offset:pt_offset + ROUTE_POINT_SIZE],
                mid_lat, mid_lon,
            )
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


# ---------------------------------------------------------------------------
# Waypoint flash format
# ---------------------------------------------------------------------------
#
# The Ambit3 stores named waypoints (route start/end points, POIs) in a
# separate "Waypoints" flash area.
#
# Layout:
#   [Header]   32 bytes — magic 0x0334, waypoint count, padding
#   [Records]  N × 52 bytes — one per waypoint
#
# Waypoint record (52 bytes):
#   Offset  Size  Field
#   0       4     latitude (int32 × 1e-7)
#   4       4     longitude (int32 × 1e-7)
#   8       16    name (null-terminated)
#   24      16    route_name (null-terminated)
#   40      2     year (uint16 LE)
#   42      1     month
#   43      1     day
#   44      1     hour
#   45      1     minute
#   46      1     second
#   47      1     flag (0=first, 1=second in pair)
#   48      2     type (uint16 LE, 5=start, 6=end)
#   50      2     extra (uint16 LE, usually 0)
# ---------------------------------------------------------------------------

WAYPOINT_HEAD_MAGIC = 0x0334
WAYPOINT_RECORD_SIZE = 52
WAYPOINT_HEAD_SIZE = 32

# Waypoint type values (offset 48 in each record)
WAYPOINT_TYPE_ROUTE_START = 5
WAYPOINT_TYPE_ROUTE_END = 6
# User-saved POIs use other type values (not 5 or 6)

_WAYPOINT_RECORD_FMT = '<ii16s16sHBBBBBBHH'  # 52 bytes


# ---------------------------------------------------------------------------
# Packed waypoint record used with NSP commands 0x0B02/0x0B03/0x0B05.
#
# This is the *real* user-POI record format on Ambit watches. It is distinct
# from the 52-byte flash records above (those only hold auto-generated route
# start/end markers). Source: openambit's ambit_pack_waypoint_t in
# src/libambit/device_driver_ambit_navigation.h
#
#   Offset  Size  Field
#   0       2     index            (u16, little-endian)
#   2       2     unknown          (u16)
#   4       16    name             (null-terminated, max 15 chars)
#   20      16    route_name       (null-terminated, max 15 chars)
#   36      1     ctime_second
#   37      1     ctime_minute
#   38      1     ctime_hour
#   39      1     ctime_day
#   40      1     ctime_month
#   41      2     ctime_year       (u16)
#   43      4     latitude         (i32 × 1e-7)
#   47      4     longitude        (i32 × 1e-7)
#   51      1     type             (u8, movescount waypoint type enum)
#   52      1     unknown2
#   53      1     name_count
#   54      1     status
# ---------------------------------------------------------------------------

PACK_WAYPOINT_SIZE = 55
_PACK_WAYPOINT_FMT = '<HH16s16sBBBBBHiiBBBB'  # 55 bytes


def decode_pack_waypoint(data: bytes) -> dict:
    """Decode a packed waypoint record (55 bytes) into a dict."""
    if len(data) < PACK_WAYPOINT_SIZE:
        raise ValueError(f"pack_waypoint too short: {len(data)} bytes")
    vals = struct.unpack_from(_PACK_WAYPOINT_FMT, data, 0)
    (index, _unknown, name_raw, rname_raw,
     sec, minute, hour, day, month, year,
     lat_raw, lon_raw, wp_type, _unknown2, name_count, status) = vals
    return {
        "Index": index,
        "Name": _decode_name(name_raw),
        "RouteName": _decode_name(rname_raw),
        "Latitude": lat_raw / COORD_SCALE,
        "Longitude": lon_raw / COORD_SCALE,
        "Type": wp_type,
        "Status": status,
        "NameCount": name_count,
        "CreationTime": {
            "Year": year, "Month": month, "Day": day,
            "Hour": hour, "Minute": minute, "Second": sec,
        },
    }


def encode_pack_waypoint(
    name: str,
    latitude: float,
    longitude: float,
    route_name: str = "",
    wp_type: int = 0,
    year: int = 2024, month: int = 1, day: int = 1,
    hour: int = 0, minute: int = 0, second: int = 0,
    index: int = 0,
) -> bytes:
    """Build a 55-byte packed waypoint record for 0x0B05 (waypoint_write)."""
    return struct.pack(
        _PACK_WAYPOINT_FMT,
        index,                              # index (u16)
        0,                                  # unknown
        _encode_name(name, 16),             # name[16]
        _encode_name(route_name, 16),       # route_name[16]
        second, minute, hour, day, month,   # ctime_second..month
        year,                               # ctime_year (u16)
        _encode_coord(latitude),            # latitude (i32)
        _encode_coord(longitude),           # longitude (i32)
        wp_type & 0xFF,                     # type
        0,                                  # unknown2
        0,                                  # name_count
        0,                                  # status
    )


def decode_waypoints(data: bytes, include_route_markers: bool = False) -> list[dict]:
    """
    Decode binary flash data from the Waypoints area into a list of dicts.

    Each dict has: Latitude, Longitude, Name, RouteName, Type, Flag.

    The Waypoints flash area holds BOTH user-saved POIs and the start/end
    marker pairs the watch auto-generates for each stored route (types 5/6).
    By default, route markers are filtered out so only user POIs are returned.
    Pass ``include_route_markers=True`` to get every record.
    """
    if len(data) < WAYPOINT_HEAD_SIZE:
        raise ValueError(f"Data too short for waypoint header: {len(data)} bytes")

    magic = struct.unpack_from('<H', data, 0)[0]
    count = struct.unpack_from('<H', data, 2)[0]

    if count == 0:
        return []

    expected_min = WAYPOINT_HEAD_SIZE + count * WAYPOINT_RECORD_SIZE
    if len(data) < expected_min:
        raise ValueError(
            f"Data too short: {len(data)} bytes, need {expected_min} "
            f"for {count} waypoints"
        )

    waypoints = []
    for i in range(count):
        off = WAYPOINT_HEAD_SIZE + i * WAYPOINT_RECORD_SIZE
        vals = struct.unpack_from(_WAYPOINT_RECORD_FMT, data, off)
        lat_raw, lon_raw = vals[0], vals[1]
        name = _decode_name(vals[2])
        route_name = _decode_name(vals[3])
        flag = vals[10]
        wp_type = vals[11]

        if not include_route_markers and wp_type in (WAYPOINT_TYPE_ROUTE_START, WAYPOINT_TYPE_ROUTE_END):
            continue

        waypoints.append({
            "Latitude": lat_raw / COORD_SCALE,
            "Longitude": lon_raw / COORD_SCALE,
            "Name": name,
            "RouteName": route_name,
            "Type": wp_type,
            "Flag": flag,
        })

    return waypoints
