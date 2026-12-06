"""
Config-push engine: sends a device-name-keyed list of raw CLI commands to
each device, transport auto-selected from its role/env (already known
from the live topology graph) - GNS3 console devices go over Telnet via
Netmiko, ESXi-hosted VMs go over pyvmomi's Guest Operations API. Per the
project's design: stop pushing a device's remaining
commands on its first failure, but always continue on to the next
device - implemented by catching/recording failures per-device rather
than letting one raise out of push_all.

Deliberately NOT using Netmiko's send_config_set()/enable() abstractions
- commands are sent exactly as given, one at a time, uniformly across
the whole heterogeneous device mix (Cisco IOS, VPCS, Linux, Windows).
That's the whole reason this project's config file holds raw command
lists instead of a structured/templated schema: a uniform "send this
verbatim" transport works across all of them without a per-vendor
renderer. send_command_timing() (not the stricter, prompt-pattern-based
send_command()) is used for the same reason - it tolerates the prompt
actually changing mid-sequence (e.g. after "configure terminal"),
which a family of commands representing modal CLI transitions needs.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from loguru import logger
from pydantic import BaseModel, Field, model_validator
from src.graph.blocks.generic_node import GenericNode
from src.graph.environment import Environment
from src.settings import Settings

from app import (
    esxi_serial,
    guest_batch,
    push_directives,
    serial_agent,
    telnet_markers,
)
from app.esxi_serial import serial_port_of
from app.gns3_state import NoLiveProject, compute_load, list_live_nodes
from app.guest_ops import (
    _GUEST_OPS_TIMEOUT_SECONDS,
    command_may_have_run,
    guest_credentials_for_image,
    run_command_in_guest,
    run_powershell_script_in_guest,
    timed_out,
)

# (device, commands done, commands total) - lets a long push report its progress.
ProgressCallback = Callable[[str, int, int], None]

# The `config_push` section of the active host profile (see initialise). Each switch is off unless the profile says true:
#   batch_guest_ops          Linux guests: consecutive ordinary commands as ONE guest-operations call (app/guest_batch.py)
#   batch_guest_ops_windows  the same for Windows guests, as a PowerShell script - independent of the Linux switch
#   telnet_error_markers     GNS3 console devices: a command whose output holds a known error text fails (app/telnet_markers.py)
#   telnet_extra_error_markers  (a list) more texts for that, for every console device
_batch_guest_ops = False
_batch_guest_ops_windows = False
_telnet_error_markers = False
_telnet_extra_markers: tuple[str, ...] = ()


def _profile_section(settings_path: str | None) -> dict:
    if not settings_path:
        return {}
    try:
        data = yaml.safe_load(Path(settings_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        # the normal settings loading reports an unreadable profile; the switches just stay off
        logger.warning(f"config_push settings: profile not readable: {exc}")
        return {}
    section = data.get("config_push") if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


def _switch(section: dict, key: str) -> bool:
    if key not in section:
        return False
    value = section[key]
    if not isinstance(value, bool):
        logger.error(
            f"config_push.{key} must be true or false, not {value!r}: it stays off"
        )
        return False
    if value:
        logger.info(f"config push: {key} is on")
    return value


def initialise(settings_path: str | None) -> None:
    """Reads the `config_push` switches from the host profile; no profile, no key or an invalid value means off."""
    global _batch_guest_ops, _batch_guest_ops_windows, _telnet_error_markers
    global _telnet_extra_markers
    section = _profile_section(settings_path)
    _batch_guest_ops = _switch(section, "batch_guest_ops")
    _batch_guest_ops_windows = _switch(section, "batch_guest_ops_windows")
    _telnet_error_markers = _switch(section, "telnet_error_markers")
    extras = section.get("telnet_extra_error_markers")
    if isinstance(extras, list) and all(isinstance(e, str) for e in extras):
        _telnet_extra_markers = tuple(e.strip() for e in extras if e.strip())
    else:
        if extras is not None:
            logger.error(
                "config_push.telnet_extra_error_markers must be a list of texts: ignored"
            )
        _telnet_extra_markers = ()


def batch_guest_ops_enabled() -> bool:
    return _batch_guest_ops


def batch_guest_ops_windows_enabled() -> bool:
    return _batch_guest_ops_windows


def telnet_error_markers_enabled() -> bool:
    return _telnet_error_markers


_NETMIKO_CONNECT_TIMEOUT_SECONDS = 20

# USB HID usage 0xE1 (left shift) on the virtual keyboard: wakes a sleeping guest, types nothing.
_WAKE_KEY_CODE = (0xE1 << 16) | 7
_WAKE_WAIT_SECONDS = 20
_WAKE_POLL_SECONDS = 2
_RESUME_WAIT_SECONDS = 120

# Minimal, deliberately narrow: only recognized for the cisco_ios_telnet
# device type, where these prefixes are well-established. No attempt is
# made to detect failures on the generic_telnet fallback (VPCS, unknown
# devices) - there's no reliable, vendor-neutral signal for that, so
# those commands are always recorded as "ok" (best-effort, not verified).
_IOS_ERROR_MARKERS = ("% invalid", "% incomplete", "% unrecognized", "% ambiguous")


class CommandResult(BaseModel):
    command: str
    output: str
    ok: bool


# A long push must not produce a gigantic answer: beyond this many executed commands
# only the failed ones and the last few are kept in the result (see _compact).
MAX_RESULT_COMMANDS = 300
_KEPT_TAIL = 50
_COMPACT_OUTPUT_CHARS = 2000


MAX_COMMAND_TIMEOUT_SECONDS = 3600


class DeviceSpec(BaseModel):
    """
    One device's push: just a command list, or - to choose the way in - an object.
    via: "auto" (guest operations when VMware Tools runs, else the serial console if the
    VM has one), "guest_ops" or "serial". profile/username/password only matter for the
    serial console (default: by image, and the template catalog's account).
    continue_on_error: keep running the remaining commands after one that failed (a ping
    without answer, a grep without hit); the device still counts as failed. Default: stop at
    the first failing command. A command that could not even be started, a lost connection
    and a failed @reboot always stop the device.
    native_shell: run the commands the way the device's own shell expects them - a Cisco IOS console
    gets them in global configuration mode (entered before the first command, left again afterwards,
    also after a failure) and a Windows VM runs each one in PowerShell instead of cmd.exe; every other
    device gets them verbatim. Default: verbatim everywhere.
    command_timeout: guest operations only - the longest wait, in seconds (1 to 3600), for ONE command of the VM to end;
    unset = 60 seconds. For commands that run long (a package installation, a role setup). A batch of n commands
    (config_push.batch_guest_ops) waits n times as long. Serial consoles and GNS3 devices have their own limits and
    ignore it.
    """

    commands: list[str]
    continue_on_error: bool = False
    native_shell: bool = False
    command_timeout: int | None = Field(
        default=None, ge=1, le=MAX_COMMAND_TIMEOUT_SECONDS
    )
    via: Literal["auto", "guest_ops", "serial"] = "auto"
    profile: str | None = None
    username: str | None = None
    password: str | None = None

    @model_validator(mode="after")
    def _login_is_a_pair(self) -> DeviceSpec:
        # One half alone used to be dropped without a word and the template catalog's account was used instead - the push
        # then logged in as somebody the operator never named.
        if (self.username is None) != (self.password is None):
            raise ValueError(
                "username and password go together: give both, or neither to use the template catalog's account"
            )
        return self


DeviceEntry = list[str] | DeviceSpec


def normalize(devices: dict[str, Any]) -> dict[str, DeviceSpec]:
    """Every entry as a DeviceSpec (a plain command list becomes {commands: [...], via: auto})."""
    result: dict[str, DeviceSpec] = {}
    for name, entry in devices.items():
        if isinstance(entry, DeviceSpec):
            result[name] = entry
        elif isinstance(entry, dict):
            result[name] = DeviceSpec(**entry)
        else:
            result[name] = DeviceSpec(commands=list(entry))
    return result


def _compact(results: list[CommandResult]) -> tuple[list[CommandResult], bool]:
    """Shrinks a very long per-command list to the failed commands plus the tail."""
    if len(results) <= MAX_RESULT_COMMANDS:
        return results, False
    failed = [i for i, r in enumerate(results) if not r.ok][
        : MAX_RESULT_COMMANDS - _KEPT_TAIL
    ]
    keep = sorted(set(failed) | set(range(len(results) - _KEPT_TAIL, len(results))))
    kept = [
        CommandResult(
            command=results[i].command,
            output=results[i].output[:_COMPACT_OUTPUT_CHARS],
            ok=results[i].ok,
        )
        for i in keep
    ]
    return kept, True


class DeviceResult(BaseModel):
    device: str
    transport: str
    ok: bool
    commands: list[CommandResult] = []
    error: str | None = None
    # How many commands the device was given / how many actually ran; with a very
    # long list `commands` holds only the failed ones and the tail (truncated=True).
    total_commands: int = 0
    executed: int = 0
    truncated: bool = False
    # True when the device could not be reached at all and NO command ran (still
    # booting, VMware Tools not up yet): trying the whole list again is safe.
    # False once a command was executed - repeating a half-applied config is not.
    not_ready: bool = False


def _finish(
    device: str,
    transport: str,
    ok: bool,
    results: list[CommandResult],
    total: int,
    error: str | None = None,
    not_ready: bool = False,
) -> DeviceResult:
    kept, truncated = _compact(results)
    return DeviceResult(
        device=device,
        transport=transport,
        ok=ok,
        commands=kept,
        error=error,
        not_ready=not_ready,
        total_commands=total,
        executed=0 if not_ready else len(results),
        truncated=truncated,
    )


def _netmiko_device_type(image: str) -> str:
    if "cisco ios" in image.lower():
        return "cisco_ios_telnet"
    return "generic_telnet"


def _looks_like_ios_error(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in _IOS_ERROR_MARKERS)


# A command that already names its interpreter is left alone by native_shell.
_EXPLICIT_WINDOWS_SHELL = re.compile(
    r"^\s*(?:cmd|powershell|pwsh)(?:\.exe)?(?:\s|$)", re.IGNORECASE
)


def windows_powershell_command(command: str) -> str:
    """
    The cmd.exe command line that runs `command` in PowerShell. The script travels base64-encoded
    (-EncodedCommand), so quotes, pipes and % signs reach PowerShell exactly as written instead of
    being interpreted by cmd.exe first; -OutputFormat Text keeps progress and error records out of
    the output as XML. A command that starts with cmd, powershell or pwsh is returned unchanged.
    """
    if _EXPLICIT_WINDOWS_SHELL.match(command):
        return command
    script = f"$ProgressPreference = 'SilentlyContinue'; {command}"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return (
        "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass "
        f"-OutputFormat Text -EncodedCommand {encoded}"
    )


# Commands whose output comes in late and slowly (a ping waits for every reply or timeout): netmiko's default of 2 s without
# new text ends the read too early, the rest of the output then shows up under the NEXT command - measured live on a VPCS
# console on 2026-12-06 (the answer of `ping` appeared under `echo done`; with the error markers on, that would have marked
# the wrong command as failed).
_SLOW_CONSOLE_COMMANDS = ("ping", "trace", "tracert", "traceroute")
_SLOW_CONSOLE_LAST_READ_SECONDS = 8.0


def _console_read_options(command: str) -> dict[str, float]:
    """Extra arguments of send_command_timing for a console command: a longer quiet period for ping/trace-like ones."""
    words = command.split()
    if words and words[0].lower() in _SLOW_CONSOLE_COMMANDS:
        return {"last_read": _SLOW_CONSOLE_LAST_READ_SECONDS}
    return {}


def _push_via_netmiko(
    node: GenericNode,
    commands: list[str],
    gns3_vm_ip: str,
    console_port: int,
    progress: Callable[[int, int], None] | None = None,
    continue_on_error: bool = False,
    native_shell: bool = False,
) -> DeviceResult:
    from netmiko import ConnectHandler
    from netmiko.exceptions import (
        NetmikoAuthenticationException,
        NetmikoTimeoutException,
        ReadTimeout,
    )

    if push_directives.has_directive(commands):
        return DeviceResult(
            device=node.name,
            transport="netmiko",
            ok=False,
            error=(
                "@reboot / @wait-reboot are not supported on GNS3 console devices "
                "(save the config with 'write memory'; restart the node from the GUI)"
            ),
            total_commands=len(commands),
        )

    device_type = _netmiko_device_type(node.image)
    try:
        conn = ConnectHandler(
            device_type=device_type,
            host=gns3_vm_ip,
            port=console_port,
            username="",
            password="",
            timeout=_NETMIKO_CONNECT_TIMEOUT_SECONDS,
        )
    except ReadTimeout:
        # Connected, but the device never answered the session set-up: still booting (or starved).
        return DeviceResult(
            device=node.name,
            transport="netmiko",
            ok=False,
            error="couldn't connect: the console did not answer in time (the device is still booting)",
            not_ready=True,
            total_commands=len(commands),
        )
    except (NetmikoTimeoutException, NetmikoAuthenticationException, OSError) as exc:
        return DeviceResult(
            device=node.name,
            transport="netmiko",
            ok=False,
            error=f"couldn't connect: {exc}",
            not_ready=True,
            total_commands=len(commands),
        )

    results: list[CommandResult] = []
    overall_ok = True
    not_ready = False
    config_mode = native_shell and device_type == "cisco_ios_telnet"
    in_config_mode = False
    try:
        if config_mode:
            try:
                prompt = conn.find_prompt(pattern=r"[>#]\s*$").strip()
                # GNS3 shares the console with interactive users. It may already
                # be in configuration mode; IOS rejects another "conf t" there.
                in_config_mode = bool(re.search(r"\(config[^()\r\n]*\)#$", prompt))
                if prompt.endswith("(config)#"):
                    entered = ""
                else:
                    entered = conn.send_command_timing("end") if in_config_mode else ""
                    if not _looks_like_ios_error(entered):
                        entered = conn.send_command_timing("configure terminal")
            except (ReadTimeout, ValueError):
                entered = None
            if entered is None or _looks_like_ios_error(entered):
                return DeviceResult(
                    device=node.name,
                    transport="netmiko",
                    ok=False,
                    error=(
                        "the console did not answer in time (the device is still booting)"
                        if entered is None
                        else f"could not enter configuration mode: {entered.strip()[:300]}"
                    ),
                    not_ready=entered is None,
                    total_commands=len(commands),
                )
            in_config_mode = True
        for command in commands:
            try:
                output = conn.send_command_timing(
                    command, **_console_read_options(command)
                )
            except ReadTimeout:
                # The console answered the login but then stopped answering (still booting, or
                # starved): nothing ran yet = safe to try the whole list again later.
                overall_ok = False
                if results:
                    results.append(
                        CommandResult(
                            command=command,
                            output="no answer from the console in time",
                            ok=False,
                        )
                    )
                else:
                    not_ready = True
                break
            except (OSError, EOFError) as exc:
                # The telnet session broke half way (node stopped, GNS3 VM restarted). Raised out of here it ended the
                # device as "unexpected error" and threw away what had already run - the operator could not tell which
                # commands were applied. The command that was being sent counts as failed: it may or may not have arrived.
                results.append(
                    CommandResult(
                        command=command,
                        output=f"lost the connection to the console: {exc}",
                        ok=False,
                    )
                )
                overall_ok = False
                break
            failed = device_type == "cisco_ios_telnet" and _looks_like_ios_error(output)
            if not failed and telnet_error_markers_enabled():
                marker = telnet_markers.looks_like_error(
                    node.image, output, _telnet_extra_markers
                )
                if marker is not None:
                    failed = True
                    output = (
                        f"{output}\n[marked as failed: the output contains {marker!r}]"
                    )
            results.append(CommandResult(command=command, output=output, ok=not failed))
            if progress is not None:
                progress(len(results), len(commands))
            if failed:
                overall_ok = False
                if not continue_on_error:
                    break
    finally:
        if in_config_mode:
            try:
                conn.send_command_timing(
                    "end"
                )  # never leave the console in configuration mode
            except Exception as exc:
                logger.warning(
                    f"Config push: could not leave configuration mode: {exc}"
                )
        try:
            conn.disconnect()
        except Exception as exc:
            # the session may be dead already; the results below are what counts
            logger.debug(
                f"Config push: closing the console of {node.name} failed: {exc}"
            )

    return _finish(
        node.name,
        "netmiko",
        overall_ok,
        results,
        len(commands),
        error="the console did not answer in time (the device is still booting)"
        if not_ready
        else None,
        not_ready=not_ready,
    )


def _guest_operations_ready(vm: Any) -> bool:
    return str(vm.guest.toolsRunningStatus) == "guestToolsRunning" and bool(
        vm.guest.guestOperationsReady
    )


def _resume_suspended(
    vm: Any,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """
    A VM that ESXi has suspended cannot run guest operations; powering it on resumes it where it
    stopped (nothing is lost). Waits until its VMware Tools answer again. Best effort - the push
    goes on either way and reports the real state.
    """
    from pyVmomi import vim

    if str(vm.runtime.powerState) != "suspended":
        return
    logger.info(f"Config push: VM '{vm.name}' is suspended, resuming it")
    try:
        task = vm.PowerOnVM_Task()
        while task.info.state not in (
            vim.TaskInfo.State.success,
            vim.TaskInfo.State.error,
        ):
            sleep(1)
        if task.info.state == vim.TaskInfo.State.error:
            logger.warning(
                f"Config push: could not resume '{vm.name}': {task.info.error}"
            )
            return
    except Exception as exc:
        logger.warning(f"Config push: could not resume '{vm.name}': {exc}")
        return
    deadline = clock() + _RESUME_WAIT_SECONDS
    while clock() < deadline and not _guest_operations_ready(vm):
        sleep(_WAKE_POLL_SECONDS)


def _wake_sleeping_windows(
    vm: Any,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """
    A Windows VM that sat idle goes to sleep: it stays powered on, but VMware Tools is gone and
    guest operations fail. A key press on the virtual keyboard wakes it (a few seconds). Done only
    for a powered-on VM whose Tools are not running; harmless for one that is merely booting.
    Best effort - the push goes on either way and reports the real state.
    """
    from pyVmomi import vim

    if (
        str(vm.runtime.powerState) != "poweredOn"
        or str(vm.guest.toolsRunningStatus) != "guestToolsNotRunning"
    ):
        return
    logger.info(
        f"Config push: VM '{vm.name}' has no VMware Tools, pressing a key to wake it"
    )
    try:
        vm.PutUsbScanCodes(
            vim.vm.UsbScanCodeSpec(
                keyEvents=[vim.vm.UsbScanCodeSpec.KeyEvent(usbHidCode=_WAKE_KEY_CODE)]
            )
        )
    except Exception as exc:
        logger.warning(f"Config push: could not press a key on '{vm.name}': {exc}")
        return
    deadline = clock() + _WAKE_WAIT_SECONDS
    while clock() < deadline and not _guest_operations_ready(vm):
        sleep(_WAKE_POLL_SECONDS)


def _guest_not_reachable_text(vm: Any, raw: str) -> str:
    """
    What a guest-operations failure on the very first command means, in words. The raw fault
    ('GuestOperationsUnavailable ...') says nothing about why - and for a VM that sits idle with
    no Tools the usual reason is one the push cannot fix (nothing boots), so say where to look.
    """
    power = str(vm.runtime.powerState)
    tools = str(vm.guest.toolsRunningStatus)
    if power != "poweredOn":
        what = f"the VM is {power}"
    elif tools == "guestToolsNotRunning":
        what = (
            "VMware Tools is not running in the guest. It may still be booting, or it is "
            "stuck before the operating system starts (for example no bootable disk, the "
            "firmware boot menu) - open the VM's screen to see which"
        )
    else:
        what = f"VMware Tools reports '{tools}'"
    return f"guest operations are not available: {what}.\n{raw[:300]}".strip()


def _run_guest_directive(
    vm: Any, directive: push_directives.Directive
) -> tuple[int, str]:
    """@reboot / @wait-reboot for a VM with VMware Tools: (0, text) once it is back, (1, reason) if not."""
    try:
        if directive.kind == "reboot":
            vm.RebootGuest()
        return 0, push_directives.wait_for_guest_reboot(vm, directive.timeout)
    except push_directives.RebootError as exc:
        return 1, str(exc)
    except Exception as exc:
        return 1, f"could not restart the guest ({type(exc).__name__}): {exc}"


def _push_via_guest_ops(
    node: GenericNode,
    commands: list[str],
    esxi_connection: Any,
    progress: Callable[[int, int], None] | None = None,
    continue_on_error: bool = False,
    native_shell: bool = False,
    batch: bool | None = None,
    command_timeout: int | None = None,
) -> DeviceResult:
    """
    `batch`: run consecutive ordinary commands of a Linux guest as one guest call each (guest_batch); None = the
    host profile's `config_push.batch_guest_ops`. `command_timeout`: seconds to wait for one command to end
    (DeviceSpec.command_timeout); None = 60.
    """
    per_command_timeout = (
        _GUEST_OPS_TIMEOUT_SECONDS if command_timeout is None else command_timeout
    )
    from pyVmomi import vim

    vm = esxi_connection.get_vm(node.name)
    if vm is None:
        return DeviceResult(
            device=node.name,
            transport="guest_ops",
            ok=False,
            error=f"VM '{node.name}' not found on ESXi",
            total_commands=len(commands),
        )

    creds = guest_credentials_for_image(node.image)
    if creds is None:
        return DeviceResult(
            device=node.name,
            transport="guest_ops",
            ok=False,
            error=f"no guest credentials found for image '{node.image}'",
            total_commands=len(commands),
        )
    username, password = creds
    auth = vim.vm.guest.NamePasswordAuthentication(username=username, password=password)
    guest_ops = esxi_connection.content.guestOperationsManager
    process_manager = guest_ops.processManager
    file_manager = guest_ops.fileManager
    is_windows = "windows" in node.image.lower()
    _resume_suspended(vm)
    if is_windows:
        _wake_sleeping_windows(vm)

    results: list[CommandResult] = []
    overall_ok = True
    not_ready = False

    def record(
        command: str,
        exit_code: int | None,
        output: str,
        is_directive: bool = False,
        may_be_not_ready: bool = True,
    ) -> bool:
        """Adds one command's result; False when the push has to stop here (the old per-command rules)."""
        nonlocal overall_ok, not_ready
        ok = exit_code == 0
        results.append(CommandResult(command=command, output=output, ok=ok))
        if progress is not None:
            progress(len(results), len(commands))
        if ok:
            return True
        overall_ok = False
        # exit_code None = the command could not even be started; for the
        # very first command that means "guest not ready", nothing was run.
        not_ready = (
            may_be_not_ready
            and not is_directive
            and exit_code is None
            and len(results) == 1
            # a first command that was started and then timed out is NOT "guest not ready": running it again would
            # repeat something that may still be running
            and not command_may_have_run(output)
        )
        if not_ready:
            results[0].output = _guest_not_reachable_text(vm, output)
        # Only a command that ran and returned non-zero may be skipped over.
        return continue_on_error and not is_directive and exit_code is not None

    def run_one(command: str) -> bool:
        """One command (or directive) in a guest call of its own; True if the push goes on."""
        directive = push_directives.parse(command)
        if directive is None:
            exit_code, output = run_command_in_guest(
                process_manager,
                vm,
                auth,
                windows_powershell_command(command)
                if native_shell and is_windows
                else command,
                is_windows,
                file_manager=file_manager,
                esxi_host=Settings.ESXI.IP,
                timeout=command_timeout,
            )
        else:
            exit_code, output = _run_guest_directive(vm, directive)
        return record(command, exit_code, output, is_directive=directive is not None)

    def all_one_by_one(group: list[str]) -> bool:
        for command in group:
            if not run_one(command):
                return False
        return True

    def run_batch(group: list[str]) -> bool:
        """
        Several ordinary commands in ONE guest call (guest_batch); True if the push goes on. Only when it is
        certain that none of them ran (the call could not start, or the script printed nothing) does a failed
        batch fall back to one call per command - a command is never run twice.
        """
        token = guest_batch.new_token()
        if is_windows:
            # a PowerShell script that writes its result into the guest file itself (guest_batch.build_windows_script)
            exit_code, text = run_powershell_script_in_guest(
                process_manager,
                vm,
                auth,
                lambda guest_file: guest_batch.build_windows_script(
                    group, token, guest_file, continue_on_error, native_shell
                ),
                file_manager=file_manager,
                esxi_host=Settings.ESXI.IP,
                timeout=per_command_timeout * len(group),
            )
        else:
            exit_code, text = run_command_in_guest(
                process_manager,
                vm,
                auth,
                guest_batch.build_script(group, token, continue_on_error),
                is_windows,
                file_manager=file_manager,
                esxi_host=Settings.ESXI.IP,
                timeout=per_command_timeout * len(group),
            )
        if exit_code is None and not timed_out(text):
            logger.info(
                f"{node.name}: the batch of {len(group)} commands could not be started "
                f"({text[:200]}), running them one by one"
            )
            return all_one_by_one(group)
        if exit_code is None:
            return record(
                group[0],
                None,
                f"the batch of {len(group)} commands (this is its first): {text}; "
                "its commands were not repeated",
                may_be_not_ready=False,
            )
        outcome = guest_batch.parse_output(text, token, len(group))
        if not outcome.started:
            if text.strip() == f"exit code {exit_code}":
                # the output could not be fetched: the script may well have run, so it must not run again
                return record(
                    group[0],
                    None,
                    f"the output of the batch of {len(group)} commands (this is its first) could not "
                    f"be read from the guest (exit code {exit_code}); its commands may have run "
                    "and were not repeated",
                    may_be_not_ready=False,
                )
            # the START line is the first thing the script prints: without it nothing of the script ran
            logger.warning(
                f"{node.name}: the batch script of {len(group)} commands printed no start marker "
                f"(exit code {exit_code}, {text[:200]!r}); nothing ran, running them one by one"
            )
            return all_one_by_one(group)
        if outcome.stray:
            logger.warning(
                f"{node.name}: unexpected text outside the markers of a batch: {outcome.stray[:5]}"
            )
        for command, (output, command_exit) in zip(group, outcome.finished):
            if not record(
                command,
                command_exit,
                output if output.strip() else f"exit code {command_exit}",
            ):
                return False
        if len(outcome.finished) == len(group):
            return True
        # The script ended early without a failure that explains it (a command took the guest down, ...):
        # the command it was in is reported as failed, the rest is NOT run - it may have run, nobody knows.
        position = len(outcome.finished)
        if outcome.unfinished is not None:
            detail = (
                f"{outcome.unfinished_output}\n" if outcome.unfinished_output else ""
            )
            note = "the batch script ended while this command was running; its result is unknown"
        else:
            detail = ""
            note = "the batch script ended before this command; it may not have run"
        record(
            group[position],
            None,
            f"{detail}[{note}, the remaining commands were not run]",
            may_be_not_ready=False,
        )
        return False

    # Linux and Windows have a setting each (config_push.batch_guest_ops / batch_guest_ops_windows); an explicit `batch`
    # decides for the guest at hand.
    use_batches = (
        (batch_guest_ops_windows_enabled() if is_windows else batch_guest_ops_enabled())
        if batch is None
        else batch
    )
    for step in guest_batch.plan(commands, use_batches, windows=is_windows):
        if step.kind == "batch":
            go_on = run_batch(step.commands)
        else:
            go_on = run_one(step.commands[0])
        if not go_on:
            break

    return _finish(
        node.name,
        "guest_ops",
        overall_ok,
        results,
        len(commands),
        not_ready=not overall_ok and not_ready,
    )


def _push_via_serial(
    node: GenericNode,
    spec: DeviceSpec,
    esxi_connection: Any,
    progress: Callable[[int, int], None] | None = None,
) -> DeviceResult:
    """
    Logs in on the VM's serial console (see app/serial_agent.py) and runs the commands.
    A console that cannot be reached or does not show a prompt yet counts as "not ready"
    (nothing ran, safe to retry); wrong credentials and failed commands do not.
    """
    total = len(spec.commands)

    def failed(error: str, not_ready: bool = False) -> DeviceResult:
        return DeviceResult(
            device=node.name,
            transport="serial",
            ok=False,
            error=error,
            not_ready=not_ready,
            total_commands=total,
        )

    vm = esxi_connection.get_vm(node.name)
    if vm is None:
        return failed(f"VM '{node.name}' not found on ESXi")
    port = serial_port_of(vm)
    if port is None:
        return failed(
            f"VM '{node.name}' has no serial console - enable it first "
            f"(POST /nodes/{node.name}/serial/enable, or the node's menu in the GUI)"
        )
    if str(vm.runtime.powerState) != "poweredOn":
        return failed(f"VM '{node.name}' is not powered on", not_ready=True)

    profile = (
        serial_agent.PROFILES.get(spec.profile)
        if spec.profile
        else serial_agent.profile_for_image(node.image)
    )
    if profile is None:
        return failed(
            f"no serial profile for '{spec.profile or node.image}' "
            f"(available: {', '.join(serial_agent.PROFILES)})"
        )
    if spec.username is not None and spec.password is not None:
        username, password = spec.username, spec.password
    else:
        creds = guest_credentials_for_image(node.image)
        if creds is None:
            return failed(f"no login for image '{node.image}' in the template catalog")
        username, password = creds

    agent = serial_agent.SerialAgent(
        host=Settings.ESXI.IP,
        port=port,
        profile=profile,
        username=username,
        password=password,
    )
    outcomes: list[tuple[str, int | None, str]] = []
    try:
        with agent:
            agent.login()
            serial_agent.run_commands(
                agent,
                spec.commands,
                on_progress=progress,
                results=outcomes,
                continue_on_error=spec.continue_on_error,
            )
    except serial_agent.LoginFailed as exc:
        return failed(str(exc))
    except (serial_agent.AgentConnectionError, serial_agent.AgentTimeout) as exc:
        # what ran before the line broke stays in the result (the list is filled as the commands finish) - without it the
        # operator could not tell which commands were already applied
        if not outcomes:
            return failed(str(exc), not_ready=True)
        return _finish(
            node.name,
            "serial",
            False,
            _serial_command_results(outcomes),
            total,
            error=str(exc),
        )

    results = _serial_command_results(outcomes)
    ok = len(results) == total and all(r.ok for r in results)
    return _finish(node.name, "serial", ok, results, total)


def _serial_command_results(
    outcomes: list[tuple[str, int | None, str]],
) -> list[CommandResult]:
    return [
        CommandResult(
            command=command,
            output=output
            if code is not None
            else f"timed out waiting for the command to finish\n{output}".strip(),
            ok=code == 0,
        )
        for command, code, output in outcomes
    ]


# How long a push waits for a device that is still booting. A router image on a small GNS3 VM can
# take a quarter of an hour (measured: ~11 minutes for IOSv with four of them booting at once).
DEFAULT_WAIT_SECONDS = 900


def _is_network_device(name: str, spec: DeviceSpec, app: Any) -> bool:
    """
    A router, switch or firewall: a GNS3 node, or an ESXi appliance that is configured over its serial console. The VMs
    behind them (guest operations) can only be configured and checked once these carry traffic, so they come second.
    """
    try:
        node = app.state.graph.nodes.get(name)
        if node is None:
            return False
        if node.env == Environment.ON_GNS3:
            return True
        if node.env == Environment.ON_ESXI:
            return spec.via == "serial" or (
                spec.via == "auto" and _is_serial_appliance(node)
            )
    except Exception as exc:
        # a push must not fail on its ordering - but the fallback order is not silent
        logger.warning(
            f"Could not tell if {name!r} is a network device ({exc}); pushing it in the second group"
        )
    return False


def _split_by_kind(devices: dict[str, Any], app: Any) -> tuple[dict, dict]:
    """(network devices, everything else), each in the given order."""
    specs = normalize(devices)
    network = {
        name: devices[name]
        for name in devices
        if _is_network_device(name, specs[name], app)
    }
    return network, {n: e for n, e in devices.items() if n not in network}


def _wait_and_push(
    pending: dict[str, Any],
    app: Any,
    deadline: float,
    interval_seconds: int,
    sleep: Any,
    on_progress: ProgressCallback | None,
    on_waiting: Callable[[list[str]], None] | None,
) -> dict[str, DeviceResult]:
    final: dict[str, DeviceResult] = {}
    while pending:
        for result in push_all(pending, app, on_progress):
            final[result.device] = result
        pending = {
            name: commands
            for name, commands in pending.items()
            if name in final and final[name].not_ready
        }
        if on_waiting is not None:
            on_waiting(sorted(pending))
        if not pending or time.monotonic() + interval_seconds > deadline:
            break
        logger.info(
            f"Config push: waiting for {sorted(pending)} to become reachable "
            f"(retrying in {interval_seconds}s)"
        )
        sleep(interval_seconds)
    return final


def push_all_waiting(
    devices: dict[str, Any],
    app: Any,
    wait_seconds: int = DEFAULT_WAIT_SECONDS,
    interval_seconds: int = 15,
    sleep: Any = time.sleep,
    on_progress: ProgressCallback | None = None,
    on_waiting: Callable[[list[str]], None] | None = None,
) -> list[DeviceResult]:
    """
    push_all that does not give up on devices that are still booting (after a deploy,
    a resume or a power-on): a device that could not be reached at all and ran no
    command (DeviceResult.not_ready) is tried again every `interval_seconds`, up
    to `wait_seconds` (per group: the network devices and the VMs each get that long). A device where a command already ran or failed is never
    repeated - re-sending a half-applied config could do harm.
    Routers, switches and firewalls go first and are waited for; the VMs follow
    only then, because their commands (and the checks in them, e.g. a ping to the
    internet) need the network to carry traffic - measured: VMs configured while the
    switch was still booting failed their internet check and had to be repeated.
    `on_waiting(names)` is told which devices are being waited for.
    """
    network, guests = _split_by_kind(devices, app)
    final: dict[str, DeviceResult] = {}
    for group in (network, guests):
        if group:
            # Each group waits for up to `wait_seconds` from ITS start. One budget for both let a switch that never came
            # up use all of it, and the VMs after it then got a single try and no waiting at all.
            deadline = time.monotonic() + wait_seconds
            final.update(
                _wait_and_push(
                    group,
                    app,
                    deadline,
                    interval_seconds,
                    sleep,
                    on_progress,
                    on_waiting,
                )
            )
    return [final[name] for name in devices if name in final]


def _log_result(result: DeviceResult) -> None:
    """One line per device - never the commands or the device's output, which can hold secrets."""
    if result.ok:
        logger.info(
            f"Config push to {result.device} ({result.transport}): ok, "
            f"{result.executed} command(s)"
        )
        return
    where = (
        f", stopped after {result.executed} of {result.total_commands} command(s)"
        if result.executed
        else ""
    )
    logger.warning(
        f"Config push to {result.device} ({result.transport}): FAILED{where}"
        f"{f' - {result.error}' if result.error else ''}"
    )


def _esxi_transport(node: GenericNode, spec: DeviceSpec, esxi_connection: Any) -> str:
    """guest_ops or serial for an ESXi VM: as asked, else guest operations when VMware Tools is up, else the serial console if the VM has one."""
    if spec.via != "auto":
        return spec.via
    vm = esxi_connection.get_vm(node.name)
    if vm is not None:
        if str(vm.guest.toolsRunningStatus) == "guestToolsRunning":
            return "guest_ops"
        if serial_port_of(vm) is not None:
            return "serial"
        if _is_serial_appliance(node):
            return "serial"  # the console gets set up by _ensure_serial, there is no other way in
    return "guest_ops"


def _is_serial_appliance(node: GenericNode) -> bool:
    """MikroTik/pfSense/OPNsense: appliances that never run VMware Tools, so serial is their only way in."""
    profile = serial_agent.profile_for_image(node.image)
    return profile is not None and profile.name != "linux"


def _ensure_serial(node: GenericNode, app: Any) -> str | None:
    """
    Gives the VM a serial console if it has none (this briefly powers it off and on again,
    see app/esxi_serial.py). Returns an error text, None when the console exists afterwards.
    A Linux guest only gets here when serial was asked for explicitly or it is an appliance
    without VMware Tools - a VM that merely has not booted its Tools yet is never power-cycled.
    """
    vm = app.state.esxi_connection.get_vm(node.name)
    if vm is None:
        return f"VM '{node.name}' not found on ESXi"
    if serial_port_of(vm) is not None:
        return None
    logger.warning(
        f"Config push: VM '{node.name}' has no serial console yet, setting it up"
    )
    try:
        esxi_serial.enable(app, node.name)
    except esxi_serial.SerialSetupError as exc:
        return f"the serial console of '{node.name}' could not be set up automatically: {exc}"
    return None


_STARVED_CPU_PERCENT = 95


def _with_load_hint(error: str | None, app: Any) -> str | None:
    """
    A console that stays unreachable on a GNS3 VM whose CPU is saturated is not 'broken' - the
    images are starved while booting. Say so; the operator can then give the VM more vCPUs
    (a GNS3 VM deployed through this program gets 4).
    """
    load = compute_load(app.state.gns3_vm_ip, Settings.GNS3.PORT)
    cpu = load["cpu"] if load else None
    if cpu is None or cpu < _STARVED_CPU_PERCENT:
        return error
    return (
        f"{error or 'console not reachable'} - the GNS3 VM's CPU is at {cpu:.0f}%, so the "
        f"router/switch images are starved and boot very slowly (or never); give the GNS3 VM "
        f"more vCPUs"
    )


def push_all(
    devices: dict[str, Any],
    app: Any,
    on_progress: ProgressCallback | None = None,
) -> list[DeviceResult]:
    """
    Pushes every device's commands (a list, or a DeviceSpec choosing the way in) and
    returns one result per device. `on_progress(device, done, total)` is called after
    each command.
    """
    specs = normalize(devices)
    logger.info(
        f"Config push started for {len(specs)} device(s): {list(specs)} "
        f"({sum(len(spec.commands) for spec in specs.values())} command(s) in total)"
    )
    results: list[DeviceResult] = []

    live_by_name: dict[str, dict] = {}
    live_error: str | None = None
    try:
        live_by_name = {n["name"]: n for n in list_live_nodes(app)}
    except NoLiveProject as exc:
        live_error = str(exc)

    # Network devices before VMs (see push_all_waiting); the results go back in the order asked for
    ordered = sorted(
        specs.items(), key=lambda item: not _is_network_device(item[0], item[1], app)
    )
    for device_name, spec in ordered:
        try:
            commands = spec.commands

            def progress(done: int, total: int, name: str = device_name) -> None:
                if on_progress is not None:
                    on_progress(name, done, total)

            node = app.state.graph.nodes.get(device_name)
            if node is None:
                results.append(
                    DeviceResult(
                        device=device_name,
                        transport="n/a",
                        ok=False,
                        error="not found in topology",
                        total_commands=len(commands),
                    )
                )
                continue

            if node.env == Environment.ON_GNS3:
                live = live_by_name.get(device_name)
                if live is None:
                    results.append(
                        DeviceResult(
                            device=device_name,
                            transport="netmiko",
                            ok=False,
                            error=live_error or "no live console info for this node",
                            total_commands=len(commands),
                        )
                    )
                    continue
                console_port = live.get("console")
                if live.get("console_type") != "telnet" or console_port is None:
                    results.append(
                        DeviceResult(
                            device=device_name,
                            transport="netmiko",
                            ok=False,
                            error=f"no telnet console available (type={live.get('console_type')!r})",
                            total_commands=len(commands),
                        )
                    )
                    continue
                result = _push_via_netmiko(
                    node,
                    commands,
                    app.state.gns3_vm_ip,
                    console_port,
                    progress,
                    spec.continue_on_error,
                    spec.native_shell,
                )
                if result.not_ready:
                    result.error = _with_load_hint(result.error, app)
                results.append(result)
            elif node.env == Environment.ON_ESXI:
                if _esxi_transport(node, spec, app.state.esxi_connection) == "serial":
                    setup_error = _ensure_serial(node, app)
                    if setup_error is not None:
                        results.append(
                            DeviceResult(
                                device=device_name,
                                transport="serial",
                                ok=False,
                                error=setup_error,
                                total_commands=len(commands),
                            )
                        )
                    else:
                        results.append(
                            _push_via_serial(
                                node, spec, app.state.esxi_connection, progress
                            )
                        )
                else:
                    # only when the device asks for it, so the call stays what it always was for everything else
                    extra = (
                        {}
                        if spec.command_timeout is None
                        else {"command_timeout": spec.command_timeout}
                    )
                    results.append(
                        _push_via_guest_ops(
                            node,
                            commands,
                            app.state.esxi_connection,
                            progress,
                            spec.continue_on_error,
                            spec.native_shell,
                            **extra,
                        )
                    )
            else:
                results.append(
                    DeviceResult(
                        device=device_name,
                        transport="n/a",
                        ok=False,
                        error=f"node environment {node.env.name} has no config-push transport",
                        total_commands=len(commands),
                    )
                )
        except Exception as exc:
            # Whatever a transport raises that it did not foresee ends this device only.
            logger.opt(exception=exc).warning(
                f"Config push to {device_name} failed unexpectedly: {exc}"
            )
            results.append(
                DeviceResult(
                    device=device_name,
                    transport="n/a",
                    ok=False,
                    error=f"unexpected error ({type(exc).__name__}): {str(exc)[:300]}",
                    total_commands=len(spec.commands),
                )
            )

    position = {name: index for index, name in enumerate(specs)}
    results.sort(key=lambda result: position.get(result.device, len(position)))
    for result in results:
        _log_result(result)
    logger.info(
        f"Config push finished: {sum(r.ok for r in results)}/{len(results)} device(s) ok"
    )
    return results
