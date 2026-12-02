"""
How the VM screen fits a desktop into its panel (the frontend block between the "screen scaling" markers, run here under
node, skipped where node is not installed), plus the wiring that must stay as text: the viewer is never left to blow a
small desktop up (blurry, not more readable), and no CSS rule may resize noVNC's canvas behind its back.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from frontend_js import read_app_js

APP_JS = read_app_js()
CSS = (
    Path(__file__).resolve().parent.parent / "app" / "static" / "styles.css"
).read_text(encoding="utf-8")

needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _run(expression):
    block = APP_JS[
        APP_JS.index("// ---- screen scaling") : APP_JS.index(
            "// ---- end screen scaling ----"
        )
    ]
    script = f"{block}\nconsole.log(JSON.stringify({expression}));"
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(out.stdout)


def _decide(mode, fb, box, dpr=1):
    args = ", ".join(json.dumps(a) for a in (mode, fb, box, dpr))
    return _run(f"screenScaleDecision({args})")


@needs_node
def test_fit_shrinks_a_desktop_larger_than_the_panel():
    d = _decide("fit", {"w": 1280, "h": 768}, {"w": 360, "h": 400})
    assert abs(d["scale"] - 360 / 1280) < 1e-9


@needs_node
def test_fit_enlarges_a_small_console_to_fill_the_window():
    # the OPNsense text console (720 x 400) looked tiny in a 900 x 584 pop-out window: it is enlarged now
    d = _decide("fit", {"w": 720, "h": 400}, {"w": 900, "h": 584})
    assert abs(d["scale"] - 1.25) < 1e-9
    assert d["crisp"] is False


@needs_node
def test_fit_enlarges_by_whole_factors_from_twice_the_size_on_and_stays_sharp():
    d = _decide("fit", {"w": 720, "h": 400}, {"w": 1920, "h": 1050})
    assert d == {"scale": 2, "crisp": True}


@needs_node
def test_fit_is_limited_by_the_tighter_side():
    d = _decide("fit", {"w": 1280, "h": 768}, {"w": 1400, "h": 700})
    assert abs(d["scale"] - 700 / 768) < 1e-9


@needs_node
def test_one_to_one_always_shows_the_real_pixels():
    assert _decide("1:1", {"w": 1280, "h": 768}, {"w": 360, "h": 400}) == {
        "scale": 1,
        "crisp": True,
    }


@needs_node
@pytest.mark.parametrize(
    ("dpr", "crisp"),
    [(1, True), (2, True), (1.25, False)],
)
def test_sharp_pixels_only_for_whole_device_pixel_multiples(dpr, crisp):
    assert (
        _decide("1:1", {"w": 1280, "h": 768}, {"w": 100, "h": 100}, dpr)["crisp"]
        is crisp
    )


@needs_node
def test_a_dropped_connection_is_retried_for_about_two_minutes_then_given_up():
    # it gave up after 8 tries 300 ms apart (~3 s): a restart of the app or a short network outage ended a screen for good
    delays = _run("Array.from({length: 12}, (_, i) => screenRetryDelay(i + 1))")
    tried = [d for d in delays if d is not None]
    assert tried[0] == 300 and tried == sorted(tried)
    assert 90_000 <= sum(tried) <= 180_000
    assert delays[-1] is None


@needs_node
def test_only_a_refusal_for_a_missing_or_powered_off_vm_is_final():
    assert _run("[1008, 1011, 1006, 1000, null].map(screenCloseIsFinal)") == [
        True,
        False,
        False,
        False,
        False,
    ]


def test_no_css_rule_resizes_the_noVNC_canvas():
    assert ".session-screen canvas" not in CSS
    assert ".screen-host canvas" not in CSS


def test_the_viewer_does_its_own_fitting_and_asks_for_the_best_picture():
    block = APP_JS[APP_JS.index("async function openVmScreen") :]
    block = block[: block.index("\n}\n")]
    assert "scaleViewport = true" not in block
    assert "thisRfb._updateScale = () => applyScreenScale(session)" in block
    assert "qualityLevel = 9" in block


def test_the_vendored_novnc_still_has_what_the_fitting_relies_on():
    rfb = (
        Path(__file__).resolve().parent.parent / "app/static/vendor/novnc/core/rfb.js"
    ).read_text(encoding="utf-8")
    display = (
        Path(__file__).resolve().parent.parent
        / "app/static/vendor/novnc/core/display.js"
    ).read_text(encoding="utf-8")
    assert "_updateScale() {" in rfb and "this._updateScale();" in rfb
    assert "set scale(scale) {" in display
    assert "this._websocket.onclose" in (
        Path(__file__).resolve().parent.parent
        / "app/static/vendor/novnc/core/websock.js"
    ).read_text(encoding="utf-8")


def test_a_given_up_screen_says_why_and_offers_a_reconnect_button():
    assert "showScreenOverlay(session, { final: true" in APP_JS
    assert 'button.textContent = "Reconnect"' in APP_JS
    assert "click Screen to retry" not in APP_JS


def test_the_frozen_picture_is_fitted_by_css_not_by_its_old_size():
    assert (
        ".screen-freeze canvas { width: 100%; height: 100%; object-fit: contain; }"
        in CSS
    )
    block = APP_JS[
        APP_JS.index("function freezeScreen(") : APP_JS.index(
            "function unfreezeScreen("
        )
    ]
    assert "style.width" not in block


def test_a_dropped_connection_keeps_the_last_picture_until_the_new_one_is_up():
    assert "freezeScreen(session)" in APP_JS
    assert "unfreezeScreen(session)" in APP_JS


def test_the_disconnect_is_handled_after_the_close_code_is_known():
    # noVNC reports the disconnect from inside the socket's close event, before a listener of ours has seen the code:
    # handled at once, a refusal for a powered-off VM (1008) was retried as if the network had dropped
    assert (
        'thisRfb.addEventListener("disconnect", () => setTimeout(onDisconnect, 0));'
        in APP_JS
    )
    assert 'addEventListener("close", (evt) => {' in APP_JS
