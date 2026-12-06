"""
Error markers for console (Telnet) devices per image family (`config_push.telnet_error_markers`, app/telnet_markers.py).
The outputs below are what the devices print for a rejected command; the VPCS ones are written down from the VPCS
source and still have to be compared with a real VPCS console (README, live checks).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app.config_push as cp
from app import connection_settings, telnet_markers

IOS_UNKNOWN = "% Unknown command or computer name, or unable to find computer address"
VPCS_BAD = 'Bad command: "foo". Use ? for help.'
VPCS_UNREACHABLE = "host (10.0.0.9) not reachable"
VPCS_PING_OK = (
    "84 bytes from 10.0.0.2 icmp_seq=1 ttl=64 time=0.411 ms\n"
    "84 bytes from 10.0.0.2 icmp_seq=2 ttl=64 time=0.538 ms"
)
IOS_SHOW = (
    "Cisco IOS Software, IOSv Software (VIOS-ADVENTERPRISEK9-M), Version 15.9(3)M6"
)


@pytest.fixture(autouse=True)
def _defaults():
    cp.initialise(None)
    yield
    cp.initialise(None)


def _profile(tmp_path, text):
    path = tmp_path / "host.yml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _push(image, outputs, commands=None, **kwargs):
    node = SimpleNamespace(name="D1", image=image)
    conn = MagicMock()
    conn.send_command_timing.side_effect = list(outputs)
    commands = commands or [f"cmd{n}" for n in range(len(outputs))]
    with patch("netmiko.ConnectHandler", return_value=conn):
        return cp._push_via_netmiko(node, commands, "127.0.0.1", 1, **kwargs)


# ---------------------------------------------------------------- the tables


def test_families_come_from_the_image_name():
    assert (
        telnet_markers.family_of("Cisco IOSv 15.9") == "cisco_ios"
    )  # the same test as _netmiko_device_type
    assert telnet_markers.family_of("VPCS") == "vpcs"
    assert telnet_markers.family_of("vpcs 0.8.3") == "vpcs"
    assert telnet_markers.family_of("Cisco IOS") == "cisco_ios"
    assert telnet_markers.family_of("Debian 12") is None


@pytest.mark.parametrize(
    "image, output, marker",
    [
        ("VPCS", VPCS_BAD, "bad command:"),
        ("VPCS", VPCS_UNREACHABLE, ") not reachable"),
        ("Cisco IOS", IOS_UNKNOWN, "% unknown command"),
    ],
)
def test_a_rejected_command_is_recognised(image, output, marker):
    assert telnet_markers.looks_like_error(image, output) == marker


@pytest.mark.parametrize(
    "image, output",
    [
        ("VPCS", VPCS_PING_OK),
        ("VPCS", "PC1> show ip\nNAME        : PC1[1]\nIP/MASK     : 10.0.0.2/24"),
        ("VPCS", "PC1 : 10.0.0.2 255.255.255.0 gateway 10.0.0.1"),
        ("Cisco IOS", IOS_SHOW),
        ("Cisco IOS", "interface description: this is not an invalid one"),
    ],
)
def test_a_good_output_is_not_marked(image, output):
    assert telnet_markers.looks_like_error(image, output) is None


def test_a_family_table_does_not_apply_to_another_family():
    assert telnet_markers.looks_like_error("Cisco IOS", VPCS_BAD) is None
    assert telnet_markers.looks_like_error("VPCS", IOS_UNKNOWN) is None
    assert telnet_markers.looks_like_error("Debian 12", VPCS_BAD) is None


def test_extra_markers_apply_to_every_image_not_case_sensitive():
    extra = ("% Bad IP address",)
    assert telnet_markers.looks_like_error("Debian 12", "% bad ip address", extra)
    assert telnet_markers.looks_like_error("VPCS", "ok", extra) is None


# ----------------------------------------------------------------- the push


def test_by_default_nothing_changes_for_a_vpcs_console():
    result = _push("VPCS", [VPCS_BAD, VPCS_UNREACHABLE])
    assert result.ok and [c.ok for c in result.commands] == [True, True]


def test_by_default_ios_keeps_its_four_markers_only():
    result = _push(
        "Cisco IOS", [IOS_UNKNOWN, "% Invalid input detected at '^' marker."]
    )
    # the unknown-command text is not one of the four: it passes; the second one fails and stops the push
    assert [c.ok for c in result.commands] == [True, False]


def test_with_the_switch_a_bad_vpcs_command_fails_and_stops_the_push(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  telnet_error_markers: true\n"))
    result = _push("VPCS", [VPCS_PING_OK, VPCS_BAD, VPCS_PING_OK])
    assert not result.ok
    assert [c.ok for c in result.commands] == [True, False]
    assert "bad command:" in result.commands[1].output
    assert result.commands[1].output.startswith(VPCS_BAD)


def test_with_the_switch_a_push_can_carry_on_after_a_failing_vpcs_command(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  telnet_error_markers: true\n"))
    result = _push("VPCS", [VPCS_UNREACHABLE, VPCS_PING_OK], continue_on_error=True)
    assert not result.ok
    assert [c.ok for c in result.commands] == [False, True]


def test_with_the_switch_a_good_vpcs_output_stays_ok(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  telnet_error_markers: true\n"))
    result = _push(
        "VPCS", [VPCS_PING_OK, "Saving startup configuration to startup.vpc\n done"]
    )
    assert result.ok


def test_with_the_switch_ios_unknown_command_fails(tmp_path):
    cp.initialise(_profile(tmp_path, "config_push:\n  telnet_error_markers: true\n"))
    result = _push("Cisco IOS", [IOS_SHOW, IOS_UNKNOWN])
    assert [c.ok for c in result.commands] == [True, False]


def test_extra_markers_need_the_switch(tmp_path):
    cp.initialise(
        _profile(
            tmp_path,
            "config_push:\n  telnet_extra_error_markers:\n    - '% Bad IP address'\n",
        )
    )
    assert _push("Cisco IOS", ["% Bad IP address"]).ok
    cp.initialise(
        _profile(
            tmp_path,
            "config_push:\n  telnet_error_markers: true\n"
            "  telnet_extra_error_markers:\n    - '% Bad IP address'\n",
        )
    )
    assert not _push("Cisco IOS", ["% BAD IP ADDRESS"]).ok


@pytest.mark.parametrize(
    "text",
    [
        "config_push:\n  telnet_error_markers: 'true'\n",
        "config_push:\n  telnet_error_markers: 1\n",
        "config_push: {}\n",
        "",
    ],
)
def test_anything_but_a_real_true_keeps_the_switch_off(tmp_path, text):
    cp.initialise(_profile(tmp_path, text))
    assert cp.telnet_error_markers_enabled() is False


@pytest.mark.parametrize("bad", ["nonsense", "{a: 1}", "[1, 2]", "[a, [b]]"])
def test_invalid_extra_markers_are_ignored(tmp_path, bad):
    cp.initialise(
        _profile(
            tmp_path,
            f"config_push:\n  telnet_error_markers: true\n  telnet_extra_error_markers: {bad}\n",
        )
    )
    assert cp._telnet_extra_markers == ()


# ---------------------------------------------------------------- the form


def test_the_host_form_offers_the_markers_off_and_empty():
    defaults = connection_settings.effective_defaults()
    assert defaults["config_push.batch_guest_ops_windows"] == "false"
    assert defaults["config_push.telnet_error_markers"] == "false"
    assert defaults["config_push.telnet_extra_error_markers"] == ""
    fields = {
        field["key"]: field
        for group in connection_settings.schema()
        for field in group["fields"]
    }
    assert fields["config_push.telnet_error_markers"]["type"] == "boolean"
    assert fields["config_push.batch_guest_ops_windows"]["type"] == "boolean"
    assert fields["config_push.telnet_extra_error_markers"]["type"] == "list"
    assert fields["config_push.telnet_extra_error_markers"]["optional"] is True


def test_the_form_keeps_the_new_keys_when_it_writes_a_profile():
    document = connection_settings.build_document(
        {
            "config_push.batch_guest_ops_windows": "true",
            "config_push.telnet_error_markers": "true",
            "config_push.telnet_extra_error_markers": "% Bad IP address\n  a, b  \n",
        }
    )
    assert document["config_push"] == {
        "batch_guest_ops": False,
        "batch_guest_ops_windows": True,
        "telnet_error_markers": True,
        "telnet_extra_error_markers": ["% Bad IP address", "a, b"],
    }


def test_the_form_reads_the_extras_back_as_lines():
    assert connection_settings.field_string(["a", "b"]) == "a\nb"


def test_too_many_or_too_long_extra_markers_are_refused():
    key = "config_push.telnet_extra_error_markers"
    with pytest.raises(ValueError):
        connection_settings.validate_fields({key: "\n".join(["x"] * 51)})
    with pytest.raises(ValueError):
        connection_settings.validate_fields({key: "y" * 201})
    assert connection_settings.validate_fields({key: ""}) == {key: []}


def test_the_example_files_name_the_new_switches():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for name in ("settings.example.yml", "host_defaults.example.yml"):
        text = (root / name).read_text(encoding="utf-8")
        for key in (
            "batch_guest_ops_windows",
            "telnet_error_markers",
            "telnet_extra_error_markers",
        ):
            assert key in text, (name, key)


def test_ping_like_console_commands_get_a_longer_quiet_period():
    node = SimpleNamespace(name="D1", image="VPCS")
    conn = MagicMock()
    conn.send_command_timing.side_effect = ["", "", "", ""]
    commands = ["ip 10.0.0.2/24", "ping 10.0.0.9 -c 1", "PING 10.0.0.9", "show ip"]
    with patch("netmiko.ConnectHandler", return_value=conn):
        cp._push_via_netmiko(node, commands, "127.0.0.1", 1)
    calls = conn.send_command_timing.call_args_list
    assert [c.kwargs for c in calls] == [
        {},
        {"last_read": 8.0},
        {"last_read": 8.0},
        {},
    ]
