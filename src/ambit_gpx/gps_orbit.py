"""
Assisted GPS / SGEE orbit data helpers.

The Ambit legacy GPS orbit endpoint still serves the binary used by the watch
to speed up satellite acquisition.
"""

from __future__ import annotations

import os
import struct
import subprocess
import urllib.error
import urllib.request
from datetime import date

GPS_ORBIT_URL = "https://devices.suunto-operations.com/devices/gpsorbit/binary"
GPS_ORBIT_MIN_SIZE = 30_000
GPS_ORBIT_MAX_SIZE = 140_000 - 4  # Ambit3 Peak area minus the PMEM length


def load_gps_orbit_data(source: str | None = None, timeout: int = 30) -> bytes:
    """Load GPS orbit data from a local file or Suunto's legacy endpoint."""
    if source:
        with open(os.path.expanduser(source), "rb") as f:
            data = f.read(GPS_ORBIT_MAX_SIZE + 1)
    else:
        req = urllib.request.Request(
            GPS_ORBIT_URL,
            headers={"User-Agent": "ambit-gpx"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(GPS_ORBIT_MAX_SIZE + 1)
        except (OSError, urllib.error.URLError) as e:
            data = _download_with_curl(timeout, e)

    validate_orbit_data(data)
    return data


def validate_orbit_data(data: bytes) -> None:
    """Accept only the legacy GPS format observed on the Ambit3 Peak."""
    if len(data) < GPS_ORBIT_MIN_SIZE:
        raise RuntimeError(
            f"GPS orbit data is too short ({len(data)} bytes, expected at least {GPS_ORBIT_MIN_SIZE})"
        )
    if len(data) > GPS_ORBIT_MAX_SIZE:
        raise RuntimeError("GPS orbit data exceeds the watch's GPS area")
    # The 122-byte header contains the sizes of the 42 orbit blocks.
    sizes = struct.unpack_from(">42H", data, 34)
    if (not data.startswith(bytes.fromhex("62123709")) or not all(sizes)
            or 122 + sum(sizes) != len(data)):
        raise RuntimeError("Invalid or incomplete GPS orbit binary")
    orbit_time(header_from_orbit_data(data))


def orbit_time(header: bytes) -> tuple[date, int]:
    year, month, day, seconds = struct.unpack("<HBBI", header)
    try:
        when = date(year, month, day)
    except ValueError as exc:
        raise RuntimeError("Invalid GPS orbit date") from exc
    if year < 2000 or seconds >= 86400:
        raise RuntimeError("Invalid GPS orbit timestamp")
    return when, seconds


def header_from_orbit_data(data: bytes) -> bytes:
    """Return the 8-byte freshness header encoded in a GPS orbit binary."""
    if len(data) < 14:
        raise RuntimeError("GPS orbit data is too short to contain a header")
    return bytes([data[7], data[6], data[8], data[9], data[13], data[12], data[11], data[10]])


def _download_with_curl(timeout: int, original_error: Exception) -> bytes:
    """Fallback for macOS Python installs with an incomplete certificate store."""
    try:
        result = subprocess.run(
            ["curl", "-fsSL", "--max-time", str(timeout),
             "--max-filesize", str(GPS_ORBIT_MAX_SIZE), GPS_ORBIT_URL],
            capture_output=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as curl_error:
        raise RuntimeError(f"Failed to download GPS orbit data: {original_error}") from curl_error
    return result.stdout
