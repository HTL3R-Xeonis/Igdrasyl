"""The page side of the VM snapshots (app/static/vm-snapshots.js, index.html, canvas-render.js): wiring, not behaviour."""

from __future__ import annotations

import re
from pathlib import Path

from frontend_js import app_js_files, read_app_js

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "vm-snapshots.js").read_text(encoding="utf-8")


def test_every_element_the_script_uses_exists_in_the_page():
    used = set(re.findall(r'getElementById\("([^"]+)"\)', JS))
    assert len(used) > 15
    missing = sorted(i for i in used if f'id="{i}"' not in HTML)
    assert missing == []


def test_the_script_is_loaded_after_the_scripts_it_builds_on():
    order = app_js_files()
    assert "vm-snapshots.js" in order
    for needed in ("core.js", "canvas-render.js", "edit-actions.js", "canvas-state.js"):
        assert order.index(needed) < order.index("vm-snapshots.js")


def test_the_popup_button_is_hidden_until_a_live_esxi_vm_is_shown():
    assert re.search(r'<button[^>]*id="selected-snapshots-btn"[^>]*\bhidden\b', HTML)
    render = (STATIC / "canvas-render.js").read_text(encoding="utf-8")
    assert "snapshotsBtn.hidden = !isVM || designMode;" in render
    assert "openVmSnapshots(name)" in render


def test_the_group_entry_sits_in_the_nodes_menu_which_the_design_canvas_hides():
    nodes_menu = HTML[HTML.index('id="nodes-menu"') : HTML.index('id="menu-view"')]
    assert 'id="nodes-snapshot-all"' in nodes_menu
    assert 'document.getElementById("nodes-menu").hidden = designMode;' in read_app_js()


def test_questions_are_asked_inside_the_dialog_not_under_it():
    # showConfirm()'s overlay would be hidden by the top-layer <dialog> (see the comment in vm-snapshots.js)
    code = "\n".join(
        line for line in JS.splitlines() if not line.lstrip().startswith("//")
    )
    assert "showConfirm" not in code and "showAlert" not in code
    assert code.count("showModal()") == 2


def test_the_dialog_has_no_tooltips_and_no_example_placeholders():
    dialog = HTML[
        HTML.index('<dialog id="vm-snapshots-dialog"') : HTML.index(
            "</dialog>", HTML.index('id="vm-snapshots-dialog"')
        )
    ]
    assert " title=" not in dialog
    for placeholder in re.findall(r'placeholder="([^"]*)"', dialog):
        assert not re.search(r"e\.g\.|example|for instance", placeholder, re.IGNORECASE)
    assert 'id="vm-snapshots-verify"' in dialog and "health-check-btn" in JS


def test_the_form_offers_what_the_feature_promises():
    for element in (
        "vm-snapshot-name",
        "vm-snapshot-description",
        "vm-snapshot-memory",
        "vm-snapshot-quiesce",
        "vm-snapshot-keep",
    ):
        assert f'id="{element}"' in HTML
    assert "paused for a moment" in HTML and "needs VMware Tools" in HTML


def test_the_dialogs_fill_keep_for_from_the_host_profile():
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "app" / "static"
    js = (static / "vm-snapshots.js").read_text(encoding="utf-8")
    html = (static / "index.html").read_text(encoding="utf-8")
    assert 'fetch("/snapshots/settings")' in js and "default_keep_days" in js
    # both dialogs ask for the defaults when they open
    assert js.count("vmSnapshotsApplyDefaults()") >= 2
    assert 'id="vm-snapshot-keep-note"' in html
