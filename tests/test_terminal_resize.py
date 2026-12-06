"""
Terminal size of the browser consoles: the fit in the browser (pure functions run under node), the resize frame the
server never types into a device, and Telnet NAWS (RFC 1073) for a GNS3 console that asks for it (`console.telnet_naws`).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from unittest.mock import patch

import pytest
from frontend_js import read_app_js

from app import console_settings, tcp_bridge

APP_JS = read_app_js()
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)

IAC, DONT, DO, WONT, WILL, SB, SE, NAWS = 255, 254, 253, 252, 251, 250, 240, 31


@pytest.fixture(autouse=True)
def _switch_off():
    console_settings.initialise(None)
    yield
    console_settings.initialise(None)


def _profile(tmp_path, text):
    path = tmp_path / "host.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------- the browser


def _run(expression):
    block = APP_JS[
        APP_JS.index("// ---- terminal fit") : APP_JS.index(
            "// ---- end terminal fit ----"
        )
    ]
    out = subprocess.run(
        ["node", "-e", f"{block}\nconsole.log(JSON.stringify({expression}));"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(out.stdout)


@needs_node
def test_the_grid_is_as_large_as_the_box_allows():
    grid = _run("terminalGridFor({width: 800, height: 400}, {width: 8, height: 17})")
    assert grid == {"cols": 100, "rows": 23}


@needs_node
@pytest.mark.parametrize(
    "box, cell",
    [
        ("null", "{width: 8, height: 17}"),
        ("{width: 0, height: 400}", "{width: 8, height: 17}"),  # a hidden tab
        ("{width: 800, height: -3}", "{width: 8, height: 17}"),
        ("{width: 800, height: 400}", "null"),  # the renderer is not ready
        ("{width: 800, height: 400}", "{width: 0, height: 17}"),
        ("{width: NaN, height: 400}", "{width: 8, height: 17}"),
    ],
)
def test_an_unknown_size_gives_no_grid(box, cell):
    assert _run(f"terminalGridFor({box}, {cell})") is None


@needs_node
def test_the_grid_stays_within_what_the_server_accepts():
    assert _run("terminalGridFor({width: 50, height: 20}, {width: 8, height: 17})") == {
        "cols": 20,
        "rows": 5,
    }
    assert _run(
        "terminalGridFor({width: 90000, height: 90000}, {width: 8, height: 17})"
    ) == {"cols": 500, "rows": 200}


@needs_node
def test_a_resize_message_is_sent_only_when_the_size_changed():
    message = _run("terminalResizeMessage({cols: 120, rows: 30}, null)")
    assert json.loads(message) == {"type": "resize", "cols": 120, "rows": 30}
    assert (
        _run("terminalResizeMessage({cols: 120, rows: 30}, {cols: 120, rows: 30})")
        is None
    )
    assert _run("terminalResizeMessage({cols: 120, rows: 31}, {cols: 120, rows: 30})")
    assert _run("terminalResizeMessage(null, null)") is None


@needs_node
def test_the_fit_can_be_turned_off_in_the_browser():
    assert _run("terminalFitEnabled(null)") is True
    assert _run("terminalFitEnabled('on')") is True
    assert _run("terminalFitEnabled('off')") is False


def test_the_serial_console_still_fits_when_its_own_text_is_shown():
    # the serial tab used to replace ws.onopen, which would have dropped the fit - its text is a parameter now
    assert "connected - press Enter if the screen stays empty" in APP_JS
    assert "session.ws.onopen =" not in APP_JS
    assert "fitTerminalToPanel(session, termHost)" in APP_JS


# ------------------------------------------------------------- the frames


def test_a_resize_frame_is_recognised_only_in_its_exact_shape():
    assert tcp_bridge.parse_resize('{"type":"resize","cols":120,"rows":30}') == (
        120,
        30,
    )
    for text in (
        "show version\r",
        "{",
        '{"type":"resize","cols":"120","rows":30}',
        '{"type":"resize","cols":0,"rows":30}',
        '{"type":"resize","cols":501,"rows":30}',
        '{"type":"resize","cols":120,"rows":201}',
        '{"type":"resize","cols":true,"rows":30}',
        '{"type":"resize","cols":120}',
        '{"type":"typed","cols":120,"rows":30}',
        "[1, 2]",
    ):
        assert tcp_bridge.parse_resize(text) is None, text


def test_the_naws_frame_doubles_a_255():
    assert tcp_bridge.naws_frame(100, 30) == bytes(
        [IAC, SB, NAWS, 0, 100, 0, 30, IAC, SE]
    )
    assert tcp_bridge.naws_frame(255, 30) == bytes(
        [IAC, SB, NAWS, 0, IAC, IAC, 0, 30, IAC, SE]
    )


def test_the_device_is_answered_once_when_it_asks_for_the_size():
    size = tcp_bridge.TerminalSize()
    assert size.negotiate(b"hello") == b""
    assert size.negotiate(bytes([IAC, DO, NAWS])) == bytes([IAC, WILL, NAWS])
    assert size.negotiate(bytes([IAC, DO, NAWS])) == b""  # asked again: already agreed
    size.cols, size.rows = 80, 24
    assert size.frame() == tcp_bridge.naws_frame(80, 24)
    assert size.negotiate(bytes([IAC, DONT, NAWS])) == bytes([IAC, WONT, NAWS])
    assert size.frame() == b""


def test_the_size_known_before_the_question_goes_out_with_the_answer():
    size = tcp_bridge.TerminalSize(cols=100, rows=30)
    assert size.negotiate(bytes([IAC, DO, NAWS])) == bytes(
        [IAC, WILL, NAWS]
    ) + tcp_bridge.naws_frame(100, 30)


def test_a_question_split_between_two_reads_is_still_heard():
    size = tcp_bridge.TerminalSize()
    assert size.negotiate(b"login: \xff\xfd") == b""
    assert size.negotiate(bytes([NAWS]) + b"rest") == bytes([IAC, WILL, NAWS])


def test_other_telnet_options_are_not_answered():
    size = tcp_bridge.TerminalSize()
    # DO ECHO, WILL SGA, DO TTYPE: nothing to do with the window size
    assert size.negotiate(bytes([IAC, DO, 1, IAC, WILL, 3, IAC, DO, 24])) == b""


# --------------------------------------------------------------- the switch


@pytest.mark.parametrize(
    "text, expected",
    [
        ("console:\n  telnet_naws: true\n", True),
        ("console:\n  telnet_naws: false\n", False),
        ("console:\n  telnet_naws: 'true'\n", False),
        ("console: {}\n", False),
        ("console: nonsense\n", False),
        ("esxi:\n  ip: 192.0.2.1\n", False),
        ("just: [unclosed\n", False),
        ("", False),
    ],
)
def test_the_naws_switch_needs_a_real_true(tmp_path, text, expected):
    console_settings.initialise(_profile(tmp_path, text))
    assert console_settings.telnet_naws_enabled() is expected


def test_a_missing_profile_keeps_the_switch_off(tmp_path):
    console_settings.initialise(str(tmp_path / "missing.yml"))
    assert console_settings.telnet_naws_enabled() is False
    console_settings.initialise(None)
    assert console_settings.telnet_naws_enabled() is False


def test_the_form_keeps_the_console_key_when_it_writes_a_profile():
    from app import connection_settings

    assert connection_settings.effective_defaults()["console.telnet_naws"] == "false"
    document = connection_settings.build_document({"console.telnet_naws": "true"})
    assert document["console"] == {"telnet_naws": True}


# --------------------------------------------------------- through a console


def _live_nodes(port):
    return [
        {
            "name": "R1",
            "node_id": "n1",
            "status": "started",
            "console": port,
            "console_type": "telnet",
        }
    ]


def _device(asks_for_size):
    """A console that echoes what it receives and, when asked to, opens with IAC DO NAWS."""

    async def handler(reader, writer):
        try:
            if asks_for_size:
                writer.write(bytes([IAC, DO, NAWS]))
                await writer.drain()
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass

    return handler


def _read(ws, count):
    data = b""
    deadline = time.monotonic() + 5
    while len(data) < count and time.monotonic() < deadline:
        data += ws.receive_bytes()
    return data


RESIZE = json.dumps({"type": "resize", "cols": 100, "rows": 30})


def test_by_default_a_resize_frame_is_swallowed_and_nothing_goes_to_the_device(
    client, app_state, fake_tcp_server
):
    port = fake_tcp_server(_device(asks_for_size=True))
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        assert _read(ws, 3) == bytes(
            [IAC, DO, NAWS]
        )  # the question reaches the browser as before
        ws.send_text(RESIZE)
        ws.send_bytes(b"x")
        # the device echoes only the typed x: no WILL NAWS, no size, and the frame was not typed
        assert _read(ws, 1) == b"x"


def test_with_the_switch_a_device_that_asks_gets_the_size(
    client, app_state, fake_tcp_server
):
    console_settings._telnet_naws = True
    port = fake_tcp_server(_device(asks_for_size=True))
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        # the question, then (echoed by the fake device) our answer
        assert _read(ws, 6) == bytes([IAC, DO, NAWS, IAC, WILL, NAWS])
        ws.send_text(RESIZE)
        assert _read(ws, 9) == tcp_bridge.naws_frame(100, 30)
        ws.send_text(json.dumps({"type": "resize", "cols": 90, "rows": 25}))
        assert _read(ws, 9) == tcp_bridge.naws_frame(90, 25)
        ws.send_bytes(b"ok")
        assert _read(ws, 2) == b"ok"


def test_with_the_switch_a_device_that_never_asks_gets_nothing(
    client, app_state, fake_tcp_server
):
    console_settings._telnet_naws = True
    port = fake_tcp_server(_device(asks_for_size=False))
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        ws.send_text(RESIZE)
        ws.send_bytes(b"x")
        assert _read(ws, 1) == b"x"


def test_ordinary_text_frames_are_still_typing(client, app_state, fake_tcp_server):
    port = fake_tcp_server(_device(asks_for_size=False))
    app_state.project_id = "proj-1"
    with (
        patch("app.console.list_live_nodes", return_value=_live_nodes(port)),
        client.websocket_connect("/ws/console/R1") as ws,
    ):
        ws.send_text("{not a resize}")
        assert _read(ws, 14) == b"{not a resize}"
