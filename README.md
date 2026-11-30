# LTspice-MCP

[![viewer-regression](https://github.com/dawn-167/LTspice-MCP/actions/workflows/viewer-regression.yml/badge.svg)](https://github.com/dawn-167/LTspice-MCP/actions/workflows/viewer-regression.yml)

A local, dependency-light MCP server for inspecting, editing, simulating and
visualising LTspice projects through AI clients.

The public repository contains the reusable MCP server, schematic/netlist
helpers, and the standalone SpiceView web viewer. It does not contain any
private circuit designs, simulation data, BOMs, PDFs or project notes.

## What is included

- `ltspice_mcp/` — the MCP server and LTspice helpers.
- `ltspice_mcp/viewer/` — the standalone SpiceView HTML builder and web UI.
- `ltspice_mcp/README.md` — installation, tool reference and viewer usage.

## Requirements

- macOS or Linux
- Python 3.9+
- LTspice (only needed for simulation-backed tools; inspection and viewer
  building work without it)

## Quick start

```bash
cd ltspice_mcp
python3 server.py
```

Register `server.py` as a stdio MCP server in your AI client, then call the
tools listed in `ltspice_mcp/README.md`.

## Viewer regression test

The waveform zoom behavior is covered by a browser-level regression test using
the real viewer files and a synthetic fixture:

```bash
python3 ltspice_mcp/viewer/tests/run_wave_regression.py
```

It fails if a zoomed trace is no longer painted or if wheel drawing
reallocates the canvas backing store every frame. Local `pre-commit` and
`pre-push` hooks run it when viewer files change, and GitHub Actions runs it on
every viewer push/PR. See `ltspice_mcp/viewer/tests/README.md` for details.

## Privacy boundary

Keep private schematics, netlists, raw waveform files, PDFs, BOMs and exported
viewer pages outside this repository. The `.gitignore` rejects common LTspice
and office formats, but it is not a substitute for reviewing what you stage.
