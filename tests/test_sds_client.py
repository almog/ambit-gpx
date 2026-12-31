"""
Tests for sds_client.py

The WebSocket connection and OS socket calls are mocked — no live watch
or SDSApplicationServer required.
"""

import json
import socket
from unittest.mock import MagicMock, call, patch

import pytest

from ambit_gpx.sds_client import PORT_RANGE, REQUEST_TIMEOUT, SDSClient, connect, find_port


SERIAL = "ABC123456"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_ws(responses):
    """
    Return a mock WebSocket whose recv() yields each item in `responses`
    in order. Each item should be a dict; it will be JSON-encoded.
    """
    ws = MagicMock()
    ws.recv.side_effect = [json.dumps(r) for r in responses]
    return ws


# ---------------------------------------------------------------------------
# find_port
# ---------------------------------------------------------------------------

class TestFindPort:
    def test_returns_none_when_nothing_listening(self):
        with patch("socket.create_connection", side_effect=OSError):
            assert find_port() is None

    def test_returns_first_open_port(self):
        def fake_connect(addr, timeout):
            if addr[1] == 9703:
                return MagicMock(__enter__=lambda s: s, __exit__=MagicMock(return_value=False))
            raise OSError

        with patch("socket.create_connection", side_effect=fake_connect):
            assert find_port() == 9703

    def test_scans_full_port_range(self):
        attempted = []

        def fake_connect(addr, timeout):
            attempted.append(addr[1])
            raise OSError

        with patch("socket.create_connection", side_effect=fake_connect):
            find_port()

        assert attempted == list(PORT_RANGE)


# ---------------------------------------------------------------------------
# SDSClient._send
# ---------------------------------------------------------------------------

class TestSdsClientSend:
    def test_events_do_not_extend_deadline(self):
        ws = make_ws([{"Uri": "event"}, {"Uri": "event"}])
        client = self._client(ws)
        with patch("time.monotonic", side_effect=[0, 1, REQUEST_TIMEOUT]):
            with pytest.raises(RuntimeError, match="timed out"):
                client.get_devices()
        ws.recv.assert_called_once()
        ws.settimeout.assert_called_with(REQUEST_TIMEOUT - 1)

    def test_unresponsive_sds_is_reported(self):
        ws = make_ws([])
        ws.recv.side_effect = TimeoutError("timed out")
        with pytest.raises(RuntimeError, match="SDS request failed"):
            self._client(ws).get_devices()

    def _client(self, ws):
        with patch("websocket.create_connection", return_value=ws):
            return SDSClient(9701)

    def test_assigns_request_id(self):
        ws = make_ws([{"RequestId": 256, "Status": 200}])
        client = self._client(ws)
        client._send({"Type": "Request", "Method": "GET", "Uri": "suunto://test", "Body": ""})
        sent = json.loads(ws.send.call_args[0][0])
        assert sent["RequestId"] == 256  # starts at 255, increments to 256

    def test_increments_request_id_each_call(self):
        ws = make_ws([
            {"RequestId": 256, "Status": 200},
            {"RequestId": 257, "Status": 200},
        ])
        client = self._client(ws)
        client._send({"Type": "Request", "Method": "GET", "Uri": "u1", "Body": ""})
        client._send({"Type": "Request", "Method": "GET", "Uri": "u2", "Body": ""})
        ids = [json.loads(c[0][0])["RequestId"] for c in ws.send.call_args_list]
        assert ids == [256, 257]

    def test_returns_matching_response(self):
        ws = make_ws([{"RequestId": 256, "Status": 200, "Body": {"ok": True}}])
        client = self._client(ws)
        resp = client._send({"Type": "Request", "Method": "GET", "Uri": "u", "Body": ""})
        assert resp["Status"] == 200
        assert resp["Body"] == {"ok": True}

    def test_skips_event_frames(self):
        # Two event frames (no RequestId) before the real response
        ws = make_ws([
            {"Uri": "suunto://SDS/EventListener/1", "Body": {}},
            {"Uri": "suunto://SDS/EventListener/2", "Body": {}},
            {"RequestId": 256, "Status": 200, "Body": "final"},
        ])
        client = self._client(ws)
        resp = client._send({"Type": "Request", "Method": "GET", "Uri": "u", "Body": ""})
        assert resp["Body"] == "final"

    def test_message_serialised_as_json(self):
        ws = make_ws([{"RequestId": 256, "Status": 200}])
        client = self._client(ws)
        client._send({"Type": "Request", "Method": "GET", "Uri": "u", "Body": {"x": 1}})
        raw = ws.send.call_args[0][0]
        parsed = json.loads(raw)
        assert parsed["Body"] == {"x": 1}


# ---------------------------------------------------------------------------
# SDSClient API methods — URI and method correctness
# ---------------------------------------------------------------------------

class TestSdsClientMethods:
    @pytest.fixture
    def client(self):
        """A client whose _send is mocked to return a 200 OK response."""
        with patch("websocket.create_connection"):
            c = SDSClient(9701)
        c._send = MagicMock(return_value={"Status": 200, "Body": {}})
        return c

    def test_get_devices_uri(self, client):
        client.get_devices()
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "GET"
        assert msg["Uri"] == "suunto://SDS/ConnectedDevices"

    def test_get_sgee_uri_and_body(self, client):
        with patch("ambit_gpx.sds_client._load_suuntolink_config", return_value={
            "appKey": "app",
            "serverUrl": "https://server.example",
        }):
            client.get_sgee(SERIAL, forced=True)
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "GET"
        assert msg["Uri"] == "suunto://SDS/SGEE/Version"
        assert msg["Body"]["Serial"] == SERIAL
        assert msg["Body"]["Forced"] is True
        assert msg["Body"]["AppKey"] == "app"
        assert msg["Body"]["ServerUri"] == "https://server.example"

    def test_post_sgee_uri_and_body(self, client):
        client.post_sgee(SERIAL, "gps.bin", "glonass.bin")
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "POST"
        assert msg["Uri"] == "suunto://SDS/SGEE"
        assert msg["Body"] == {
            "Serial": SERIAL,
            "GPSSGEEFileURI": "gps.bin",
            "GlonassSGEEFileURI": "glonass.bin",
        }

    def test_get_route_list_uri(self, client):
        client.get_route_list(SERIAL)
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "GET"
        assert msg["Uri"] == f"suunto://{SERIAL}/Settings/Navigation/RouteList"

    def test_get_route_uri(self, client):
        client.get_route(SERIAL, 5)
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "GET"
        assert msg["Uri"] == f"suunto://SDS/Routes/{SERIAL}/5"

    def test_put_route_uri_and_method(self, client):
        payload = {"Header": {}, "Data": {}}
        client.put_route(SERIAL, payload)
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "PUT"
        assert msg["Uri"] == f"suunto://SDS/Routes/{SERIAL}"
        assert msg["Body"] is payload

    def test_post_routes_uri_and_method(self, client):
        routes = [{"Header": {}, "Data": {}}]
        client.post_routes(SERIAL, routes)
        msg = client._send.call_args[0][0]
        assert msg["Method"] == "POST"
        assert msg["Uri"] == f"suunto://SDS/Routes/{SERIAL}"
        assert msg["Body"] is routes

    def test_post_routes_sends_array(self, client):
        routes = [{"Header": {"Id": 1}}, {"Header": {"Id": 2}}]
        client.post_routes(SERIAL, routes)
        msg = client._send.call_args[0][0]
        assert isinstance(msg["Body"], list)
        assert len(msg["Body"]) == 2

    def test_close_calls_ws_close(self):
        mock_ws = MagicMock()
        with patch("websocket.create_connection", return_value=mock_ws):
            c = SDSClient(9701)
        c.close()
        mock_ws.close.assert_called_once()

    def test_context_manager_closes_on_exit(self):
        mock_ws = MagicMock()
        with patch("websocket.create_connection", return_value=mock_ws):
            with SDSClient(9701):
                pass
        mock_ws.close.assert_called_once()


# ---------------------------------------------------------------------------
# connect()
# ---------------------------------------------------------------------------

class TestConnect:
    def test_returns_client_when_port_found(self):
        with patch("ambit_gpx.sds_client.find_port", return_value=9701), \
             patch("websocket.create_connection") as mock_ws:
            client, port = connect(auto_start=False)
        assert port == 9701
        mock_ws.assert_called_once_with("ws://localhost:9701", timeout=REQUEST_TIMEOUT)

    def test_raises_when_not_running_and_auto_start_false(self):
        with patch("ambit_gpx.sds_client.find_port", return_value=None):
            with pytest.raises(RuntimeError, match="not running"):
                connect(auto_start=False)

    def test_starts_sds_when_not_found_and_auto_start_true(self):
        with patch("ambit_gpx.sds_client.find_port", return_value=None), \
             patch("ambit_gpx.sds_client.start_sds", return_value=(9701, MagicMock())) as mock_start, \
             patch("websocket.create_connection"):
            connect(auto_start=True)
        mock_start.assert_called_once()

    def test_does_not_start_sds_when_already_running(self):
        with patch("ambit_gpx.sds_client.find_port", return_value=9701), \
             patch("ambit_gpx.sds_client.start_sds") as mock_start, \
             patch("websocket.create_connection"):
            connect(auto_start=True)
        mock_start.assert_not_called()
