"""
Batch mode of the guest-operations config push (app/guest_batch.py, `config_push.batch_guest_ops`). Offline: the guest
call is a fake that runs the script in a local /bin/bash (the batch script is real bash, so its markers, exit codes,
abort and output cap are exercised for real), or returns canned text for the failure paths.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app.config_push as cp
from app import guest_batch
from app.guest_ops import TIMED_OUT_TEXT

TOKEN = "tok0123456789abc"


@pytest.fixture(autouse=True)
def _batch_setting_back_to_default():
    cp.initialise(None)
    yield
    cp.initialise(None)


@pytest.fixture(autouse=True)
def _fixed_token(monkeypatch):
    monkeypatch.setattr(guest_batch, "new_token", lambda: TOKEN)


def _bash(command: str) -> tuple[int, str]:
    done = subprocess.run(
        ["/bin/bash", "-c", command],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


class FakeGuest:
    """Stands in for run_command_in_guest; `batch_reply` replaces the answer to a batch script."""

    def __init__(self, batch_reply=None):
        self.calls: list[dict] = []
        self.batch_reply = batch_reply

    def __call__(
        self,
        process_manager,
        vm,
        auth,
        command,
        is_windows,
        file_manager=None,
        esxi_host=None,
        timeout=None,
    ):
        is_batch = "__TOPO_START_" in command
        self.calls.append({"command": command, "batch": is_batch, "timeout": timeout})
        if is_batch and self.batch_reply is not None:
            return self.batch_reply
        return _bash(command)

    @property
    def batches(self):
        return [call for call in self.calls if call["batch"]]

    @property
    def singles(self):
        return [call for call in self.calls if not call["batch"]]


def _push(commands, guest, image="Rocky Linux 9.2", **kwargs):
    node = SimpleNamespace(name="VM1", image=image)
    esxi = MagicMock()
    with (
        patch.object(cp, "guest_credentials_for_image", return_value=("u", "p")),
        patch.object(cp, "run_command_in_guest", guest),
        patch.object(cp, "_run_guest_directive", return_value=(0, "restarted")),
    ):
        return cp._push_via_guest_ops(node, commands, esxi, **kwargs)


def _marker_names(text: str) -> bool:
    return "__TOPO_" in text


# ----------------------------------------------------------------- planning


def test_plan_without_batching_is_one_step_per_command():
    steps = guest_batch.plan(["a", "@reboot", "b", "c"], batching=False)
    assert [(s.kind, s.commands) for s in steps] == [
        ("single", ["a"]),
        ("directive", ["@reboot"]),
        ("single", ["b"]),
        ("single", ["c"]),
    ]


def test_plan_ends_a_batch_before_a_directive_and_starts_again_after_it():
    steps = guest_batch.plan(
        ["a", "b", "@reboot 60", "c", "d", "e", "@wait-reboot", "f"], batching=True
    )
    assert [(s.kind, s.commands) for s in steps] == [
        ("batch", ["a", "b"]),
        ("directive", ["@reboot 60"]),
        ("batch", ["c", "d", "e"]),
        ("directive", ["@wait-reboot"]),
        ("single", ["f"]),
    ]


def test_plan_splits_a_long_list_by_count():
    commands = [f"echo {n}" for n in range(guest_batch.MAX_BATCH_COMMANDS * 2 + 3)]
    steps = guest_batch.plan(commands, batching=True)
    assert [len(s.commands) for s in steps] == [
        guest_batch.MAX_BATCH_COMMANDS,
        guest_batch.MAX_BATCH_COMMANDS,
        3,
    ]
    assert [
        c for s in steps for c in s.commands
    ] == commands  # nothing lost or reordered


def test_plan_splits_by_script_size_and_runs_a_huge_command_alone():
    big = "echo " + "x" * 5000
    huge = "echo " + "y" * (guest_batch.MAX_SCRIPT_CHARS + 10)
    steps = guest_batch.plan([big, big, big, huge, "echo z", "echo w"], batching=True)
    assert [(s.kind, len(s.commands)) for s in steps] == [
        ("batch", 2),
        ("single", 1),
        ("single", 1),
        ("batch", 2),
    ]
    assert steps[2].commands == [huge]
    for step in steps:
        if step.kind == "batch":
            script = guest_batch.build_script(step.commands, TOKEN, False)
            assert len(script) <= guest_batch.MAX_SCRIPT_CHARS


# ---------------------------------------------------------- real bash script


def test_a_batch_is_one_guest_call_with_output_and_exit_code_per_command():
    guest = FakeGuest()
    result = _push(
        ["echo one", "echo two >&2; exit 0", "printf 'no newline'", "echo $((6*7))"],
        guest,
        batch=True,
    )
    assert len(guest.calls) == 1 and len(guest.batches) == 1
    assert result.ok is True and result.executed == 4
    assert [c.command for c in result.commands] == [
        "echo one",
        "echo two >&2; exit 0",
        "printf 'no newline'",
        "echo $((6*7))",
    ]
    assert [c.output for c in result.commands] == [
        "one\n",
        "two\n",
        "no newline",
        "42\n",
    ]
    assert not any(_marker_names(c.output) for c in result.commands)


def test_a_command_without_output_reports_its_exit_code_like_a_single_call():
    result = _push(
        ["true", "false", "echo after"], FakeGuest(), batch=True, continue_on_error=True
    )
    assert [c.output for c in result.commands] == [
        "exit code 0",
        "exit code 1",
        "after\n",
    ]
    assert [c.ok for c in result.commands] == [True, False, True]


def test_the_batch_waits_long_enough_for_all_its_commands():
    guest = FakeGuest()
    _push(["echo a", "echo b", "echo c"], guest, batch=True)
    assert guest.batches[0]["timeout"] == 60 * 3


def test_commands_do_not_share_a_shell_state_like_separate_calls():
    guest = FakeGuest()
    result = _push(
        [
            "cd /; export TOPO_X=1; pwd",
            "pwd | grep -qx / && echo leaked; echo ${TOPO_X:-unset}",
            "exit 5",
            "echo still",
        ],
        guest,
        batch=True,
        continue_on_error=True,
    )
    outputs = [c.output for c in result.commands]
    assert outputs[0] == "/\n"
    assert "leaked" not in outputs[1] and "unset" in outputs[1]
    assert result.commands[2].ok is False
    assert outputs[3] == "still\n"


def test_a_failure_stops_the_rest_of_the_batch_inside_the_script(tmp_path):
    side_effect = tmp_path / "ran"
    guest = FakeGuest()
    progress = []
    result = _push(
        ["echo ok", "echo bad; exit 3", f"touch {side_effect}", "echo never"],
        guest,
        batch=True,
        progress=lambda done, total: progress.append((done, total)),
    )
    assert len(guest.calls) == 1
    assert not side_effect.exists()  # the script itself did not run it
    assert result.ok is False
    assert [c.ok for c in result.commands] == [True, False]
    assert result.commands[1].output == "bad\n"
    assert result.executed == 2 and result.total_commands == 4
    assert progress == [(1, 4), (2, 4)]


def test_continue_on_error_runs_the_whole_batch(tmp_path):
    side_effect = tmp_path / "ran"
    guest = FakeGuest()
    progress = []
    result = _push(
        ["echo ok", "echo bad; exit 3", f"touch {side_effect}", "echo last"],
        guest,
        batch=True,
        continue_on_error=True,
        progress=lambda done, total: progress.append((done, total)),
    )
    assert len(guest.calls) == 1
    assert side_effect.exists()
    assert result.ok is False  # the device still counts as failed
    assert [c.ok for c in result.commands] == [True, False, True, True]
    assert result.executed == 4
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]


def test_directives_stay_separate_steps_and_the_batches_around_them_run():
    guest = FakeGuest()
    result = _push(
        ["echo a", "echo b", "@reboot", "echo c", "echo d"], guest, batch=True
    )
    assert [call["batch"] for call in guest.calls] == [
        True,
        True,
    ]  # two batches, the directive is no guest call
    assert [c.command for c in result.commands] == [
        "echo a",
        "echo b",
        "@reboot",
        "echo c",
        "echo d",
    ]
    assert result.commands[2].output == "restarted"
    assert result.ok is True


def test_a_failed_batch_before_a_directive_stops_the_push_before_it():
    guest = FakeGuest()
    result = _push(
        ["echo a", "exit 1", "@reboot", "echo c", "echo d"], guest, batch=True
    )
    assert [c.command for c in result.commands] == ["echo a", "exit 1"]
    assert len(guest.calls) == 1


def test_output_that_looks_like_a_marker_stays_output():
    fake = (
        f"echo __TOPO_END_{TOKEN}_1_0__; "  # right token, but not the command being read
        f"echo __TOPO_BEGIN_{TOKEN}_1__; "
        f"echo __TOPO_END_other_0_0__; "
        f"echo __TOPO_DONE_{TOKEN}__x"
    )
    result = _push([fake, "echo second"], FakeGuest(), batch=True)
    assert result.ok is True
    assert result.commands[0].output == (
        f"__TOPO_END_{TOKEN}_1_0__\n__TOPO_BEGIN_{TOKEN}_1__\n"
        f"__TOPO_END_other_0_0__\n__TOPO_DONE_{TOKEN}__x\n"
    )
    assert result.commands[1].output == "second\n"


def test_the_script_never_contains_a_marker_line_literally():
    script = guest_batch.build_script(["echo a", "echo b"], TOKEN, False)
    assert f"__TOPO_BEGIN_{TOKEN}" not in script
    assert f"__TOPO_END_{TOKEN}" not in script
    assert f"__TOPO_START_{TOKEN}__" not in script


def test_very_large_output_is_cut_visibly_and_never_costs_a_command():
    flood = "head -c 60000 /dev/zero | tr '\\0' 'x'"
    commands = ["echo first", flood, "echo middle", flood, "echo last"]
    guest = FakeGuest()
    result = _push(commands, guest, batch=True)
    assert len(guest.calls) == 1
    assert result.ok is True and result.executed == 5
    assert result.commands[0].output == "first\n"
    assert "[output cut:" in result.commands[1].output
    assert result.commands[2].output == "middle\n"
    assert "[output cut:" in result.commands[3].output
    assert result.commands[4].output == "last\n"
    assert sum(len(c.output) for c in result.commands) < 20_000


def test_the_output_stays_inside_the_guest_call_limit_for_a_full_batch():
    commands = [
        "head -c 5000 /dev/zero | tr '\\0' 'y'"
    ] * guest_batch.MAX_BATCH_COMMANDS
    script = guest_batch.build_script(commands, TOKEN, False)
    code, text = _bash(script)
    assert code == 0
    assert len(text) < 20_000
    outcome = guest_batch.parse_output(text, TOKEN, len(commands))
    assert outcome.done and len(outcome.finished) == len(commands)


# --------------------------------------------------------------- fallbacks


def test_no_start_marker_means_nothing_ran_and_every_command_runs_one_by_one():
    guest = FakeGuest(batch_reply=(0, "something unexpected from the guest"))
    result = _push(["echo a", "echo b", "echo c"], guest, batch=True)
    assert len(guest.batches) == 1 and len(guest.singles) == 3
    assert [c.output for c in result.commands] == ["a\n", "b\n", "c\n"]
    assert result.ok is True


def test_a_batch_that_could_not_start_falls_back_to_single_calls():
    guest = FakeGuest(batch_reply=(None, "InvalidArgument: arguments too long"))
    result = _push(["echo a", "echo b"], guest, batch=True)
    assert len(guest.singles) == 2
    assert result.ok is True and result.executed == 2


def test_the_fallback_keeps_the_rules_of_single_calls(tmp_path):
    side_effect = tmp_path / "ran"
    guest = FakeGuest(batch_reply=(0, "garbage"))
    result = _push(["exit 1", f"touch {side_effect}"], guest, batch=True)
    assert len(result.commands) == 1 and not side_effect.exists()
    assert result.ok is False


def test_unreadable_batch_output_is_an_error_and_never_run_again():
    guest = FakeGuest(batch_reply=(0, "exit code 0"))
    result = _push(["echo a", "echo b"], guest, batch=True)
    assert len(guest.calls) == 1  # no single calls: the commands may have run
    assert result.ok is False
    assert len(result.commands) == 1
    assert result.commands[0].command == "echo a"
    assert "may have run" in result.commands[0].output
    assert result.not_ready is False


def test_a_timed_out_batch_is_an_error_and_never_run_again():
    guest = FakeGuest(batch_reply=(None, TIMED_OUT_TEXT))
    result = _push(["echo a", "echo b"], guest, batch=True)
    assert len(guest.calls) == 1
    assert result.ok is False and result.not_ready is False
    assert "still be running" in result.commands[0].output
    assert result.executed == 1


def test_a_script_that_ends_in_the_middle_of_a_command_reports_that_command():
    text = (
        f"__TOPO_START_{TOKEN}__\n"
        f"__TOPO_BEGIN_{TOKEN}_0__\nfirst\n__TOPO_END_{TOKEN}_0_0__\n"
        f"__TOPO_BEGIN_{TOKEN}_1__\nhalf of the output\n"
    )
    guest = FakeGuest(batch_reply=(137, text))
    result = _push(["echo a", "reboot", "echo c"], guest, batch=True)
    assert len(guest.calls) == 1
    assert [c.ok for c in result.commands] == [True, False]
    assert result.commands[0].output == "first"
    assert "half of the output" in result.commands[1].output
    assert "result is unknown" in result.commands[1].output
    assert result.ok is False and result.not_ready is False


def test_a_script_that_ends_between_commands_does_not_swallow_the_rest():
    text = (
        f"__TOPO_START_{TOKEN}__\n"
        f"__TOPO_BEGIN_{TOKEN}_0__\nfirst\n__TOPO_END_{TOKEN}_0_0__\n"
    )
    guest = FakeGuest(batch_reply=(0, text))
    result = _push(["echo a", "echo b", "echo c"], guest, batch=True)
    assert len(guest.calls) == 1
    assert result.ok is False
    assert [c.command for c in result.commands] == ["echo a", "echo b"]
    assert "may not have run" in result.commands[1].output


# ------------------------------------------------------------ the parser


def test_parser_reads_commands_with_empty_output_and_stray_lines():
    text = (
        "bash: warning\n"
        f"__TOPO_START_{TOKEN}__\n"
        f"__TOPO_BEGIN_{TOKEN}_0__\n\n__TOPO_END_{TOKEN}_0_0__\n"
        f"__TOPO_BEGIN_{TOKEN}_1__\nline1\nline2\n\n__TOPO_END_{TOKEN}_1_7__\n"
        f"__TOPO_DONE_{TOKEN}__\n"
    )
    outcome = guest_batch.parse_output(text, TOKEN, 2)
    assert outcome.started and outcome.done and not outcome.aborted
    assert outcome.finished == [("", 0), ("line1\nline2\n", 7)]
    assert outcome.unfinished is None


def test_parser_without_start_marker_is_not_started():
    assert guest_batch.parse_output("nothing", TOKEN, 2).started is False
    other = "__TOPO_START_other__\n__TOPO_BEGIN_other_0__\n"
    assert guest_batch.parse_output(other, TOKEN, 2).started is False


# ---------------------------------------------- setting, default, Windows


def test_default_is_off_one_guest_call_per_command():
    assert cp.batch_guest_ops_enabled() is False
    guest = FakeGuest()
    result = _push(["echo a", "echo b", "echo c"], guest)
    assert len(guest.calls) == 3 and not guest.batches
    assert result.ok is True


def _profile(tmp_path, text):
    path = tmp_path / "host.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_the_profile_setting_turns_batching_on(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  batch_guest_ops: true\n"))
    assert cp.batch_guest_ops_enabled() is True
    guest = FakeGuest()
    _push(["echo a", "echo b", "echo c"], guest)
    assert len(guest.calls) == 1 and guest.batches


@pytest.mark.parametrize(
    "text",
    [
        "esxi:\n  ip: 192.0.2.1\n",
        "config_push:\n  batch_guest_ops: false\n",
        "config_push:\n  batch_guest_ops: 'true'\n",  # a string is not a yes
        "config_push: nonsense\n",
        "just: [unclosed\n",
        "",
    ],
)
def test_anything_but_a_real_true_keeps_batching_off(tmp_path, text):
    cp.initialise(_profile(tmp_path, text))
    assert cp.batch_guest_ops_enabled() is False


def test_a_missing_profile_file_keeps_batching_off(tmp_path):
    cp.initialise(str(tmp_path / "missing.yml"))
    assert cp.batch_guest_ops_enabled() is False


def test_a_windows_guest_is_not_batched_by_the_linux_setting_alone(tmp_path):
    """The Linux switch does not batch a Windows guest: it has a switch of its own (tests/test_guest_batch_windows.py)."""
    cp.initialise(_profile(tmp_path, "config_push:\n  batch_guest_ops: true\n"))
    guest = FakeGuest()
    node = SimpleNamespace(name="W1", image="Windows 10 Pro Education")
    esxi = MagicMock()
    with (
        patch.object(cp, "guest_credentials_for_image", return_value=("u", "p")),
        patch.object(cp, "run_command_in_guest", guest),
        patch.object(cp, "_resume_suspended"),
        patch.object(cp, "_wake_sleeping_windows"),
    ):
        cp._push_via_guest_ops(node, ["echo a", "echo b", "echo c"], esxi)
    assert len(guest.calls) == 3 and not guest.batches


def test_a_batch_of_one_command_is_a_plain_call():
    guest = FakeGuest()
    result = _push(["echo only"], guest, batch=True)
    assert len(guest.calls) == 1 and not guest.batches
    assert result.commands[0].output == "only\n"


def test_the_host_form_offers_the_setting_off_by_default():
    from app import connection_settings

    assert (
        connection_settings.effective_defaults()["config_push.batch_guest_ops"]
        == "false"
    )
    document = connection_settings.build_document(
        {"config_push.batch_guest_ops": "true"}
    )
    assert document["config_push"]["batch_guest_ops"] is True
    assert document["config_push"]["batch_guest_ops_windows"] is False
