"""
Gaps found in a review of the config push: results that were thrown away, a first command that timed out and was run again,
limits that only the browser applied, two pushes at once, a login half given.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

import app.config_push as cp
import app.main as main_module
from app import guest_ops, push_jobs
from app import serial_agent as sa
from app.guest_ops import run_command_in_guest

# ---- netmiko ----


def test_a_console_that_breaks_half_way_keeps_what_already_ran(graph):
    conn = MagicMock()
    conn.send_command_timing.side_effect = ["R1#", OSError("Socket is closed")]
    with patch("netmiko.ConnectHandler", return_value=conn):
        result = cp._push_via_netmiko(
            graph.nodes["R1"], ["enable", "show x", "show y"], "127.0.0.1", 1
        )
    assert not result.ok and not result.not_ready
    assert [c.command for c in result.commands] == ["enable", "show x"]
    assert result.commands[0].ok and not result.commands[1].ok
    assert "lost the connection" in result.commands[1].output
    assert "Socket is closed" in result.commands[1].output
    assert result.executed == 2 and result.total_commands == 3
    conn.disconnect.assert_called_once()


def test_closing_a_dead_console_session_does_not_hide_the_results(graph):
    conn = MagicMock()
    conn.send_command_timing.return_value = "R1#"
    conn.disconnect.side_effect = OSError("already closed")
    with patch("netmiko.ConnectHandler", return_value=conn):
        result = cp._push_via_netmiko(graph.nodes["R1"], ["show x"], "127.0.0.1", 1)
    assert result.ok and result.executed == 1


# ---- serial ----


def _serial_vm():
    from pyVmomi import vim

    vm = MagicMock()
    vm.runtime.powerState = "poweredOn"
    backing = vim.vm.device.VirtualSerialPort.URIBackingInfo()
    backing.serviceURI = "tcp://:2001"
    backing.direction = "server"
    device = vim.vm.device.VirtualSerialPort()
    device.backing = backing
    vm.config.hardware.device = [device]
    return vm


def _push_serial_breaking_after(graph, ran, error):
    esxi = MagicMock()
    esxi.get_vm.return_value = _serial_vm()

    def run_commands(agent, commands, on_progress=None, results=None, **_kwargs):
        results.extend(ran)
        raise error

    spec = cp.DeviceSpec(commands=["a", "b", "c"], via="serial", profile="linux")
    with (
        patch.object(cp.serial_agent, "SerialAgent", MagicMock()),
        patch.object(cp.serial_agent, "run_commands", run_commands),
        patch.object(
            cp, "guest_credentials_for_image", return_value=("root", "secret")
        ),
    ):
        return cp._push_via_serial(graph.nodes["VM1"], spec, esxi)


def test_a_serial_line_that_breaks_half_way_keeps_what_already_ran(graph):
    result = _push_serial_breaking_after(
        graph, [("a", 0, "done a")], sa.AgentTimeout("the line went quiet")
    )
    assert not result.ok and not result.not_ready
    assert [(c.command, c.ok, c.output) for c in result.commands] == [
        ("a", True, "done a")
    ]
    assert result.error == "the line went quiet"
    assert result.executed == 1 and result.total_commands == 3


def test_a_serial_line_that_breaks_before_any_command_is_still_not_ready(graph):
    result = _push_serial_breaking_after(graph, [], sa.AgentConnectionError("refused"))
    assert not result.ok and result.not_ready and result.commands == []


# ---- guest operations ----


def _guest(exit_code=0):
    process_manager = MagicMock()
    process_manager.StartProgramInGuest.return_value = 7
    process_manager.ListProcessesInGuest.return_value = [
        MagicMock(endTime="2026-01-01T00:00:00Z", exitCode=exit_code)
    ]
    return process_manager


def test_a_command_that_restarts_the_guest_does_not_end_the_device_with_a_crash():
    """`reboot` takes VMware Tools away while the push waits for the exit code: ListProcessesInGuest then raises."""
    process_manager = _guest()
    process_manager.ListProcessesInGuest.side_effect = RuntimeError("tools gone")
    code, output = run_command_in_guest(
        process_manager, MagicMock(), MagicMock(), "reboot", is_windows=False
    )
    assert code is None
    assert guest_ops.command_may_have_run(output)
    assert "tools gone" in output and "@wait-reboot" in output


def test_a_timeout_says_how_long_and_that_the_command_may_still_run():
    process_manager = _guest()
    process_manager.ListProcessesInGuest.return_value = [MagicMock(endTime=None)]
    with patch.object(guest_ops, "wait_for_guest_process", return_value=None):
        code, output = run_command_in_guest(
            process_manager, MagicMock(), MagicMock(), "sleep 999", is_windows=False
        )
    assert code is None
    assert output.startswith("timed out after 60 s")
    assert "still be running" in output
    assert guest_ops.command_may_have_run(output)


def test_a_command_that_never_started_is_not_marked_as_possibly_run():
    process_manager = MagicMock()
    process_manager.StartProgramInGuest.side_effect = RuntimeError("no tools")
    _code, output = run_command_in_guest(
        process_manager, MagicMock(), MagicMock(), "x", is_windows=False
    )
    assert not guest_ops.command_may_have_run(output)


def _push_guest_with_first_command(graph, exit_code, output):
    esxi = MagicMock()
    esxi.get_vm.return_value = MagicMock()
    with (
        patch.object(cp, "guest_credentials_for_image", return_value=("u", "p")),
        patch.object(cp, "run_command_in_guest", return_value=(exit_code, output)),
    ):
        return cp._push_via_guest_ops(graph.nodes["VM1"], ["dnf -y install x"], esxi)


def test_a_first_command_that_timed_out_is_not_run_again_as_not_ready(graph):
    """
    Exit code None on the very first command meant "guest not ready, nothing ran" - so the waiting push repeated the whole
    list, also after a command that had started and merely taken longer than the limit (an installation).
    """
    result = _push_guest_with_first_command(
        graph, None, "timed out after 60 s waiting for the command to finish"
    )
    assert not result.ok and not result.not_ready
    assert result.commands[0].output.startswith("timed out after 60 s")


def test_a_first_command_that_could_not_start_is_still_not_ready(graph):
    result = _push_guest_with_first_command(graph, None, "GuestOperationsUnavailable")
    assert not result.ok and result.not_ready


def test_a_refused_guest_login_is_named_not_dumped():
    from pyVmomi import vim

    process_manager = MagicMock()
    process_manager.StartProgramInGuest.side_effect = vim.fault.InvalidGuestLogin()
    code, output = run_command_in_guest(
        process_manager, MagicMock(), MagicMock(), "x", is_windows=False
    )
    assert code is None
    assert "InvalidGuestLogin" in output and "refused" in output
    assert "dynamicType" not in output


def test_long_output_keeps_its_end_where_the_error_is():
    process_manager = _guest(exit_code=1)
    file_manager = MagicMock()
    file_manager.InitiateFileTransferFromGuest.return_value = MagicMock(
        url="https://*/guestFile"
    )
    response = MagicMock()
    response.content = ("progress\n" * 5000 + "FATAL: no such package\n").encode()
    with patch("requests.get", return_value=response):
        code, output = run_command_in_guest(
            process_manager,
            MagicMock(),
            MagicMock(),
            "dnf install x",
            is_windows=False,
            file_manager=file_manager,
            esxi_host="h",
        )
    assert code == 1
    assert output.endswith("FATAL: no such package\n")
    assert (
        output.startswith("[first ") and "characters omitted]" in output.split("\n")[0]
    )
    assert len(output) < 20_100


def test_a_failed_output_download_is_logged_not_silent():
    process_manager = _guest(exit_code=3)
    file_manager = MagicMock()
    file_manager.InitiateFileTransferFromGuest.side_effect = RuntimeError("no tools")
    with patch.object(guest_ops.logger, "warning") as warning:
        code, output = run_command_in_guest(
            process_manager,
            MagicMock(),
            MagicMock(),
            "false",
            is_windows=False,
            file_manager=file_manager,
            esxi_host="h",
        )
    assert (code, output) == (3, "exit code 3")
    assert any("no tools" in str(call.args[0]) for call in warning.call_args_list)


# ---- the request and the jobs ----


def test_a_half_given_login_is_refused_instead_of_silently_ignored():
    with pytest.raises(ValidationError, match="go together"):
        cp.DeviceSpec(commands=["a"], via="serial", username="me")
    with pytest.raises(ValidationError, match="go together"):
        cp.DeviceSpec(commands=["a"], via="serial", password="secret")
    assert cp.DeviceSpec(commands=["a"], username="me", password="secret").username
    assert cp.DeviceSpec(commands=["a"]).username is None


@pytest.mark.parametrize(
    ("devices", "message"),
    [
        ({}, "no devices"),
        ({"VM1": []}, "no commands"),
        ({"VM1": {"commands": []}}, "no commands"),
        ({"VM1": ["x"] * 10_001}, "10,000"),
        ({"VM1": ["x" * 4001]}, "longer than"),
        ({"VM1": ["a\x00b"]}, "NUL"),
        ({"VM1": {"commands": ["a"], "username": "me"}}, "go together"),
    ],
)
def test_a_direct_push_gets_the_limits_of_the_push_tab(client, devices, message):
    for url in ("/config-push", "/config-push/jobs"):
        response = client.post(url, json={"devices": devices})
        assert response.status_code == 422, url
        assert message in response.text, url


def test_ten_thousand_commands_are_still_accepted(client, app_state):
    with patch.object(push_jobs, "push_all", return_value=[]):
        response = client.post(
            "/config-push/jobs", json={"devices": {"VM1": ["echo x"] * 10_000}}
        )
    assert response.status_code == 202
    for _ in range(100):  # let the job end before the next test starts its own
        if client.get("/config-push/jobs/current").status_code == 404:
            break
        time.sleep(0.05)


def test_a_direct_push_waits_for_a_running_job_like_a_second_job_does(
    client, app_state
):
    release = threading.Event()

    def slow_push(devices, app, on_progress=None):
        release.wait(5)
        return []

    with patch.object(push_jobs, "push_all", slow_push):
        job = push_jobs.start_job(main_module.app, {"R1": ["a"]}, wait_seconds=0)
        try:
            response = client.post("/config-push", json={"devices": {"R1": ["b"]}})
            assert response.status_code == 409
            assert job.id in response.json()["detail"]
        finally:
            release.set()
            for _ in range(50):
                if job.status != "running":
                    break
                time.sleep(0.05)


def test_the_running_push_can_be_found_again_after_a_reload(client, app_state):
    assert client.get("/config-push/jobs/current").status_code == 404
    release = threading.Event()

    def slow_push(devices, app, on_progress=None):
        on_progress("R1", 1, 2)
        release.wait(5)
        return []

    with patch.object(push_jobs, "push_all", slow_push):
        job = push_jobs.start_job(main_module.app, {"R1": ["a", "b"]}, wait_seconds=0)
        try:
            time.sleep(0.2)
            current = client.get("/config-push/jobs/current")
            assert current.status_code == 200
            body = current.json()
            assert body["job_id"] == job.id and body["status"] == "running"
            assert body["devices"] == [{"device": "R1", "done": 1, "total": 2}]
        finally:
            release.set()
            for _ in range(50):
                if job.status != "running":
                    break
                time.sleep(0.05)
    assert client.get("/config-push/jobs/current").status_code == 404


def test_two_jobs_started_together_cannot_both_run(app_state):
    """The "is one running" check and the registration were two steps: requests arriving together both passed."""
    release = threading.Event()

    def slow_push(devices, app, on_progress=None):
        release.wait(5)
        return []

    started: list[push_jobs.PushJob] = []
    refused: list[Exception] = []
    gate = threading.Barrier(8)
    real_start = push_jobs._start_locked

    def slow_start(*args, **kwargs):
        time.sleep(0.05)  # widens the window between the check and the registration
        return real_start(*args, **kwargs)

    def attempt():
        gate.wait()
        try:
            started.append(
                push_jobs.start_job(main_module.app, {"R1": ["a"]}, wait_seconds=0)
            )
        except push_jobs.AlreadyRunning as exc:
            refused.append(exc)

    with (
        patch.object(push_jobs, "push_all", slow_push),
        patch.object(push_jobs, "_start_locked", slow_start),
    ):
        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        release.set()
        for _ in range(50):
            if started[0].status != "running":
                break
            time.sleep(0.05)
    assert len(started) == 1 and len(refused) == 7
