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


def _decide(mode, fb, box, shown=1, dpr=1):
    block = APP_JS[
        APP_JS.index("// ---- screen scaling") : APP_JS.index(
            "// ---- end screen scaling ----"
        )
    ]
    args = ", ".join(json.dumps(a) for a in (mode, fb, box, shown, dpr))
    script = f"{block}\nconsole.log(JSON.stringify(screenScaleDecision({args})));"
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(out.stdout)


@needs_node
def test_fit_shrinks_a_desktop_larger_than_the_panel():
    assert _decide("fit", {"w": 1280, "h": 768}, {"w": 360, "h": 400}, 0.28)["shrink"]


@needs_node
def test_fit_shows_a_desktop_that_fits_at_its_real_size_instead_of_enlarging_it():
    assert not _decide("fit", {"w": 1280, "h": 768}, {"w": 1900, "h": 1000})["shrink"]


@needs_node
def test_fit_shrinks_when_only_the_height_does_not_fit():
    assert _decide("fit", {"w": 1280, "h": 768}, {"w": 1400, "h": 700}, 0.91)["shrink"]


@needs_node
def test_one_to_one_never_shrinks():
    assert not _decide("1:1", {"w": 1280, "h": 768}, {"w": 360, "h": 400})["shrink"]


@needs_node
@pytest.mark.parametrize(
    ("shown", "dpr", "crisp"),
    [
        (1, 1, True),  # real pixels on a normal display
        (1, 2, True),  # each pixel becomes exactly 2x2 device pixels
        (1, 1.25, False),  # 1.25 device pixels per pixel - smoothing looks better
        (0.5, 1, False),  # shrunk - smoothing keeps text legible
        (0.5, 2, True),
    ],
)
def test_sharp_pixels_only_for_whole_device_pixel_multiples(shown, dpr, crisp):
    decision = _decide("fit", {"w": 1280, "h": 768}, {"w": 2000, "h": 2000}, shown, dpr)
    assert decision["crisp"] is crisp


def test_no_css_rule_resizes_the_noVNC_canvas():
    assert ".session-screen canvas" not in CSS
    assert ".screen-host canvas" not in CSS


def test_viewer_does_not_enlarge_by_itself_and_asks_for_the_best_picture():
    block = APP_JS[APP_JS.index("async function openVmScreen") :]
    block = block[: block.index("\n}\n")]
    assert "scaleViewport = true" not in block
    assert "qualityLevel = 9" in block


def test_a_dropped_connection_keeps_the_last_picture_until_the_new_one_is_up():
    assert "freezeScreen(session)" in APP_JS
    assert "unfreezeScreen(session)" in APP_JS
