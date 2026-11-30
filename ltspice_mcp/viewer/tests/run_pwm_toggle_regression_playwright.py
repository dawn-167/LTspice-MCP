#!/usr/bin/env python3
"""Headless Chromium regression for the PWM source card toggle.

This covers the interaction that the waveform-only fixture cannot see:

* a real pointer click on the PWM hotspot opens the card and adds V(REF);
* a second real pointer click closes the card and removes V(REF);
* if V(REF) was selected manually before opening the card, the second click
  still clears both the card and that trace;
* double-clicking the PWM block ends in the closed/unselected state;
* dragging a hotspot pans the schematic instead of selecting it.

The page is synthetic and uses the real ``web/index.html`` + ``web/app.js``.
No private circuit data is used.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from run_wave_regression import FIXTURE_N, WEB, make_fixture


def _fixture():
    viewer, waves = make_fixture()
    pulse = {
        "low": 0, "high": 3.3, "delay": 0,
        "rise": 1e-6, "fall": 1e-6, "width": 0.5e-3, "period": 1e-3,
    }
    viewer["pwm"] = [{
        "ref": "Vpwm",
        "label": "PWM (0-10V)",
        "net": "N1",
        "value": "PULSE(0 3.3 0 1u 1u 0.5m 1m)",
        "pulse": pulse,
        "bridge": {},
    }]
    viewer["devices"].append({
        "ref": "Vpwm",
        "value": "PULSE(0 3.3 0 1u 1u 0.5m 1m)",
        "symbol": "voltage",
        "kind": "SRC",
        "sim_only": True,
        "pins": [
            {"name": "N", "net": "0"},
            {"name": "P", "net": "N1"},
        ],
    })
    viewer["signals"].append({
        "name": "V(Vpwm)",
        "raw_name": None,
        "kind": "voltage",
        "subject": "Vpwm",
        "unit": "V",
        "color": "#67e8f9",
        "ref": "Vpwm",
        "differential": True,
        "pins": ["N1", "0"],
    })
    # A background is needed so the production renderer takes its image branch,
    # which is where schematic hotspots live.
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="900" height="560">'
           '<rect width="900" height="560" fill="#ffffff"/></svg>')
    viewer["schematic"]["background"] = {
        "kind": "image",
        "src": "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode(),
        "width": 900,
        "height": 560,
    }
    viewer["schematic"]["hotspots"] = [{
        "kind": "pwm", "ref": "Vpwm", "name": "PWM (0-10V)",
        "x": 90, "y": 80, "w": 160, "h": 44,
    }]
    waves["signals"]["V(Vpwm)"] = [
        0.0 if (i % 100) < 50 else 3.3 for i in range(FIXTURE_N)
    ]
    return viewer, waves


def build_page(app_path: Path) -> str:
    viewer, waves = _fixture()
    index = (WEB / "index.html").read_text(encoding="utf-8")
    base = WEB.as_uri().rstrip("/") + "/"
    fixture = (
        "<script>window.__VIEWER__ = "
        + json.dumps(viewer, ensure_ascii=False, separators=(",", ":"))
        + "; window.__WAVES__ = "
        + json.dumps(waves, ensure_ascii=False, separators=(",", ":"))
        + ";</script>"
    )
    app_script = f'<script src="{app_path.as_uri()}"></script>'
    html = index.replace(
        '<link rel="stylesheet" href="style.css">',
        f'<base href="{base}">\n  <link rel="stylesheet" href="style.css">',
        1,
    )
    html = html.replace(
        '<script src="app.js"></script>',
        fixture + "\n  " + app_script,
        1,
    )
    return html


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, default=WEB / "app.js")
    args = parser.parse_args()
    app_path = args.app.resolve()
    if not app_path.exists():
        print(f"missing app.js: {app_path}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="spiceview-pwm-toggle-") as tmp:
        page_path = Path(tmp) / "pwm_toggle.html"
        page_path.write_text(build_page(app_path), encoding="utf-8")
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('[data-pwm=\"Vpwm\"]')",
                timeout=30_000,
            )

            def legend() -> str:
                return page.locator("#legend").inner_text().strip()

            def card_hidden() -> bool:
                return page.locator("#probeCard").is_hidden()

            def click_pwm() -> None:
                page.locator('[data-pwm="Vpwm"]').click()
                page.wait_for_timeout(350)

            # A sim_only PWM source must still be reachable from the netlist,
            # and its row must open the PWM editor and highlight the block.
            pwm_row = page.locator('#deviceList [data-ref="Vpwm"]')
            assert pwm_row.count() == 1, "PWM source missing from netlist"
            pwm_row.click()
            page.wait_for_timeout(350)
            assert not card_hidden(), "netlist PWM click should open the card"
            assert page.locator("#probeCard .eyebrow").inner_text() == "PWM SOURCE"
            assert "V(Vpwm)" in legend()
            cls = page.locator('[data-pwm="Vpwm"]').get_attribute("class")
            assert "is-selected" in (cls or ""), f"PWM hotspot not highlighted: {cls!r}"

            # Fresh state: one click selects, second click clears.
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('[data-pwm=\"Vpwm\"]')",
                timeout=30_000,
            )
            assert card_hidden()
            click_pwm()
            assert not card_hidden(), "first PWM click should open the card"
            assert "V(Vpwm)" in legend(), f"first click legend: {legend()!r}"
            click_pwm()
            assert card_hidden(), "second PWM click should close the card"
            assert legend() == "", f"second click left a trace: {legend()!r}"

            # Manual V(Vpwm) selection before opening the card must not leave
            # an orphaned trace when the card is toggled off.
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('[data-pwm=\"Vpwm\"]')",
                timeout=30_000,
            )
            page.evaluate(
                "document.querySelector('#signalList [data-signal=\"V(Vpwm)\"]').click()"
            )
            page.wait_for_timeout(250)
            assert "V(Vpwm)" in legend()
            click_pwm()
            assert not card_hidden(), "PWM click should open card over manual trace"
            click_pwm()
            assert card_hidden(), "second click should close card"
            assert legend() == "", f"manual trace survived PWM toggle: {legend()!r}"

            # A real double-click must end closed.
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('[data-pwm=\"Vpwm\"]')",
                timeout=30_000,
            )
            box = page.locator('[data-pwm="Vpwm"]').bounding_box()
            page.mouse.dblclick(
                box["x"] + box["width"] / 2,
                box["y"] + box["height"] / 2,
                delay=80,
            )
            page.wait_for_timeout(500)
            assert card_hidden(), "double-click should leave the card closed"
            assert legend() == "", f"double-click left a trace: {legend()!r}"

            # Dragging a hotspot pans and must not select.
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('[data-pwm=\"Vpwm\"]')",
                timeout=30_000,
            )
            box = page.locator('[data-pwm="Vpwm"]').bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()
            page.mouse.move(
                box["x"] + box["width"] / 2 - 40,
                box["y"] + box["height"] / 2 + 20,
                steps=5,
            )
            page.mouse.up()
            page.wait_for_timeout(400)
            assert card_hidden(), "drag should not select PWM"
            assert legend() == "", f"drag selected a trace: {legend()!r}"

            browser.close()
    print("PASS: PWM toggle regression")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
