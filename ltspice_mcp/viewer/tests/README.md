# SpiceView viewer regression tests

These tests exercise the **real** `web/index.html`, `web/app.js` and
`web/style.css` with a synthetic waveform fixture. No private circuit data is
used.

## Run the browser regressions

Viewer data unit regression:

```bash
python3 -m unittest ltspice_mcp.viewer.tests.test_device_voltage_sign -v
```

Headless Chromium (same entry point as CI):

```bash
python3 ltspice_mcp/viewer/tests/run_wave_regression_playwright.py
python3 ltspice_mcp/viewer/tests/run_pwm_toggle_regression_playwright.py
python3 ltspice_mcp/viewer/tests/run_trace_interpolation_regression_playwright.py
```

Safari (macOS local runner for the waveform test):

```bash
python3 ltspice_mcp/viewer/tests/run_wave_regression.py
```

Expected output ends with:

```text
PASS: waveform zoom regression
```

On macOS the runner opens a temporary page in Safari, polls
`window.__TEST_RESULT__`, closes the test window, and exits non-zero on any
failed check. Safari must allow JavaScript from Apple Events
(`Safari > Settings > Advanced > Allow JavaScript from Apple Events`).

Use `--keep` to keep the generated page and Safari window for inspection.

## What it checks

- full-range `I(D1)` trace is painted after selecting the signal;
- 30 wheel steps shrink the time window monotonically and land in the quiet
  part of the record;
- `canvas.width` is not assigned during wheel drawing (the old code
  reallocated the canvas backing store every frame);
- after zooming into a ~2 µA slice of a record containing a 6.7 mA startup
  spike, the trace still covers the plot.

The fixture has a deliberate startup transient. The old implementation
computed digital high/low levels from the entire record, so the zoomed trace
was mapped outside the local y-axis and disappeared. `zoomed_trace_visible`
catches that regression.

## Voltage-source sign test

`test_device_voltage_sign.py` covers the generated `V(REF)` differential:
voltage sources are always `V(P) - V(N)`, never pin-array order. This catches
the PWM source turning into `-3.3 V` when its symbol pins are ordered N/P.

## PWM toggle test

`run_pwm_toggle_regression_playwright.py` uses a synthetic schematic hotspot
and waveform fixture. It checks that:

- a sim-only PWM source still appears in the netlist, opens the PWM editor,
  and highlights its schematic block;
- a real pointer click opens the PWM card and adds `V(Vpwm)`;
- a second click closes the card and removes the trace;
- opening the card over an already-selected `V(Vpwm)` still removes that trace
  when the card is closed;
- double-click ends closed with no trace;
- dragging a hotspot pans instead of selecting.

## Trace interpolation test

`run_trace_interpolation_regression_playwright.py` uses a two-level current with
a deliberate slow ramp. It checks that an analog trace is painted through the
intermediate samples instead of being snapped into a single vertical digital
edge.

## Negative control

Pass an alternate `app.js` to prove the test detects the old behavior:

```bash
python3 ltspice_mcp/viewer/tests/run_wave_regression.py \
  --app /tmp/old_app.js
```

The old trace-level implementation leaves only ~350 edge pixels and fails
`zoomed_trace_visible` (threshold is 5,000 pixels). The old unconditional
canvas resize fails `canvas_not_reallocated` with 30 width assignments.

## When to run

Run this test after any change to:

- `viewer/web/app.js` (wave drawing, zoom, sheet switching, PWM selection);
- `viewer/web/index.html` or `viewer/web/style.css` when layout changes;
- `viewer/build.py` or `viewer/schema.py` when generated viewer data changes.

The test is intentionally browser-level: it checks the rendered canvas, not
just helper functions, so layout and event-handler regressions are visible too.

## Local guards

To make this automatic for local commits and pushes, install both hooks:

```bash
sh ltspice_mcp/viewer/tests/install_pre_commit.sh
```

- `pre-commit` runs only when viewer web/builder files are staged.
- `pre-push` runs when the commits being pushed changed those files.
- The installer refuses to overwrite an unrelated existing hook.

## CI guard

`.github/workflows/viewer-regression.yml` runs the same fixture in headless
Chromium on every push and pull request. Running on every change keeps the
required status check present for README-only or other non-viewer PRs; a
viewer-only path filter would leave those PRs stuck at "Expected".

For a hard merge gate, protect `main` in GitHub and require the
`viewer-regression / wave-regression` status check before merging. Without that
branch rule, CI still detects a regression but cannot stop a direct push that
already landed.
