#!/usr/bin/env python3
"""Build one standalone SpiceView HTML from several single-sheet viewer pages.

Each --sheet is ``ID=path/to/index.html``. The page must be a standalone viewer
with its ``window.__VIEWER__`` and ``window.__WAVES__`` data embedded. The
template must already contain the multi-sheet shell (pager, CSS and app.js);
normally this is the previous multi-sheet viewer template.

Example:
  python3 -m ltspice_mcp.viewer.build_multisheet \
    --template /path/viewer-template.html \
    --out /path/output.html \
    --sheet 01=/path/sheet-01/index.html \
    --sheet 02=/path/sheet-02/index.html
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

VIEWER_WAVES_RE = re.compile(r"window\.__VIEWER__=(.*?);window\.__WAVES__=(.*?);</script>", re.S)
SHEETS_START = "<script>window.__SHEETS__="
SHEETS_END = ";</script>"


def load_sheet(path: Path) -> dict:
    text = path.read_text()
    match = VIEWER_WAVES_RE.search(text)
    if not match:
        raise SystemExit(f"{path}: no window.__VIEWER__ / window.__WAVES__ block")
    viewer = json.loads(match.group(1))
    waves = json.loads(match.group(2))
    title = (viewer.get("meta") or {}).get("title") or path.stem
    return {"viewer": viewer, "waves": waves, "title": title}


def validate_manifest(manifest_path: Path, entries: list[dict], tol: float = 0.01) -> dict:
    manifest = json.loads(manifest_path.read_text())
    wanted = set((manifest.get("sheets") or {}).keys())
    got = {e["id"] for e in entries}
    missing = sorted(wanted - got)
    extra = sorted(got - wanted)
    if missing or extra:
        raise SystemExit("manifest/sheet mismatch: missing=%s extra=%s" % (missing, extra))
    shared = [n for n in (manifest.get("shared_nets") or []) if n != "0"]
    expected = (manifest.get("run") or {}).get("shared_checks") or {}
    checked = {}
    for net in shared:
        key = "V(%s)" % net
        traces = []
        for e in entries:
            arr = (e.get("waves") or {}).get("signals", {}).get(key)
            if not arr:
                raise SystemExit("sheet %s has no %s; page data is not from the design raw" % (e["id"], key))
            traces.append(arr)
        n = len(traces[0])
        if any(len(a) != n for a in traces):
            raise SystemExit("sheet shared-net lengths differ for %s: %s" % (key, [len(a) for a in traces]))
        first = traces[0]
        for e, a in zip(entries[1:], traces[1:]):
            if any(abs(float(x) - float(y)) > 1e-9 for x, y in zip(first, a)):
                raise SystemExit("sheet %s shares %s but the trace differs; refusing to build a fake merge" % (e["id"], key))
        end = float(first[-1])
        exp = (expected.get(key) or {}).get("end")
        if exp is not None and abs(end - float(exp)) > tol:
            raise SystemExit("sheet %s %s end=%g differs from manifest end=%g by more than %g V"
                             % (entries[0]["id"], key, end, float(exp), tol))
        checked[key] = {"end": end, "points": n, "expected_end": exp}
    return {"ok": True, "manifest": str(manifest_path), "shared_checks": checked}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--template", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--sheet", action="append", required=True, metavar="ID=HTML")
    ap.add_argument("--manifest", type=Path, help="design manifest from ltspice_compile_design; validates sheet IDs and shared-net traces")
    ap.add_argument("--manifest-tol", type=float, default=0.01, help="allowed difference between page V(net) end and manifest run value, default 0.01 V")
    args = ap.parse_args()

    entries = []
    for spec in args.sheet:
        if "=" not in spec:
            raise SystemExit(f"bad --sheet value: {spec!r}; expected ID=HTML")
        sheet_id, path = spec.split("=", 1)
        data = load_sheet(Path(path))
        entries.append({"id": sheet_id, **data})

    if args.manifest:
        report = validate_manifest(args.manifest, entries, args.manifest_tol)
        print("manifest validation: OK " + json.dumps(report["shared_checks"], ensure_ascii=False))

    template = args.template.read_text()
    start = template.find(SHEETS_START)
    if start < 0:
        raise SystemExit("template has no <script>window.__SHEETS__=...;</script> block")
    end = template.find(SHEETS_END, start)
    if end < 0:
        raise SystemExit("template multi-sheet block is not terminated by ;</script>")
    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    out = template[:start] + SHEETS_START + payload + SHEETS_END + template[end + len(SHEETS_END):]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(out)
    print(f"wrote {args.out} ({len(out.encode())} bytes, {len(entries)} sheets)")
    for entry in entries:
        print(f"  {entry['id']}: {entry['title']} ({len(entry['viewer'].get('devices', []))} devices)")


if __name__ == "__main__":
    main()
