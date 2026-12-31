from unittest.mock import Mock, patch

import pytest

from ambit_gpx import ambit_usb as usb
from ambit_gpx.backend_usb import USBBackend
from ambit_gpx.poi_format import Poi, decode_poi_payload, encode_poi_payload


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


def receive(packets):
    u = usb.AmbitUSB()
    u._dev = Mock()
    u._dev.write.return_value = 65
    u._dev.read.side_effect = packets
    return u.send_command(usb.CMD_POI_READ)


def test_match_sequence_not_just_command():
    old = usb._build_packets(usb.CMD_POI_READ, seq=65535, send_recv=10)
    new = usb._build_packets(usb.CMD_POI_READ, send_recv=258)
    assert receive(old + new)[1] == 258
    with pytest.raises(RuntimeError, match="matching"):
        receive(old * 8)


def test_validate_all_multipart_frames():
    data = bytes(range(180))
    packets = usb._build_packets(usb.CMD_POI_READ, data, send_recv=10)
    assert receive(packets)[2] == data
    corrupt = bytearray(packets[1])
    corrupt[10] ^= 1
    for bad in ([b""], [packets[0], b""], [packets[0], corrupt],
                [packets[0], packets[2]], [packets[0][:12]]):
        with pytest.raises(RuntimeError):
            receive(bad)


def test_incomplete_poi_never_gets_invented_coordinates():
    raw = encode_poi_payload([Poi("A", 1, 2), Poi("B", 3, 4)])
    assert [p.name for p in decode_poi_payload(raw)] == ["A", "B"]
    for size in range(len(raw)):
        with pytest.raises(RuntimeError):
            decode_poi_payload(raw[:size])
