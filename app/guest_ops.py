"""
Shared pyvmomi Guest Operations helpers - credential lookup and one-
command-at-a-time execution, used by app/config_push.py (pushing a
device's raw command list). Originally factored out once a second
consumer (a now-removed ESXi VM serial-console feature's one-off
guest-side console=ttyS0 setup) needed the exact same two things, same
reasoning as app/tcp_bridge.py.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from loguru import logger
from src.connections.api_handler import APIHandler
from src.graph.environment import normalize_template_name
from src.settings import Settings

_GUEST_OPS_TIMEOUT_SECONDS = 60
_GUEST_OPS_POLL_INTERVAL_SECONDS = 1.0


def guest_credentials_for_image(image: str) -> tuple[str, str] | None:
    """
    The `root` user/password pair (parallel lists, index-matched) from
    the ESXi Template-API's per-template metadata for the given image,
    falling back to the first pair if no `root` entry exists (e.g. the
    Windows templates, which only ever list one non-root account),
    confirmed live on the lab's real infrastructure (e.g. debian:
    users=[junioradmin, root], passwords=[junioradmin, <root password>]). Real bug found live: the first pair (junioradmin on
    every Linux template) has no passwordless sudo configured, so
    config-push commands needing root - i.e. almost anything that
    actually configures the guest - failed silently (guest-ops only
    ever reports an exit code, never *why* a command failed). Mirrors
    APIHandler.find_esxi_template_file's own lenient-name-match pattern
    rather than adding a new endpoint.
    """
    data = APIHandler.get(f"{Settings.API.ESXI_TEMPLATE_SERVER_URL}/api/templates")
    normalized = normalize_template_name(image)
    for template in data["templates"]:
        if normalize_template_name(template["name"]) != normalized:
            continue
        users = template.get("users") or []
        passwords = template.get("passwords") or []
        if not users or not passwords:
            return None
        for user, password in zip(users, passwords):
            if user.lower() == "root":
                return user, password
        return users[0], passwords[0]
    return None


def wait_for_guest_process(
    process_manager, vm, auth, pid: int, timeout: float | None = None
) -> int | None:
    """Polls until the guest process exits, or returns None on timeout (default 60 seconds)."""
    deadline = time.monotonic() + (
        _GUEST_OPS_TIMEOUT_SECONDS if timeout is None else timeout
    )
    while time.monotonic() < deadline:
        procs = process_manager.ListProcessesInGuest(vm, auth, [pid])
        if procs and procs[0].endTime is not None:
            return procs[0].exitCode
        time.sleep(_GUEST_OPS_POLL_INTERVAL_SECONDS)
    return None


# run_command_in_guest returns exit code None both for "never started" and for "started, but what became of it is not known".
# Only the first is safe to run again later; these texts mark the second (see command_may_have_run / timed_out).
_TIMED_OUT_PREFIX = "timed out after "


def _timed_out_text(seconds: float) -> str:
    return f"{_TIMED_OUT_PREFIX}{seconds:g} s waiting for the command to finish (it may still be running in the guest)"


_LOST_GUEST_TEXT = "lost contact with the guest while waiting for the command"


def timed_out(output: str) -> bool:
    """True for the output of a command that was started and did not end in time (whatever the time limit was)."""
    return output.startswith(_TIMED_OUT_PREFIX)


def command_may_have_run(output: str) -> bool:
    """True for the output of a command that was started and then timed out or lost its guest - not safe to repeat."""
    return timed_out(output) or output.startswith(_LOST_GUEST_TEXT)


_MAX_OUTPUT_CHARS = 20_000
# The text of a timeout with the default limit (what the tests of the callers use as a stand-in).
TIMED_OUT_TEXT = _timed_out_text(_GUEST_OPS_TIMEOUT_SECONDS)
_GUEST_FILE_TRANSFER_TIMEOUT_SECONDS = 20


def _quote_for_bash(command: str) -> str:
    """Single-quotes the command for `bash -c`, so quotes/$/spaces in it reach bash untouched."""
    return "'" + command.replace("'", "'\\''") + "'"


def _fault_text(exc: Any) -> str:
    """
    A vSphere fault in words. str() of a fault is a dump of its fields ("(vim.fault.InvalidGuestLogin) { dynamicType = ...")
    that says nothing a person can act on; the fault's own name and message do - and a refused guest login says whose
    login it was.
    """
    name = type(exc).__name__
    message = getattr(exc, "msg", None)
    text = f"{name}: {message}" if message else name
    if name.endswith("InvalidGuestLogin"):
        text += " - the guest refused the template's account (changed password, or the account does not exist in this image)"
    return text


def _read_and_delete_guest_file(
    file_manager: Any, vm: Any, auth: Any, guest_path: str, esxi_host: str
) -> str | None:
    """
    Downloads a text file out of the guest through ESXi's guest file transfer
    (an HTTPS URL it hands out) and deletes it in the guest afterwards.
    Best effort: None if anything fails - the caller then just reports the
    exit code, which is all guest operations offer by themselves.
    """
    import requests

    try:
        info = file_manager.InitiateFileTransferFromGuest(vm, auth, guest_path)
        # ESXi writes "*" where its own hostname belongs.
        url = info.url.replace("*", esxi_host, 1)
        response = requests.get(
            url, verify=False, timeout=_GUEST_FILE_TRANSFER_TIMEOUT_SECONDS
        )
        response.raise_for_status()
        text = response.content.decode("utf-8", errors="replace")
    except Exception as exc:
        # not silent: the result then says only "exit code N", and this line says why the real text is missing
        logger.warning(
            f"Could not fetch the output {guest_path!r} from the guest: {exc!r}"
        )
        return None
    finally:
        try:
            file_manager.DeleteFileInGuest(vm, auth, guest_path)
        except Exception as exc:
            logger.warning(
                f"Could not delete the transferred file {guest_path!r} in the guest: {exc}"
            )
    return _keep_the_end(text)


def _keep_the_end(text: str) -> str:
    """
    At most 20 000 characters, the END of a longer text: what a failing command says (the error, the summary line) comes
    last - keeping the first characters kept the progress noise and cut exactly that off.
    """
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    omitted = len(text) - _MAX_OUTPUT_CHARS
    return f"[first {omitted} characters omitted]\n{text[omitted:]}"


# powershell.exe is started directly (not through cmd.exe, whose command line stops at 8191 characters) with the script as
# -EncodedCommand: base64 of UTF-16, 2.67 times the script. CreateProcess takes 32 767 characters in all.
_POWERSHELL_PATH = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
MAX_ENCODED_SCRIPT_CHARS = 30_000


def encode_powershell(script: str) -> str:
    """The script as the value of powershell -EncodedCommand (base64 of its UTF-16 little-endian bytes)."""
    import base64

    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def run_powershell_script_in_guest(
    process_manager: Any,
    vm: Any,
    auth: Any,
    script_for: Callable[[str], str],
    *,
    file_manager: Any,
    esxi_host: str,
    timeout: float | None = None,
) -> tuple[int | None, str]:
    """
    Runs a PowerShell script in a Windows guest as ONE guest-operations call and returns (exit code, text) like
    run_command_in_guest. `script_for(guest_file)` builds the script; it must write everything it wants back into the
    file `guest_file` itself (UTF-8) - powershell.exe is started directly, so there is no cmd.exe redirect that could
    capture it - and is fetched and deleted afterwards exactly like any command's output. A script too long for the
    command line is refused with (None, text) before anything is started.
    """
    return run_command_in_guest(
        process_manager,
        vm,
        auth,
        "",
        True,
        file_manager=file_manager,
        esxi_host=esxi_host,
        timeout=timeout,
        powershell_script=script_for,
    )


def run_command_in_guest(
    process_manager: Any,
    vm: Any,
    auth: Any,
    command: str,
    is_windows: bool,
    file_manager: Any = None,
    esxi_host: str | None = None,
    timeout: float | None = None,
    powershell_script: Callable[[str], str] | None = None,
) -> tuple[int | None, str]:
    """
    Runs one command to completion via guest-ops, waiting for its exit
    code. Returns (exit_code, output) - exit_code is None if the
    process couldn't even start (bad credentials, guest ops unavailable,
    or a timeout), with output describing which.

    Guest operations only ever report an exit code. With a `file_manager`
    (and the ESXi host's address) the command's own stdout/stderr is
    redirected to a temporary file in the guest, fetched through ESXi's guest
    file transfer and deleted again, so the output is the command's real text
    (at most 20 000 characters); if that fails the output is just
    "exit code N". The command is passed to the guest quoted, so it may
    contain quotes, $variables and pipes. `timeout` is the longest wait for the
    process to end (default 60 seconds); the result of a timeout is
    (None, <text starting "timed out after">) - the command was started and may still be running.
    """
    import uuid

    from pyVmomi import vim, vmodl

    capture = file_manager is not None and esxi_host is not None
    token = uuid.uuid4().hex[:12]
    if powershell_script is not None:
        guest_file = f"C:\\Windows\\Temp\\topo-push-{token}.out"
        encoded = encode_powershell(powershell_script(guest_file))
        if len(encoded) > MAX_ENCODED_SCRIPT_CHARS:
            return None, (
                f"the PowerShell script is too long for one guest call ({len(encoded)} of "
                f"{MAX_ENCODED_SCRIPT_CHARS} characters once encoded); nothing was started"
            )
        spec = vim.vm.guest.ProcessManager.ProgramSpec(
            programPath=_POWERSHELL_PATH,
            arguments=(
                "-NoProfile -NonInteractive -ExecutionPolicy Bypass "
                f"-OutputFormat Text -EncodedCommand {encoded}"
            ),
        )
    elif is_windows:
        guest_file = f"C:\\Windows\\Temp\\topo-push-{token}.out"
        arguments = (
            f'/c ({command}) > "{guest_file}" 2>&1' if capture else f"/c {command}"
        )
        spec = vim.vm.guest.ProcessManager.ProgramSpec(
            programPath="C:\\Windows\\System32\\cmd.exe", arguments=arguments
        )
    else:
        guest_file = f"/tmp/topo-push-{token}.out"
        script = f"{{ {command}\n}} > {guest_file} 2>&1" if capture else command
        spec = vim.vm.guest.ProcessManager.ProgramSpec(
            programPath="/bin/bash", arguments=f"-c {_quote_for_bash(script)}"
        )

    try:
        pid = process_manager.StartProgramInGuest(vm, auth, spec)
    except vmodl.MethodFault as exc:
        # Real, pre-existing bug found live (an OPNsense VM with no
        # VMware Tools installed hit this): the base vSphere API fault
        # class is `vmodl.MethodFault`, not `vim.fault.MethodFault` -
        # `vim.fault` only holds specific subtypes (InvalidLogin,
        # NoPermission, ...), not the base class itself. The original
        # `except vim.fault.MethodFault` here could never actually
        # match anything - referencing that attribute at all raises its
        # own `AttributeError('MethodFault')` from pyvmomi's lazy
        # WSDL-type lookup (confirmed directly: `hasattr(vim.fault,
        # "MethodFault")` is False in this pyvmomi version), which is
        # exactly the cryptic error this project's own logs showed
        # instead of a clean "guest ops failed" message.
        return None, _fault_text(exc)
    except Exception as exc:
        # Still a safety net beneath the fix above - any other failure
        # (not a vmodl.MethodFault at all) still returns cleanly rather
        # than breaking this function's own documented "always returns
        # (None, reason), never raises" contract.
        return None, f"{type(exc).__name__}: {exc}"

    try:
        exit_code = wait_for_guest_process(process_manager, vm, auth, pid, timeout)
    except Exception as exc:
        # The guest went away while the command ran - typically the command itself restarted it (`reboot`, a role
        # installation). Raised out of here it ended the device as "unexpected error" and dropped every result before it.
        return None, (
            f"{_LOST_GUEST_TEXT} ({type(exc).__name__}: {exc}); the command may have restarted the guest - "
            "put @wait-reboot after a command that does"
        )
    if exit_code is None:
        return None, _timed_out_text(
            _GUEST_OPS_TIMEOUT_SECONDS if timeout is None else timeout
        )
    if capture:
        text = _read_and_delete_guest_file(
            file_manager, vm, auth, guest_file, esxi_host
        )
        if text is not None:
            return exit_code, text if text.strip() else f"exit code {exit_code}"
    return exit_code, f"exit code {exit_code}"
