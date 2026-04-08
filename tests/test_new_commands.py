"""
Tests for the simplify and waypoints commands.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ambit_gpx.cli import cli
from ambit_gpx.gpx_convert import MAX_POINTS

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


def _mock_client(waypoints_body=None):
    client = MagicMock()
    client.get_devices.return_value = {"Status": 200, "Body": {"Devices": [SERIAL]}}
    client.get_waypoints.return_value = {
        "Status": 200,
        "Body": waypoints_body or {},
    }
    return client


class TestSimplify:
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
        # Extract the simplified count from output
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
        # Should only print stats, not create a file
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
    def test_exports_waypoints_to_file(self, runner, tmp_path):
        wps = [
            {"Latitude": 48.8566, "Longitude": 2.3522, "Altitude": 35.0, "Name": "Paris"},
            {"Latitude": 51.5074, "Longitude": -0.1278, "Altitude": 11.0, "Name": "London"},
        ]
        client = _mock_client({"POIs": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        assert "2 waypoints" in result.output

    def test_output_is_valid_gpx_with_waypoints(self, runner, tmp_path):
        import gpxpy
        wps = [{"Latitude": 48.8566, "Longitude": 2.3522, "Altitude": 35.0, "Name": "Paris"}]
        client = _mock_client({"POIs": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            runner.invoke(cli, ["waypoints", str(out)])
        with open(out) as f:
            parsed = gpxpy.parse(f)
        assert len(parsed.waypoints) == 1
        assert parsed.waypoints[0].name == "Paris"

    def test_default_output_filename(self, runner, tmp_path):
        client = _mock_client({"POIs": [
            {"Latitude": 1.0, "Longitude": 1.0, "Name": "A"},
        ]})
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            with runner.isolated_filesystem(temp_dir=tmp_path):
                result = runner.invoke(cli, ["waypoints"])
        assert result.exit_code == 0

    def test_empty_waypoints_message(self, runner, tmp_path):
        client = _mock_client({})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code == 0
        assert "No waypoints" in result.output
        assert not out.exists()

    def test_handles_lowercase_keys(self, runner, tmp_path):
        wps = [{"latitude": 48.8566, "longitude": 2.3522, "name": "Paris"}]
        client = _mock_client({"POIs": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code == 0
        assert "1 waypoints" in result.output

    def test_handles_waypoints_key(self, runner, tmp_path):
        wps = [{"Latitude": 48.8566, "Longitude": 2.3522, "Name": "X"}]
        client = _mock_client({"Waypoints": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert "1 waypoints" in result.output

    def test_handles_zero_latitude(self, runner, tmp_path):
        """Waypoint at the equator (lat=0) must not be dropped."""
        wps = [{"Latitude": 0.0, "Longitude": 29.0, "Altitude": 1135.0, "Name": "Equator"}]
        client = _mock_client({"POIs": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code == 0
        assert "1 waypoints" in result.output

    def test_handles_zero_altitude(self, runner, tmp_path):
        """Waypoint at sea level (alt=0) must keep altitude=0, not None."""
        import gpxpy
        wps = [{"Latitude": 48.8, "Longitude": 2.3, "Altitude": 0.0, "Name": "Beach"}]
        client = _mock_client({"POIs": wps})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            runner.invoke(cli, ["waypoints", str(out)])
        with open(out) as f:
            parsed = gpxpy.parse(f)
        assert parsed.waypoints[0].elevation == 0.0

    def test_handles_content_pois_nested_key(self, runner, tmp_path):
        """POIs nested under Content.POIs should be found."""
        wps = [{"Latitude": 48.8, "Longitude": 2.3, "Name": "Nested"}]
        client = _mock_client({"Content": {"POIs": wps}})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert "1 waypoints" in result.output

    def test_api_error_exits_nonzero(self, runner, tmp_path):
        client = _mock_client()
        client.get_waypoints.return_value = {"Status": 500}
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            result = runner.invoke(cli, ["waypoints", str(out)])
        assert result.exit_code != 0

    def test_closes_client(self, runner, tmp_path):
        client = _mock_client({"POIs": []})
        out = tmp_path / "wps.gpx"
        with patch("ambit_gpx.cli.connect", return_value=(client, 9701)):
            runner.invoke(cli, ["waypoints", str(out)])
        client.close.assert_called_once()
