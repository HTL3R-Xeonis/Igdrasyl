"""
Low-risk additions: a per-device command timeout, a wait budget per group, a hint for a suspended VM's screen,
"last sign-in" in the user list, the push history as CSV, readable validation errors in the Push tab.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from frontend_js import read_app_js
from pydantic import ValidationError
from pyVmomi import vim
from starlette.websockets import WebSocketDisconnect

import app.config_push as cp
from app import audit_log, guest_ops, push_audit

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)

# ---- command_timeout ----


def test_command_timeout_is_optional_and_bounded():
    assert cp.DeviceSpec(commands=["a"]).command_timeout is None
    assert cp.DeviceSpec(commands=["a"], command_timeout=600).command_timeout == 600
    for bad in (0, -5, 3601):
        with pytest.raises(ValidationError):
            cp.DeviceSpec(commands=["a"], command_timeout=bad)


def _guest_push(graph, spec_timeout, commands=("dnf -y install x",), batch=False):
    esxi = MagicMock()
    esxi.get_vm.return_value = MagicMock()
    seen = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return 0, "ok"

    extra = {} if spec_timeout is None else {"command_timeout": spec_timeout}
    with (
        patch.object(cp, "guest_credentials_for_image", return_value=("u", "p")),
        patch.object(cp, "run_command_in_guest", side_effect=fake_run),
    ):
        cp._push_via_guest_ops(
            graph.nodes["VM1"], list(commands), esxi, batch=batch, **extra
        )
    return seen


def test_a_command_waits_as_long_as_the_device_asks(graph):
    assert _guest_push(graph, 900) == [900]


def test_without_a_command_timeout_the_old_limit_stays(graph):
    # None = run_command_in_guest's own default of 60 s
    assert _guest_push(graph, None) == [None]


def test_a_batch_waits_the_per_command_limit_times_its_commands(graph):
    from app import guest_batch

    commands = ["echo a", "echo b", "echo c"]
    with patch.object(guest_batch, "parse_output") as parse:
        parse.return_value = MagicMock(
            started=True, stray=[], finished=[("", 0)] * 3, unfinished=None
        )
        assert _guest_push(graph, 100, commands, batch=True) == [300]
        assert _guest_push(graph, None, commands, batch=True) == [180]


def test_push_all_passes_the_timeout_only_when_it_is_set(graph):
    app = MagicMock()
    app.state.graph = graph
    calls = []

    def fake(
        node,
        commands,
        esxi,
        progress=None,
        continue_on_error=False,
        native_shell=False,
        **extra,
    ):
        calls.append(extra)
        return cp.DeviceResult(device=node.name, transport="guest_ops", ok=True)

    for devices in (
        {"VM1": ["x"]},
        {"VM1": {"commands": ["x"], "command_timeout": 500}},
    ):
        with (
            patch.object(cp, "_push_via_guest_ops", fake),
            patch.object(cp, "list_live_nodes", return_value=[]),
            patch.object(cp, "_esxi_transport", return_value="guest_ops"),
        ):
            cp.push_all(devices, app)
    assert calls == [{}, {"command_timeout": 500}]


def test_the_timeout_text_names_the_limit_that_applied():
    process_manager = MagicMock()
    process_manager.StartProgramInGuest.return_value = 1
    with patch.object(guest_ops, "wait_for_guest_process", return_value=None):
        _code, text = guest_ops.run_command_in_guest(
            process_manager, MagicMock(), MagicMock(), "x", False, timeout=900
        )
    assert text.startswith("timed out after 900 s")


# ---- wait budget per group ----


def test_a_switch_that_never_comes_up_does_not_use_the_vms_waiting_time(graph):
    """One shared budget: the network devices waited it all away and the VMs got one try. Now each group has its own."""
    clock = {"now": 0.0}
    tries: dict[str, int] = {"R1": 0, "VM1": 0}

    def fake_push_all(devices, app, on_progress=None):
        results = []
        for name in devices:
            tries[name] += 1
            booting = name == "R1" or tries[name] < 3
            results.append(
                cp.DeviceResult(
                    device=name,
                    transport="x",
                    ok=not booting,
                    not_ready=booting,
                )
            )
        return results

    def sleep(seconds):
        clock["now"] += seconds

    app = MagicMock()
    with (
        patch.object(cp, "push_all", fake_push_all),
        patch.object(
            cp, "_split_by_kind", return_value=({"R1": ["a"]}, {"VM1": ["b"]})
        ),
        patch.object(cp.time, "monotonic", lambda: clock["now"]),
    ):
        results = cp.push_all_waiting(
            {"R1": ["a"], "VM1": ["b"]},
            app,
            wait_seconds=100,
            interval_seconds=15,
            sleep=sleep,
        )
    by_name = {r.device: r for r in results}
    assert not by_name["R1"].ok and by_name["R1"].not_ready
    assert by_name["VM1"].ok and tries["VM1"] == 3


# ---- the screen of a suspended VM ----


def test_a_suspended_vm_gets_a_hint_what_to_do_not_a_status_word(client, app_state):
    vm = MagicMock()
    vm.runtime.powerState = vim.VirtualMachine.PowerState.suspended
    app_state.esxi_connection.get_vm.return_value = vm
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/vm-screen/VM1") as ws:
            ws.receive_bytes()
    assert exc_info.value.code == 1008
    assert "suspended" in exc_info.value.reason and "resume" in exc_info.value.reason
    vm.PowerOnVM_Task.assert_not_called()  # looking at a VM never changes it


@needs_node
def test_the_suspended_hint_is_recognised_by_the_servers_reason_only():
    script = (
        f"{_js_function('screenCloseIsSuspended')}\n"
        "console.log(JSON.stringify(["
        "screenCloseIsSuspended({code: 1008, reason: \"VM 'PC1' is suspended - resume it (power it on), then open the screen\"}),"
        "screenCloseIsSuspended({code: 1008, reason: \"VM 'PC1' must be powered on\"}),"
        "screenCloseIsSuspended({code: 1006, reason: \"VM 'PC1' is suspended - x\"}),"
        "screenCloseIsSuspended(null)]));"
    )
    assert _node(script) == [True, False, False, False]


def test_the_suspended_hint_offers_to_resume_through_the_start_route():
    js = read_app_js()
    assert 'resume.textContent = "Resume VM"' in js
    assert "/nodes/${encodeURIComponent(session.nodeName)}/start" in js
    assert "resumable: screenCloseIsSuspended(lastClose)" in js


# ---- last sign-in ----


def _write_audit(tmp_path, monkeypatch, lines):
    path = tmp_path / "audit.log"
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
    )
    monkeypatch.setenv("TOPOLOGYOPERATOR_AUDIT_LOG_FILE", str(path))


def test_the_newest_successful_sign_in_per_account_is_found(tmp_path, monkeypatch):
    _write_audit(
        tmp_path,
        monkeypatch,
        [
            {"ts": 100, "event": "login_success", "username": "Alice"},
            {"ts": 300, "event": "login_success", "username": "alice"},
            {"ts": 400, "event": "login_failure", "username": "alice"},
            {"ts": 200, "event": "login_success", "username": "bob"},
            {"ts": "bad", "event": "login_success", "username": "carol"},
            {"ts": 500, "event": "logout", "username": "bob"},
        ],
    )
    assert audit_log.last_logins() == {"alice": 300.0, "bob": 200.0}


def test_accounts_without_a_sign_in_in_the_log_get_null(tmp_path, monkeypatch):
    _write_audit(
        tmp_path,
        monkeypatch,
        [{"ts": 86400, "event": "login_success", "username": "admin"}],
    )
    listed = audit_log.with_last_login(
        [{"username": "Admin", "role": "admin"}, {"username": "new", "role": "user"}]
    )
    assert listed[0] == {
        "username": "Admin",
        "role": "admin",
        "last_login": "1970-01-02T00:00:00Z",
    }
    assert listed[1]["last_login"] is None


def test_the_user_list_endpoint_carries_last_login(client, tmp_path, monkeypatch):
    now = time.time()
    _write_audit(
        tmp_path,
        monkeypatch,
        [{"ts": now, "event": "login_success", "username": "test-admin"}],
    )
    listed = client.get("/admin/users").json()
    admin = listed[0]
    assert admin["last_login"].endswith("Z")
    stamp = datetime.strptime(admin["last_login"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert abs(stamp.timestamp() - now) < 2
    assert all("last_login" in u for u in listed)


# ---- push history as CSV ----


def test_the_push_history_csv_has_one_row_per_device():
    text = push_audit.to_csv(
        [
            {
                "timestamp": "2026-12-06T10:00:00+00:00",
                "status": "failed",
                "note": "Direct push",
                "devices": [
                    {
                        "device": "R1",
                        "transport": "netmiko",
                        "ok": True,
                        "executed": 3,
                        "total_commands": 3,
                    },
                    {
                        "device": "VM1",
                        "transport": "guest_ops",
                        "ok": False,
                        "executed": 1,
                        "total_commands": 4,
                    },
                ],
            },
            {
                "timestamp": "2026-12-06T09:00:00+00:00",
                "status": "ok",
                "note": None,
                "devices": [],
            },
        ]
    )
    rows = text.split("\r\n")
    assert rows[0].startswith("Time (UTC),Run,Run result,Device,Transport")
    assert rows[1] == "2026-12-06 10:00:00,Direct push,failed,R1,netmiko,ok,3,3"
    assert rows[2] == "2026-12-06 10:00:00,Direct push,failed,VM1,guest_ops,failed,1,4"
    assert rows[3] == "2026-12-06 09:00:00,,ok,,,,,"


def test_the_push_history_csv_does_not_run_as_a_formula():
    text = push_audit.to_csv(
        [
            {
                "timestamp": "x",
                "status": "ok",
                "note": "=cmd|' /c calc'!A1",
                "devices": [],
            }
        ]
    )
    assert "'=cmd" in text and ",=cmd" not in text


def test_the_push_history_download_endpoint(client, tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGYOPERATOR_PUSH_AUDIT_FILE", str(tmp_path / "p.jsonl"))
    push_audit.record(
        [
            cp.DeviceResult(
                device="R1", transport="netmiko", ok=True, executed=2, total_commands=2
            )
        ],
        "Direct push",
    )
    response = client.get("/config-push/audit/download")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "config-push-history.csv" in response.headers["content-disposition"]
    assert "R1,netmiko,ok,2,2" in response.text


# ---- frontend ----


def _js_function(name):
    match = re.search(
        rf"^function {name}\(.*?^\}}", read_app_js(), re.DOTALL | re.MULTILINE
    )
    assert match, name
    return match.group(0)


def _node(script):
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(out.stdout)


@needs_node
def test_a_validation_answer_reads_as_sentences():
    detail = [
        {
            "loc": ["body", "devices"],
            "msg": "Value error, VM1: no commands to push",
            "type": "value_error",
        },
        {
            "loc": ["body", "devices", "VM1", "command_timeout"],
            "msg": "Input should be less than or equal to 3600",
        },
    ]
    script = f"{_js_function('pushErrorText')}\nconsole.log(JSON.stringify([pushErrorText('plain'), pushErrorText({json.dumps(detail)}), pushErrorText({{a: 1}})]));"
    assert _node(script) == [
        "plain",
        "VM1: no commands to push; VM1 / command_timeout: Input should be less than or equal to 3600",
        '{"a":1}',
    ]


@needs_node
def test_the_last_sign_in_cell_is_a_dash_without_a_usable_time():
    admin_js = (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "app"
        / "static"
        / "admin.js"
    ).read_text(encoding="utf-8")
    match = re.search(
        r"^function lastSignInText\(.*?^\}", admin_js, re.DOTALL | re.MULTILINE
    )
    assert match
    script = f"{match.group(0)}\nconsole.log(JSON.stringify([lastSignInText(null), lastSignInText(''), lastSignInText('nonsense'), lastSignInText('2026-12-06T10:00:00Z') !== '-']));"
    assert _node(script) == ["-", "-", "-", True]


def test_the_push_history_offers_the_csv_export():
    html = (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "app"
        / "static"
        / "index.html"
    ).read_text(encoding="utf-8")
    assert 'id="push-history-export" href="/config-push/audit/download"' in html
