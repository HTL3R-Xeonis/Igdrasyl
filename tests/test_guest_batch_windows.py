"""
Windows (PowerShell) batch mode of the guest-operations config push (`config_push.batch_guest_ops_windows`).

`pwsh` is not installed here, so nothing in this file runs the PowerShell script: it checks the script TEXT (quoting,
markers, abort rule, size), the planning, the parsing of realistic transcripts, the guest call that carries the script
and the push around it with a fake guest. The behaviour of the script inside a real Windows guest is a live check.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app.config_push as cp
from app import guest_batch, guest_ops

TOKEN = "tok0123456789abc"
GUEST_FILE = "C:\\Windows\\Temp\\topo-push-0123456789ab.out"
WINDOWS = "Windows 10 Pro Education"


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    cp.initialise(None)
    monkeypatch.setattr(guest_batch, "new_token", lambda: TOKEN)
    yield
    cp.initialise(None)


def _profile(tmp_path, text):
    path = tmp_path / "host.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------ switch


def test_the_windows_switch_is_off_by_default_and_independent_of_the_linux_one(
    tmp_path,
):
    assert cp.batch_guest_ops_windows_enabled() is False
    cp.initialise(_profile(tmp_path, "config_push:\n  batch_guest_ops: true\n"))
    assert cp.batch_guest_ops_enabled() is True
    assert cp.batch_guest_ops_windows_enabled() is False
    cp.initialise(_profile(tmp_path, "config_push:\n  batch_guest_ops_windows: true\n"))
    assert cp.batch_guest_ops_enabled() is False
    assert cp.batch_guest_ops_windows_enabled() is True


@pytest.mark.parametrize("value", ["'true'", "1", "yes please", "null"])
def test_only_a_real_true_turns_the_windows_switch_on(tmp_path, value):
    cp.initialise(
        _profile(tmp_path, f"config_push:\n  batch_guest_ops_windows: {value}\n")
    )
    assert cp.batch_guest_ops_windows_enabled() is False


# ------------------------------------------------------------------ script


def test_the_script_quotes_every_command_as_a_literal():
    script = guest_batch.build_windows_script(
        ["Write-Host 'it''s'", "echo $env:USERNAME; `n"], TOKEN, GUEST_FILE, False, True
    )
    # a single quote is doubled, nothing else is changed ($, backtick stay literal inside single quotes)
    assert "'Write-Host ''it''''s'''" in script
    assert "'echo $env:USERNAME; `n'" in script


def test_typographic_single_quotes_are_doubled_too():
    # PowerShell ends a string at U+2019 as well - a pasted command with one must not break out of its literal
    quoted = guest_batch.powershell_quote("echo \u2019x\u2018 \u201ay\u201b")
    assert quoted == "'echo \u2019\u2019x\u2018\u2018 \u201a\u201ay\u201b\u201b'"


def test_the_script_writes_the_marker_lines_around_each_command():
    script = guest_batch.build_windows_script(
        ["a", "b"], TOKEN, GUEST_FILE, False, True
    )
    assert f"$__k = '{TOKEN}'" in script
    assert f"$__f = '{GUEST_FILE}'" in script
    assert "__TOPO_START_${__k}__" in script
    assert "__TOPO_BEGIN_${__k}_${i}__" in script
    assert "__TOPO_END_${__k}_${i}_${rc}__" in script
    assert "__TOPO_DONE_${__k}__" in script
    # the token only ever appears as the variable's value, never inside a marker line of the script text
    assert script.count(TOKEN) == 1
    assert script.rstrip().endswith("exit 0")


def test_without_continue_on_error_the_script_stops_after_a_failing_command():
    stop = guest_batch.build_windows_script(["a", "b"], TOKEN, GUEST_FILE, False, True)
    go_on = guest_batch.build_windows_script(["a", "b"], TOKEN, GUEST_FILE, True, True)
    assert stop.count("__TOPO_ABORT_${__k}__") == 2
    assert "__TOPO_ABORT_" not in go_on
    assert "$ErrorActionPreference = 'Stop'" not in stop


def test_a_native_shell_runs_script_blocks_and_a_plain_push_runs_cmd():
    native = guest_batch.build_windows_script(
        ["Get-Date"], TOKEN, GUEST_FILE, False, True
    )
    plain = guest_batch.build_windows_script(
        ["dir C:\\"], TOKEN, GUEST_FILE, False, False
    )
    assert "Get-Date' $true" in native
    assert "'dir C:\\' $false" in plain
    # cmd commands go through a temporary .cmd file run by `cmd.exe /d /c`, never through a command-line argument
    assert "cmd.exe /d /c $bat" in plain
    assert "[scriptblock]::Create($c)" in native


def test_the_script_stays_far_below_the_command_line_limit():
    commands = [f"Get-Process -Name svc{n} | Select-Object -First 1" for n in range(25)]
    script = guest_batch.build_windows_script(commands, TOKEN, GUEST_FILE, False, True)
    assert len(script) < guest_batch.MAX_SCRIPT_CHARS_WINDOWS
    assert len(guest_ops.encode_powershell(script)) < guest_ops.MAX_ENCODED_SCRIPT_CHARS


def test_the_budget_uses_the_20000_character_limit_of_a_guest_call():
    script = guest_batch.build_windows_script(["a"] * 4, TOKEN, GUEST_FILE, False, True)
    expected = guest_ops._MAX_OUTPUT_CHARS - 150 - 200 * 4
    assert f"$__b = {expected}" in script


# ------------------------------------------------------------------ planning


def test_plan_for_windows_splits_by_the_smaller_script_limit():
    command = "Write-Output '" + "x" * 900 + "'"
    steps = guest_batch.plan([command] * 20, batching=True, windows=True)
    sizes = [len(step.commands) for step in steps]
    assert sum(sizes) == 20 and len(sizes) > 1
    for step in steps:
        if step.kind == "batch":
            script = guest_batch.build_windows_script(
                step.commands, TOKEN, GUEST_FILE, False, True
            )
            assert len(script) <= guest_batch.MAX_SCRIPT_CHARS_WINDOWS


def test_a_windows_command_too_long_for_any_batch_is_a_single_call():
    huge = "Write-Output '" + "y" * 9000 + "'"
    steps = guest_batch.plan(["a", huge, "b", "c"], batching=True, windows=True)
    assert [(s.kind, len(s.commands)) for s in steps] == [
        ("single", 1),
        ("single", 1),
        ("batch", 2),
    ]


def test_plan_for_windows_keeps_directives_apart_like_for_linux():
    steps = guest_batch.plan(["a", "b", "@reboot 60", "c"], True, windows=True)
    assert [(s.kind, s.commands) for s in steps] == [
        ("batch", ["a", "b"]),
        ("directive", ["@reboot 60"]),
        ("single", ["c"]),
    ]


# ------------------------------------------------------------------ parsing


def test_a_realistic_powershell_transcript_is_parsed_like_a_linux_one():
    text = (
        f"__TOPO_START_{TOKEN}__\n"
        f"__TOPO_BEGIN_{TOKEN}_0__\n"
        "\nName   Value\n----   -----\nfoo    1\n\n\n"
        f"__TOPO_END_{TOKEN}_0_0__\n"
        f"__TOPO_BEGIN_{TOKEN}_1__\n"
        "ping: transmit failed\n"
        f"__TOPO_END_{TOKEN}_1_1__\n"
        f"__TOPO_ABORT_{TOKEN}__\n"
    )
    outcome = guest_batch.parse_output(text, TOKEN, 3)
    assert outcome.started and outcome.aborted and not outcome.done
    assert [rc for _output, rc in outcome.finished] == [0, 1]
    assert "foo    1" in outcome.finished[0][0]


# ------------------------------------------------------------- the guest call


def _decoded(arguments: str) -> str:
    encoded = arguments.split("-EncodedCommand ", 1)[1]
    return base64.b64decode(encoded).decode("utf-16-le")


def test_encode_powershell_is_base64_of_utf16():
    assert (
        base64.b64decode(guest_ops.encode_powershell("Get-Date äö")).decode("utf-16-le")
        == "Get-Date äö"
    )


def test_the_script_is_started_in_powershell_directly_with_an_encoded_command():
    process_manager = MagicMock()
    process_manager.StartProgramInGuest.return_value = 4711
    seen = {}

    def script_for(guest_file):
        seen["file"] = guest_file
        return "Write-Output 1"

    with (
        patch.object(guest_ops, "wait_for_guest_process", return_value=0),
        patch.object(
            guest_ops, "_read_and_delete_guest_file", return_value="the transcript"
        ) as fetch,
    ):
        exit_code, text = guest_ops.run_powershell_script_in_guest(
            process_manager,
            MagicMock(),
            MagicMock(),
            script_for,
            file_manager=MagicMock(),
            esxi_host="10.0.0.1",
        )
    assert (exit_code, text) == (0, "the transcript")
    spec = process_manager.StartProgramInGuest.call_args.args[2]
    assert spec.programPath.endswith("WindowsPowerShell\\v1.0\\powershell.exe")
    assert "-NonInteractive" in spec.arguments and "-NoProfile" in spec.arguments
    assert _decoded(spec.arguments) == "Write-Output 1"
    # the script was given the same file the output is fetched from afterwards
    assert fetch.call_args.args[3] == seen["file"]
    assert seen["file"].startswith("C:\\Windows\\Temp\\topo-push-")


def test_a_script_too_long_for_the_command_line_is_refused_before_anything_starts():
    process_manager = MagicMock()
    exit_code, text = guest_ops.run_powershell_script_in_guest(
        process_manager,
        MagicMock(),
        MagicMock(),
        lambda _file: "x" * 20_000,
        file_manager=MagicMock(),
        esxi_host="10.0.0.1",
    )
    assert exit_code is None and "nothing was started" in text
    process_manager.StartProgramInGuest.assert_not_called()


# ------------------------------------------------------------------ the push


class FakeWindows:
    """Stands in for run_powershell_script_in_guest and for run_command_in_guest on a Windows guest."""

    def __init__(self, batch_reply=None):
        self.batch_reply = batch_reply
        self.scripts: list[str] = []
        self.timeouts: list[float | None] = []
        self.singles: list[str] = []

    def script(self, process_manager, vm, auth, script_for, *, timeout=None, **_kw):
        self.scripts.append(script_for(GUEST_FILE))
        self.timeouts.append(timeout)
        return self.batch_reply

    def single(self, process_manager, vm, auth, command, is_windows, **_kw):
        self.singles.append(command)
        return 0, f"ran {command}"


def _push(commands, fake, **kwargs):
    node = SimpleNamespace(name="W1", image=WINDOWS)
    with (
        patch.object(cp, "guest_credentials_for_image", return_value=("u", "p")),
        patch.object(cp, "run_powershell_script_in_guest", fake.script),
        patch.object(cp, "run_command_in_guest", fake.single),
        patch.object(cp, "_resume_suspended"),
        patch.object(cp, "_wake_sleeping_windows"),
    ):
        return cp._push_via_guest_ops(node, commands, MagicMock(), **kwargs)


def _transcript(*results, tail="DONE"):
    lines = [f"__TOPO_START_{TOKEN}__"]
    for index, (output, rc) in enumerate(results):
        lines += [
            f"__TOPO_BEGIN_{TOKEN}_{index}__",
            output,
            f"__TOPO_END_{TOKEN}_{index}_{rc}__",
        ]
    lines.append(f"__TOPO_{tail}_{TOKEN}__")
    return "\n".join(lines) + "\n"


def test_by_default_a_windows_guest_still_gets_one_call_per_command():
    fake = FakeWindows()
    result = _push(["a", "b", "c"], fake)
    assert fake.singles == ["a", "b", "c"] and not fake.scripts
    assert result.ok


def test_with_the_switch_on_the_commands_run_as_one_script(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  batch_guest_ops_windows: true\n"))
    fake = FakeWindows(batch_reply=(0, _transcript(("one", 0), ("two", 0), ("", 0))))
    result = _push(["a", "b", "c"], fake)
    assert len(fake.scripts) == 1 and not fake.singles
    assert result.ok
    assert [c.output for c in result.commands] == ["one", "two", "exit code 0"]


def test_the_timeout_of_a_windows_batch_is_the_field_times_the_count():
    fake = FakeWindows(batch_reply=(0, _transcript(("", 0), ("", 0))))
    _push(["a", "b"], fake, batch=True, command_timeout=100)
    assert fake.timeouts == [200]


def test_a_failing_command_ends_the_batch_and_is_reported():
    fake = FakeWindows(
        batch_reply=(0, _transcript(("fine", 0), ("broken", 1), tail="ABORT"))
    )
    result = _push(["a", "b", "c"], fake, batch=True)
    assert not result.ok
    assert [c.ok for c in result.commands] == [True, False]
    assert not fake.singles


def test_a_script_that_printed_nothing_falls_back_to_one_call_each():
    fake = FakeWindows(batch_reply=(0, "Access is denied."))
    result = _push(["a", "b"], fake, batch=True)
    assert fake.singles == ["a", "b"]
    assert result.ok


def test_an_unreadable_output_is_not_repeated():
    fake = FakeWindows(batch_reply=(0, "exit code 0"))
    result = _push(["a", "b"], fake, batch=True)
    assert not fake.singles
    assert not result.ok and "may have run" in result.commands[0].output


def test_a_script_that_could_not_start_falls_back_to_one_call_each():
    fake = FakeWindows(batch_reply=(None, "the guest tools do not answer"))
    result = _push(["a", "b"], fake, batch=True)
    assert fake.singles == ["a", "b"]
    assert result.ok


def test_native_shell_and_cmd_choose_the_shell_of_the_script():
    fake = FakeWindows(batch_reply=(0, _transcript(("", 0), ("", 0))))
    _push(["a", "b"], fake, batch=True, native_shell=True)
    _push(["a", "b"], fake, batch=True, native_shell=False)
    assert fake.scripts[0].count(" $true | Out-Null") == 2
    assert " $false | Out-Null" not in fake.scripts[0]
    assert fake.scripts[1].count(" $false | Out-Null") == 2


def test_a_native_program_that_exits_nonzero_inside_a_powershell_command_counts_as_failed():
    script = guest_batch.build_windows_script(
        ["cmd /c exit 3"], "t" * 16, "C:\\Windows\\Temp\\x.out", False, True
    )
    assert "$ok = ($? -and ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0))" in script
