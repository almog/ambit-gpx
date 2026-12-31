"""
Tests for cli.py

All backend calls are mocked — no watch or filesystem side-effects
beyond pytest's tmp_path.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ambit_gpx.cli import cli
from ambit_gpx.gpx_convert import MAX_POINTS


SERIAL = "ABC123456"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def runner():
    return CliRunner()


def _make_mock_backend(route_ids=None, route_points=None):
    """Create a mock backend conforming to AmbitBackend protocol."""
    if route_ids is None:
        route_ids = [1, 2, 3]
    if route_points is None:
        route_points = _make_points(3)

    backend = MagicMock()
    backend.list_routes.return_value = [
        {"Id": rid, "Name": f"Route {rid}", "RoutePointCount": len(route_points)}
        for rid in route_ids
    ]
    backend.get_route.return_value = route_points
    backend.put_route.return_value = max(route_ids) + 1 if route_ids else 1
    backend.get_device_info.return_value = {"serial": SERIAL, "model": "Ambit3 Peak", "firmware": "2.4.17"}
    return backend


@pytest.fixture
def mock_backend():
    return _make_mock_backend()


@pytest.fixture
def patch_backend(mock_backend):
    """Patch cli._create_backend to return mock_backend."""
    with patch("ambit_gpx.cli._create_backend", return_value=mock_backend):
        yield mock_backend


def _make_points(n):
    """Generate n minimal route point dicts."""
    return [
        {
            "Latitude": 48.0 + i * 0.01,
            "Longitude": 2.0 + i * 0.01,
            "Altitude": 100.0,
            "RelativeDistance": i / max(n - 1, 1),
            "Type": None,
            "Name": None,
        }
        for i in range(n)
    ]


def _make_gpx(name="Test Route", points=None):
    if points is None:
        points = [(48.0 + i * 0.01, 2.0 + i * 0.01, 100.0) for i in range(3)]
    trkpts = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>'
        for lat, lon, ele in points
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f'<trk><name>{name}</name><trkseg>{trkpts}</trkseg></trk>'
        '</gpx>'
    )


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

class TestList:
    def test_shows_header(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "list"])
        assert result.exit_code == 0
        assert "ID" in result.output
        assert "Points" in result.output

    def test_shows_route_ids(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "list"])
        assert "1" in result.output
        assert "2" in result.output
        assert "3" in result.output

    def test_empty_watch(self, runner):
        backend = _make_mock_backend(route_ids=[])
        backend.list_routes.return_value = []
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "list"])
        assert result.exit_code == 0
        assert "No routes" in result.output

    def test_shows_route_name(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "list"])
        assert "Route 1" in result.output

    def test_closes_backend_on_success(self, runner, patch_backend):
        runner.invoke(cli, ["--backend", "sds", "list"])
        patch_backend.close.assert_called_once()

    def test_closes_backend_on_error(self, runner):
        backend = _make_mock_backend()
        backend.list_routes.side_effect = RuntimeError("fail")
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            runner.invoke(cli, ["--backend", "sds", "list"])
        backend.close.assert_called_once()


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

class TestImport:
    @pytest.mark.parametrize("paths", [("trk", "trk"), ("rte", "rte"), ("rte", "trk")])
    def test_ambiguous_import_never_connects(self, paths, runner, patch_backend, tmp_path):
        parts = {
            "trk": '<trk><trkseg><trkpt lat="1" lon="2"/><trkpt lat="1" lon="3"/></trkseg></trk>',
            "rte": '<rte><rtept lat="4" lon="5"/><rtept lat="4" lon="6"/></rte>',
        }
        gpx = tmp_path / "multi.gpx"
        gpx.write_text('<gpx version="1.1">' + "".join(parts[p] for p in paths) + "</gpx>")
        result = runner.invoke(cli, ["import", str(gpx), "--name", "Trip"])
        assert result.exit_code == 1
        assert "Multiple tracks or routes" in result.output
        assert "separate GPX files" in result.output
        patch_backend.connect.assert_not_called()
        patch_backend.put_route.assert_not_called()

    @pytest.mark.parametrize("path", [
        '<trk><name>Trip</name><trkseg/><trkseg><trkpt lat="1" lon="2"/><trkpt lat="1" lon="3"/></trkseg></trk>',
        '<rte><name>Trip</name><rtept lat="4" lon="5"/><rtept lat="4" lon="6"/></rte>',
    ], ids=["track", "route"])
    def test_empty_containers_do_not_hide_the_only_path(self, path, runner, patch_backend, tmp_path):
        gpx = tmp_path / "one.gpx"
        gpx.write_text(f'<gpx version="1.1"><wpt lat="0" lon="0"/><rte/><trk/>{path}</gpx>')
        result = runner.invoke(cli, ["import", str(gpx)])
        assert result.exit_code == 0, result.output
        name, points = patch_backend.put_route.call_args.args
        assert name == "Trip"
        assert len(points) == 2

    def test_successful_import(self, runner, patch_backend, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx("Trail"))
        result = runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        assert result.exit_code == 0
        assert "uploaded" in result.output or "Done" in result.output

    def test_name_defaults_to_filename_stem(self, runner, patch_backend, tmp_path):
        gpx = tmp_path / "my_trail.gpx"
        pts = "".join(
            f'<trkpt lat="{48+i*0.01}" lon="{2+i*0.01}"><ele>100</ele></trkpt>'
            for i in range(3)
        )
        gpx.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
            f'<trk><trkseg>{pts}</trkseg></trk>'
            '</gpx>'
        )
        result = runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        assert "my_trail" in result.output

    def test_name_override_flag(self, runner, patch_backend, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        result = runner.invoke(cli, ["--backend", "sds", "import", str(gpx), "--name", "Custom Name"])
        assert "Custom Name" in result.output

    def test_put_route_called_with_name_and_points(self, runner, patch_backend, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx("My Route"))
        runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        patch_backend.put_route.assert_called_once()
        name_arg = patch_backend.put_route.call_args[0][0]
        assert name_arg == "My Route"

    def test_shows_simplification_message(self, runner, patch_backend, tmp_path):
        pts = [(i * 0.001, i * 0.001, 100.0) for i in range(MAX_POINTS + 200)]
        gpx = tmp_path / "big.gpx"
        gpx.write_text(_make_gpx(points=pts))
        result = runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        assert result.exit_code == 0
        assert f"{MAX_POINTS + 200} points" in result.output
        assert "Simplified to" in result.output

    def test_upload_failure_exits_nonzero(self, runner, tmp_path):
        backend = _make_mock_backend()
        backend.put_route.side_effect = RuntimeError("Upload failed")
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        assert result.exit_code != 0

    def test_closes_backend(self, runner, patch_backend, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        runner.invoke(cli, ["--backend", "sds", "import", str(gpx)])
        patch_backend.close.assert_called_once()


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

class TestExport:
    def test_backup_reserves_unique_names(self, runner, patch_backend, tmp_path):
        patch_backend.list_routes.return_value = [
            {"Id": 1, "Name": "A/B"}, {"Id": 2, "Name": "A:B"},
        ]
        existing = tmp_path / "A_B.gpx"
        existing.write_text("original")
        result = runner.invoke(cli, ["export", "--all", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert existing.read_text() == "original"
        assert len(list(tmp_path.glob("*.gpx"))) == 3
        assert runner.invoke(cli, ["export", "1", str(existing)]).exit_code != 0
        assert existing.read_text() == "original"

    def test_failed_fetch_is_not_a_successful_backup(self, runner, patch_backend, tmp_path):
        patch_backend.get_route.side_effect = [RuntimeError("lost"), [], _make_points(3)]
        result = runner.invoke(cli, ["export", "--all", "--dir", str(tmp_path)])
        assert result.exit_code != 0
        assert "2 of 3" in result.output
        assert len(list(tmp_path.glob("*.gpx"))) == 1
        patch_backend.get_route.side_effect = RuntimeError("lost")
        assert runner.invoke(cli, ["export", "1"]).exit_code != 0

    def test_export_single_creates_file(self, runner, patch_backend, tmp_path):
        out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["--backend", "sds", "export", "1", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        assert "<gpx" in out.read_text()

    def test_export_single_default_filename(self, runner, patch_backend, tmp_path):
        with runner.isolated_filesystem(temp_dir=tmp_path):
            result = runner.invoke(cli, ["--backend", "sds", "export", "1"])
        assert result.exit_code == 0

    def test_export_all_creates_files(self, runner, patch_backend, tmp_path):
        out_dir = tmp_path / "exports"
        result = runner.invoke(cli, ["--backend", "sds", "export", "--all", "--dir", str(out_dir)])
        assert result.exit_code == 0
        gpx_files = list(out_dir.glob("*.gpx"))
        assert len(gpx_files) == 3

    def test_export_all_empty_watch(self, runner, tmp_path):
        backend = _make_mock_backend(route_ids=[])
        backend.list_routes.return_value = []
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "export", "--all", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "No routes" in result.output

    def test_export_uses_route_name(self, runner, patch_backend, tmp_path):
        out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["--backend", "sds", "export", "1", str(out)])
        assert result.exit_code == 0
        assert "Route 1" in result.output

    def test_export_no_args_shows_error(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "export"])
        assert result.exit_code != 0
        assert "ROUTE_ID" in result.output or "--all" in result.output

    def test_closes_backend(self, runner, patch_backend, tmp_path):
        runner.invoke(cli, ["--backend", "sds", "export", "1", str(tmp_path / "out.gpx")])
        patch_backend.close.assert_called_once()


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

class TestDelete:
    @pytest.mark.parametrize("args", [["1", "--all"], ["--all", "1"], ["0"], ["invalid"]])
    def test_bad_delete_never_connects(self, args, runner, patch_backend):
        result = runner.invoke(cli, ["delete", *args])
        assert result.exit_code == 2
        patch_backend.connect.assert_not_called()

    def test_delete_single(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "delete", "1"])
        assert result.exit_code == 0
        patch_backend.delete_route.assert_called_once_with(1)

    def test_delete_all(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "delete", "--all"])
        assert result.exit_code == 0
        patch_backend.delete_all_routes.assert_called_once()
        assert "Deleted all 3 routes" in result.output

    def test_delete_all_empty_watch(self, runner):
        backend = _make_mock_backend(route_ids=[])
        backend.list_routes.return_value = []
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "delete", "--all"])
        assert result.exit_code == 0
        assert "No routes" in result.output

    def test_delete_failure_shows_error(self, runner):
        backend = _make_mock_backend()
        backend.delete_route.side_effect = RuntimeError("not found")
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "delete", "99"])
        assert result.exit_code != 0
        assert "Error" in result.output

    def test_delete_no_args_shows_error(self, runner, patch_backend):
        result = runner.invoke(cli, ["--backend", "sds", "delete"])
        assert result.exit_code != 0

    def test_closes_backend(self, runner, patch_backend):
        runner.invoke(cli, ["--backend", "sds", "delete", "1"])
        patch_backend.close.assert_called_once()


# ---------------------------------------------------------------------------
# sync-gps
# ---------------------------------------------------------------------------

class TestSyncGps:
    def test_usb_open_failure_reports_error_before_download(self, runner):
        pytest.importorskip("hid")
        with patch("ambit_gpx.ambit_usb.hid.device") as device, \
             patch("ambit_gpx.gps_orbit.load_gps_orbit_data") as download:
            device.return_value.open.side_effect = OSError("open failed")
            result = runner.invoke(cli, ["--backend", "usb", "sync-gps"])

        assert result.exit_code == 1
        assert "Error: Could not open the watch over USB (open failed)" in result.output
        assert "Moveslink2" in result.output
        download.assert_not_called()

    def test_sync_gps_updated_message(self, runner, patch_backend):
        patch_backend.sync_gps.return_value = {"status": "updated", "bytes": 71426}
        result = runner.invoke(cli, ["--backend", "sds", "sync-gps"])
        assert result.exit_code == 0
        assert "GPS data updated" in result.output
        patch_backend.sync_gps.assert_called_once_with(source=None, force=False)

    def test_sync_gps_up_to_date_message(self, runner, patch_backend):
        patch_backend.sync_gps.return_value = {"status": "up_to_date"}
        result = runner.invoke(cli, ["--backend", "sds", "sync-gps"])
        assert result.exit_code == 0
        assert "already up to date" in result.output

    def test_sync_gps_started_message(self, runner, patch_backend):
        patch_backend.sync_gps.return_value = {"status": "started"}
        result = runner.invoke(cli, ["--backend", "sds", "sync-gps"])
        assert result.exit_code == 0
        assert "started via SuuntoLink" in result.output

    def test_sync_gps_passes_file_and_force(self, runner, patch_backend, tmp_path):
        source = tmp_path / "gps.bin"
        source.write_bytes(b"x")
        patch_backend.sync_gps.return_value = {"status": "updated"}
        result = runner.invoke(cli, ["--backend", "sds", "sync-gps", "--file", str(source), "--force"])
        assert result.exit_code == 0
        patch_backend.sync_gps.assert_called_once_with(source=str(source), force=True)

    def test_sync_gps_failure_exits_nonzero(self, runner):
        backend = _make_mock_backend()
        backend.sync_gps.side_effect = RuntimeError("failed")
        with patch("ambit_gpx.cli._create_backend", return_value=backend):
            result = runner.invoke(cli, ["--backend", "sds", "sync-gps"])
        assert result.exit_code != 0
        assert "Error: failed" in result.output
        backend.close.assert_called_once()
