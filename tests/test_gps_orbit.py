from unittest.mock import MagicMock, patch

import pytest

from ambit_gpx.gps_orbit import GPS_ORBIT_MIN_SIZE, header_from_orbit_data, load_gps_orbit_data


def test_header_from_orbit_data_swaps_expected_bytes():
    data = bytes(range(32))
    assert header_from_orbit_data(data) == bytes([7, 6, 8, 9, 13, 12, 11, 10])


def test_header_from_short_data_raises():
    with pytest.raises(RuntimeError, match="too short"):
        header_from_orbit_data(b"short")


def test_load_gps_orbit_data_from_file(tmp_path):
    source = tmp_path / "gps.bin"
    payload = b"x" * GPS_ORBIT_MIN_SIZE
    source.write_bytes(payload)
    assert load_gps_orbit_data(str(source)) == payload


def test_load_gps_orbit_data_rejects_short_file(tmp_path):
    source = tmp_path / "gps.bin"
    source.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="too short"):
        load_gps_orbit_data(str(source))


def test_load_gps_orbit_data_downloads_when_no_source():
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b"x" * GPS_ORBIT_MIN_SIZE
    response.__exit__.return_value = False
    with patch("urllib.request.urlopen", return_value=response):
        data = load_gps_orbit_data()
    assert len(data) == GPS_ORBIT_MIN_SIZE


def test_load_gps_orbit_data_falls_back_to_curl():
    completed = MagicMock(stdout=b"x" * GPS_ORBIT_MIN_SIZE)
    with patch("urllib.request.urlopen", side_effect=OSError("ssl")), \
         patch("subprocess.run", return_value=completed) as run:
        data = load_gps_orbit_data()
    assert len(data) == GPS_ORBIT_MIN_SIZE
    assert run.call_args[0][0][0] == "curl"


def test_load_gps_orbit_data_download_failure_is_runtime_error():
    with patch("urllib.request.urlopen", side_effect=OSError("ssl")), \
         patch("subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(RuntimeError, match="Failed to download"):
            load_gps_orbit_data()
