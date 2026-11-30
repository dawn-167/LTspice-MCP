#!/usr/bin/env python3
"""Build the SpiceView HTML viewer from an LTspice .asc / .raw pair.

Usage:
  python3 -m ltspice_mcp.viewer.build --asc foo.asc --raw foo.raw --out viewer_out/foo
  python3 -m ltspice_mcp.viewer.build --asc foo.asc --raw foo.raw --out viewer_out/foo --standalone
  python3 -m ltspice_mcp.viewer.build --asc foo.asc --raw foo.raw --out viewer_out/foo \
      --pdf schematic.pdf --pdf-page 3 --clip 76,150,1160,610 --boxes hotspots.json

With --pdf the schematic picture is a crop of the real PDF page; device and
net hotspots are placed from PDF word boxes (and --boxes). No symbol is redrawn.
When --clip is omitted, a full-page PDF background is auto-trimmed to the frame
that contains every component hotspot; pass --clip to override that view.

The builder is deliberately split from the frontend:
  - this file produces viewer.json + waveforms.json + a copied static site
  - web/app.js consumes only JSON, never Python templates
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path

# __file__ is ltspice_mcp/viewer/build.py; server.py lives one directory up.
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import server as S  # noqa: E402  (reuse the tested .asc/.raw reader)
try:
    from . import schema  # noqa: E402
except ImportError:  # direct ``python viewer/build.py`` mode
    import schema  # noqa: E402


WEB_DIR = _HERE / "web"
DEFAULT_POINTS = 20000
# Trace colors encode the physical quantity first: voltages stay cool, currents
# stay warm.  The same device uses the same palette index in both ramps, so
# I(R36) and V(R36) are a deliberate pair instead of the same color.
VOLTAGE_COLORS = [
    "#67e8f9", "#60a5fa", "#a78bfa", "#2dd4bf", "#38bdf8",
    "#818cf8", "#c084fc", "#5eead4", "#93c5fd", "#22d3ee",
]
CURRENT_COLORS = [
    "#fbbf24", "#fb7185", "#f97316", "#eab308", "#f472b6",
    "#f59e0b", "#ef4444", "#fb923c", "#facc15", "#f87171",
]


def _color_slot(key):
    text = str(key or "")
    return sum((i + 1) * ord(ch) for i, ch in enumerate(text)) % len(VOLTAGE_COLORS)


def _signal_color(kind, key):
    if kind == "current":
        return CURRENT_COLORS[_color_slot(key)]
    return VOLTAGE_COLORS[_color_slot(key)]


# ----------------------------------------------------------------- symbol geometry
def _asy_path(name, asc_path=None):
    try:
        candidates = S._asy_candidates(name, asc_path)
    except Exception:
        candidates = []
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _float_nums(parts, start=2):
    out = []
    for token in parts[start:]:
        try:
            out.append(float(token))
        except ValueError:
            pass
    return out


def _arc_points(x1, y1, x2, y2, sx, sy, ex, ey, steps=18):
    """Sample an LTspice ARC (bbox + endpoints) into a polyline."""
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    rx, ry = abs(x2 - x1) / 2.0, abs(y2 - y1) / 2.0
    if rx == 0 or ry == 0:
        return [(sx, sy), (ex, ey)]
    a0 = math.atan2((sy - cy) / ry, (sx - cx) / rx)
    a1 = math.atan2((ey - cy) / ry, (ex - cx) / rx)
    # LTspice arcs are usually 90/180 degrees; pick the short sweep.  A full
    # ambiguity remains for exactly 180 degrees, but either half looks correct
    # at schematic scale.
    delta = (a1 - a0 + math.pi) % (2 * math.pi) - math.pi
    pts = []
    for i in range(steps + 1):
        a = a0 + delta * i / steps
        pts.append((cx + rx * math.cos(a), cy + ry * math.sin(a)))
    return pts


def _symbol_geometry(name, asc_path=None):
    """Return local shape list + local text list for a .asy file."""
    path = _asy_path(name, asc_path)
    shapes, texts = [], []
    if not path:
        return {"path": None, "shapes": shapes, "texts": texts}
    for raw in S.read_text(path).splitlines():
        p = raw.split()
        if not p:
            continue
        kind = p[0].upper()
        nums = _float_nums(p, 2) if len(p) > 2 else []
        try:
            if kind == "LINE" and len(nums) >= 4:
                shapes.append({"type": "line", "x1": nums[0], "y1": nums[1],
                               "x2": nums[2], "y2": nums[3]})
            elif kind == "RECTANGLE" and len(nums) >= 4:
                shapes.append({"type": "rect", "x1": nums[0], "y1": nums[1],
                               "x2": nums[2], "y2": nums[3]})
            elif kind == "CIRCLE" and len(nums) >= 4:
                shapes.append({"type": "ellipse", "x1": nums[0], "y1": nums[1],
                               "x2": nums[2], "y2": nums[3]})
            elif kind == "ARC" and len(nums) >= 8:
                pts = _arc_points(*nums[:8])
                shapes.append({"type": "poly", "points": pts})
            elif kind == "TEXT" and len(nums) >= 2:
                # TEXT x y align size content
                align = p[3] if len(p) > 3 else "Left"
                size = int(float(p[4])) if len(p) > 4 and re.match(r"^[0-9.]+$", p[4]) else 2
                content = " ".join(p[5:]) if len(p) > 5 else ""
                if content:
                    texts.append({"x": nums[0], "y": nums[1], "text": content,
                                  "align": align, "size": size})
        except Exception:
            continue
    return {"path": path, "shapes": shapes, "texts": texts}


def _xf(sym, x, y):
    dx, dy = S.tf(sym["rot"], x, y)
    return sym["x"] + dx, sym["y"] + dy


def _transform_shapes(sym, shapes):
    out = []
    for sh in shapes:
        kind = sh["type"]
        if kind == "line":
            x1, y1 = _xf(sym, sh["x1"], sh["y1"])
            x2, y2 = _xf(sym, sh["x2"], sh["y2"])
            out.append({"type": "line", "x1": round(x1, 2), "y1": round(y1, 2),
                        "x2": round(x2, 2), "y2": round(y2, 2)})
        elif kind in ("rect", "ellipse"):
            pts = [_xf(sym, x, y) for x, y in
                   ((sh["x1"], sh["y1"]), (sh["x2"], sh["y2"]),
                    (sh["x1"], sh["y2"]), (sh["x2"], sh["y1"]))]
            x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
            y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
            if kind == "rect":
                out.append({"type": "rect", "x": round(x0, 2), "y": round(y0, 2),
                            "w": round(x1 - x0, 2), "h": round(y1 - y0, 2)})
            else:
                out.append({"type": "ellipse", "cx": round((x0 + x1) / 2, 2),
                            "cy": round((y0 + y1) / 2, 2),
                            "rx": round((x1 - x0) / 2, 2),
                            "ry": round((y1 - y0) / 2, 2)})
        elif kind == "poly":
            pts = [_xf(sym, x, y) for x, y in sh["points"]]
            out.append({"type": "poly", "points": [[round(x, 2), round(y, 2)] for x, y in pts]})
    return out


def _transform_texts(sym, texts):
    out = []
    for t in texts:
        x, y = _xf(sym, t["x"], t["y"])
        out.append({"x": round(x, 2), "y": round(y, 2), "text": t["text"],
                    "align": t.get("align", "Left"), "size": t.get("size", 2)})
    return out


def _bbox_from(shapes, pins):
    xs, ys = [], []
    for sh in shapes:
        if sh["type"] == "line":
            xs += [sh["x1"], sh["x2"]]; ys += [sh["y1"], sh["y2"]]
        elif sh["type"] == "rect":
            xs += [sh["x"], sh["x"] + sh["w"]]; ys += [sh["y"], sh["y"] + sh["h"]]
        elif sh["type"] == "ellipse":
            xs += [sh["cx"] - sh["rx"], sh["cx"] + sh["rx"]]
            ys += [sh["cy"] - sh["ry"], sh["cy"] + sh["ry"]]
        elif sh["type"] == "poly":
            xs += [p[0] for p in sh["points"]]; ys += [p[1] for p in sh["points"]]
    for p in pins:
        xs.append(p["x"]); ys.append(p["y"])
    if not xs:
        return [0, 0, 0, 0]
    return [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]


def _fallback_geometry(pins):
    if not pins:
        return [{"type": "rect", "x": 0, "y": 0, "w": 32, "h": 32}]
    xs = [p["x"] for p in pins]; ys = [p["y"] for p in pins]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    if x1 - x0 < 16:
        x0 -= 8; x1 += 8
    if y1 - y0 < 16:
        y0 -= 8; y1 += 8
    return [{"type": "rect", "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}]


def _kinds(sym_name):
    n = sym_name.lower()
    if n in ("res", "r"):
        return "R"
    if n in ("cap", "c"):
        return "C"
    if n in ("ind", "l"):
        return "L"
    if n in ("diode", "zener", "schottky", "led", "polcap"):
        return "D"
    if n in ("npn", "pnp", "npn4", "pnp4"):
        return "Q"
    if n in ("nmos", "pmos", "nmos4", "pmos4"):
        return "M"
    if n in ("voltage", "current", "bv", "bi"):
        return "SRC"
    if n.startswith("opamp") or n.startswith("universalopamp"):
        return "U"
    return "X"


def _signal_kind(name):
    low = name.lower()
    if low.startswith("v("):
        return "voltage"
    if low.startswith("i(") or re.match(r"^i[a-z]+\(", low):
        return "current"
    return "other"


def _signal_subject(name):
    low = name.lower()
    for prefix in ("v(", "i(", "ib(", "ic(", "ie(", "is(", "id(", "ig(", "vgs(", "vds("):
        if low.startswith(prefix):
            return name[len(prefix):-1]
    return name


def _signal_unit(kind, name):
    if kind == "voltage":
        return "V"
    if kind == "current":
        return "A"
    return ""


def _raw_var_names(raw_path):
    blob = open(raw_path, "rb").read()
    text, _, _ = S._raw_header(blob)
    lines = text.splitlines()
    nvar = 0
    names = []
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("No. Variables:"):
            try:
                nvar = int(s.split(":")[1].strip())
            except Exception:
                nvar = 0
        elif s.startswith("Variables:"):
            for k in range(nvar):
                if i + 1 + k < len(lines):
                    parts = lines[i + 1 + k].split()
                    if len(parts) >= 2:
                        names.append(parts[1])
    return [n for n in names if n and not n.lower().startswith("time")]


def _read_waveforms(raw_path, names, max_points):
    """Read all requested traces at a bounded number of points."""
    result = S.read_raw_arrays(raw_path, names, max_points=max_points)
    if result.get("error"):
        return None, result["error"]
    t = list(result.get("time") or [])
    sig = result.get("signals") or {}
    if not t:
        return None, "raw contains no time/sweep points"
    # ASCII raw readers may ignore max_points; enforce the hard cap here so a
    # 5 MB JSON payload never sneaks into the page.  A reader that already
    # honours max_points can return a few extra samples because it decimates
    # by an integer stride; do not divide by ten again just because the result
    # is slightly over the requested budget.
    limit = max(1, int(max_points))
    local_stride = math.ceil(len(t) / limit) if len(t) > limit * 1.05 else 1
    if local_stride > 1:
        t = t[::local_stride]
        sig = {name: (values[::local_stride] if values else values)
               for name, values in sig.items()}
    # Normalise each trace to a plain JSON-safe list. Use significant digits,
    # not fixed decimal places: round(y, 7) silently turns 23.8 nA (2.38e-8 A)
    # into 0.0 and makes legitimate sub-microamp device currents look dead.
    traces = {}
    for name in names:
        v = sig.get(name)
        if not v:
            continue
        traces[name] = [float(f"{float(y):.9g}") for y in v]
    return {
        "t": [round(float(x), 9) for x in t],
        "signals": traces,
        "points": len(t),
        "total_points": result.get("total", len(t)),
        "stride": int(result.get("stride", 1)) * local_stride,
    }, None


# ----------------------------------------------------------------- schematic model
def _parse_sheet(text):
    m = re.search(r"^SHEET\s+\d+\s+(\d+)\s+(\d+)", text, re.M)
    if m:
        return float(m.group(1)), float(m.group(2))
    return 1920.0, 1152.0


def _asc_texts(text):
    out = []
    for line in text.splitlines():
        p = line.split()
        if not p or p[0] != "TEXT":
            continue
        # TEXT x y align size content
        try:
            x, y = float(p[1]), float(p[2])
        except Exception:
            continue
        content = " ".join(p[5:]) if len(p) > 5 else ""
        out.append({"x": x, "y": y, "text": content, "align": p[3] if len(p) > 3 else "Left",
                    "size": int(float(p[4])) if len(p) > 4 and re.match(r"^[0-9.]+$", p[4]) else 2})
    return out


def _junctions(wires):
    degree = {}
    for x1, y1, x2, y2 in wires:
        degree[(x1, y1)] = degree.get((x1, y1), 0) + 1
        degree[(x2, y2)] = degree.get((x2, y2), 0) + 1
    return [{"x": x, "y": y} for (x, y), n in degree.items() if n >= 3]


def _netlist_pin_map(asc_path, syms):
    """Map SPICE node names from the generated .net back to symbol pins.

    LTspice renames auto-generated nodes in the netlist (the PDF/ASC calls them
    ``N$01`` while the raw calls the same node ``N002``).  The viewer needs that
    bridge to expose node voltages for unnamed nets.
    """
    net_path = os.path.splitext(asc_path)[0] + ".net"
    if not os.path.exists(net_path):
        return {}
    by_ref = {sym.get("inst") or sym.get("sym"): sym for sym in syms}
    out = {}
    for line in Path(net_path).read_text(encoding="utf-8", errors="replace").splitlines():
        toks = line.split()
        if len(toks) < 2 or toks[0].startswith(("*", ".")):
            continue
        inst = toks[0]
        ref = inst
        if inst.startswith("X§"):
            ref = inst[2:]
        elif inst.startswith("X") and inst[1:] in by_ref:
            ref = inst[1:]
        sym = by_ref.get(ref)
        if sym is None:
            continue
        pins = list(S.pin_map(sym).keys())
        if not pins or len(toks) < 1 + len(pins):
            continue
        out[ref] = {pin: node for pin, node in zip(pins, toks[1:1 + len(pins)])}
    return out


def _collect_symbols(syms, wires, flags, asc_path, net_table, raw_pin_map=None):
    pins_by_ref = {}
    nets_by_ref = {}
    for inst, pin, net in net_table:
        pins_by_ref.setdefault(inst, []).append({"name": pin, "net": net})
        nets_by_ref.setdefault(inst, set()).add(net)
    out = []
    for sym in syms:
        ref = sym.get("inst") or sym.get("sym")
        pin_map = S.pin_map(sym)
        raw_pins = (raw_pin_map or {}).get(ref) or {}
        pins = []
        for name, (x, y) in sorted(pin_map.items()):
            pins.append({"name": name, "x": round(x, 2), "y": round(y, 2),
                         "net": next((p["net"] for p in pins_by_ref.get(ref, [])
                                      if p["name"] == name), None),
                         "raw_net": raw_pins.get(name)})
        geom = _symbol_geometry(sym["sym"], asc_path)
        shapes = _transform_shapes(sym, geom["shapes"]) or _fallback_geometry(pins)
        texts = _transform_texts(sym, geom["texts"])
        bbox = _bbox_from(shapes, pins)
        # Give a tiny item a usable click target.
        if bbox[2] - bbox[0] < 16:
            bbox[0] -= 8; bbox[2] += 8
        if bbox[3] - bbox[1] < 16:
            bbox[1] -= 8; bbox[3] += 8
        out.append({
            "ref": ref,
            "value": sym.get("val", ""),
            "symbol": sym["sym"],
            "kind": _kinds(sym["sym"]),
            "x": sym["x"], "y": sym["y"], "rot": sym["rot"],
            "bbox": bbox,
            "shapes": shapes,
            "texts": texts,
            "pins": pins,
            "nets": sorted(nets_by_ref.get(ref, [])),
            "spice": sym.get("spice", ""),
        })
    return out


def _collect_nets(net_table, symbols):
    by_net = {}
    for inst, pin, net in net_table:
        by_net.setdefault(net, []).append({"ref": inst, "pin": pin})
    nets = []
    for name, pins in sorted(by_net.items(), key=lambda kv: (kv[0].startswith("N$"), kv[0])):
        nets.append({"name": name, "pins": pins, "count": len(pins)})
    return nets


def _collect_signals(raw_names, net_names, symbols):
    refs = {s["ref"] for s in symbols}
    net_case = {n.lower(): n for n in net_names}
    # The .net file is the bridge between PDF/ASC auto-net names (N$01) and raw
    # node names (N002).  Without it, unnamed node voltages never reach the card.
    raw_to_viewer = {}
    for sym in symbols:
        for pin in sym.get("pins") or []:
            raw = str(pin.get("raw_net") or "")
            viewer = str(pin.get("net") or "")
            if raw and viewer:
                raw_to_viewer.setdefault(raw.lower(), viewer)
    signals = []
    used = set()
    for name in raw_names:
        kind = _signal_kind(name)
        subject = _signal_subject(name)
        display = name
        display_subject = subject
        net = None
        if kind == "voltage":
            mapped = raw_to_viewer.get(subject.lower()) or net_case.get(subject.lower())
            if mapped:
                display = "V(%s)" % mapped
                display_subject = mapped
                net = mapped
        if display.lower() in used:
            continue
        used.add(display.lower())
        sig = {
            "name": display,
            "raw_name": name,
            "kind": kind,
            "subject": display_subject,
            "unit": _signal_unit(kind, name),
            "color": _signal_color(kind, display_subject),
        }
        if net:
            sig["net"] = net
        if kind == "current":
            for ref in refs:
                if subject.lower() == ref.lower() or name.lower().startswith("i" + ref.lower() + "("):
                    sig["ref"] = ref
                    break
            if "ref" not in sig:
                # Ib(Q11), Ic(Q11), Ie(Q11) all belong to Q11.
                m = re.match(r"^i[a-z]*\((.+)\)$", name, re.I)
                if m and m.group(1).lower() in {r.lower() for r in refs}:
                    sig["ref"] = m.group(1)
        signals.append(sig)
    return signals


def _alias_waveforms(waves, signals):
    """Rename raw-node traces to their viewer-net names (V(n002) -> V(N$01))."""
    if not waves:
        return waves
    raw_signals = waves.get("signals") or {}
    out = {}
    for sig in signals:
        raw_name = sig.get("raw_name") or sig["name"]
        if raw_name in raw_signals and sig["name"] not in out:
            out[sig["name"]] = raw_signals[raw_name]
    out_waves = dict(waves)
    out_waves["signals"] = out
    return out_waves


def _add_device_voltages(signals, waves, symbols):
    """Add V(REF) = V(pin A) - V(pin B) for every two-pin device.

    This is the electrical voltage across a resistor/diode/capacitor/inductor;
    the raw only contains node voltages, so the difference is computed here.
    """
    if not waves:
        return signals
    traces = waves.get("signals") or {}
    t_len = len(waves.get("t") or [])
    existing = {s["name"].lower() for s in signals}
    zero = [0.0] * t_len

    def values(net):
        if str(net).lower() in ("0", "gnd"):
            return zero if t_len else None
        return traces.get("V(%s)" % net)

    out = list(signals)
    for sym in symbols:
        pins = sym.get("pins") or []
        if len(pins) != 2:
            continue
        nets = [p.get("net") for p in pins]
        if not all(nets) or nets[0] == nets[1]:
            continue
        if str(sym.get("symbol", "")).lower() == "voltage":
            # The source's symbol pins are ordered N then P in some schematic
            # orientations. Voltage is defined P-N, not pin-array order.
            positive = next((p for p in pins if str(p.get("name", "")).upper() in ("P", "+", "POS")), None)
            negative = next((p for p in pins if str(p.get("name", "")).upper() in ("N", "-", "NEG")), None)
            if positive and negative and positive.get("net") and negative.get("net"):
                nets = [positive.get("net"), negative.get("net")]
        va, vb = values(nets[0]), values(nets[1])
        if va is None or vb is None or len(va) != len(vb):
            continue
        ref = sym["ref"]
        display = "V(%s)" % ref
        if display.lower() in existing:
            continue
        out.append({
            "name": display,
            "raw_name": None,
            "kind": "voltage",
            "subject": ref,
            "unit": "V",
            "color": _signal_color("voltage", ref),
            "ref": ref,
            "differential": True,
            "pins": nets,
        })
        existing.add(display.lower())
        traces[display] = [round(float(a) - float(b), 7) for a, b in zip(va, vb)]
    return out


def _default_signals(signals, raw_names):
    """The viewer starts clean; a device/net/signal click adds the first trace."""
    return []


def _build_waveform(url, waves, selected):
    if not waves:
        return {"file": url, "signals": selected, "points": 0, "t0": 0, "t1": 0}
    t = waves.get("t") or []
    return {"file": url, "signals": selected, "points": len(t),
            "t0": t[0] if t else 0, "t1": t[-1] if t else 0}


_SPICE_SUFFIX = {
    "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
    "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9,
    "p": 1e-12, "f": 1e-15,
}


def _spice_number(token):
    """Parse a scalar SPICE value (3.3 / 1u / 0.5m).  Return None if not numeric."""
    text = str(token or "").strip()
    m = re.fullmatch(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)([a-zA-Zµ]*)", text)
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    suffix = m.group(2).lower()
    if suffix:
        if suffix not in _SPICE_SUFFIX:
            return None
        value *= _SPICE_SUFFIX[suffix]
    return value


def _parse_pulse(value):
    """Return the seven PULSE() scalars as seconds/volts, or None."""
    m = re.search(r"\bPULSE\s*\(\s*([^)]*)\)", str(value or ""), re.I)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,]+", m.group(1).strip()) if p]
    if len(parts) < 7:
        return None
    nums = [_spice_number(p) for p in parts[:7]]
    if any(v is None for v in nums):
        return None
    low, high, delay, rise, fall, width, period = nums
    if period <= 0 or width < 0:
        return None
    return {
        "low": low, "high": high, "delay": delay,
        "rise": rise, "fall": fall, "width": width, "period": period,
    }


def _pwm_sources(symbols):
    """Expose voltage sources whose Value is a PULSE() as editable PWM channels.

    This is a frontend hint only: the source remains the LTspice source of truth.
    The optional ``bridge`` object is added by a local build, never by the
    public builder, so a distributed viewer opens read-only without a service.
    """
    out = []
    for sym in symbols:
        pulse = _parse_pulse(sym.get("value"))
        if not pulse:
            continue
        pins = sym.get("pins") or []
        positive = next((p for p in pins if str(p.get("name", "")).upper() in ("P", "+", "POS")), None)
        net = positive.get("net") if positive else (pins[0].get("net") if pins else None)
        out.append({
            "ref": sym.get("ref"),
            "net": net,
            "label": "PWM",
            "value": sym.get("value"),
            "pulse": pulse,
        })
    return out


# ----------------------------------------------------------------- public builder
# ----------------------------------------------------------------- real schematic image
def _parse_clip(value):
    if not value:
        return None
    if isinstance(value, (list, tuple)):
        parts = [float(v) for v in value]
    else:
        parts = [float(v) for v in str(value).replace(" ", "").split(",")]
    if len(parts) != 4:
        raise ValueError("clip must be x0,y0,x1,y1")
    x0, y0, x1, y1 = parts
    if x1 <= x0 or y1 <= y0:
        raise ValueError("clip is empty")
    return (x0, y0, x1, y1)


def _pdf_word_boxes(doc, page_no, clip):
    page = doc[page_no - 1]
    words = page.get_text("words")
    boxes = {}
    for w in words:
        x0, y0, x1, y1, word = w[0], w[1], w[2], w[3], w[4]
        if not (clip[0] <= x0 <= clip[2] and clip[1] <= y0 <= clip[3]):
            continue
        boxes.setdefault(word, []).append((x0, y0, x1, y1))
    return boxes


def _hotspot(x0, y0, x1, y1, clip, *, kind, name, signals=None, ref=None, net=None):
    """Turn PDF page coordinates into a schematic-local hotspot."""
    pad = 4.0
    x0, y0, x1, y1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    x0 = max(clip[0], x0); y0 = max(clip[1], y0)
    x1 = min(clip[2], x1); y1 = min(clip[3], y1)
    item = {
        "kind": kind,
        "name": name,
        "x": round(x0 - clip[0], 2),
        "y": round(y0 - clip[1], 2),
        "w": round(max(8.0, x1 - x0), 2),
        "h": round(max(8.0, y1 - y0), 2),
    }
    if ref:
        item["ref"] = ref
    if net:
        item["net"] = net
    if signals:
        item["signals"] = signals
    return item


def _auto_pdf_view_box(page, hotspots, clip):
    """Find a readable view box for a full-page PDF background.

    A full PDF sheet usually has large white margins and a title block.  When
    the caller did not supply --clip, use the frame that contains all component
    hotspots as the starting view.  This keeps every editable device inside the
    initial view while removing the unused top/bottom of the page.  If no such
    drawing frame exists, fall back to the hotspot union plus a small margin.
    """
    if not hotspots:
        return None
    centers = []
    for h in hotspots:
        x = clip[0] + h["x"] + h["w"] / 2.0
        y = clip[1] + h["y"] + h["h"] / 2.0
        centers.append((x, y))
    if not centers:
        return None
    page_area = max(1.0, float(page.rect.width * page.rect.height))
    candidates = []
    for drawing in page.get_drawings():
        r = drawing.get("rect")
        if not r:
            continue
        w = float(r.x1 - r.x0)
        h = float(r.y1 - r.y0)
        if w <= 0 or h <= 0:
            continue
        # Ignore the page border and title-block-sized frames.
        if w > page.rect.width * 0.92 or h > page.rect.height * 0.92:
            continue
        if w * h > page_area * 0.40:
            continue
        if all(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1
               for cx, cy in centers):
            candidates.append((w * h, r))
    if candidates:
        base = min(candidates, key=lambda item: item[0])[1]
    else:
        hx0 = min(clip[0] + h["x"] for h in hotspots)
        hy0 = min(clip[1] + h["y"] for h in hotspots)
        hx1 = max(clip[0] + h["x"] + h["w"] for h in hotspots)
        hy1 = max(clip[1] + h["y"] + h["h"] for h in hotspots)
        if hx1 <= hx0 or hy1 <= hy0:
            return None
        base = type(page.rect)(hx0, hy0, hx1, hy1)
    # Keep side callouts/connectors that sit on the same horizontal band as the
    # component frame, e.g. a connector at the right edge of the sheet.
    x0, y0 = float(base.x0), float(base.y0)
    x1, y1 = float(base.x1), float(base.y1)
    for word in page.get_text("words"):
        # Ignore page-border tick labels; keep callouts near the drawing.
        if float(word[0]) <= page.rect.x0 + 30 or float(word[2]) >= page.rect.x1 - 30:
            continue
        wy = (float(word[1]) + float(word[3])) / 2.0
        if y0 <= wy <= y1:
            x0 = min(x0, float(word[0]))
            x1 = max(x1, float(word[2]))
    base = type(page.rect)(x0, y0, x1, y1)
    margin = 12.0
    x0 = max(clip[0], float(base.x0) - margin)
    y0 = max(clip[1], float(base.y0) - margin)
    x1 = min(clip[2], float(base.x1) + margin)
    y1 = min(clip[3], float(base.y1) + margin)
    if x1 - x0 < 120 or y1 - y0 < 90:
        return None
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]


def _build_background_image(pdf_path, page_no, clip, out_dir, *, symbols=None,
                            net_boxes=None, net_names=None, dpi=220):
    """Render a real PDF schematic page as the viewer background.

    The PDF is the source of truth for the picture and for the text positions.
    We only add invisible hotspots on top of the existing drawing; nothing is
    redrawn from .asc geometry.
    """
    try:
        import pymupdf
    except ImportError:
        return None, {"error": "PyMuPDF is required for --pdf mode"}
    doc = pymupdf.open(os.path.abspath(os.path.expanduser(pdf_path)))
    if page_no < 1 or page_no > len(doc):
        return None, {"error": "PDF page out of range: %s" % page_no}
    page = doc[page_no - 1]
    explicit_clip = _parse_clip(clip)
    clip = explicit_clip
    if not clip:
        r = page.rect
        clip = (r.x0, r.y0, r.x1, r.y1)
    pix = page.get_pixmap(clip=pymupdf.Rect(*clip), dpi=dpi, alpha=False)
    image_name = "schematic.png"
    image_path = out_dir / image_name
    pix.save(str(image_path))

    words = _pdf_word_boxes(doc, page_no, clip)
    hotspots = []
    if symbols:
        # A dual-diode package (e.g. BAV99) is drawn once in the PDF but is
        # split into D8A / D8B Diode instances by LTspice.  Both units used to
        # share the same "D8" word box, so D8B was always on top and clicking
        # the upper diode selected D8B.  Use the PDF pin markers
        # (PID801/PID802/PID803) to give each unit its own hit area.
        dual_units = {}
        for sym in symbols:
            ref = sym.get("ref") or ""
            if len(ref) > 1 and ref[-1] in "AB" and str(sym.get("kind", "")).lower() in ("d", "diode"):
                base = ref[:-1]
                if (base in words and ("PI%s01" % base) in words
                        and ("PI%s02" % base) in words):
                    dual_units.setdefault(base, set()).add(ref)
        dual_units = {base: refs for base, refs in dual_units.items() if len(refs) >= 2}

        for sym in symbols:
            ref = sym.get("ref") or ""
            if not ref:
                continue
            base = ref[:-1] if (len(ref) > 1 and ref[-1] in "AB"
                               and ref in dual_units.get(ref[:-1], set())) else None
            if base:
                # Unit A: label + pin 1 + common pin 3 (upper diode).
                # Unit B: pin 2 + common pin 3 (lower diode).  Keep the boxes
                # disjoint around the middle pin so only one unit wins a click.
                pin_no = "01" if ref[-1] == "A" else "02"
                boxes = [words["PI%s%s" % (base, pin_no)][0]]
                common = words.get("PI%s03" % base)
                if common:
                    boxes.append(common[0])
                if ref[-1] == "A" and words.get(base):
                    boxes.append(words[base][0])
                x0 = min(b[0] for b in boxes) - 3.0
                y0 = min(b[1] for b in boxes) - 3.0
                x1 = max(b[2] for b in boxes) + 3.0
                y1 = max(b[3] for b in boxes) + 3.0
                if ref[-1] == "A" and common:
                    # Do not let unit A's box cover unit B's lower diode.
                    y1 = min(y1, words["PI%s03" % base][0][3] + 3.0)
                if ref[-1] == "B" and common:
                    y0 = max(y0, words["PI%s03" % base][0][1] - 3.0)
            else:
                hit = words.get(ref)
                if not hit:
                    continue
                x0, y0, x1, y1 = hit[0]
            signals = []
            # Current is always useful; for transistors expose all terminal
            # currents that actually exist in the .raw file later.
            signals.append("I(%s)" % ref)
            if sym.get("kind") in ("q", "bjt", "npn", "pnp") or sym.get("symbol", "").startswith("npn"):
                signals += ["Ic(%s)" % ref, "Ib(%s)" % ref, "Ie(%s)" % ref]
            hotspots.append(_hotspot(x0, y0, x1, y1, clip, kind="ref",
                                     name=ref, ref=ref, signals=signals))

    if net_boxes:
        for b in net_boxes:
            try:
                x0, y0, x1, y1 = (float(b[k]) for k in ("x0", "y0", "x1", "y1"))
            except Exception:
                continue
            signals = [op.get("expr") for op in (b.get("ops") or [])
                       if op.get("expr")]
            expr = signals[0] if signals else ""
            raw_net = expr[2:-1] if expr.upper().startswith("V(") else ""
            net = next((n for n in (net_names or [])
                        if n.lower() == raw_net.lower()), raw_net)
            hotspots.append(_hotspot(x0, y0, x1, y1, clip, kind="net",
                                     name=b.get("name") or "", net=net,
                                     signals=signals))

    background = {
        "kind": "image",
        "src": image_name,
        "width": round(clip[2] - clip[0], 2),
        "height": round(clip[3] - clip[1], 2),
        "pixels": [pix.width, pix.height],
        "dpi": dpi,
        "page": page_no,
        "clip": [round(v, 2) for v in clip],
    }
    if not explicit_clip:
        view_box = _auto_pdf_view_box(page, hotspots, clip)
        if view_box:
            background["view_box"] = view_box
    return background, hotspots


def build(asc_path, raw_path=None, out_dir=None, *, max_points=DEFAULT_POINTS,
          standalone=False, include_web=True, pdf_path=None, pdf_page=1,
          clip=None, boxes_path=None, allow_truncated=False):
    """Build a static viewer directory and return a result dict."""
    t_start = time.time()
    asc_path = os.path.abspath(os.path.expanduser(asc_path))
    if not os.path.exists(asc_path):
        return {"ok": False, "error": "no such .asc: " + asc_path}
    if raw_path:
        raw_path = os.path.abspath(os.path.expanduser(raw_path))
        if not os.path.exists(raw_path):
            return {"ok": False, "error": "no such .raw: " + raw_path}
    out_dir = Path(out_dir or (_HERE / "out" / Path(asc_path).stem)).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    text = S.read_text(asc_path)
    wires, flags, syms = S.parse_asc(asc_path)
    net_table, conflicts = S.nets_of(wires, flags, syms)
    raw_pin_map = _netlist_pin_map(asc_path, syms)
    symbols = _collect_symbols(syms, wires, flags, asc_path, net_table, raw_pin_map)
    nets = _collect_nets(net_table, symbols)
    net_names = {n["name"] for n in nets}
    labels = _asc_texts(text)

    raw_names = []
    waves = None
    wave_error = None
    if raw_path:
        try:
            raw_names = _raw_var_names(raw_path)
            if raw_names:
                waves, wave_error = _read_waveforms(raw_path, raw_names, max_points)
        except Exception as e:
            wave_error = "raw read failed: %s" % e

    integrity = None
    if raw_path:
        log_path = os.path.splitext(raw_path)[0] + ".log"
        log_text = S.read_text(log_path) if os.path.exists(log_path) else ""
        ts = (waves or {}).get("t") or []
        actual_end = ts[-1] if ts else None
        integrity = S.simulation_integrity(raw_path=raw_path, raw_end=actual_end,
                                           log_text=log_text, schematic=asc_path)
        if integrity.get("status") in ("truncated", "missing_raw") and not allow_truncated:
            expected = integrity.get("expected_stop_s")
            actual = integrity.get("actual_end_s")
            msg = ("simulation data is incomplete: raw ends at %s s, .tran stop is %s s"
                   % (actual, expected))
            if integrity.get("reason"):
                msg += " (%s)" % integrity["reason"]
            return {"ok": False, "error": msg, "integrity": integrity}
    signals = _collect_signals(raw_names, net_names, symbols)
    waves = _alias_waveforms(waves, signals)
    signals = _add_device_voltages(signals, waves, symbols)
    selected = _default_signals(signals, raw_names)
    background = None
    hotspots = []
    sheet_w, sheet_h = _parse_sheet(text)
    if pdf_path:
        net_boxes = []
        if boxes_path:
            try:
                net_boxes = json.loads(Path(boxes_path).read_text(encoding="utf-8"))
            except Exception as e:
                return {"ok": False, "error": "cannot read --boxes: %s" % e}
        background, hotspots = _build_background_image(
            pdf_path, pdf_page, clip, out_dir, symbols=symbols,
            net_boxes=net_boxes, net_names=list(net_names)
        )
        if background is None:
            return {"ok": False, "error": (hotspots or {}).get("error", "PDF render failed")}
        sheet_w = background["width"]
        sheet_h = background["height"]
    # A PDF/background crop defines its own coordinate system. Only grow the
    # sheet for vector mode, otherwise the image would sit in a huge empty page.
    if not background:
        all_x, all_y = [], []
        for s in symbols:
            all_x += [s["bbox"][0], s["bbox"][2]]
            all_y += [s["bbox"][1], s["bbox"][3]]
        for w in wires:
            all_x += [w[0], w[2]]; all_y += [w[1], w[3]]
        for f in flags:
            all_x.append(f[0][0]); all_y.append(f[0][1])
        if all_x and all_y:
            sheet_w = max(sheet_w, max(all_x) + 64)
            sheet_h = max(sheet_h, max(all_y) + 64)
    sheet = {"width": round(sheet_w, 2), "height": round(sheet_h, 2),
             "background": "#f4efe5"}

    # Devices whose ref label is not found in the PDF are simulation-only
    # (e.g. the ideal input source V1 and the test load RL).  Keep their
    # signals, but do not present them as schematic devices in the sidebar.
    schematic_refs = {h.get("ref") for h in hotspots if h.get("kind") == "ref"}
    device_rows = []
    for s in symbols:
        row = {k: s[k] for k in ("ref", "value", "symbol", "kind", "bbox", "pins", "nets")}
        if background:
            row["sim_only"] = s["ref"] not in schematic_refs
        device_rows.append(row)

    wave_doc = _build_waveform(schema.WAVES_JSON, waves, selected)
    if integrity:
        wave_doc["integrity"] = integrity
    pwm_sources = _pwm_sources(device_rows)
    viewer = schema.document(
        title=Path(asc_path).stem,
        source=os.path.basename(asc_path),
        sheet=sheet,
        symbols=symbols,
        wires=[[round(v, 2) for v in w] for w in wires],
        flags=[{"x": round(f[0][0], 2), "y": round(f[0][1], 2), "net": f[1]} for f in flags],
        junctions=_junctions(wires),
        devices=device_rows,
        nets=nets,
        signals=signals,
        waveform=wave_doc,
        provenance={
            "asc": asc_path,
            "raw": raw_path,
            "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "max_points": max_points,
            "raw_total_points": (waves or {}).get("total_points", 0) if waves else 0,
            "raw_stride": (waves or {}).get("stride", 1) if waves else 1,
            "wave_error": wave_error,
            "net_conflicts": conflicts,
            "pdf": os.path.abspath(os.path.expanduser(pdf_path)) if pdf_path else None,
            "pdf_page": pdf_page if pdf_path else None,
            "background_mode": "pdf" if pdf_path else "vector",
            "simulation_integrity": integrity,
        },
        labels=labels,
        background=background,
        hotspots=hotspots,
        pwm=pwm_sources,
    )
    errors = schema.validate(viewer)
    if errors:
        return {"ok": False, "error": "schema validation failed", "errors": errors}

    viewer_path = out_dir / schema.VIEWER_JSON
    viewer_path.write_text(json.dumps(viewer, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
    waves_path = out_dir / schema.WAVES_JSON
    if waves:
        waves_path.write_text(json.dumps(waves, ensure_ascii=False, separators=(",", ":")),
                              encoding="utf-8")
    else:
        waves_path.write_text(json.dumps({"t": [], "signals": {}}, ensure_ascii=False),
                              encoding="utf-8")

    html_path = out_dir / schema.VIEWER_HTML
    if include_web:
        _copy_web(out_dir)
        if standalone:
            html_path.write_text(_standalone_html(viewer, waves, out_dir), encoding="utf-8")
        else:
            html_path.write_text((WEB_DIR / schema.VIEWER_HTML).read_text(encoding="utf-8"),
                                 encoding="utf-8")

    return {
        "ok": True,
        "html": str(html_path),
        "viewer_json": str(viewer_path),
        "waveforms_json": str(waves_path),
        "out_dir": str(out_dir),
        "sheet": sheet,
        "devices": len(symbols),
        "nets": len(nets),
        "signals": len(signals),
        "selected_signals": selected,
        "wave_error": wave_error,
        "integrity": integrity,
        "background": "pdf" if background else "vector",
        "hotspots": len(hotspots),
        "elapsed_ms": round((time.time() - t_start) * 1000),
    }


def _copy_web(out_dir):
    for name in ("app.js", "style.css"):
        src = WEB_DIR / name
        if src.exists():
            shutil.copyfile(src, out_dir / name)
    index = WEB_DIR / "index.html"
    if index.exists():
        # Copy only once; standalone builder overwrites the same path.
        shutil.copyfile(index, out_dir / "index.html")


def _standalone_html(viewer, waves, out_dir=None):
    # A standalone page must not depend on a sibling schematic.png. Fold the
    # real PDF crop into a data URI so the one HTML file is portable.
    if out_dir:
        bg = (viewer.get("schematic") or {}).get("background") or {}
        src = bg.get("src")
        image_path = Path(out_dir) / src if src and not str(src).startswith("data:") else None
        if image_path and image_path.exists():
            data = base64.b64encode(image_path.read_bytes()).decode("ascii")
            viewer = json.loads(json.dumps(viewer))
            viewer["schematic"]["background"]["src"] = "data:image/png;base64," + data
    index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    payload_v = json.dumps(viewer, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    payload_w = json.dumps(waves or {"t": [], "signals": {}}, ensure_ascii=False,
                           separators=(",", ":")).replace("</", "<\\/")
    index = index.replace('<link rel="stylesheet" href="style.css">',
                          "<style>\n" + css + "\n</style>")
    script = ('<script>window.__VIEWER__=' + payload_v +
              ';window.__WAVES__=' + payload_w + ';</script>\n'
              '<script>\n' + js + '\n</script>')
    index = index.replace('<script src="app.js"></script>', script)
    return index


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build SpiceView HTML viewer")
    ap.add_argument("--asc", required=True, help="LTspice .asc file")
    ap.add_argument("--raw", help="optional .raw file (schematic-only if omitted)")
    ap.add_argument("--out", help="output directory")
    ap.add_argument("--max-points", type=int, default=DEFAULT_POINTS)
    ap.add_argument("--standalone", action="store_true",
                    help="emit one self-contained HTML file (easier to double-click)")
    ap.add_argument("--pdf", help="PDF schematic to use as the real background image")
    ap.add_argument("--pdf-page", type=int, default=1)
    ap.add_argument("--clip", help="PDF crop x0,y0,x1,y1 in page points")
    ap.add_argument("--boxes", help="JSON hotspot list")
    ap.add_argument("--allow-truncated", action="store_true",
                    help="allow a .raw that stops before .tran Tstop (diagnostic only)")
    a = ap.parse_args(argv)
    r = build(a.asc, a.raw, a.out, max_points=a.max_points, standalone=a.standalone,
              pdf_path=a.pdf, pdf_page=a.pdf_page, clip=a.clip, boxes_path=a.boxes,
              allow_truncated=a.allow_truncated)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
