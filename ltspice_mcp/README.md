# LTspice MCP

A small stdio MCP server that lets an AI client inspect, edit, simulate and
visualise LTspice projects locally.

It is intentionally dependency-light: the core server uses Python's standard
library, and the viewer is a single self-contained HTML file.

## Install

```bash
cd ltspice_mcp
python3 server.py
```

The server speaks JSON-RPC 2.0 over stdio. Register it in your AI client with
an entry such as:

```json
{
  "mcpServers": {
    "ltspice": {
      "command": "python3",
      "args": ["/path/to/ltspice_mcp/server.py"]
    }
  }
}
```

Set `LTSPICE_EXE` if LTspice is not installed in its default location.

## Tool groups

- **Inspect** — list components, read a netlist, measure a node, inspect
  connectivity and layout quality.
- **Edit** — change component values, add symbols, wires and flags, delete
  objects, snap a schematic to a grid, edit text placement.
- **Simulate** — run a `.tran`, `.ac` or `.dc` analysis, read `.meas` results,
  and fetch waveform samples.
- **Design compile** — combine several sheet netlists with shared rails,
  namespace local nets, reject conflicting sources, and produce a runnable
  design plus manifest.
- **SpiceView** — build a standalone interactive HTML viewer from a schematic,
  an optional PDF page and waveform data.

## SpiceView

The viewer supports:

- a PDF-page or vector schematic background;
- component and net hotspots;
- voltage/current waveform selection, zooming and cursors;
- per-sheet selection, view and waveform state;
- automatic view-box cropping and responsive pan/zoom;
- optional PWM source editing when the schematic contains a literal
  `PULSE()` source.

Build a viewer with the package's Python entry point:

```bash
python3 -m ltspice_mcp.viewer.build --help
```

The builder accepts an `.asc`/`.net` input, a `.raw` file, and optionally a
PDF page plus hotspot metadata. Output is a single HTML file that can be opened
directly from disk.

### PWM source editor

When a component's `Value` is a literal `PULSE(low high delay rise fall width
period)` waveform, the viewer exposes it as a PWM card.  The card derives
HIGH/LOW, period and edge from that source.  HIGH/LOW are read-only: the
schematic remains the source of truth, and only duty is sent to a local run
service.

A local bridge can rerun the complete sheet in real LTspice instead of
approximating the waveform in JavaScript.  Create a private JSON config
outside this repository:

```json
{
  "asc": "/absolute/path/to/private/source.asc",
  "source_ref": "V1",
  "token": "a-long-random-local-token",
  "port": 8765,
  "socket_name": "Pwm",
  "idle_seconds": 25,
  "timeout_s": 180,
  "max_points": 20000,
  "label": "PWM"
}
```

Install the per-user macOS service (it copies the package and schematic into
`~/Library/Application Support/SpiceViewPWM`, so launchd does not need access
to the private project folder):

```bash
python3 -m ltspice_mcp.viewer.pwm_install \
  --config /absolute/path/to/pwm_bridge.json \
  --python /opt/homebrew/bin/python3
```

The service listens only on `127.0.0.1`, checks the token in constant time,
starts on demand through launchd socket activation, and exits after its idle
interval.  The source `.asc` is patched in a temporary copy; the original is
never modified.  The bridge deliberately ignores HIGH/LOW supplied by a client
and takes those values from the schematic's `PULSE()` source.

The bridge is optional.  A viewer opened without a configured token remains
usable for inspection and shows a clear message if **Apply and rerun** is
pressed.  Generated viewer pages and private configs must stay out of public
repositories.

## Notes

- Keep private circuit designs, raw files, PDFs, BOMs and generated viewer pages
  out of public repositories.
- Simulation tools require LTspice. Inspection and viewer building do not.
- The public package does not ship any private example project or fixture.
