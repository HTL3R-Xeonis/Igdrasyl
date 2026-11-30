"""
"Add interface…" / "Remove interface…" in the node popup: structural checks on the page sources (the behaviour itself is
run in tests/js/interface-actions.test.js) and that the page and the server agree on the numbers and the name rule.
"""

import re

from frontend_js import STATIC, read_app_js

from app import node_names, topology_write


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_the_popup_has_both_entries_hidden_until_the_script_decides():
    html = _html()
    for button in ("selected-add-if-btn", "selected-remove-if-btn"):
        assert re.search(rf'<button[^>]*id="{button}"[^>]*\bhidden\b', html), button
    assert "Add interface…" in html and "Remove interface…" in html


def test_the_node_popup_asks_which_entries_apply_and_a_gns3_device_gets_none():
    js = read_app_js()
    assert (
        "refreshInterfaceButtons(name);" in js[js.index("function showNodeActions(") :]
    )
    body = js[js.index("function interfaceActionsApply(") :]
    body = body[: body.index("\n}\n")]
    # ESXi VMs of the live lab only: simply absent (hidden) for everything else, not greyed out
    assert '"ON_ESXI"' in body and "!designMode" in body
    refresh = js[js.index("function refreshInterfaceButtons(") :]
    refresh = refresh[: refresh.index("\n}\n")]
    assert "addBtn.hidden = !applies" in refresh
    assert "disabled" not in refresh


def test_the_new_entries_add_no_tooltip_and_no_hover_effect():
    html = _html()
    for button in ("selected-add-if-btn", "selected-remove-if-btn"):
        tag = re.search(rf'<button[^>]*id="{button}"[^>]*>', html).group(0)
        assert "title=" not in tag
    js = (STATIC / "edit-actions.js").read_text(encoding="utf-8")
    section = js[js.index("// ---- Network interfaces without a link") :]
    assert ".title =" not in section and "mouseover" not in section


def test_the_page_and_the_server_agree_on_the_limits_and_the_name_rule():
    js = read_app_js()
    assert f"const ESXI_MAX_ADAPTERS = {topology_write.ESXI_MAX_ADAPTERS};" in js
    assert f"const INTERFACE_NAME_MAX_LENGTH = {node_names.MAX_INTERFACE_LENGTH};" in js


def test_the_interface_jobs_are_followed_with_the_same_status_bar_as_add_node():
    js = read_app_js()
    change = js[js.index("async function changeInterface(") :]
    assert "waitForNodeJob(done.job_id, label, kind)" in change
    assert "responseReason(resp)" in change
    assert "(await resp.json()).detail" not in js
