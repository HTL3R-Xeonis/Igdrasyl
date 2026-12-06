"""The pages carry the entries of the small canvas and admin tools (align/distribute, device list export, audit filters)."""

from __future__ import annotations

import re

from frontend_js import STATIC, read_app_js

ALIGN_MODES = {
    "left",
    "hcenter",
    "right",
    "top",
    "vmiddle",
    "bottom",
    "hdistribute",
    "vdistribute",
}


def test_every_align_entry_of_the_edit_menu_has_a_mode_the_script_knows():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    modes = set(re.findall(r'data-align="(\w+)"', html))
    assert modes == ALIGN_MODES
    script = read_app_js()
    for mode in ALIGN_MODES:
        assert (
            mode
            in script.split("function alignedPositions", 1)[1].split(
                "function alignSelection", 1
            )[0]
        ), mode


def test_the_device_list_export_is_wired_to_its_menu_entry():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="export-devices-btn"' in html
    assert 'getElementById("export-devices-btn")' in read_app_js()


def test_the_audit_panel_filters_and_export_are_wired():
    html = (STATIC / "admin.html").read_text(encoding="utf-8")
    script = (STATIC / "admin.js").read_text(encoding="utf-8")
    for element in (
        "ap-audit-event",
        "ap-audit-username",
        "ap-audit-search",
        "ap-audit-reset",
        "ap-audit-export",
    ):
        assert f'id="{element}"' in html
        assert f'"{element}"' in script
    assert "/admin/audit-log/download" in script
    assert "/admin/audit-log/events" in script
