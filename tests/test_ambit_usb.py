from unittest.mock import Mock, patch

import pytest

from ambit_gpx import ambit_usb as usb
from ambit_gpx.backend_usb import USBBackend


@pytest.mark.parametrize("fail", [None, "init", "map"])
def test_usb_never_manages_sds_and_releases_hid(fail):
    b = USBBackend()
    with patch("subprocess.Popen") as popen, patch.object(usb.hid, "device") as device:
        b._usb.send_command = Mock(return_value=(2, 0 if fail == "init" else 2, bytes(36)))
        b._usb.get_memory_map = Mock(return_value={})
        if fail == "map":
            b._usb.get_memory_map.side_effect = RuntimeError("bad map")
        if fail:
            with pytest.raises(RuntimeError):
                b.connect()
        else:
            b.connect()
            b.close()
        device.return_value.close.assert_called_once()
        popen.assert_not_called()
