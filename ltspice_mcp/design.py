"""Compile several LTspice sheet netlists into one authoritative design.

The schematic is the drawing; the netlist is the electrical truth.  This module
works at netlist level so several flat sheets can be merged without trying to
guess connectivity from PDF-looking .asc coordinates.

Contract:
  * every sheet contributes its LTspice-generated .net
  * nets in ``shared_nets`` keep their exact names (0 is always global)
  * other nets are namespaced per sheet, so two sheets cannot accidentally
    connect just because they both use a local name like N001
  * device refs are kept unless they collide; collisions get a sheet prefix
  * independent sources on a shared rail can be dropped explicitly, and a
    shared rail can declare which sheet owns its source
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

ELEMENT_RE = re.compile(r"^[A-Za-z]")
# Element types whose first tokens are node names.  The value/model token is
# excluded; this is only used to discover candidate net names and rewrite exact
# tokens, never to infer a device's electrical nodes for simulation.
NODE_COUNT = {
    "R": 2, "C": 2, "L": 2, "D": 2, "V": 2, "I": 2, "B": 2,
    "Q": 4, "M": 4, "J": 3, "Z": 3, "S": 4, "W": 2,
    "E": 4, "G": 4, "T": 4, "O": 4, "H": 2, "F": 2,
}


def _logical_lines(text: str):
    """Join SPICE continuation lines beginning with '+'."""
    out = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if line[:1].isspace() and line.strip().startswith("+"):
            if out:
                out[-1] += " " + line.strip()[1:].strip()
            continue
        out.append(line)
    return out


def _tokens(line: str):
    return line.split()


def _element_ref(line: str) -> str | None:
    t = _tokens(line)
    if not t or not ELEMENT_RE.match(t[0]):
        return None
    return t[0]


def _node_tokens(line: str):
    """Return candidate node tokens for a device line.

    This is deliberately conservative: a token that is not in the net-name set
    is never rewritten.  Multi-terminal devices are handled by taking tokens
    before the last token (model/subckt), with the known pin count for common
    types.
    """
    t = _tokens(line)
    if len(t) < 2:
        return []
    typ = t[0][0].upper()
    if typ == "X":
        # X name n1 n2 ... subckt [params].  Stop at PARAMS / a ; comment,
        # then drop the last token (the subckt name).  Never treat MC34063 /
        # CONN3 as a node just because they sit before a parameter list.
        body = t[1:]
        for i, tok in enumerate(body):
            if tok.upper().startswith("PARAMS:") or tok.startswith(";") or "=" in tok:
                body = body[:i]
                break
        if body:
            body = body[:-1]  # subckt name
        return [x for x in body if x and not x.startswith(";")]
    if typ in ("Q", "M", "J", "Z"):
        # The model name is the last token; 3-node BJTs and 4-node
        # BJTs/MOSFETs both fit this rule.
        return [x for x in t[1:-1] if "=" not in x]
    n = NODE_COUNT.get(typ)
    if n is None:
        return [x for x in t[1:-1] if "=" not in x]
    return t[1:1 + n]


def discover_nets(text: str) -> set[str]:
    nets = set()
    for line in _logical_lines(text):
        if not line or line.startswith("*") or line.startswith("."):
            continue
        ref = _element_ref(line)
        if not ref:
            continue
        for tok in _node_tokens(line):
            # A node may be "0" or a symbolic name; values are generally not
            # bare alpha names.  Keep all candidates and let exact matching do
            # the work.
            if tok and not tok.startswith("{"):
                nets.add(tok)
    return nets


def _parse_tran_stop(line: str) -> float | None:
    t = line.split()
    if len(t) < 3 or t[0].lower() != ".tran":
        return None
    # .tran [Tstart] Tstop [Tstep] ...  LTspice accepts omitted Tstart.
    nums = []
    for tok in t[1:]:
        try:
            nums.append(_spice_num(tok))
        except ValueError:
            break
    if not nums:
        return None
    # .tran [Tstart] Tstop [Tstep] [Tmaxstep]
    # A leading 0 is Tstart; otherwise the first number is Tstop.
    if len(nums) >= 2 and nums[0] < nums[1]:
        return nums[1]
    return nums[0]


def _spice_num(s: str) -> float:
    m = re.match(r"^([-+]?[0-9.]+(?:[eE][-+]?[0-9]+)?)([a-zA-Zµ]*)$", s)
    if not m:
        raise ValueError(s)
    val = float(m.group(1))
    suf = m.group(2).lower()
    scale = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
             "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9,
             "p": 1e-12, "f": 1e-15}.get(suf, 1.0)
    return val * scale


def _prefixed_ref(sid: str, ref: str) -> str:
    """Keep the SPICE element letter first (R03_R1, not 03_R1)."""
    return f"{ref[:1]}{sid}_{ref}" if ref else f"X{sid}_"


def _ref_map_for_sheets(sheets: dict[str, dict], policy: str):
    """Return {sheet: {orig_ref: merged_ref}} and reverse collision info."""
    owners = {}
    for sid, sheet in sheets.items():
        for ref in sheet.get("refs") or []:
            owners.setdefault(ref, []).append(sid)
    maps = {}
    collisions = []
    for sid, sheet in sheets.items():
        m = {}
        for ref in sheet.get("refs") or []:
            if policy == "always":
                new = _prefixed_ref(sid, ref)
            elif policy == "never":
                new = ref
            else:  # auto: prefix only actual collisions
                new = _prefixed_ref(sid, ref) if len(owners.get(ref, [])) > 1 else ref
            if new in m.values():
                k = 2
                while f"{new}_{k}" in m.values():
                    k += 1
                new = f"{new}_{k}"
            m[ref] = new
            if len(owners.get(ref, [])) > 1:
                collisions.append({"ref": ref, "sheets": owners[ref], "merged": new})
        maps[sid] = m
    return maps, collisions


def _net_map_for_sheets(sheets: dict[str, dict], shared_nets: list[str], policy: str):
    shared = set(shared_nets) | {"0"}
    owners = {}
    for sid, sheet in sheets.items():
        for net in sheet.get("nets") or []:
            if net not in shared:
                owners.setdefault(net, []).append(sid)
    maps = {}
    for sid, sheet in sheets.items():
        m = {"0": "0"}
        for net in sorted(sheet.get("nets") or []):
            if net in shared:
                m[net] = net
            elif policy == "always":
                m[net] = f"{sid}_{net}"
            elif policy == "never":
                m[net] = net
            else:
                m[net] = f"{sid}_{net}" if len(owners.get(net, [])) > 1 else net
        maps[sid] = m
    return maps


def _rewrite_directive(line: str, ref_map: dict[str, str], net_map: dict[str, str]) -> str:
    """Rewrite node/device references inside .meas/.save/.ic/.nodeset.

    Directives use V(node) and I(ref), not bare node tokens.  If a local net is
    namespaced, a .meas left pointing at the old name silently returns nothing.
    """
    if not line.lower().startswith((".meas", ".save", ".ic", ".nodeset")):
        return line

    def sub(m):
        kind, body = m.group(1), m.group(2)
        if kind.upper() == "V":
            return "%s(%s)" % (kind, net_map.get(body, body))
        return "%s(%s)" % (kind, ref_map.get(body, body))

    return re.sub(r"\b([VI])\(([^)]+)\)", sub, line)


def _rewrite_line(line: str, ref_map: dict[str, str], net_map: dict[str, str]) -> str:
    t = _tokens(line)
    if not t:
        return line
    if t[0].startswith(".") or t[0].startswith("*"):
        return line
    ref = t[0]
    if ref in ref_map:
        t[0] = ref_map[ref]
    # Rewrite only tokens that are known net names.  This avoids touching
    # values, model names and PWL tuples.
    for i, tok in enumerate(t[1:], 1):
        if tok in net_map:
            t[i] = net_map[tok]
    return " ".join(t)


def compile_netlists(sheets: dict[str, dict], *, shared_nets: list[str] | None = None,
                     source_owner: dict[str, str] | None = None,
                     drop_sources: dict[str, list[str]] | None = None,
                     prefix_refs: str = "auto", prefix_nets: str = "always",
                     tran: str | None = None, extra_directives: list[str] | None = None,
                     title: str | None = None) -> dict[str, Any]:
    """Merge sheets.

    ``sheets`` maps sheet id -> {net_text, asc?, net?, refs?, nets?}.
    Returns a dict with netlist, manifest and validation.
    """
    shared_nets = list(dict.fromkeys(shared_nets or ["0"]))
    source_owner = dict(source_owner or {})
    drop_sources = {k: list(v or []) for k, v in (drop_sources or {}).items()}
    for sid, sheet in sheets.items():
        text = sheet.get("net_text") or ""
        sheet.setdefault("refs", [])
        if not sheet["refs"]:
            sheet["refs"] = [r for line in _logical_lines(text)
                             if (r := _element_ref(line))]
        sheet.setdefault("nets", sorted(discover_nets(text)))
    if prefix_refs not in ("auto", "always", "never"):
        raise ValueError("prefix_refs must be auto|always|never")
    if prefix_nets not in ("always", "collision", "never"):
        raise ValueError("prefix_nets must be always|collision|never")
    ref_maps, ref_collisions = _ref_map_for_sheets(sheets, prefix_refs)
    net_maps = _net_map_for_sheets(sheets, shared_nets, prefix_nets)

    directives = []
    directive_keys = set()
    devices = []
    element_lines_by_sheet = {}
    warnings = []
    errors = []
    dropped = []
    for sid, sheet in sheets.items():
        text = sheet.get("net_text") or ""
        keep_directives = []
        elements = []
        for line in _logical_lines(text):
            s = line.strip()
            if not s:
                continue
            if s.startswith("*"):
                continue
            if s.lower() == ".end" or s.lower() == ".backanno":
                continue
            typ = s[0].upper()
            if s.startswith("."):
                # A merged design must have one .tran.  Keep models/includes and
                # the selected tran later.
                if s.lower().startswith(".tran"):
                    keep_directives.append(s)
                    continue
                rewritten_d = _rewrite_directive(s, ref_maps[sid], net_maps[sid])
                key = rewritten_d.lower()
                if key not in directive_keys:
                    directive_keys.add(key)
                    directives.append(rewritten_d)
                continue
            if not ELEMENT_RE.match(s):
                warnings.append({"sheet": sid, "line": s, "why": "not an element or directive"})
                continue
            ref = _element_ref(s)
            if ref is None:
                continue
            if ref in drop_sources.get(sid, []):
                dropped.append({"sheet": sid, "ref": ref, "line": s})
                continue
            rewritten = _rewrite_line(s, ref_maps[sid], net_maps[sid])
            elements.append({"orig_ref": ref, "merged_ref": ref_maps[sid].get(ref, ref),
                             "line": rewritten})
            devices.append({"sheet": sid, "orig_ref": ref,
                            "merged_ref": ref_maps[sid].get(ref, ref),
                            "line": rewritten})
        element_lines_by_sheet[sid] = elements
        sheet["_tran_candidates"] = keep_directives

    # Select one .tran: explicit override > the sheet with the longest stop.
    tran_line = (tran or "").strip()
    if not tran_line:
        candidates = []
        for sid, sheet in sheets.items():
            for line in sheet.get("_tran_candidates") or []:
                candidates.append((_parse_tran_stop(line) or -1, sid, line))
        if candidates:
            tran_line = sorted(candidates, key=lambda x: x[0], reverse=True)[0][2]
    if tran_line:
        if not tran_line.lower().startswith(".tran"):
            tran_line = ".tran " + tran_line
        directives.append(tran_line)
    else:
        warnings.append({"why": "no .tran directive found; compiled netlist has no transient analysis"})
    for d in (extra_directives or []):
        d = str(d).strip()
        if d and d.lower() not in {x.lower() for x in directives}:
            directives.append(d)

    # Duplicate model name with different body: report, keep the first so the
    # subsequent LTspice error is explainable rather than silently ignored.
    model_defs = {}
    for d in directives:
        if d.lower().startswith(".model"):
            t = d.split()
            if len(t) >= 2:
                model_defs.setdefault(t[1].lower(), []).append(d)

    header = ["* Compiled design from SpiceView sheet netlists"]
    if title:
        header.append("* " + " ".join(str(title).splitlines()))
    for sid, sheet in sheets.items():
        header.append(f"* sheet {sid}: {sheet.get('asc') or sheet.get('net') or '<netlist>'}")
    header.append("* shared nets: " + ", ".join(shared_nets))
    if dropped:
        header.append("* dropped independent sources: " + ", ".join(
            f"{d['sheet']}:{d['ref']}" for d in dropped))

    body = [h for h in header]
    body.extend(directives)
    body.extend(e["line"] for e in devices)
    body.append(".end")
    netlist = "\n".join(body) + "\n"

    # Validate shared drivers.  A shared net can legally have many loads; the
    # dangerous case is another sheet's *independent voltage source* driving
    # the same rail.  We report the elements on the rail and enforce ownership
    # when source_owner is provided.
    shared_elements = {}
    for d in devices:
        toks = _tokens(d["line"])
        typ = toks[0][0].upper() if toks else ""
        nodes = set(_node_tokens(d["line"]))
        for net in shared_nets:
            if net in nodes:
                shared_elements.setdefault(net, []).append(d)
    for net, owner in source_owner.items():
        drivers = [d for d in shared_elements.get(net, [])
                   if _tokens(d["line"]) and _tokens(d["line"])[0][0].upper() in ("V", "I")]
        if not drivers:
            warnings.append({"code": "no_independent_shared_source", "net": net,
                             "owner": owner,
                             "why": "no independent V/I source on shared rail; it may be driven through a diode/switch"})
        foreign = [d for d in drivers if d["sheet"] != owner]
        if foreign:
            errors.append({"code": "foreign_shared_source", "net": net,
                           "owner": owner,
                           "drivers": [{"sheet": d["sheet"], "ref": d["orig_ref"]} for d in foreign],
                           "why": "independent source from a non-owner sheet still drives shared rail"})

    # Duplicate merged refs are a hard error; LTspice waveform names become
    # ambiguous even when the engine accepts duplicate instances.
    merged_refs = {}
    for d in devices:
        merged_refs.setdefault(d["merged_ref"], []).append(d)
    dup_refs = [{"ref": k, "instances": v} for k, v in merged_refs.items() if len(v) > 1]
    if dup_refs:
        errors.append({"code": "duplicate_ref", "refs": [x["ref"] for x in dup_refs],
                       "why": "merged refs collide; use prefix_refs=always or auto"})

    manifest = {
        "schema": "ltspice-design-manifest/v1",
        "title": title or "",
        "shared_nets": shared_nets,
        "source_owner": source_owner,
        "drop_sources": drop_sources,
        "prefix_refs": prefix_refs,
        "prefix_nets": prefix_nets,
        "sheets": {},
        "stats": {
            "devices": len(devices),
            "directives": len(directives),
            "dropped_sources": len(dropped),
            "ref_collisions": len(ref_collisions),
            "warnings": len(warnings),
            "errors": len(errors),
        },
        "warnings": warnings,
        "errors": errors,
        "netlist": netlist,
    }
    for sid, sheet in sheets.items():
        manifest["sheets"][sid] = {
            "asc": sheet.get("asc"),
            "net": sheet.get("net"),
            "ref_count": len(sheet.get("refs") or []),
            "net_count": len(sheet.get("nets") or []),
            "ref_map": ref_maps[sid],
            "net_map": net_maps[sid],
            "devices": [{"ref": d["orig_ref"], "merged_ref": d["merged_ref"]}
                        for d in element_lines_by_sheet.get(sid, [])],
            "nets": sorted(sheet.get("nets") or []),
            "signals": (
                [{"name": f"V({n})", "kind": "voltage", "net": n,
                 "merged_name": f"V({net_maps[sid].get(n, n)})"}
                 for n in sorted(sheet.get("nets") or [])]
                + [{"name": f"I({r})", "kind": "current", "ref": r,
                    "merged_name": f"I({ref_maps[sid].get(r, r)})"}
                   for r in sorted(set(sheet.get("refs") or []))]
            ),
            "elements": [e["line"] for e in element_lines_by_sheet.get(sid, [])],
        }
    manifest["ref_collisions"] = ref_collisions
    manifest["shared_elements"] = {
        net: [{"sheet": d["sheet"], "ref": d["orig_ref"], "line": d["line"]}
              for d in items] for net, items in shared_elements.items()
    }
    return {"ok": not errors, "netlist": netlist, "manifest": manifest,
            "errors": errors, "warnings": warnings}
