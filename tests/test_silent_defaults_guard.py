"""
Guards against the "silent default" patterns the audit found: code that hides a failure, or falls back to a permissive
value, instead of telling the user. They are structural checks on the sources, with a short allow-list (and a reason) for
the cases that are deliberate - a new occurrence has to be justified here or fixed.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from frontend_js import read_app_js

APP = Path(__file__).resolve().parent.parent / "app"
STATIC = APP / "static"


def _scripts() -> list[Path]:
    return sorted(STATIC.glob("*.js"))  # vendor/ is third-party code and not scanned


# Empty `.catch(() => {})` handlers (file -> how many are allowed, and why):
#   canvas-state.js: 4 - the template-service refresh loop (a failed request is simply asked again by the next attempt, and
#   the health poll that follows decides), the Retry button's loadCanvas() (loadCanvas reports its own failure in the
#   status bar), and the optional login hints of the note dialog (the note itself works without them).
#   import-and-generate.js: 1 - the acknowledgement that a deploy's end was shown (pollImportJob): when it fails (a read-only
#   user may not POST, the server is gone) the only effect is that the next page that opens is offered the result once more.
#   palette-and-screenshot.js: 1 - the same acknowledgement for a live "Add node" job (acknowledgeNodeJob): the node is on the
#   canvas whatever it answers; the worst case is that a page opened later is offered the finished job once more.
_EMPTY_CATCH_ALLOWED = {
    "canvas-state.js": 4,
    "import-and-generate.js": 1,
    "palette-and-screenshot.js": 1,
}
_EMPTY_CATCH = re.compile(
    r"\.catch\(\s*(?:\(\s*\w*\s*\)|\w+)?\s*=>\s*(?:\{\s*\}|undefined)\s*\)"
)


def test_no_new_empty_catch_handlers_in_the_frontend():
    found = {
        path.name: len(_EMPTY_CATCH.findall(path.read_text(encoding="utf-8")))
        for path in _scripts()
    }
    found = {name: count for name, count in found.items() if count}
    assert found == _EMPTY_CATCH_ALLOWED, (
        "An empty .catch() handler hides a failure from the user - report it (setMenubarMessage/showAlert) or, if it is "
        f"deliberate, add it to _EMPTY_CATCH_ALLOWED with the reason. Found: {found}"
    )


# Statements that send a request and drop the answer (file -> how many), all of them "POST /reload": the server
# re-resolves its startup state, and the loadCanvas() right after reports whatever is still wrong. The one in
# import-and-generate.js and palette-and-screenshot.js are the acknowledgements of a deploy's / an Add-node job's end (see the
# empty-catch note above): nothing depends on their answer.
_UNCHECKED_FETCH_ALLOWED = {
    "canvas-state.js": 2,
    "import-and-generate.js": 1,
    "palette-and-screenshot.js": 1,
    "projects.js": 2,
}


def _unchecked_fetches(text: str) -> list[int]:
    lines = text.split("\n")
    flagged = []
    for number, line in enumerate(lines):
        stripped = line.strip()
        assigned = re.match(r"(?:const|let)\s+(\w+)\s*=\s*await fetch\(", stripped)
        if assigned and ".then(" not in stripped:
            variable = assigned.group(1)
            window = "\n".join(lines[number : number + 15])
            if not re.search(rf"\b{variable}\.(?:ok|status)\b", window):
                flagged.append(number + 1)
        elif re.match(r"(?:await\s+)?fetch\(", stripped):
            statement = "\n".join(lines[number : number + 3])
            if ".then(" not in statement:
                flagged.append(number + 1)
    return flagged


def test_no_new_fetch_result_is_ignored_in_the_frontend():
    found = {
        path.name: len(_unchecked_fetches(path.read_text(encoding="utf-8")))
        for path in _scripts()
    }
    found = {name: count for name, count in found.items() if count}
    assert found == _UNCHECKED_FETCH_ALLOWED, (
        "A fetch whose result is never checked (response.ok/status) treats a refused request as success - check it and show "
        f"responseReason(resp), or allow-list it with the reason. Found: {found}"
    )


def test_the_unchecked_fetch_detector_sees_what_it_should():
    ignored = 'await fetch("/x", { method: "POST" });\n'
    assert _unchecked_fetches(ignored) == [1]
    checked = 'const resp = await fetch("/x");\nif (!resp.ok) return;\n'
    assert _unchecked_fetches(checked) == []
    unchecked = 'const resp = await fetch("/x");\nawait resp.json();\n'
    assert _unchecked_fetches(unchecked) == [1]


def _silent_broad_handlers(path: Path) -> list[int]:
    """Line numbers of `except Exception/BaseException/bare` handlers that do nothing but `pass` (comments allowed)."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.ExceptHandler):
            continue
        caught = (
            []
            if node.type is None
            else [
                ast.unparse(item)
                for item in (
                    node.type.elts if isinstance(node.type, ast.Tuple) else [node.type]
                )
            ]
        )
        broad = node.type is None or {"Exception", "BaseException"} & set(caught)
        only_pass = all(isinstance(statement, ast.Pass) for statement in node.body)
        if broad and only_pass:
            found.append(node.lineno)
    return found


def test_no_broad_except_swallows_a_failure_without_a_log_line():
    offenders = {
        str(path.relative_to(APP)): lines
        for path in sorted(APP.rglob("*.py"))
        if (lines := _silent_broad_handlers(path))
    }
    assert not offenders, (
        f"`except Exception: pass` hides the failure - log it (logger.warning/debug): {offenders}"
    )


def test_a_missing_allowed_hosts_never_defaults_to_all_hosts():
    offenders = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "allowed_hosts"
            ):
                continue
            default = node.args[1] if len(node.args) > 1 else None
            fails_closed = default is None or (
                isinstance(default, ast.List) and not default.elts
            )
            if not fails_closed:
                offenders.append(f"{path.relative_to(APP)}:{node.lineno}")
    assert not offenders, (
        f"allowed_hosts .get() with a permissive default (use [] - no host): {offenders}"
    )


def test_canvas_saves_report_a_refusal_instead_of_ignoring_the_status():
    script = read_app_js()
    for route in ("/drawings", "/labels", "/layout", "/layout/batch"):
        assert f'fetch(apiPath("{route}"), {{' not in script.replace(
            'fetch(apiPath("/drawings")).then', ""
        ), f"{route} is saved with a bare fetch - use saveJson()"
        assert "saveJson(" in script and f'apiPath("{route}")' in script
    # the shared helpers the saves and reads rely on
    assert "async function saveJson(" in script
    assert "async function responseReason(" in script
    assert "async function fetchJsonOrWarn(" in script
    # a failed job poll is thrown, not returned as if the job had ended
    assert "async function jobStatus(" in script
    assert "fetch(`/project/import/${jobId}`)" not in script


def test_link_conditions_are_validated_not_coerced_to_zero():
    script = read_app_js()
    assert "parseInt(document.getElementById(id).value, 10) || 0" not in script
    assert "function readLinkCondition(" in script


def test_a_failed_answer_is_never_read_as_json_directly_in_the_frontend():
    """
    `(await resp.json()).detail` on a failed answer throws a SyntaxError when a proxy answered in plain text ("Upstream
    unreachable: ..."), and the user then sees "Unexpected token 'U'" instead of the reason. responseReason(resp) reads it
    safely (JSON detail, else the status with a hint for a gateway error).
    """
    unsafe = re.compile(r"\(\s*await\s+\w+\.json\(\)\s*\)\.detail")
    found = {
        path.name: len(unsafe.findall(path.read_text(encoding="utf-8")))
        for path in _scripts()
    }
    found = {name: count for name, count in found.items() if count}
    assert not found, (
        f"use `await responseReason(resp)` instead of `(await resp.json()).detail`: {found}"
    )


def test_the_live_add_node_runs_as_a_job_the_page_follows():
    """A live add deploys the whole project and can run past the gateway's timeout: the page must not wait on one request."""
    script = read_app_js()
    assert (
        "background: !designMode" in script
        or "const background = !designMode" in script
    )
    assert "async function waitForNodeJob(" in script
    assert "async function resumeRunningNodeJob(" in script
    assert "resumeRunningNodeJob();" in script
