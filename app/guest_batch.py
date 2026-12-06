"""
Batch mode of the guest-operations config push (setting `config_push.batch_guest_ops`).

A guest-operations call costs a fixed 5 s on a Linux guest (1.5 s on Windows) whatever it runs: start the program,
wait, fetch the output through ESXi. Fifty commands one by one are minutes; the same commands as ONE script are
seconds. This module builds that script and takes its output apart again, so the result per command (output and
exit code) stays exactly what the one-by-one push reports. It does no guest calls itself (app/config_push.py does).

Linux guests are batched with a bash script (the setting `config_push.batch_guest_ops`); Windows guests with a PowerShell
script (the separate setting `config_push.batch_guest_ops_windows`, see build_windows_script) - each is off unless the
host profile says true.

How the script works (bash):
  - every command is a single-quoted literal and runs as its own `/bin/bash -c` - exactly the isolation of one call
    per command (no shared `cd`, variables or `exit`), and a command with a syntax error only fails itself;
  - its output goes to a temporary file first, so it can be capped (the whole answer is limited to 20 000
    characters by run_command_in_guest) and is then written between marker lines:
        __TOPO_START_<token>__
        __TOPO_BEGIN_<token>_<n>__ ... output ... __TOPO_END_<token>_<n>_<exit code>__
        __TOPO_DONE_<token>__          (or __TOPO_ABORT_<token>__ after a failure without continue_on_error)
  - the token is random per batch and only ever written as `${__k}`, so the marker lines are not in the script's
    text (a `ps` in a command does not print one); the parser only accepts a marker as a whole line, in order;
  - without continue_on_error the script checks the exit code after each command and stops itself (no `set -e`).
Output over a command's share of the 20 000 characters is cut with a visible note; unused share goes to the
commands after it.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Literal

from app import push_directives
from app.guest_ops import _MAX_OUTPUT_CHARS, _quote_for_bash

# More commands than this are split into several batches (and the output budget per command stays usable).
MAX_BATCH_COMMANDS = 25
# The script is one program argument of the guest call; stay far below any command-line limit.
MAX_SCRIPT_CHARS = 12_000
# The PowerShell script travels as -EncodedCommand (base64 of UTF-16: 2.67 times its length) on a command line that
# Windows limits to 32 767 characters (guest_ops.MAX_ENCODED_SCRIPT_CHARS): 8000 characters of script stay far below it.
MAX_SCRIPT_CHARS_WINDOWS = 8_000
# Reserved of the 20 000 characters: the START/DONE lines, and per command both marker lines plus the cut note.
_RESERVED_FIXED = 150
_RESERVED_PER_COMMAND = 200
_COST_PER_COMMAND = 60  # script text a command adds besides its quoted literal

_RUN_FUNCTION = """\
__run() {
  echo "__TOPO_BEGIN_${__k}_$1__"
  /bin/bash -c "$3" > "$__f" 2>&1
  __rc=$?
  __sz=$(wc -c < "$__f")
  __cap=$(( __b > 0 ? __b / $2 : 0 ))
  head -c "$__cap" "$__f"
  if [ "$__sz" -gt "$__cap" ]; then
    printf '\\n[output cut: %s of %s bytes shown]' "$__cap" "$__sz"
  fi
  printf '\\n'
  __b=$(( __b - (__sz < __cap ? __sz : __cap) ))
  echo "__TOPO_END_${__k}_$1_${__rc}__"
}"""


def new_token() -> str:
    return uuid.uuid4().hex[:16]


@dataclass(frozen=True)
class Step:
    """One unit of a push: a directive, one ordinary command, or a batch of several ordinary commands."""

    kind: Literal["directive", "single", "batch"]
    commands: list[str]


def plan(commands: list[str], batching: bool, windows: bool = False) -> list[Step]:
    """
    The push as steps, in order. A directive is always a step of its own; consecutive ordinary commands become
    batches (never across a directive, at most MAX_BATCH_COMMANDS and MAX_SCRIPT_CHARS of script each) when
    `batching`; a batch of one command, and a command too long for any batch, is a plain single call.
    `windows`: sized for the PowerShell script (a much shorter script limit, see MAX_SCRIPT_CHARS_WINDOWS).
    """
    steps: list[Step] = []
    current: list[str] = []
    limit = MAX_SCRIPT_CHARS_WINDOWS if windows else MAX_SCRIPT_CHARS
    start = _WINDOWS_FIXED_CHARS if windows else 0
    size = start

    def flush() -> None:
        nonlocal current, size
        if len(current) == 1:
            steps.append(Step("single", current))
        elif current:
            steps.append(Step("batch", current))
        current, size = [], start

    for command in commands:
        if push_directives.parse(command) is not None:
            flush()
            steps.append(Step("directive", [command]))
        elif not batching:
            steps.append(Step("single", [command]))
        else:
            cost = (
                len(powershell_quote(command))
                if windows
                else len(_quote_for_bash(command))
            ) + _COST_PER_COMMAND
            if start + cost > limit:
                flush()
                steps.append(Step("single", [command]))
                continue
            if len(current) >= MAX_BATCH_COMMANDS or size + cost > limit:
                flush()
            current.append(command)
            size += cost
    flush()
    return steps


def build_script(commands: list[str], token: str, continue_on_error: bool) -> str:
    """The bash script that runs `commands` in order and prints the marker lines described above."""
    count = len(commands)
    budget = _MAX_OUTPUT_CHARS - _RESERVED_FIXED - _RESERVED_PER_COMMAND * count
    lines = [
        f"__k={token}",
        f"__b={budget}",
        f"__f=/tmp/topo-batch-{token}.out",
        _RUN_FUNCTION,
        'echo "__TOPO_START_${__k}__"',
    ]
    for index, command in enumerate(commands):
        lines.append(f"__run {index} {count - index} {_quote_for_bash(command)}")
        if not continue_on_error:
            lines.append(
                '[ "$__rc" -eq 0 ] || { echo "__TOPO_ABORT_${__k}__"; rm -f "$__f"; exit 0; }'
            )
    lines.append('rm -f "$__f"')
    lines.append('echo "__TOPO_DONE_${__k}__"')
    return "\n".join(lines)


@dataclass
class BatchOutcome:
    """What the output of a batch script says."""

    # the START line was found: the script began to run (it is the first thing it prints)
    started: bool = False
    # (output, exit code) of every command that has both its BEGIN and its END line, in order
    finished: list[tuple[str, int]] = field(default_factory=list)
    # the command whose BEGIN line is there but its END line is not (the script ended, or the text was cut, in it)
    unfinished: int | None = None
    unfinished_output: str = ""
    done: bool = False
    aborted: bool = False
    # text outside every marker pair after START - not expected, the caller logs it
    stray: list[str] = field(default_factory=list)


def parse_output(text: str, token: str, count: int) -> BatchOutcome:
    """
    Takes the output of build_script's script apart. A marker counts only as a whole line, with this batch's
    token, in the order of the script: a command whose own output looks like a marker (another token, the right
    token but another number) stays plain output.
    """
    outcome = BatchOutcome()
    lines = text.split("\n")
    try:
        position = lines.index(f"__TOPO_START_{token}__") + 1
    except ValueError:
        return outcome
    outcome.started = True
    begin = [f"__TOPO_BEGIN_{token}_{index}__" for index in range(count)]
    end = [
        re.compile(rf"^__TOPO_END_{token}_{index}_(\d+)__$") for index in range(count)
    ]
    expected = 0
    while position < len(lines):
        line = lines[position]
        if expected < count and line == begin[expected]:
            body: list[str] = []
            cursor = position + 1
            match = None
            while cursor < len(lines):
                match = end[expected].match(lines[cursor])
                if match:
                    break
                body.append(lines[cursor])
                cursor += 1
            if match is None:
                outcome.unfinished = expected
                outcome.unfinished_output = "\n".join(body)
                return outcome
            outcome.finished.append(("\n".join(body), int(match.group(1))))
            expected += 1
            position = cursor + 1
            continue
        if line == f"__TOPO_DONE_{token}__":
            outcome.done = True
        elif line == f"__TOPO_ABORT_{token}__":
            outcome.aborted = True
        elif line:
            outcome.stray.append(line)
        position += 1
    return outcome


# ---- Windows (PowerShell) ----

# Characters PowerShell treats as a single quote: the plain one and the typographic ones (a pasted command can hold them).
_PS_QUOTES = "'\u2018\u2019\u201a\u201b"


def powershell_quote(text: str) -> str:
    """The text as a single-quoted PowerShell string literal - nothing in it is interpreted."""
    return "'" + "".join(c + c if c in _PS_QUOTES else c for c in text) + "'"


# `$ok = ($? -and ...)` in the native branch: `$?` alone only says that the assignment worked, so a native program that exited
# with 3 inside the block must count as failed through $LASTEXITCODE too (found live on 2026-12-06: `cmd /c exit 3` was
# reported as success in a batch). Kept out of the script text itself: the script size is limited.
_WINDOWS_RUN_FUNCTION = """\
function __run($i, $left, $c, $native) {
  __w("__TOPO_BEGIN_${__k}_${i}__`n")
  $global:LASTEXITCODE = 0
  $ok = $true
  $text = ''
  try {
    if ($native) {
      $res = & ([scriptblock]::Create($c)) 2>&1
      $ok = ($? -and ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0))
      $text = ($res | Out-String)
    } else {
      $bat = Join-Path $env:TEMP ('topo-' + $__k + '.cmd')
      [System.IO.File]::WriteAllText($bat, "@echo off`r`n" + $c + "`r`n", $__oem)
      $res = & cmd.exe /d /c $bat 2>&1
      $ok = ($LASTEXITCODE -eq 0)
      $text = ($res | Out-String)
      Remove-Item -LiteralPath $bat -Force -ErrorAction SilentlyContinue
    }
  } catch {
    $ok = $false
    $text = $text + ($_ | Out-String)
  }
  $rc = 0
  if (-not $ok) {
    $rc = 1
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne $null) { $rc = $LASTEXITCODE }
  }
  if ($null -eq $text) { $text = '' }
  $text = $text -replace "`r`n", "`n"
  $cap = [int][Math]::Max(0, [Math]::Floor($global:__b / $left))
  if ($text.Length -gt $cap) {
    $full = $text.Length
    $text = $text.Substring(0, $cap) + "`n[output cut: $cap of $full characters shown]"
  }
  $global:__b = $global:__b - [Math]::Min($text.Length, $cap)
  __w($text + "`n")
  __w("__TOPO_END_${__k}_${i}_${rc}__`n")
  $global:__rc = $rc
}"""


def build_windows_script(
    commands: list[str],
    token: str,
    guest_file: str,
    continue_on_error: bool,
    native_shell: bool,
) -> str:
    """
    The PowerShell script that runs `commands` in order and writes the same marker lines as build_script into the file
    `guest_file` (UTF-8; guest_ops.run_powershell_script_in_guest fetches it). Run as -EncodedCommand of a powershell.exe
    that was started directly, because cmd.exe in between would cap the command line at 8191 characters.

      - `native_shell`: every command is PowerShell code, run as its own script block (its own scope: variables do
        not leak from one command to the next). Without it every command is cmd.exe code - the same as one call
        per command - written to a temporary .cmd file and run by `cmd.exe /d /c`, which avoids every quoting
        problem of passing the text as an argument;
      - a PowerShell command succeeds (exit code 0) when its last statement did (`$?`) - what `powershell -EncodedCommand`
        reports for one call per command as well - and otherwise fails with the native exit code (`$LASTEXITCODE`) or 1;
        a cmd command succeeds when cmd.exe exits with 0. A command that throws fails only itself;
      - the text of a command is read in the console's OEM code page (what cmd.exe and most tools write) and the file
        is written as UTF-8, so umlauts arrive intact;
      - without continue_on_error the script stops itself after the first failing command (no `$ErrorActionPreference
        = 'Stop'`, which would end it on any non-terminating error) and always ends with `exit 0`: the result is in the
        markers, the process exit code says nothing.
    """
    count = len(commands)
    budget = _MAX_OUTPUT_CHARS - _RESERVED_FIXED - _RESERVED_PER_COMMAND * count
    lines = [
        "$ErrorActionPreference = 'Continue'",
        "$ProgressPreference = 'SilentlyContinue'",
        f"$__k = '{token}'",
        f"$__f = {powershell_quote(guest_file)}",
        f"$__b = {budget}",
        "$__u = New-Object System.Text.UTF8Encoding($false)",
        "$__oem = [System.Text.Encoding]::GetEncoding([System.Globalization.CultureInfo]::CurrentCulture.TextInfo.OEMCodePage)",
        "[Console]::OutputEncoding = $__oem",
        "function __w($s) { [System.IO.File]::AppendAllText($__f, $s, $__u) }",
        _WINDOWS_RUN_FUNCTION,
        '__w("__TOPO_START_${__k}__`n")',
    ]
    shell = "$true" if native_shell else "$false"
    for index, command in enumerate(commands):
        lines.append(
            f"__run {index} {count - index} {powershell_quote(command)} {shell} | Out-Null"
        )
        if not continue_on_error:
            lines.append(
                'if ($global:__rc -ne 0) { __w("__TOPO_ABORT_${__k}__`n"); exit 0 }'
            )
    lines.append('__w("__TOPO_DONE_${__k}__`n")')
    lines.append("exit 0")
    return "\n".join(lines)


# Script text of the fixed part (everything but the commands) - measured, with room: plan() counts it per batch.
_WINDOWS_FIXED_CHARS = (
    len(
        build_windows_script(
            [],
            "0" * 16,
            "C:\\Windows\\Temp\\topo-push-" + "0" * 12 + ".out",
            False,
            False,
        )
    )
    + 100
)
