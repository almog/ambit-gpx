"""
GPX ↔ SDS route data conversion.

SDS route point format (what SDSApplicationServer expects):
  {"latitude": float, "longitude": float, "altitude": float,
   "distance": float,           # cumulative metres
   "relativeDistance": float}   # 0.0–1.0

GPX input accepts both <trk>/<trkpt> (tracks) and <rte>/<rtept> (routes).
When point count exceeds max_points, Ramer-Douglas-Peucker simplification
is applied with a fixed point budget.
"""

import heapq
import math
import time
from datetime import datetime, timezone
from xml.dom import minidom

import gpxpy
import gpxpy.gpx

MAX_POINTS = 1000  # watch limit per route


# ---------------------------------------------------------------------------
# Haversine distance
# ---------------------------------------------------------------------------

def _haversine_m(lat1, lon1, lat2, lon2):
    R = 6_371_274  # Earth radius in metres (WGS-84 mean)
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def matches_route_readback(expected: list[dict], saved: list[dict]) -> bool:
    """Compare paths in order, allowing metre-level watch coordinate rounding."""
    return len(expected) == len(saved) and all(
        _haversine_m(a["Latitude"], a["Longitude"], b["Latitude"], b["Longitude"]) <= 2
        and abs(a.get("Altitude", 0) - b.get("Altitude", 0)) <= 1
        for a, b in zip(expected, saved)
    )


# ---------------------------------------------------------------------------
# GPX → route points
# ---------------------------------------------------------------------------

def gpx_to_route_points(gpx_path: str, route_name: str | None = None) -> tuple[str, list[dict], int]:
    """
    Parse a GPX file and return (name, route_points, original_count).

    Extracts the first track or route found.
    Applies simplification if > MAX_POINTS points.
    original_count is the number of points before simplification.
    """
    with open(gpx_path, "r", encoding="utf-8") as f:
        gpx = gpxpy.parse(f)

    # Prefer tracks, fall back to routes
    raw_points = []
    name = route_name

    if gpx.tracks:
        track = gpx.tracks[0]
        if name is None:
            name = track.name or _stem(gpx_path)
        segments = [seg for seg in track.segments if seg.points]
        if len(segments) > 1:
            raise ValueError("Multiple track segments: split them into separate GPX files before import")
        for seg in segments:
            for pt in seg.points:
                raw_points.append((pt.latitude, pt.longitude, pt.elevation))
    elif gpx.routes:
        route = gpx.routes[0]
        if name is None:
            name = route.name or _stem(gpx_path)
        for pt in route.points:
            raw_points.append((pt.latitude, pt.longitude, pt.elevation))
    else:
        raise ValueError(f"No tracks or routes found in {gpx_path}")

    if not raw_points:
        raise ValueError("GPX file contains no points")
    for lat, lon, ele in raw_points:
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid route coordinates")
        if ele is not None and not -32768 <= ele <= 32767:
            raise ValueError("Route elevation outside watch range")

    original_count = len(raw_points)

    # Simplify if needed
    if original_count > MAX_POINTS:
        raw_points = _simplify(raw_points, MAX_POINTS)
    if not 2 <= len(raw_points) <= MAX_POINTS or not any(
        _haversine_m(*raw_points[0][:2], *p[:2]) >= 1 for p in raw_points[1:]
    ):
        raise ValueError("Route needs at least two distinct points at watch resolution")

    return name or "Unnamed", _build_route_points(raw_points), original_count


def _stem(path: str) -> str:
    import os
    return os.path.splitext(os.path.basename(path))[0]


def _simplify(points: list, target: int) -> list:
    return [points[i] for i in _simplify_indices(points, target)]


def _simplify_indices(points: list, target: int) -> list[int]:
    """Split the largest remaining horizontal or elevation error first."""
    if target < 2:
        raise ValueError("Need at least two points")
    if len(points) <= target:
        return list(range(len(points)))
    lat0, lon0, _ = points[0]
    x_scale = 111120 * math.cos(math.radians(lat0))
    xy = [((lon - lon0) * x_scale, (lat - lat0) * 111120) for lat, lon, _ in points]
    elevations = [ele for _, _, ele in points]
    pending = []

    def consider(start, end):
        x, y = xy[start]
        dx, dy = xy[end][0] - x, xy[end][1] - y
        length_sq = dx * dx + dy * dy
        # Missing elevations aren't sea level. Use the nearest measured heights
        # at the segment ends for scoring only, never to fill in GPX samples.
        left, right = start, end
        while left < right and elevations[left] is None:
            left += 1
        while right > left and elevations[right] is None:
            right -= 1
        z0, z1 = elevations[left], elevations[right]
        worst = 0.5 ** 2  # sub-metre detail is below the USB coordinate resolution
        split = None
        for i in range(start + 1, end):
            px, py = xy[i][0] - x, xy[i][1] - y
            # Clamp to the finite segment: collinear backtracking matters.
            t = min(1, max(0, (px * dx + py * dy) / length_sq)) if length_sq else 0
            error = (px - t * dx) ** 2 + (py - t * dy) ** 2
            if elevations[i] is not None:
                error += (elevations[i] - (z0 + t * (z1 - z0))) ** 2
            if error > worst:
                worst, split = error, i
        if split is not None:
            heapq.heappush(pending, (-worst, start, split, end))

    keep = [0, len(points) - 1]
    consider(*keep)
    while pending and len(keep) < target:
        _, start, split, end = heapq.heappop(pending)
        keep.append(split)
        consider(start, split)
        consider(split, end)
    return sorted(keep)


def simplify_gpx(data: bytes) -> tuple[bytes, int, int]:
    """Thin each path in place in the XML, keeping metadata and extension namespaces."""
    with minidom.parseString(data) as doc:
        root = doc.documentElement
        if root.localName != "gpx":
            raise ValueError("Expected a GPX document")

        def children(parent, tag):
            return [n for n in parent.childNodes
                    if n.localName == tag and n.namespaceURI == root.namespaceURI]

        segments = [seg for trk in children(root, "trk") for seg in children(trk, "trkseg")]
        before = after = 0
        for path in segments + children(root, "rte"):
            nodes = children(path, "trkpt" if path.localName == "trkseg" else "rtept")
            points = []
            for node in nodes:
                lat, lon = float(node.getAttribute("lat")), float(node.getAttribute("lon"))
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("Invalid route coordinates")
                ele = children(node, "ele")
                height = None
                if ele:
                    height = float("".join(n.data for n in ele[0].childNodes
                                           if n.nodeType in (n.TEXT_NODE, n.CDATA_SECTION_NODE)))
                    if not math.isfinite(height):
                        raise ValueError("Invalid route elevation")
                points.append((lat, lon, height))
            before += len(nodes)
            keep = set(_simplify_indices(points, MAX_POINTS))
            after += len(keep)
            for i, node in enumerate(nodes):
                if i not in keep:
                    path.removeChild(node)
        if not before:
            raise ValueError("GPX file contains no track or route points")
        return (data if before == after else doc.toxml(encoding="utf-8")), before, after


def _build_route_points(raw: list) -> list[dict]:
    """Compute cumulative distances and RelativeDistance, return list of dicts."""
    if not raw:
        return []

    pts = []
    cumulative = 0.0
    prev = None

    for i, (lat, lon, ele) in enumerate(raw):
        if prev is not None:
            cumulative += _haversine_m(prev[0], prev[1], lat, lon)
        type_ = None
        name = None
        if i == 0:
            type_ = 23  # start waypoint
            name = "Start"
        elif i == len(raw) - 1:
            type_ = 24  # end waypoint
            name = "End"
        pts.append({
            "Latitude": lat,
            "Longitude": lon,
            "Altitude": ele if ele is not None else 0.0,
            "_distance": cumulative,
            "Type": type_,
            "Name": name,
        })
        prev = (lat, lon)

    total = cumulative if cumulative > 0 else 1.0
    for pt in pts:
        pt["RelativeDistance"] = round(pt.pop("_distance") / total, 4)

    return pts


# ---------------------------------------------------------------------------
# Route points → SDS payload
# ---------------------------------------------------------------------------

def build_sds_payload(name: str, points: list[dict], route_id: int = 1) -> dict:
    """
    Wrap route points in the SDS PUT body format.
    Pass the result directly to SDSClient.put_route().
    """
    total_dist = points[-1]["RelativeDistance"] if points else 0.0
    # Recover actual distance from last point's RelativeDistance=1.0; compute from raw distance field
    # The _build_route_points function stores absolute distance before normalising;
    # recompute total distance by summing haversine across points.
    total_m = 0.0
    for i in range(1, len(points)):
        total_m += _haversine_m(
            points[i-1]["Latitude"], points[i-1]["Longitude"],
            points[i]["Latitude"], points[i]["Longitude"],
        )
    return {
        "Header": {
            "Id": route_id,
            "Name": name[:50],
            "ActivityId": 1,
            "Distance": total_m,
            "LastModifiedDate": int(time.time() * 1000),
            "RoutePointCount": len(points),
        },
        "Data": {"RoutePoints": points},
    }


def _calc_ascent(points: list[dict]) -> float:
    ascent = 0.0
    prev_alt = None
    for pt in points:
        alt = pt.get("Altitude", pt.get("altitude", 0.0))
        if prev_alt is not None and alt > prev_alt:
            ascent += alt - prev_alt
        prev_alt = alt
    return ascent


# ---------------------------------------------------------------------------
# SDS route data → GPX
# ---------------------------------------------------------------------------

def route_points_to_gpx(name: str, points: list[dict]) -> str:
    """Convert a list of SDS route points back to a GPX string (as a track)."""
    gpx = gpxpy.gpx.GPX()
    gpx.name = name

    track = gpxpy.gpx.GPXTrack(name=name)
    gpx.tracks.append(track)

    seg = gpxpy.gpx.GPXTrackSegment()
    track.segments.append(seg)

    for pt in points:
        seg.points.append(gpxpy.gpx.GPXTrackPoint(
            latitude=pt.get("Latitude", pt.get("latitude")),
            longitude=pt.get("Longitude", pt.get("longitude")),
            elevation=pt.get("Altitude", pt.get("altitude")),
        ))

    return gpx.to_xml()


def waypoints_to_gpx(waypoints: list[dict]) -> gpxpy.gpx.GPX:
    gpx = gpxpy.gpx.GPX()
    for wp in waypoints:
        lat = wp.get("Latitude") if "Latitude" in wp else wp.get("latitude")
        lon = wp.get("Longitude") if "Longitude" in wp else wp.get("longitude")
        alt = wp.get("Altitude") if "Altitude" in wp else wp.get("altitude")
        name = wp.get("Name") if "Name" in wp else wp.get("name", "")
        if lat is None or lon is None:
            continue
        wpt = gpxpy.gpx.GPXWaypoint(latitude=lat, longitude=lon, elevation=alt, name=name)
        # NSP and SDS use different numeric category codes.
        if "Type" in wp:
            wpt.type = f"suunto:nsp:{wp['Type']}"
        elif "_type" in wp:
            wpt.type = f"suunto:sds:{wp['_type']}"
        if wp.get("Timestamp"):
            wpt.time = datetime.fromisoformat(wp["Timestamp"]).replace(tzinfo=timezone.utc)
        elif wp.get("_creation") is not None:
            wpt.time = datetime.fromtimestamp(wp["_creation"], tz=timezone.utc)
        gpx.waypoints.append(wpt)
    return gpx
