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


def fake_usb():
    u = usb.AmbitUSB()
    u._drain_stale_packets = Mock()
    u._hid_reconnect = Mock()
    u.send_command = Mock(side_effect=lambda cmd, *args: (cmd, 10, b""))
    return u


@pytest.mark.parametrize("failed", [usb.CMD_WRITE_START, usb.CMD_DATA_WRITE, usb.CMD_DATA_TAIL])
@pytest.mark.parametrize("status", [None, 258])
def test_route_write_requires_every_ack(failed, status):
    u = fake_usb()
    u.send_command.side_effect = lambda cmd, *args: (cmd, status if failed == cmd else 10, b"")
    with pytest.raises(RuntimeError, match="failed"):
        u.write_flash(10, b"abc")
    assert u.send_command.call_args.args[0] == failed


def test_route_write_requires_readback():
    u = fake_usb()
    u.read_flash = Mock(return_value=b"xyz")
    with pytest.raises(RuntimeError, match="verification"):
        u.write_flash(10, b"abc")


def test_flash_read_retries_a_lost_frame_only_up_to_limit():
    u = fake_usb()
    data = bytes.fromhex("0a00000002000000abcd")
    u.send_command.side_effect = [RuntimeError("lost frame"), (usb.CMD_LOG_READ, 10, data)]
    assert u.read_flash(10, 2) == bytes.fromhex("abcd")
    u.send_command.reset_mock()
    u.send_command.side_effect = RuntimeError("still failing")
    with pytest.raises(RuntimeError, match="still failing"):
        u.read_flash(10, 2)
    assert u.send_command.call_count == 3


def test_packet_checksum_reference():
    assert usb.crc16_ccitt_false(b"123456789") == 0x29B1


def test_failed_poi_initialization_prevents_delete():
    u = fake_usb()
    with pytest.raises(RuntimeError, match="count"):
        u.poi_write([])
    assert usb.CMD_NAV_MEMORY_DELETE not in [c.args[0] for c in u.send_command.call_args_list]


def test_poi_finalize_rejection_is_an_error():
    u = fake_usb()
    u.poi_read = Mock(return_value=[])
    u.send_command.side_effect = lambda cmd, *args: (cmd, 258 if cmd == usb.CMD_POI_FINALIZE else 10, b"")
    with pytest.raises(RuntimeError, match="1201"):
        u.poi_write([Poi("One", 1, 1)])


@pytest.mark.parametrize("name", ["x" * 16, "caf\u00e9", "a\0b"])
def test_reject_lossy_poi_names_before_delete(name):
    u = fake_usb()
    with pytest.raises(RuntimeError, match="ASCII"):
        u.poi_write([Poi("Valid", 1, 2), Poi(name, 2, 3)])
    u.send_command.assert_not_called()
