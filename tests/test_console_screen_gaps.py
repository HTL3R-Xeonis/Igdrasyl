"""
Gaps found in a review of the consoles and VM screens (the WebSocket bridges of app/ws_bridge.py, app/tcp_bridge.py and
the routes on top of them): a close reason the browser never received, a console that waited minutes to give up, a text
frame that silently ended a console.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pyVmomi import vim
from starlette.websockets import WebSocketDisconnect

from app import ws_bridge
from app.proxy import make_proxy_app


def _screen_vm(app_state):
    vm = MagicMock()
    vm.runtime.powerState = vim.VirtualMachine.PowerState.poweredOn
    ticket = MagicMock()
    ticket.host = "10.20.20.202"
    ticket.port = 443
    ticket.ticket = "fake-ticket"
    vm.AcquireTicket.return_value = ticket
    app_state.esxi_connection.get_vm.return_value = vm


def _redirect_to(port):
    import websockets

    real_connect = websockets.connect

    async def connect(_url, **kwargs):
        kwargs.pop("ssl", None)
        return await real_connect(f"ws://127.0.0.1:{port}", **kwargs)

    return connect


# ---- close reasons ----


def test_a_close_reason_is_cut_to_what_a_close_frame_can_carry():
    assert len(ws_bridge.clip_reason("x" * 500).encode()) == 123
    # never in the middle of a multi-byte character
    clipped = ws_bridge.clip_reason("ä" * 100)
    assert len(clipped.encode()) <= 123
    assert clipped == "ä" * (len(clipped))
    assert ws_bridge.clip_reason(None) == ""


@pytest.mark.parametrize(
    ("code", "reason", "expected"),
    [
        (1008, "VM 'PC4' must be powered on", (1008, "VM 'PC4' must be powered on")),
        (1011, "x", (1011, "x")),
        (4001, "app code", (4001, "app code")),
        (1000, "", (1000, "")),
        (None, None, (1000, "")),
        (1005, "", (1000, "")),
        # the upstream vanished: 1006 cannot be sent on - the browser must still learn it was not a clean end
        (1006, "", (1011, "the connection to the upstream was lost")),
        (1015, "", (1011, "the connection to the upstream was lost")),
        (1004, "", (1011, "the upstream closed the connection with an unusable code")),
    ],
)
def test_the_close_the_browser_gets_follows_the_upstreams(code, reason, expected):
    assert ws_bridge._forwardable_close(code, reason) == expected


def test_a_refusal_of_the_backend_reaches_the_browser_through_the_gateway(
    fake_ws_server,
):
    """
    The backend accepts a VM-screen socket and then closes it with 1008 "must be powered on". The gateway's bridge used to
    answer the browser with a plain 1000 and no text, so in gateway mode the viewer retried for two minutes and then said
    "the connection closed (code 1000)" instead of stopping at once with the reason.
    """

    async def refuse(websocket) -> None:
        await websocket.close(1008, "VM 'PC4' must be powered on for a screen")

    port = fake_ws_server(refuse)
    app = FastAPI()
    app.mount("/", make_proxy_app(lambda scope: ("127.0.0.1", port)))
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/vm-screen/PC4") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1008
    assert exc_info.value.reason == "VM 'PC4' must be powered on for a screen"


def test_a_gateway_that_cannot_reach_the_backend_says_so_instead_of_a_blank_403():
    """Closing before the accept is an HTTP 403 handshake failure: the browser reports 1006 and no text at all."""
    app = FastAPI()
    app.mount("/", make_proxy_app(lambda scope: ("127.0.0.1", 1)))
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/console/R1", subprotocols=["binary"]) as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1011
    assert exc_info.value.reason.startswith("the backend did not take the connection")


def test_the_screen_refuses_with_a_reason_when_esxi_cannot_be_asked(client, app_state):
    app_state.esxi_connection.get_vm.side_effect = RuntimeError("session expired " * 30)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/vm-screen/VM1") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1011
    assert exc_info.value.reason.startswith("couldn't read the VM from ESXi")
    assert len(exc_info.value.reason.encode()) <= 123


def test_a_long_upstream_error_still_closes_the_screen_with_its_reason(
    client, app_state
):
    _screen_vm(app_state)
    with (
        patch(
            "app.vm_screen.websockets.connect",
            new=AsyncMock(side_effect=OSError("connection refused " * 20)),
        ),
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        with client.websocket_connect("/ws/vm-screen/VM1") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1011
    assert exc_info.value.reason.startswith("couldn't reach WebMKS console")
    assert len(exc_info.value.reason.encode()) <= 123


def test_a_screen_whose_upstream_vanishes_is_not_closed_as_a_clean_end(
    client, app_state, fake_ws_server
):
    async def drop(websocket) -> None:
        await websocket.send(b"RFB 003.008\n")
        websocket.transport.abort()  # no close frame at all

    port = fake_ws_server(drop)
    _screen_vm(app_state)
    with patch("app.vm_screen.websockets.connect", new=_redirect_to(port)):
        with client.websocket_connect("/ws/vm-screen/VM1") as ws:
            assert ws.receive_bytes() == b"RFB 003.008\n"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_bytes()
    assert exc_info.value.code == 1011


# ---- GNS3 console ----


def _live_nodes(**overrides):
    node = {
        "name": "R1",
        "node_id": "n1",
        "status": "started",
        "console": 1,
        "console_type": "telnet",
    }
    node.update(overrides)
    return [node]


def test_a_console_that_does_not_answer_gives_up_after_the_connect_limit(
    client, app_state
):
    app_state.project_id = "proj-1"

    async def never(*_args, **_kwargs):
        await asyncio.sleep(60)

    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes()),
        patch("app.console.asyncio.open_connection", new=never),
        patch("app.console._CONNECT_TIMEOUT_SECONDS", 0.05),
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        with client.websocket_connect("/ws/console/R1") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1011
    assert "did not answer" in exc_info.value.reason


def test_gns3_not_answering_closes_the_console_with_a_reason(client, app_state):
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", side_effect=OSError("no route to host")),
        pytest.raises(WebSocketDisconnect) as exc_info,
    ):
        with client.websocket_connect("/ws/console/R1") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1011
    assert "no route to host" in exc_info.value.reason


def test_the_node_list_is_asked_in_a_worker_thread(client, app_state):
    """list_live_nodes is a blocking HTTP call - on the event loop a slow GNS3 held up every other console and screen."""
    import threading

    app_state.project_id = "proj-1"
    seen = {}

    def list_nodes(_app):
        seen["thread"] = threading.current_thread()
        return _live_nodes(console_type="vnc")

    with (
        patch("app.console.list_live_nodes", new=list_nodes),
        pytest.raises(WebSocketDisconnect),
    ):
        with client.websocket_connect("/ws/console/R1") as ws:
            ws.receive_bytes()
    assert seen["thread"] is not threading.main_thread()


async def _echo(reader, writer):
    try:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass


def test_a_text_frame_is_typing_too_not_the_end_of_the_console(
    client, app_state, fake_tcp_server
):
    port = fake_tcp_server(_echo)
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(console=port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        ws.send_text("show version\r")
        assert ws.receive_bytes() == b"show version\r"
        ws.send_bytes(b"still open")
        assert ws.receive_bytes() == b"still open"


def test_a_device_that_hangs_up_says_so_in_the_close(
    client, app_state, fake_tcp_server
):
    async def hang_up(reader, writer):
        writer.write(b"bye\r\n")
        await writer.drain()
        writer.close()

    port = fake_tcp_server(hang_up)
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(console=port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        assert ws.receive_bytes() == b"bye\r\n"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_bytes()
    assert exc_info.value.code == 1000
    assert exc_info.value.reason == "the device closed the console connection"
