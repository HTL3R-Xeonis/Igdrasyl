"""The in-app confirm box must show above - and stay clickable in - a <dialog> opened with showModal() (project library -> delete a project)."""

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def test_openmodal_moves_the_overlay_into_an_open_dialog_and_back():
    core = (STATIC / "core.js").read_text(encoding="utf-8")
    body = core[core.index("function openModal(config)") :]
    assert 'document.querySelector("dialog[open]")' in body
    assert "openDialog.appendChild(overlay)" in body
    assert "overlayHome.parent.insertBefore(overlay, overlayHome.next)" in body


def test_overlay_is_not_a_popover():
    # a popover is outside the modal dialog and therefore inert: visible, but not clickable
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<div id="modal-overlay" hidden>' in html
    assert "showPopover" not in (STATIC / "core.js").read_text(encoding="utf-8")
