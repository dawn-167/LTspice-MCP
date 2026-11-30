#!/usr/bin/env python3
"""Headless Chromium runner for the SpiceView wave regression fixture.

Uses the same generated page and checks as ``run_wave_regression.py``; only the
browser driver differs.  This is the cross-platform/CI entry point.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from run_wave_regression import WEB, build_page

try:
    from playwright.sync_api import sync_playwright
except ImportError as exc:  # pragma: no cover - exercised only without deps
    raise SystemExit(
        "Playwright is not installed. Run:\n"
        "  python3 -m pip install -r ltspice_mcp/viewer/tests/requirements.txt\n"
        "  python3 -m playwright install chromium"
    ) from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, default=WEB / "app.js")
    args = parser.parse_args()

    app_path = args.app.resolve()
    if not app_path.exists():
        print(f"missing app.js: {app_path}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="spiceview-wave-pw-") as tmp:
        page_path = Path(tmp) / "wave_regression.html"
        page_path.write_text(build_page(app_path), encoding="utf-8")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(page_path.as_uri(), wait_until="load", timeout=30_000)
            try:
                page.wait_for_function(
                    "window.__TEST_RESULT__ && window.__TEST_RESULT__.done",
                    timeout=30_000,
                )
            except Exception:
                print("FAIL: browser did not finish the regression test", file=sys.stderr)
                print(f"page: {page_path.as_uri()}", file=sys.stderr)
                browser.close()
                return 1
            result = page.evaluate("window.__TEST_RESULT__")
            browser.close()

    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get("error"):
        print("FAIL: " + result["error"], file=sys.stderr)
        return 1
    if not result.get("pass"):
        print("FAIL: one or more checks failed", file=sys.stderr)
        return 1
    print("PASS: waveform zoom regression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
