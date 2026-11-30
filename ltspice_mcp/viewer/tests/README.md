# SpiceView viewer regression tests

These tests exercise the **real** `web/index.html`, `web/app.js` and
`web/style.css` with a synthetic waveform fixture. No private circuit data is
used.

## Run the waveform test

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

- `viewer/web/app.js` (wave drawing, zoom, sheet switching);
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
