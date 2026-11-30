"""Stable data contract for the LTspice HTML viewer.

Keep this module dependency-free: it is imported by both the builder and
tests, and must never pull MCP/server runtime into the schema layer.
"""

from __future__ import annotations

SCHEMA = "ltspice-viewer/1"
VIEWER_HTML = "index.html"
VIEWER_JSON = "viewer.json"
WAVES_JSON = "waveforms.json"

COLORS = [
    "#67e8f9",  # cyan
    "#fbbf24",  # amber
    "#a78bfa",  # violet
    "#4ade80",  # green
    "#fb7185",  # rose
    "#60a5fa",  # blue
    "#f97316",  # orange
    "#c084fc",  # purple
    "#2dd4bf",  # teal
    "#eab308",  # yellow
]


def document(*, title, source, sheet, symbols, wires, flags, junctions,
             devices, nets, signals, waveform, provenance, labels=None,
             background=None, hotspots=None, pwm=None):
    """Build the JSON document consumed by ``web/app.js``.

    The builder is intentionally permissive: the frontend should be able to
    render a schematic-only document if no .raw is available.
    """
    return {
        "schema": SCHEMA,
        "meta": {
            "title": title,
            "source": source,
            "viewer": "SpiceView",
        },
        "sheet": sheet,
        "schematic": {
            "symbols": symbols,
            "wires": wires,
            "flags": flags,
            "junctions": junctions,
            "labels": labels or [],
            "background": background,
            "hotspots": hotspots or [],
        },
        "devices": devices,
        "nets": nets,
        "signals": signals,
        "waveform": waveform,
        "provenance": provenance,
        **({"pwm": pwm} if pwm else {}),
    }


def validate(doc):
    """Minimal contract check used by build and selftests."""
    errors = []
    if not isinstance(doc, dict):
        return ["document is not an object"]
    if doc.get("schema") != SCHEMA:
        errors.append("schema must be %s" % SCHEMA)
    for key in ("meta", "sheet", "schematic", "devices", "nets", "signals",
                "waveform", "provenance"):
        if key not in doc:
            errors.append("missing %s" % key)
    sheet = doc.get("sheet") or {}
    for key in ("width", "height"):
        if not isinstance(sheet.get(key), (int, float)) or sheet.get(key) <= 0:
            errors.append("sheet.%s must be a positive number" % key)
    schematic = doc.get("schematic") or {}
    for key in ("symbols", "wires", "flags", "junctions"):
        if not isinstance(schematic.get(key), list):
            errors.append("schematic.%s must be a list" % key)
    if not isinstance(doc.get("devices"), list):
        errors.append("devices must be a list")
    if not isinstance(doc.get("nets"), list):
        errors.append("nets must be a list")
    if not isinstance(doc.get("signals"), list):
        errors.append("signals must be a list")
    wave = doc.get("waveform") or {}
    if not isinstance(wave.get("file"), str):
        errors.append("waveform.file must be a string")
    return errors
