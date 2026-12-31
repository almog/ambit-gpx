"""
Tests for the simplify and waypoints commands.
"""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ambit_gpx.cli import cli
from ambit_gpx.gpx_convert import MAX_POINTS


def test_usb_restore_preserves_category_and_timestamp(tmp_path):
    from ambit_gpx.backend_usb import USBBackend
    from ambit_gpx.poi_format import Poi

    backend = USBBackend()
    backend._usb = MagicMock()
    backend._read_routes_flash = MagicMock(return_value=[])
    original = [Poi("Camp", 1, 2, nsp_type=5, timestamp="2025-01-02T03:04:05")]
    backend._usb.poi_read.return_value = original
    backend.put_waypoints(backend.get_waypoints())
    backend._usb.poi_write.assert_called_once_with(original)
    backend._usb.poi_write.reset_mock()
    path = str(tmp_path / "poi.gpx")
    with patch("ambit_gpx.cli._get_backend", return_value=backend):
        runner = CliRunner()
        assert runner.invoke(cli, ["waypoints", path]).exit_code == 0
        assert runner.invoke(cli, ["import-waypoints", path]).exit_code == 0
    backend._usb.poi_write.assert_called_once_with(original)

SERIAL = "ABC123456"


@pytest.fixture
def runner():
    return CliRunner()


def _make_gpx(n_points):
    pts = "".join(
        f'<trkpt lat="{i * 0.001}" lon="{i * 0.001}"><ele>100</ele></trkpt>'
        for i in range(n_points)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f'<trk><name>Test</name><trkseg>{pts}</trkseg></trk>'
        '</gpx>'
    )


def _make_mock_backend(waypoints=None):
    """Create a mock backend for waypoint tests."""
    backend = MagicMock()
    backend.get_waypoints.return_value = waypoints or []
    backend.get_device_info.return_value = {"serial": SERIAL, "model": "Ambit3 Peak", "firmware": "2.4.17"}
    return backend


@pytest.mark.parametrize("target, source, tag", [
    ("usb", "sds", "suunto:sds:5"), ("sds", "usb", "suunto:nsp:5"),
    ("sds", "usb", "suunto:nsp:0"), ("usb", "sds", "suunto:sds:9"),
])
def test_unmapped_poi_category_stops_entire_import_before_connecting(runner, tmp_path, target, source, tag):
    path = tmp_path / "mixed.gpx"
    path.write_text(
        '<gpx version="1.1"><wpt lat="1" lon="2"><name>First</name></wpt>'
        f'<wpt lat="3" lon="4"><name>Summit</name><type>{tag}</type></wpt></gpx>'
    )
    with patch("ambit_gpx.cli._get_backend") as connect:
        result = runner.invoke(cli, ["--backend", target, "import-waypoints", str(path)])
    assert result.exit_code == 1
    assert "Summit" in result.output and f"--backend {source}" in result.output
    connect.assert_not_called()


@pytest.mark.parametrize("target, tag, field, expected", [
    ("usb", "suunto:sds:0", "Type", 9),
    ("sds", "suunto:nsp:9", "_type", 0),
    ("usb", "suunto:nsp:0", "Type", 0),
    ("sds", "suunto:sds:9", "_type", 9),
])
def test_poi_import_preserves_native_and_translates_generic_codes(runner, tmp_path, target, tag, field, expected):
    path = tmp_path / "poi.gpx"
    path.write_text(
        '<gpx version="1.1"><wpt lat="1" lon="2"><time>2025-01-02T03:04:05Z</time>'
        f'<name>Camp</name><type>{tag}</type></wpt></gpx>'
    )
    backend = _make_mock_backend()
    with patch("ambit_gpx.cli._get_backend", return_value=backend):
        result = runner.invoke(cli, ["--backend", target, "import-waypoints", str(path)])
    assert result.exit_code == 0, result.output
    wp, = backend.put_waypoints.call_args.args[0]
    assert wp[field] == expected
    assert wp["Timestamp"] == "2025-01-02T03:04:05"


def test_backend_calls_cannot_silently_drop_foreign_categories():
    from ambit_gpx.backend_sds import SDSBackend
    from ambit_gpx.backend_usb import USBBackend

    usb, sds = USBBackend(), SDSBackend()
    usb._usb = MagicMock()
    usb._read_routes_flash = MagicMock(return_value=[])
    sds._client = MagicMock()
    sds._client.get_route_list.return_value = {"Status": 200, "Body": {"Content": {"ids": []}}}
    wp = dict(Name="Camp", Latitude=1, Longitude=2)
    with pytest.raises(RuntimeError, match="--backend sds"):
        usb.put_waypoints([dict(wp, _type=5)])
    with pytest.raises(RuntimeError, match="--backend usb"):
        sds.put_waypoints([dict(wp, Type=5)])
    usb._usb.poi_write.assert_not_called()
    sds._client.post_waypoints.assert_not_called()


class TestSimplify:
    def test_in_place_keeps_paths_metadata_and_retained_point_data(self, runner, tmp_path):
        from xml.etree import ElementTree as ET

        src = tmp_path / "mixed.gpx"
        pts = "".join(f'<trkpt lat="0" lon="{i / 1000}"/>' for i in range(1, MAX_POINTS + 1))
        pts = ('<trkpt lat="0" lon="0"><time>2024-01-01T12:00:00Z</time>'
               '<extensions><x:speed>3</x:speed></extensions></trkpt>') + pts
        src.write_text(
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1" xmlns:x="urn:example">'
            '<metadata><name>Trip</name></metadata><wpt lat="1" lon="2"><name>Camp</name></wpt>'
            '<rte><rtept lat="1" lon="2"/></rte>'
            f'<rte>{pts.replace("trkpt", "rtept")}</rte>'
            f'<trk><trkseg>{pts}</trkseg><trkseg><trkpt lat="1" lon="2"/></trkseg></trk>'
            f'<trk><trkseg>{pts}</trkseg></trk></gpx>'
        )
        result = runner.invoke(cli, ["simplify", str(src), "-o", str(src)])
        assert result.exit_code == 0, result.output
        root = ET.parse(src).getroot()
        assert root.findtext("{*}metadata/{*}name") == "Trip"
        assert root.findtext("{*}wpt/{*}name") == "Camp"
        assert [len(r) for r in root.findall("{*}rte")] == [1, 2]
        tracks = root.findall("{*}trk")
        assert [[len(s) for s in t] for t in tracks] == [[2, 1], [2]]
        for path in (tracks[0][0], tracks[1][0], root.findall("{*}rte")[1]):
            assert path[0].findtext("{*}time") == "2024-01-01T12:00:00Z"
            assert path[0].findtext("{*}extensions/{urn:example}speed") == "3"
            assert path[-1].get("lon") == "1.0"

    def test_failed_in_place_replacement_keeps_input(self, runner, tmp_path):
        src = tmp_path / "original.gpx"
        data = _make_gpx(MAX_POINTS + 1)
        src.write_text(data)
        with patch("pathlib.Path.replace", side_effect=OSError("disk full")):
            result = runner.invoke(cli, ["simplify", str(src), "-o", str(src)])
        assert result.exit_code != 0
        assert "disk full" in result.output
        assert src.read_text() == data
        assert list(tmp_path.iterdir()) == [src]

    @pytest.mark.parametrize("points", [2, MAX_POINTS])
    def test_output_preserves_small_file_verbatim(self, points, runner, tmp_path):
        src = tmp_path / "small.gpx"
        dest = tmp_path / "out.gpx"
        src.write_text(_make_gpx(points))
        dest.write_text("stale")
        result = runner.invoke(cli, ["simplify", str(src), "-o", str(dest)])
        assert result.exit_code == 0
        assert dest.read_bytes() == src.read_bytes()

    def test_small_file_no_simplification_needed(self, runner, tmp_path):
        gpx = tmp_path / "small.gpx"
        gpx.write_text(_make_gpx(10))
        result = runner.invoke(cli, ["simplify", str(gpx)])
        assert result.exit_code == 0
        assert "No simplification needed" in result.output
        assert "10 points" in result.output

    def test_large_file_shows_reduction(self, runner, tmp_path):
        gpx = tmp_path / "big.gpx"
        gpx.write_text(_make_gpx(MAX_POINTS + 500))
        result = runner.invoke(cli, ["simplify", str(gpx)])
        assert result.exit_code == 0
        assert "Original:" in result.output
        assert "Simplified:" in result.output

    def test_simplified_count_at_most_max_points(self, runner, tmp_path):
        gpx = tmp_path / "big.gpx"
        gpx.write_text(_make_gpx(MAX_POINTS + 500))
        result = runner.invoke(cli, ["simplify", str(gpx)])
        for line in result.output.splitlines():
            if "Simplified:" in line:
                count = int(line.split()[1])
                assert count <= MAX_POINTS

    def test_output_flag_writes_file(self, runner, tmp_path):
        gpx_in = tmp_path / "big.gpx"
        gpx_in.write_text(_make_gpx(MAX_POINTS + 200))
        gpx_out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["simplify", str(gpx_in), "--output", str(gpx_out)])
        assert result.exit_code == 0
        assert gpx_out.exists()
        assert "<gpx" in gpx_out.read_text()

    def test_output_file_is_valid_gpx(self, runner, tmp_path):
        import gpxpy
        gpx_in = tmp_path / "big.gpx"
        gpx_in.write_text(_make_gpx(MAX_POINTS + 200))
        gpx_out = tmp_path / "out.gpx"
        runner.invoke(cli, ["simplify", str(gpx_in), "--output", str(gpx_out)])
        with open(gpx_out) as f:
            parsed = gpxpy.parse(f)
        assert parsed.tracks

    def test_no_output_file_without_flag(self, runner, tmp_path):
        gpx = tmp_path / "big.gpx"
        gpx.write_text(_make_gpx(MAX_POINTS + 200))
        result = runner.invoke(cli, ["simplify", str(gpx)])
        assert "Written to" not in result.output

    def test_missing_file_exits_nonzero(self, runner):
        result = runner.invoke(cli, ["simplify", "nonexistent.gpx"])
        assert result.exit_code != 0

    def test_exact_max_points_no_simplification(self, runner, tmp_path):
        gpx = tmp_path / "exact.gpx"
        gpx.write_text(_make_gpx(MAX_POINTS))
        result = runner.invoke(cli, ["simplify", str(gpx)])
        assert result.exit_code == 0
        assert "No simplification needed" in result.output


# ---------------------------------------------------------------------------
# waypoints
# ---------------------------------------------------------------------------

class TestWaypoints:
    @pytest.mark.parametrize("output", [[], ["backup.gpx"]])
    @pytest.mark.parametrize("waypoints", [[], [{"Latitude": 1, "Longitude": 2}]])
    def test_refuses_existing_backup_even_when_watch_is_empty(self, runner, output, waypoints):
        from pathlib import Path

        with runner.isolated_filesystem():
            path = Path(output[0] if output else "waypoints.gpx")
            path.write_bytes(b"original")
            with patch("ambit_gpx.cli._get_backend", return_value=_make_mock_backend(waypoints)):
                result = runner.invoke(cli, ["waypoints", *output])
            assert result.exit_code != 0
            assert "already exists" in result.output
            assert path.read_bytes() == b"original"

    def test_concurrent_export_cannot_overwrite_new_file(self, runner, tmp_path):
        out = tmp_path / "backup.gpx"
        backend = _make_mock_backend()

        def read():
            out.write_bytes(b"other export")
            return [{"Latitude": 1, "Longitude": 2}]

        backend.get_waypoints.side_effect = read
        with patch("ambit_gpx.cli._get_backend", return_value=backend):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code != 0
        assert out.read_bytes() == b"other export"

    def test_exports_waypoints_to_file(self, runner, tmp_path):
        wps = [
            {"Latitude": 48.8566, "Longitude": 2.3522, "Altitude": 35.0, "Name": "Paris"},
            {"Latitude": 51.5074, "Longitude": -0.1278, "Altitude": 11.0, "Name": "London"},
        ]
        backend = _make_mock_backend(waypoints=wps)
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        assert "2 waypoints" in result.output

    def test_output_is_valid_gpx_with_waypoints(self, runner, tmp_path):
        import gpxpy
        wps = [{"Latitude": 48.8566, "Longitude": 2.3522, "Altitude": 35.0, "Name": "Paris"}]
        backend = _make_mock_backend(waypoints=wps)
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        with open(out) as f:
            parsed = gpxpy.parse(f)
        assert len(parsed.waypoints) == 1
        assert parsed.waypoints[0].name == "Paris"

    def test_default_output_filename(self, runner, tmp_path):
        backend = _make_mock_backend(waypoints=[
            {"Latitude": 1.0, "Longitude": 1.0, "Name": "A"},
        ])
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            with runner.isolated_filesystem(temp_dir=tmp_path):
                result = runner.invoke(cli, ["--backend", "sds", "waypoints"])
        assert result.exit_code == 0

    def test_empty_waypoints_message(self, runner, tmp_path):
        backend = _make_mock_backend(waypoints=[])
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        assert result.exit_code == 0
        assert "No waypoints" in result.output
        assert not out.exists()

    def test_handles_lowercase_keys(self, runner, tmp_path):
        wps = [{"latitude": 48.8566, "longitude": 2.3522, "name": "Paris"}]
        backend = _make_mock_backend(waypoints=wps)
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        assert result.exit_code == 0
        assert "1 waypoints" in result.output

    def test_handles_zero_latitude(self, runner, tmp_path):
        wps = [{"Latitude": 0.0, "Longitude": 29.0, "Altitude": 1135.0, "Name": "Equator"}]
        backend = _make_mock_backend(waypoints=wps)
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        assert result.exit_code == 0
        assert "1 waypoints" in result.output

    def test_handles_zero_altitude(self, runner, tmp_path):
        import gpxpy
        wps = [{"Latitude": 48.8, "Longitude": 2.3, "Altitude": 0.0, "Name": "Beach"}]
        backend = _make_mock_backend(waypoints=wps)
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        with open(out) as f:
            parsed = gpxpy.parse(f)
        assert parsed.waypoints[0].elevation == 0.0

    def test_api_error_exits_nonzero(self, runner, tmp_path):
        backend = _make_mock_backend()
        backend.get_waypoints.side_effect = RuntimeError("Failed")
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        assert result.exit_code != 0

    def test_closes_backend(self, runner, tmp_path):
        backend = _make_mock_backend(waypoints=[])
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            runner.invoke(cli, ["--backend", "sds", "waypoints", str(out)])
        backend.close.assert_called_once()
