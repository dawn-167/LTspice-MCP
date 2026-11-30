#!/usr/bin/env python3
"""Regression: analog traces connect actual samples, not snapped digital steps.

A current trace that is two-level for most of the record but has a deliberate
slow ramp is still an analog trace.  The old renderer classified it as digital
and drew a single vertical edge at the midpoint between samples.  The correct
renderer paints a diagonal through the intermediate samples.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

from run_wave_regression import FIXTURE_N, WEB, make_fixture


def _fixture():
    viewer, waves = make_fixture()
    values = [0.0] * 8000 + [i / 1000.0 for i in range(1, 1001)] + [1.0] * 11001
    assert len(values) == FIXTURE_N
    viewer["signals"] = [{
        "name": "I(C16)",
        "raw_name": "I(C16)",
        "kind": "current",
        "subject": "C16",
        "unit": "A",
        "color": "#ef4444",
        "ref": "C16",
    }]
    waves["signals"] = {"I(C16)": values}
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

    with tempfile.TemporaryDirectory(prefix="spiceview-trace-interp-") as tmp:
        page_path = Path(tmp) / "trace_interpolation.html"
        page_path.write_text(build_page(app_path), encoding="utf-8")
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            page.wait_for_function(
                "document.getElementById('loading')?.classList.contains('is-hidden')"
                " && document.querySelector('#signalList [data-signal=\"I(C16)\"]')",
                timeout=30_000,
            )
            page.evaluate(
                "document.querySelector('#signalList [data-signal=\"I(C16)\"]').click()"
            )
            page.wait_for_timeout(350)
            result = page.evaluate('''() => {
              const c = document.getElementById('waveCanvas');
              const data = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
              const midColumns = new Set();
              for (let y = Math.round(c.height * 0.20); y < Math.round(c.height * 0.80); y += 1) {
                for (let x = 0; x < c.width; x += 1) {
                  const i = (y * c.width + x) * 4;
                  if (data[i] > 180 && data[i + 1] < 100 && data[i + 2] < 100) midColumns.add(x);
                }
              }
              return { midColumns: midColumns.size, canvas: [c.width, c.height] };
            }''')
            browser.close()

    if result["midColumns"] <= 5:
        print(
            "FAIL: analog trace was snapped to a digital edge "
            f"(mid columns={result['midColumns']}, canvas={result['canvas']})",
            file=sys.stderr,
        )
        return 1
    print(
        "PASS: analog trace follows samples "
        f"(mid columns={result['midColumns']}, canvas={result['canvas']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
