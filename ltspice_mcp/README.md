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
- automatic view-box cropping and responsive pan/zoom.

Build a viewer with the package's Python entry point:

```bash
python3 -m ltspice_mcp.viewer.build --help
```

The builder accepts an `.asc`/`.net` input, a `.raw` file, and optionally a
PDF page plus hotspot metadata. Output is a single HTML file that can be opened
directly from disk.

## Notes

- Keep private circuit designs, raw files, PDFs, BOMs and generated viewer pages
  out of public repositories.
- Simulation tools require LTspice. Inspection and viewer building do not.
- The public package does not ship any private example project or fixture.
