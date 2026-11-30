#!/usr/bin/env python3
"""Browser regression test for the SpiceView waveform viewer.

The test uses the real production ``web/index.html`` and ``web/app.js`` with a
synthetic waveform fixture.  It checks the two properties that regressed in the
past:

* a trace must still be painted after the user zooms into a quiet part of a
  record that contains a large startup transient elsewhere;
* wheel zoom must keep shrinking the window, and must not reallocate the
  canvas backing store on every frame.

Safari is used as the browser because this repository is developed and tested
on macOS.  On other platforms the generated page can be opened manually; the
page writes its result to ``window.__TEST_RESULT__``.

Usage:
    python3 ltspice_mcp/viewer/tests/run_wave_regression.py
    python3 ltspice_mcp/viewer/tests/run_wave_regression.py --keep
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
VIEWER = HERE.parent
WEB = VIEWER / "web"

# The fixture deliberately has a 6.7 mA startup spike followed by a ~2.2 uA
# ripple.  The old full-record digital-level logic stretched the y-axis to the
# spike and then mapped the zoomed 2 uA slice outside the local plot.
FIXTURE_N = 20_001
FIXTURE_DT = 1.0 / 20_000.0


def make_fixture() -> tuple[dict, dict]:
    times = []
    current = []
    for i in range(FIXTURE_N):
        t = i * FIXTURE_DT
        times.append(round(t, 12))
        if i < 18:
            value = 0.0067 * math.exp(-i / 2.5)
        else:
            value = 2.2e-6 + 0.22e-6 * math.sin((i - 18) * 0.9)
        current.append(value)

    viewer = {
        "schema": "ltspice-viewer/1",
        "meta": {
            "title": "Wave zoom regression",
            "source": "wave_regression.asc",
            "viewer": "SpiceView",
        },
        "sheet": {"width": 900, "height": 560},
        "schematic": {
            "symbols": [],
            "wires": [],
            "flags": [],
            "junctions": [],
            "labels": [],
            "hotspots": [],
        },
        "devices": [{
            "ref": "D1",
            "value": "BAT54W",
            "symbol": "diode",
            "kind": "D",
            "pins": [
                {"name": "A", "net": "N1"},
                {"name": "K", "net": "N2"},
            ],
        }],
        "nets": [
            {"name": "N1", "count": 2, "pins": []},
            {"name": "N2", "count": 2, "pins": []},
        ],
        "signals": [{
            "name": "I(D1)",
            "raw_name": "I(D1)",
            "kind": "current",
            "subject": "D1",
            "unit": "A",
            "color": "#ef4444",
            "ref": "D1",
        }],
        "waveform": {"file": "wave_regression.raw", "t0": 0, "t1": 1},
        "provenance": {"raw": "wave_regression.raw"},
    }
    waves = {
        "t": times,
        "points": FIXTURE_N,
        "signals": {"I(D1)": current},
    }
    return viewer, waves


CHECKS_JS = r'''
(async () => {
  const result = { pass: false, done: false, checks: [], error: null };
  window.__TEST_RESULT__ = result;

  const wait = async (fn, timeout = 12000) => {
    const until = performance.now() + timeout;
    while (performance.now() < until) {
      if (fn()) return true;
      await new Promise((r) => requestAnimationFrame(r));
    }
    throw new Error("timeout waiting for viewer");
  };
  const frame = () => new Promise((r) => requestAnimationFrame(r));
  const frames = async (n = 2) => { for (let i = 0; i < n; i += 1) await frame(); };
  const redPixels = () => {
    const c = document.getElementById("waveCanvas");
    const data = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let n = 0;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i] > 180 && data[i + 1] < 120 && data[i + 2] < 120) n += 1;
    }
    return n;
  };
  const timeMs = (value, unit) => Number(value) * (unit === "s" ? 1000 : 1);
  const windowSpan = () => {
    const text = document.getElementById("waveWindow").textContent || "";
    const m = text.match(/([0-9]+(?:\.[0-9]+)?)\s*(ms|s)\s*(?:→|—|-)\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s)/);
    if (!m) return null;
    const start = timeMs(m[1], m[2]);
    const end = timeMs(m[3], m[4]);
    return { start, end, span: end - start, text };
  };
  const check = (name, ok, detail) => result.checks.push({ name, ok: Boolean(ok), detail });

  try {
    await wait(() => document.getElementById("loading")?.classList.contains("is-hidden")
      && document.querySelector('#signalList [data-signal="I(D1)"]'));
    await frames(3);

    const signalRow = document.querySelector('#signalList [data-signal="I(D1)"]');
    signalRow.click();
    await frames(3);

    const canvas = document.getElementById("waveCanvas");
    const full = windowSpan();
    check("full_window", full && full.start === 0 && full.end >= 999, full);
    const fullPixels = redPixels();
    check("full_trace_visible", fullPixels > 100, { pixels: fullPixels });

    // Watch the canvas.width setter.  The old drawWave() assigned it every
    // frame; a working implementation only resizes when the CSS box or DPR
    // changes.
    const widthDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, "width");
    let widthSets = 0;
    if (widthDesc && widthDesc.set) {
      Object.defineProperty(canvas, "width", {
        configurable: true,
        get() { return widthDesc.get.call(this); },
        set(value) { widthSets += 1; widthDesc.set.call(this, value); },
      });
    }

    const rect = canvas.getBoundingClientRect();
    const x = rect.left + rect.width * 0.89;
    const y = rect.top + rect.height * 0.5;
    const spans = [];
    let previous = full?.span ?? 999.96;
    for (let i = 0; i < 30; i += 1) {
      canvas.dispatchEvent(new WheelEvent("wheel", {
        deltaY: -100,
        clientX: x,
        clientY: y,
        bubbles: true,
        cancelable: true,
      }));
      await frames(2);
      const current = windowSpan();
      if (!current) throw new Error("wave window label disappeared");
      spans.push(current.text);
      if (!(current.span < previous * 0.99)) {
        throw new Error(`wheel zoom stalled at step ${i}: ${current.text}`);
      }
      previous = current.span;
    }

    const zoomed = windowSpan();
    check("zoom_reaches_quiet_slice", zoomed && zoomed.start > 820 && zoomed.start < 930, zoomed);
    check("wheel_monotonic", spans.length === 30, spans.slice(0, 3).concat(spans.slice(-3)));
    check("canvas_not_reallocated", widthSets === 0, { widthSets });
    const zoomedPixels = redPixels();
    // A thin surviving line at the axis edge is not enough: the trace must
    // actually cover a meaningful part of the zoomed plot. The old global-level
    // implementation left only a few hundred edge pixels here.
    check("zoomed_trace_visible", zoomedPixels > 5000, { pixels: zoomedPixels });

    result.pass = result.checks.every((c) => c.ok);
    document.title = result.pass ? "PASS · SpiceView wave regression" : "FAIL · SpiceView wave regression";
  } catch (error) {
    result.error = String(error?.stack || error);
    document.title = "FAIL · SpiceView wave regression";
  }
  const box = document.createElement("pre");
  box.id = "regressionResult";
  box.style.cssText = "position:fixed;z-index:99999;left:8px;bottom:8px;max-width:90vw;max-height:40vh;overflow:auto;background:#111;color:#ddd;padding:8px;font:12px monospace";
  box.textContent = JSON.stringify(result, null, 2);
  document.body.appendChild(box);
  result.done = true;
  window.__TEST_RESULT__ = result;
})();
'''


def build_page(app_path: Path) -> str:
    viewer, waves = make_fixture()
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
    checks = "<script>" + CHECKS_JS + "</script>"
    html = index.replace(
        '<link rel="stylesheet" href="style.css">',
        f'<base href="{base}">\n  <link rel="stylesheet" href="style.css">',
        1,
    )
    html = html.replace(
        '<script src="app.js"></script>',
        fixture + "\n  " + app_script + "\n  " + checks,
        1,
    )
    return html


def osa(script: str) -> str:
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip())
    return proc.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, default=WEB / "app.js")
    parser.add_argument("--keep", action="store_true",
                        help="keep the generated page and leave the Safari window open")
    args = parser.parse_args()

    app_path = args.app.resolve()
    if not app_path.exists():
        print(f"missing app.js: {app_path}", file=sys.stderr)
        return 2

    page_dir = Path(tempfile.mkdtemp(prefix="spiceview-wave-test-"))
    page = page_dir / "wave_regression.html"
    page.write_text(build_page(app_path), encoding="utf-8")
    page_url = page.as_uri()

    win_id = None
    try:
        osa('tell application "Safari"\n'
            f'  make new document with properties {{URL:"{page_url}"}}\n'
            '  activate\n'
            'end tell')
        time.sleep(0.4)
        win_id = osa('tell application "Safari" to get id of front window')
        deadline = time.time() + 30
        result = None
        while time.time() < deadline:
            try:
                raw = osa('tell application "Safari" to do JavaScript '
                          '"JSON.stringify(window.__TEST_RESULT__||null)" in front document')
            except RuntimeError:
                time.sleep(0.25)
                continue
            if raw and raw != "null":
                candidate = json.loads(raw)
                if candidate.get("done"):
                    result = candidate
                    break
            time.sleep(0.25)

        if result is None:
            print("FAIL: browser did not finish the regression test", file=sys.stderr)
            print(f"page: {page_url}", file=sys.stderr)
            return 1

        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result.get("error"):
            print("FAIL: " + result["error"], file=sys.stderr)
            return 1
        if not result.get("pass"):
            print("FAIL: one or more checks failed", file=sys.stderr)
            return 1
        print("PASS: waveform zoom regression")
        return 0
    finally:
        if not args.keep:
            try:
                if win_id:
                    osa(f'tell application "Safari" to close (first window whose id is {win_id})')
            except RuntimeError:
                pass
            shutil.rmtree(page_dir, ignore_errors=True)
        else:
            print(f"kept: {page_url}")


if __name__ == "__main__":
    raise SystemExit(main())
