"""
Tests for gpx_convert.py

All tests are pure unit tests — no watch, no filesystem side-effects beyond
tmp_path fixtures.
"""

import math
import textwrap

import pytest

from ambit_gpx.gpx_convert import (
    MAX_POINTS,
    _simplify,
    _build_route_points,
    _calc_ascent,
    _haversine_m,
    build_sds_payload,
    gpx_to_route_points,
    route_points_to_gpx,
    simplify_gpx,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_gpx(tracks=None, routes=None, name="Test"):
    """Build a minimal valid GPX string with a track or route element."""
    if tracks is not None:
        pts = "".join(
            f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>'
            for lat, lon, ele in tracks
        )
        body = f"<trk><name>{name}</name><trkseg>{pts}</trkseg></trk>"
    elif routes is not None:
        pts = "".join(
            f'<rtept lat="{lat}" lon="{lon}"><ele>{ele}</ele></rtept>'
            for lat, lon, ele in routes
        )
        body = f"<rte><name>{name}</name>{pts}</rte>"
    else:
        body = ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        + body +
        "</gpx>"
    )


THREE_POINTS = [
    (48.8566, 2.3522, 35.0),   # Paris
    (51.5074, -0.1278, 11.0),  # London
    (52.3676, 4.9041, 0.0),    # Amsterdam
]

TWO_POINTS = [
    (0.0, 0.0, 100.0),
    (1.0, 0.0, 200.0),
]


# ---------------------------------------------------------------------------
# _haversine_m
# ---------------------------------------------------------------------------

class TestHaversine:
    def test_same_point_is_zero(self):
        assert _haversine_m(48.8566, 2.3522, 48.8566, 2.3522) == 0.0

    def test_one_degree_latitude_approx_111km(self):
        # 1° of latitude ≈ 111 km at any longitude
        d = _haversine_m(0.0, 0.0, 1.0, 0.0)
        assert 110_000 < d < 112_000

    def test_paris_to_london(self):
        # ~341 km straight line
        d = _haversine_m(48.8566, 2.3522, 51.5074, -0.1278)
        assert 330_000 < d < 360_000

    def test_symmetry(self):
        d1 = _haversine_m(48.8566, 2.3522, 51.5074, -0.1278)
        d2 = _haversine_m(51.5074, -0.1278, 48.8566, 2.3522)
        assert math.isclose(d1, d2, rel_tol=1e-9)

    def test_equator_one_degree_longitude(self):
        # 1° of longitude at equator ≈ 111 km
        d = _haversine_m(0.0, 0.0, 0.0, 1.0)
        assert 110_000 < d < 112_000

    def test_returns_metres_not_km(self):
        # Paris–London is hundreds of thousands of metres, not hundreds
        d = _haversine_m(48.8566, 2.3522, 51.5074, -0.1278)
        assert d > 1_000


# ---------------------------------------------------------------------------
# _build_route_points
# ---------------------------------------------------------------------------

class TestBuildRoutePoints:
    def test_empty_input_returns_empty(self):
        assert _build_route_points([]) == []

    def test_single_point_relative_distance_zero(self):
        pts = _build_route_points([(48.0, 2.0, 100.0)])
        assert len(pts) == 1
        assert pts[0]["RelativeDistance"] == 0.0

    def test_two_points_relative_distances(self):
        pts = _build_route_points(TWO_POINTS)
        assert pts[0]["RelativeDistance"] == 0.0
        assert pts[-1]["RelativeDistance"] == 1.0

    def test_three_points_relative_distance_monotone(self):
        pts = _build_route_points(THREE_POINTS)
        distances = [p["RelativeDistance"] for p in pts]
        assert distances[0] == 0.0
        assert distances[-1] == 1.0
        assert distances[0] < distances[1] < distances[2]

    def test_correct_keys_present(self):
        pts = _build_route_points(THREE_POINTS)
        for pt in pts:
            assert "Latitude" in pt
            assert "Longitude" in pt
            assert "Altitude" in pt
            assert "RelativeDistance" in pt
            assert "Type" in pt
            assert "Name" in pt

    def test_start_point_type_and_name(self):
        pts = _build_route_points(THREE_POINTS)
        assert pts[0]["Type"] == 23
        assert pts[0]["Name"] == "Start"

    def test_end_point_type_and_name(self):
        pts = _build_route_points(THREE_POINTS)
        assert pts[-1]["Type"] == 24
        assert pts[-1]["Name"] == "End"

    def test_middle_points_type_and_name_are_none(self):
        pts = _build_route_points(THREE_POINTS)
        assert pts[1]["Type"] is None
        assert pts[1]["Name"] is None

    def test_none_elevation_defaults_to_zero(self):
        pts = _build_route_points([(48.0, 2.0, None)])
        assert pts[0]["Altitude"] == 0.0

    def test_coordinates_preserved(self):
        pts = _build_route_points(THREE_POINTS)
        for i, (lat, lon, ele) in enumerate(THREE_POINTS):
            assert math.isclose(pts[i]["Latitude"], lat)
            assert math.isclose(pts[i]["Longitude"], lon)
            assert math.isclose(pts[i]["Altitude"], ele)

    def test_two_identical_points_no_division_error(self):
        # Total distance is 0 — should not raise ZeroDivisionError
        pts = _build_route_points([(48.0, 2.0, 0.0), (48.0, 2.0, 0.0)])
        assert pts[0]["RelativeDistance"] == 0.0
        assert pts[1]["RelativeDistance"] == 0.0  # all 0 / 1.0 fallback

    def test_relative_distance_four_decimal_places(self):
        pts = _build_route_points(THREE_POINTS)
        for pt in pts:
            rd = pt["RelativeDistance"]
            assert rd == round(rd, 4)


# ---------------------------------------------------------------------------
# _calc_ascent
# ---------------------------------------------------------------------------

class TestCalcAscent:
    def _pts(self, altitudes):
        return [{"Altitude": a} for a in altitudes]

    def test_flat_route_zero_ascent(self):
        assert _calc_ascent(self._pts([100, 100, 100])) == 0.0

    def test_pure_descent_zero_ascent(self):
        assert _calc_ascent(self._pts([300, 200, 100])) == 0.0

    def test_pure_ascent(self):
        assert math.isclose(_calc_ascent(self._pts([100, 200, 300])), 200.0)

    def test_mixed_profile(self):
        # up 100, down 50, up 200 → total ascent 300
        alts = [0, 100, 50, 250]
        assert math.isclose(_calc_ascent(self._pts(alts)), 300.0)

    def test_single_point_zero_ascent(self):
        assert _calc_ascent(self._pts([500])) == 0.0

    def test_handles_capitalized_key(self):
        pts = [{"Altitude": 0}, {"Altitude": 50}, {"Altitude": 30}]
        assert math.isclose(_calc_ascent(pts), 50.0)

    def test_handles_lowercase_key_fallback(self):
        pts = [{"altitude": 0}, {"altitude": 50}]
        assert math.isclose(_calc_ascent(pts), 50.0)


# ---------------------------------------------------------------------------
# build_sds_payload
# ---------------------------------------------------------------------------

class TestBuildSdsPayload:
    @pytest.fixture
    def points(self):
        return _build_route_points(THREE_POINTS)

    def test_top_level_keys(self, points):
        payload = build_sds_payload("My Route", points, route_id=3)
        assert set(payload.keys()) == {"Header", "Data"}

    def test_header_keys(self, points):
        header = build_sds_payload("My Route", points)["Header"]
        assert "Id" in header
        assert "Name" in header
        assert "ActivityId" in header
        assert "Distance" in header
        assert "LastModifiedDate" in header
        assert "RoutePointCount" in header

    def test_route_id_in_header(self, points):
        assert build_sds_payload("X", points, route_id=7)["Header"]["Id"] == 7

    def test_default_route_id_is_1(self, points):
        assert build_sds_payload("X", points)["Header"]["Id"] == 1

    def test_name_stored(self, points):
        assert build_sds_payload("My Trail", points)["Header"]["Name"] == "My Trail"

    def test_name_truncated_at_50_chars(self, points):
        long_name = "A" * 60
        name = build_sds_payload(long_name, points)["Header"]["Name"]
        assert len(name) == 50

    def test_activity_id_is_1(self, points):
        assert build_sds_payload("X", points)["Header"]["ActivityId"] == 1

    def test_point_count_matches(self, points):
        payload = build_sds_payload("X", points)
        assert payload["Header"]["RoutePointCount"] == len(points)

    def test_distance_positive(self, points):
        d = build_sds_payload("X", points)["Header"]["Distance"]
        assert d > 0

    def test_distance_paris_london_amsterdam_approx(self, points):
        # Paris→London ~341km, London→Amsterdam ~357km, total ~698km
        d = build_sds_payload("X", points)["Header"]["Distance"]
        assert 600_000 < d < 800_000

    def test_last_modified_date_is_ms_timestamp(self, points):
        import time
        ts = build_sds_payload("X", points)["Header"]["LastModifiedDate"]
        now_ms = time.time() * 1000
        assert now_ms - 5000 < ts < now_ms + 5000

    def test_data_contains_route_points(self, points):
        data = build_sds_payload("X", points)["Data"]
        assert "RoutePoints" in data
        assert len(data["RoutePoints"]) == len(points)

    def test_route_points_are_same_objects(self, points):
        # build_sds_payload should pass through the points list as-is
        payload = build_sds_payload("X", points)
        assert payload["Data"]["RoutePoints"] is points


# ---------------------------------------------------------------------------
# gpx_to_route_points
# ---------------------------------------------------------------------------

class TestGpxToRoutePoints:
    @pytest.mark.parametrize("path_type", ["tracks", "routes"])
    def test_straight_climb_and_descent_survive_both_simplification_paths(self, tmp_path, path_type):
        path = tmp_path / "hill.gpx"
        raw = [(32 + i * 0.00001, 35, 600 - abs(i - 500)) for i in range(1001)]
        path.write_text(make_gpx(**{path_type: raw}))
        _, uploaded, original = gpx_to_route_points(str(path))
        reduced, before, after = simplify_gpx(path.read_bytes())
        assert before == original == 1001
        assert after == len(uploaded) == 3
        assert [p["Altitude"] for p in uploaded] == [100, 600, 100]
        assert _calc_ascent(uploaded) == 500
        path.write_bytes(reduced)
        assert gpx_to_route_points(str(path))[1] == uploaded

    def test_simplification_keeps_valley_and_ignores_missing_samples(self):
        raw = [(i / 1000, 0, alt) for i, alt in enumerate([100, None, -40, 30, 100])]
        assert _simplify(raw, 4) == [raw[0], raw[2], raw[-1]]

    def test_simplification_keeps_elevation_extremes_with_missing_endpoints(self):
        raw = [(i / 1000, 0, alt) for i, alt in enumerate([None, 0, 40, 100, 0, None])]
        simplified = _simplify(raw, 5)
        assert raw[3] in simplified
        assert simplified[0] == raw[0] and simplified[-1] == raw[-1]
        assert len(simplified) <= 5

    def test_linear_grade_simplifies_like_flat_ground(self):
        raw = [(i / 1000, 0, i * 10) for i in range(30)]
        assert _simplify(raw, 10) == [raw[0], raw[-1]]

    @pytest.mark.parametrize("return_steps", [600, 480])
    def test_out_and_back_keeps_turnaround(self, tmp_path, return_steps):
        path = tmp_path / "turn.gpx"
        steps = list(range(601)) + list(range(599, 599 - return_steps, -1))
        raw = [(35 + i * 0.00005, 32, 0) for i in steps]
        path.write_text(make_gpx(tracks=raw))
        _, points, _ = gpx_to_route_points(str(path))
        assert [p["Latitude"] for p in points] == [raw[0][0], raw[600][0], raw[-1][0]]
        assert build_sds_payload("turn", points)["Header"]["Distance"] > 6000

    def test_switchbacks_stay_within_budget_without_recursion(self):
        raw = [(32 + i * 0.0001, 32 + (i % 2) * 0.001, 0) for i in range(1500)]
        result = _simplify(raw, MAX_POINTS)
        assert len(result) == MAX_POINTS
        assert result[0] == raw[0] and result[-1] == raw[-1]

    def test_reject_degenerate_route(self, tmp_path):
        path = tmp_path / "empty.gpx"
        path.write_text(make_gpx(tracks=[(1, 2, 0)] * 1201))
        with pytest.raises(ValueError, match="distinct points"):
            gpx_to_route_points(str(path))

    def test_disconnected_segments_do_not_become_a_navigation_leg(self, tmp_path):
        path = tmp_path / "gap.gpx"
        path.write_text(make_gpx(tracks=TWO_POINTS).replace(
            "</trkpt><trkpt", "</trkpt></trkseg><trkseg><trkpt"
        ))
        with pytest.raises(ValueError, match="Multiple track segments"):
            gpx_to_route_points(str(path))

    def test_reads_track(self, tmp_path):
        gpx_file = tmp_path / "track.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS, name="My Track"))
        name, pts, _ = gpx_to_route_points(str(gpx_file))
        assert name == "My Track"
        assert len(pts) == 3

    def test_reads_route_element(self, tmp_path):
        gpx_file = tmp_path / "route.gpx"
        gpx_file.write_text(make_gpx(routes=THREE_POINTS, name="My Route"))
        name, pts, _ = gpx_to_route_points(str(gpx_file))
        assert name == "My Route"
        assert len(pts) == 3

    def test_name_override(self, tmp_path):
        gpx_file = tmp_path / "track.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS, name="Original"))
        name, pts, _ = gpx_to_route_points(str(gpx_file), route_name="Override")
        assert name == "Override"

    def test_name_falls_back_to_filename_stem(self, tmp_path):
        gpx_file = tmp_path / "mystem.gpx"
        gpx_content = make_gpx(tracks=THREE_POINTS)
        # Remove the name element from the track
        gpx_content = gpx_content.replace("<name>Test</name>", "")
        gpx_file.write_text(gpx_content)
        name, *_ = gpx_to_route_points(str(gpx_file))
        assert name == "mystem"

    def test_raises_on_no_tracks_or_routes(self, tmp_path):
        gpx_file = tmp_path / "empty.gpx"
        gpx_file.write_text(make_gpx())
        with pytest.raises(ValueError, match="No tracks or routes"):
            gpx_to_route_points(str(gpx_file))

    def test_raises_on_empty_track(self, tmp_path):
        gpx_file = tmp_path / "nopts.gpx"
        gpx_file.write_text(make_gpx(tracks=[]))
        with pytest.raises(ValueError):
            gpx_to_route_points(str(gpx_file))

    def test_simplifies_over_max_points(self, tmp_path):
        # Generate MAX_POINTS + 100 collinear points
        pts = [(i * 0.001, 0.0, 100.0) for i in range(MAX_POINTS + 100)]
        gpx_file = tmp_path / "big.gpx"
        gpx_file.write_text(make_gpx(tracks=pts))
        _, route_pts, _ = gpx_to_route_points(str(gpx_file))
        assert len(route_pts) <= MAX_POINTS

    def test_preserves_coordinates(self, tmp_path):
        gpx_file = tmp_path / "coords.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS))
        _, pts, _ = gpx_to_route_points(str(gpx_file))
        assert math.isclose(pts[0]["Latitude"], THREE_POINTS[0][0], rel_tol=1e-5)
        assert math.isclose(pts[0]["Longitude"], THREE_POINTS[0][1], rel_tol=1e-5)

    def test_result_points_have_required_keys(self, tmp_path):
        gpx_file = tmp_path / "track.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS))
        _, pts, _ = gpx_to_route_points(str(gpx_file))
        for pt in pts:
            for key in ("Latitude", "Longitude", "Altitude", "RelativeDistance", "Type", "Name"):
                assert key in pt, f"Missing key: {key}"

    def test_under_max_points_not_simplified(self, tmp_path):
        pts = [(i * 0.01, 0.0, 0.0) for i in range(10)]
        gpx_file = tmp_path / "small.gpx"
        gpx_file.write_text(make_gpx(tracks=pts))
        _, route_pts, _ = gpx_to_route_points(str(gpx_file))
        assert len(route_pts) == 10

    def test_returns_original_count(self, tmp_path):
        pts = [(i * 0.001, 0.0, 100.0) for i in range(MAX_POINTS + 100)]
        gpx_file = tmp_path / "big.gpx"
        gpx_file.write_text(make_gpx(tracks=pts))
        _, route_pts, original_count = gpx_to_route_points(str(gpx_file))
        assert original_count == MAX_POINTS + 100
        assert len(route_pts) <= MAX_POINTS

    def test_original_count_equals_len_when_no_simplification(self, tmp_path):
        gpx_file = tmp_path / "small.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS))
        _, pts, original_count = gpx_to_route_points(str(gpx_file))
        assert original_count == 3
        assert len(pts) == 3


# ---------------------------------------------------------------------------
# route_points_to_gpx
# ---------------------------------------------------------------------------

class TestRoutePointsToGpx:
    @pytest.fixture
    def points(self):
        return _build_route_points(THREE_POINTS)

    def test_produces_xml_string(self, points):
        result = route_points_to_gpx("Test", points)
        assert isinstance(result, str)
        assert result.strip().startswith("<?xml")

    def test_contains_gpx_element(self, points):
        result = route_points_to_gpx("Test", points)
        assert "<gpx" in result

    def test_contains_track_points(self, points):
        result = route_points_to_gpx("Test", points)
        assert "trkpt" in result

    def test_correct_number_of_points(self, points):
        result = route_points_to_gpx("Test", points)
        assert result.count("trkpt") == len(points) * 2  # open + close tags

    def test_coordinates_in_output(self, points):
        result = route_points_to_gpx("Test", points)
        # Check first point's lat appears in output
        assert str(THREE_POINTS[0][0]) in result or f'{THREE_POINTS[0][0]:.4f}' in result

    def test_handles_lowercase_keys(self):
        pts = [
            {"latitude": 48.8566, "longitude": 2.3522, "altitude": 35.0},
            {"latitude": 51.5074, "longitude": -0.1278, "altitude": 11.0},
        ]
        result = route_points_to_gpx("Test", pts)
        assert "trkpt" in result


# ---------------------------------------------------------------------------
# Round-trip: GPX → SDS payload → GPX
# ---------------------------------------------------------------------------

class TestRoundTrip:
    def test_coordinates_survive_roundtrip(self, tmp_path):
        gpx_file = tmp_path / "roundtrip.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS, name="Loop"))

        name, pts, _ = gpx_to_route_points(str(gpx_file))
        payload = build_sds_payload(name, pts, route_id=1)
        recovered_pts = payload["Data"]["RoutePoints"]
        gpx_out = route_points_to_gpx(name, recovered_pts)

        # Re-parse the output GPX
        gpx_file2 = tmp_path / "out.gpx"
        gpx_file2.write_text(gpx_out)
        name2, pts2, _ = gpx_to_route_points(str(gpx_file2))

        assert len(pts2) == len(pts)
        for orig, recovered in zip(pts, pts2):
            assert math.isclose(orig["Latitude"], recovered["Latitude"], rel_tol=1e-5)
            assert math.isclose(orig["Longitude"], recovered["Longitude"], rel_tol=1e-5)

    def test_name_survives_roundtrip(self, tmp_path):
        gpx_file = tmp_path / "named.gpx"
        gpx_file.write_text(make_gpx(tracks=THREE_POINTS, name="Scenic Route"))
        name, pts, _ = gpx_to_route_points(str(gpx_file))
        payload = build_sds_payload(name, pts)
        assert payload["Header"]["Name"] == "Scenic Route"
