"""
Disruption warnings (asked before add node/link/interface and an import that deletes nothing): short texts, a "Don't show
these warnings again" checkbox in the dialog, the Settings switch stored with the account (PUT /me/preferences), and an
admin column for every account. Actions that delete something keep asking (showConfirm), whatever the setting.
"""

from pathlib import Path

from frontend_js import read_app_js

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
APP_JS = read_app_js()
ADMIN_JS = (STATIC / "admin.js").read_text(encoding="utf-8")
ADMIN_HTML = (STATIC / "admin.html").read_text(encoding="utf-8")


def test_the_long_explanation_is_gone_from_every_warning():
    assert "briefly disrupts every" not in APP_JS
    assert "already-running ESXi-bridged" not in APP_JS
    assert (
        'const DISRUPTION_NOTE = "Running ESXi connections drop for a moment.";'
        in APP_JS
    )


def test_the_add_node_warning_is_two_short_lines():
    assert '`Add "${name}" (${image})?\\n\\n${DISRUPTION_NOTE}`' in APP_JS


def test_the_dialog_offers_to_stop_asking_and_that_switches_the_account_setting_off():
    block = APP_JS[APP_JS.index("function confirmDisruption(") :]
    block = block[: block.index("\n}\n")]
    assert 'optOutLabel: "Don\'t show these warnings again"' in block
    assert "onOptOut: () => setDisruptionWarnings(false)" in block
    assert "if (optOutBox?.checked && config.onOptOut) config.onOptOut();" in APP_JS


def test_the_settings_switch_is_stored_with_the_account_and_read_back_on_load():
    assert (
        'saveJson("the warning setting", "/me/preferences", { disruption_warnings: on }, "PUT")'
        in APP_JS
    )
    assert "me.preferences.disruption_warnings" in APP_JS


def test_deleting_actions_still_always_ask():
    remove = APP_JS[APP_JS.index('Remove interface "${chosen}"') - 200 :][:400]
    assert "showConfirm(" in remove and "confirmDisruption(" not in remove
    assert 'confirmLabel: "Delete and import", danger: true' in APP_JS
    assert 'title: "Review & Apply", confirmLabel: "Apply", danger: true' in APP_JS


def test_admins_see_and_switch_the_warnings_of_every_account():
    assert ">Warnings</th>" in ADMIN_HTML
    assert (
        "/preferences`" in ADMIN_JS
        and "disruption_warnings: warningsBox.checked" in ADMIN_JS
    )
