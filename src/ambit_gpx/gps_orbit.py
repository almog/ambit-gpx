"""
Assisted GPS / SGEE orbit data helpers.

The Ambit legacy GPS orbit endpoint still serves the binary used by the watch
to speed up satellite acquisition.
"""

from __future__ import annotations

import os
import subprocess
import urllib.error
import urllib.request

GPS_ORBIT_URL = "https://devices.suunto-operations.com/devices/gpsorbit/binary"
GPS_ORBIT_MIN_SIZE = 30_000


def load_gps_orbit_data(source: str | None = None, timeout: int = 30) -> bytes:
    """Load GPS orbit data from a local file or Suunto's legacy endpoint."""
    if source:
        with open(os.path.expanduser(source), "rb") as f:
            data = f.read()
    else:
        req = urllib.request.Request(
            GPS_ORBIT_URL,
            headers={"User-Agent": "ambit-gpx"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
        except (OSError, urllib.error.URLError) as e:
            data = _download_with_curl(timeout, e)

    if len(data) < GPS_ORBIT_MIN_SIZE:
        raise RuntimeError(
            f"GPS orbit data is too short ({len(data)} bytes, expected at least {GPS_ORBIT_MIN_SIZE})"
        )
    return data


def header_from_orbit_data(data: bytes) -> bytes:
    """Return the 8-byte freshness header encoded in a GPS orbit binary."""
    if len(data) < 14:
        raise RuntimeError("GPS orbit data is too short to contain a header")
    return bytes([data[7], data[6], data[8], data[9], data[13], data[12], data[11], data[10]])


def _download_with_curl(timeout: int, original_error: Exception) -> bytes:
    """Fallback for macOS Python installs with an incomplete certificate store."""
    try:
        result = subprocess.run(
            ["curl", "-fsSL", "--max-time", str(timeout), GPS_ORBIT_URL],
            capture_output=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as curl_error:
        raise RuntimeError(f"Failed to download GPS orbit data: {original_error}") from curl_error
    return result.stdout
