"""
Frontend gaps of the consoles, the VM screen and the Config Push tab. There is no browser in the test setup: the small pure
functions are cut out of the scripts and run with node (skipped where node is missing); the wiring is checked as text.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from frontend_js import read_app_js

APP_JS = read_app_js()
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _function(name: str) -> str:
    match = re.search(rf"^function {name}\(.*?^\}}", APP_JS, re.DOTALL | re.MULTILINE)
    assert match, f"{name} is missing from the frontend scripts"
    return match.group(0)


def _constant(name: str) -> str:
    match = re.search(rf"^const {name} = .*?;$", APP_JS, re.MULTILINE)
    assert match, f"{name} is missing from the frontend scripts"
    return match.group(0)


def _node(script: str):
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(out.stdout)


def _notes(result):
    script = f"{_function('pushResultNotes')}\nconsole.log(JSON.stringify(pushResultNotes({json.dumps(result)})));"
    return _node(script)


@needs_node
def test_a_device_that_was_not_reached_says_nothing_was_changed():
    notes = _notes(
        {
            "ok": False,
            "not_ready": True,
            "executed": 0,
            "total_commands": 5,
            "commands": [],
        }
    )
    assert notes == [
        "The device could not be reached - no command ran. Nothing was changed on it."
    ]


@needs_node
def test_a_push_that_stopped_part_way_says_how_far():
    notes = _notes(
        {"ok": False, "executed": 3, "total_commands": 10, "commands": [{}, {}, {}]}
    )
    assert notes == ["Stopped after 3 of 10 commands - the other 7 did not run."]


@needs_node
def test_a_compacted_result_says_that_it_is_not_the_whole_list():
    notes = _notes(
        {
            "ok": True,
            "truncated": True,
            "executed": 5000,
            "total_commands": 5000,
            "commands": [{}] * 50,
        }
    )
    assert notes == [
        "A long push: only the failed commands and the last ones are listed (50 of 5000 that ran)."
    ]


@needs_node
def test_a_clean_push_has_no_notes():
    assert (
        _notes({"ok": True, "executed": 2, "total_commands": 2, "commands": [{}, {}]})
        == []
    )
    # a failed last command: nothing is skipped, so no "stopped" line
    assert (
        _notes({"ok": False, "executed": 2, "total_commands": 2, "commands": [{}, {}]})
        == []
    )


def _poll(failures, status):
    script = (
        f"{_constant('PUSH_POLL_MAX_FAILURES')}\n{_function('pushPollFailureAction')}\n"
        f"console.log(JSON.stringify(pushPollFailureAction({failures}, {status})));"
    )
    return _node(script)


@needs_node
def test_a_followed_push_survives_a_short_gap_but_not_a_vanished_job():
    assert _poll(1, 0) == "retry"  # network error
    assert _poll(3, 502) == "retry"  # the gateway restarting
    assert _poll(10, 502) == "stop"  # gone for good
    assert _poll(1, 404) == "stop"  # the server no longer knows the job


@needs_node
def test_a_terminal_whose_connection_ended_is_reopened_not_just_shown():
    script = (
        "const WebSocket = { CLOSED: 3, OPEN: 1 };\n"
        f"{_function('terminalConnectionEnded')}\n"
        "console.log(JSON.stringify([terminalConnectionEnded({ ws: { readyState: 3 } }),"
        " terminalConnectionEnded({ ws: { readyState: 1 } }), terminalConnectionEnded({})]));"
    )
    assert _node(script) == [True, False, False]


def test_the_gns3_console_reconnects_like_the_serial_one():
    block = APP_JS[
        APP_JS.index("function openConsole(") : APP_JS.index("// ---- VM screen view")
    ]
    assert "terminalConnectionEnded(session)" in block
    assert "if (session.kind) return;" not in block
    # the terminal of the ended connection is released
    assert "session.term.dispose()" in APP_JS


def test_a_screen_viewer_that_failed_to_load_can_be_opened_again():
    block = APP_JS[
        APP_JS.index("couldn't load screen viewer") - 400 : APP_JS.index(
            "couldn't load screen viewer"
        )
        + 300
    ]
    assert "session.screenWanted = false;" in block
    assert "final: true" in block  # with the Reconnect button


def test_a_push_start_refused_because_one_runs_shows_that_one():
    assert "resp.status === 409 && await resumeRunningPush()" in APP_JS
    assert '"/config-push/jobs/current"' in APP_JS
    # and the tab picks a running push up when it is opened
    block = APP_JS[
        APP_JS.index("function showTab(") : APP_JS.index("const LOGS_AUTO_REFRESH")
    ]
    assert "resumeRunningPush()" in block
