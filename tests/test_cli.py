"""
Tests for cli.py

All SDS network calls and the local cache file are mocked — no watch or
filesystem side-effects beyond pytest's tmp_path.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ambit_gpx.cli import CACHE_PATH, cli


SERIAL = "ABC123456"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def mock_client():
    """A pre-configured mock SDSClient."""
    client = MagicMock()
    client.get_devices.return_value = {
        "Status": 200,
        "Body": {"Devices": [SERIAL]},
    }
    client.get_route_list.return_value = {
        "Status": 200,
        "Body": {"Content": {"ids": [1, 2, 3]}},
    }
    client.get_route.return_value = {
        "Status": 200,
        "Body": {"RoutePoints": _make_points(3)},
    }
    client.put_route.return_value = {"Status": 200}
    client.post_routes.return_value = {"Status": 200}
    return client


@pytest.fixture
def patch_connect(mock_client):
    """Patch cli.connect to return mock_client without touching the network."""
    with patch("ambit_gpx.cli.connect", return_value=(mock_client, 9701)):
        yield mock_client


@pytest.fixture
def patch_cache(tmp_path, monkeypatch):
    """Redirect the cache file to a temp directory."""
    cache_file = tmp_path / "routes.json"
    monkeypatch.setattr("ambit_gpx.cli.CACHE_PATH", str(cache_file))
    return cache_file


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
    def test_shows_header(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0
        assert "ID" in result.output
        assert "Points" in result.output

    def test_shows_route_ids(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["list"])
        assert "1" in result.output
        assert "2" in result.output
        assert "3" in result.output

    def test_empty_watch(self, runner, patch_connect, patch_cache):
        patch_connect.get_route_list.return_value = {
            "Status": 200,
            "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0
        assert "No routes" in result.output

    def test_shows_cached_name(self, runner, patch_connect, patch_cache):
        patch_cache.write_text(json.dumps({SERIAL: {"1": "Mont Blanc"}}))
        result = runner.invoke(cli, ["list"])
        assert "Mont Blanc" in result.output

    def test_no_watch_connected(self, runner):
        with patch("ambit_gpx.cli.connect", return_value=(MagicMock(
            get_devices=MagicMock(return_value={
                "Status": 200,
                "Body": {"Devices": []},
            })
        ), 9701)):
            result = runner.invoke(cli, ["list"])
        assert result.exit_code != 0
        assert "no watch connected" in result.output.lower()

    def test_route_list_api_error(self, runner, patch_connect, patch_cache):
        patch_connect.get_route_list.return_value = {"Status": 500}
        result = runner.invoke(cli, ["list"])
        assert result.exit_code != 0

    def test_closes_client_on_success(self, runner, patch_connect, patch_cache):
        runner.invoke(cli, ["list"])
        patch_connect.close.assert_called_once()

    def test_closes_client_on_error(self, runner, patch_connect, patch_cache):
        patch_connect.get_route_list.return_value = {"Status": 500}
        runner.invoke(cli, ["list"])
        patch_connect.close.assert_called_once()


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

class TestImport:
    def test_successful_import(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx("Trail"))
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["import", str(gpx)])
        assert result.exit_code == 0
        assert "uploaded" in result.output

    def test_name_defaults_to_filename_stem(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "my_trail.gpx"
        # GPX with no track name — forces fallback to filename stem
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
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["import", str(gpx)])
        assert "my_trail" in result.output

    def test_name_override_flag(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["import", str(gpx), "--name", "Custom Name"])
        assert "Custom Name" in result.output

    def test_auto_assigns_lowest_available_id(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": [1, 2, 4]}},
        }
        runner.invoke(cli, ["import", str(gpx)])
        payload = patch_connect.put_route.call_args[0][1]
        assert payload["Header"]["Id"] == 3  # lowest not in {1,2,4}

    def test_saves_name_to_cache(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx("My Route"))
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        runner.invoke(cli, ["import", str(gpx)])
        cache = json.loads(patch_cache.read_text())
        assert any("My Route" in v for v in cache.get(SERIAL, {}).values())

    def test_shows_simplification_message(self, runner, patch_connect, patch_cache, tmp_path):
        from ambit_gpx.gpx_convert import MAX_POINTS
        pts = [(i * 0.001, i * 0.001, 100.0) for i in range(MAX_POINTS + 200)]
        gpx = tmp_path / "big.gpx"
        gpx.write_text(_make_gpx(points=pts))
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["import", str(gpx)])
        assert result.exit_code == 0
        assert f"{MAX_POINTS + 200} points" in result.output
        assert "Simplified to" in result.output

    def test_rejects_when_50_routes_present(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": list(range(1, 51))}},
        }
        result = runner.invoke(cli, ["import", str(gpx)])
        assert result.exit_code != 0
        assert "50" in result.output

    def test_upload_api_failure_exits_nonzero(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        patch_connect.put_route.return_value = {"Status": 400, "Body": "Error"}
        result = runner.invoke(cli, ["import", str(gpx)])
        assert result.exit_code != 0

    def test_does_not_save_cache_on_upload_failure(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        patch_connect.put_route.return_value = {"Status": 400}
        runner.invoke(cli, ["import", str(gpx)])
        assert not patch_cache.exists()

    def test_closes_client(self, runner, patch_connect, patch_cache, tmp_path):
        gpx = tmp_path / "trail.gpx"
        gpx.write_text(_make_gpx())
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        runner.invoke(cli, ["import", str(gpx)])
        patch_connect.close.assert_called_once()


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

class TestExport:
    def test_export_single_creates_file(self, runner, patch_connect, tmp_path):
        out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["export", "1", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        assert "<gpx" in out.read_text()

    def test_export_single_default_filename(self, runner, patch_connect, tmp_path):
        with runner.isolated_filesystem(temp_dir=tmp_path):
            result = runner.invoke(cli, ["export", "1"])
        assert result.exit_code == 0

    def test_export_all_creates_files(self, runner, patch_connect, tmp_path):
        out_dir = tmp_path / "exports"
        result = runner.invoke(cli, ["export", "--all", "--dir", str(out_dir)])
        assert result.exit_code == 0
        gpx_files = list(out_dir.glob("*.gpx"))
        assert len(gpx_files) == 3  # three routes in mock

    def test_export_all_empty_watch(self, runner, patch_connect, tmp_path):
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["export", "--all", "--dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "No routes" in result.output

    def test_export_uses_cached_name(self, runner, patch_connect, patch_cache, tmp_path):
        patch_cache.write_text(json.dumps({SERIAL: {"1": "Mont Blanc"}}))
        out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["export", "1", str(out)])
        assert result.exit_code == 0
        assert "Mont Blanc" in result.output

    def test_export_falls_back_to_generic_name(self, runner, patch_connect, patch_cache, tmp_path):
        # No cache entry — should use route_<id>
        out = tmp_path / "out.gpx"
        result = runner.invoke(cli, ["export", "1", str(out)])
        assert result.exit_code == 0
        assert "route_1" in result.output

    def test_export_no_args_shows_error(self, runner, patch_connect):
        result = runner.invoke(cli, ["export"])
        assert result.exit_code != 0
        assert "ROUTE_ID" in result.output or "--all" in result.output

    def test_export_api_error_continues(self, runner, patch_connect, tmp_path):
        patch_connect.get_route.return_value = {"Status": 404}
        result = runner.invoke(cli, ["export", "99", str(tmp_path / "out.gpx")])
        # Should not crash — just report the error
        assert "Error" in result.output or result.exit_code == 0

    def test_closes_client(self, runner, patch_connect, tmp_path):
        runner.invoke(cli, ["export", "1", str(tmp_path / "out.gpx")])
        patch_connect.close.assert_called_once()


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

class TestDelete:
    def test_delete_single_calls_post_routes(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["delete", "1"])
        assert result.exit_code == 0
        patch_connect.post_routes.assert_called_once()

    def test_delete_posts_remaining_routes(self, runner, patch_connect, patch_cache):
        # Watch has routes 1, 2, 3 — delete 1 — should POST [2, 3]
        runner.invoke(cli, ["delete", "1"])
        posted = patch_connect.post_routes.call_args[0][1]
        posted_ids = [r["Header"]["Id"] for r in posted]
        assert 1 not in posted_ids
        assert 2 in posted_ids
        assert 3 in posted_ids

    def test_delete_all(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["delete", "--all"])
        assert result.exit_code == 0
        patch_connect.post_routes.assert_called_once()
        # Should POST an empty array (delete everything at once)
        posted = patch_connect.post_routes.call_args[0][1]
        assert posted == []
        assert "Deleted all 3 routes" in result.output

    def test_delete_all_empty_watch(self, runner, patch_connect, patch_cache):
        patch_connect.get_route_list.return_value = {
            "Status": 200, "Body": {"Content": {"ids": []}},
        }
        result = runner.invoke(cli, ["delete", "--all"])
        assert result.exit_code == 0
        assert "No routes" in result.output
        patch_connect.post_routes.assert_not_called()

    def test_delete_all_clears_cache(self, runner, patch_connect, patch_cache):
        patch_cache.write_text(json.dumps({SERIAL: {"1": "A", "2": "B", "3": "C"}}))
        runner.invoke(cli, ["delete", "--all"])
        cache = json.loads(patch_cache.read_text())
        assert SERIAL not in cache

    def test_delete_nonexistent_route_exits_nonzero(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["delete", "99"])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_delete_no_args_shows_error(self, runner, patch_connect, patch_cache):
        result = runner.invoke(cli, ["delete"])
        assert result.exit_code != 0

    def test_delete_removes_from_cache(self, runner, patch_connect, patch_cache):
        patch_cache.write_text(json.dumps({SERIAL: {"1": "Mont Blanc", "2": "Tour"}}))
        runner.invoke(cli, ["delete", "1"])
        cache = json.loads(patch_cache.read_text())
        assert "1" not in cache.get(SERIAL, {})
        assert "2" in cache.get(SERIAL, {})

    def test_delete_uses_cached_names_for_kept_routes(self, runner, patch_connect, patch_cache):
        patch_cache.write_text(json.dumps({SERIAL: {"2": "Tour du Queyras", "3": "GR20"}}))
        runner.invoke(cli, ["delete", "1"])
        posted = patch_connect.post_routes.call_args[0][1]
        names = {r["Header"]["Id"]: r["Header"]["Name"] for r in posted}
        assert names[2] == "Tour du Queyras"
        assert names[3] == "GR20"

    def test_delete_uses_generic_name_for_uncached_routes(self, runner, patch_connect, patch_cache):
        # No cache — kept routes should get "Route {id}" names
        runner.invoke(cli, ["delete", "1"])
        posted = patch_connect.post_routes.call_args[0][1]
        for route in posted:
            rid = route["Header"]["Id"]
            assert route["Header"]["Name"] == f"Route {rid}"

    def test_delete_post_failure_shows_error(self, runner, patch_connect, patch_cache):
        patch_connect.post_routes.return_value = {"Status": 500}
        result = runner.invoke(cli, ["delete", "1"])
        assert "Error" in result.output

    def test_delete_aborts_if_fetch_fails(self, runner, patch_connect, patch_cache):
        patch_connect.get_route.return_value = {"Status": 404}
        result = runner.invoke(cli, ["delete", "1"])
        assert "Error" in result.output
        patch_connect.post_routes.assert_not_called()

    def test_closes_client(self, runner, patch_connect, patch_cache):
        runner.invoke(cli, ["delete", "1"])
        patch_connect.close.assert_called_once()


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

class TestCache:
    def test_load_missing_file_returns_empty(self, monkeypatch, tmp_path):
        monkeypatch.setattr("ambit_gpx.cli.CACHE_PATH", str(tmp_path / "nonexistent.json"))
        from ambit_gpx.cli import _load_cache
        assert _load_cache() == {}

    def test_load_invalid_json_returns_empty(self, monkeypatch, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("not valid json{{{")
        monkeypatch.setattr("ambit_gpx.cli.CACHE_PATH", str(bad))
        from ambit_gpx.cli import _load_cache
        assert _load_cache() == {}

    def test_save_creates_directory(self, monkeypatch, tmp_path):
        nested = tmp_path / "a" / "b" / "routes.json"
        monkeypatch.setattr("ambit_gpx.cli.CACHE_PATH", str(nested))
        from ambit_gpx.cli import _save_cache
        _save_cache({"x": 1})
        assert nested.exists()

    def test_save_and_load_roundtrip(self, monkeypatch, tmp_path):
        cache_file = tmp_path / "routes.json"
        monkeypatch.setattr("ambit_gpx.cli.CACHE_PATH", str(cache_file))
        from ambit_gpx.cli import _load_cache, _save_cache
        data = {SERIAL: {"1": "Mont Blanc", "2": "Tour"}}
        _save_cache(data)
        assert _load_cache() == data
