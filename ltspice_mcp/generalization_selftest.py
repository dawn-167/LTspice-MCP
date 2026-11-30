#!/usr/bin/env python3
"""0.9.11 六个全新泛化网表的回归：只看 _wired_test/generalization，不复用旧模块。

跑法：python3 generalization_selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, "_wired_test", "generalization")
OUT = os.path.join(ROOT, "_wired_test", "results", "generalization")

CASES = [
    ("bjt_current_mirror", {}, "BJT current mirror"),
    ("cmos_diff_pair", {}, "CMOS differential pair"),
    ("nested_x_opamp", {"symbol_dir": [BASE]}, "nested X opamp"),
    ("rlc_controlled", {}, "RLC + controlled source"),
    ("large_mixed", {}, "28-device large mixed"),
    ("hier_auto_new", {"symbol_dir": [BASE], "hier_mode": "block",
                       "hier_ports_auto": True}, "hierarchy auto ports"),
]


def main():
    os.makedirs(OUT, exist_ok=True)
    all_ok = True
    for name, extra, desc in CASES:
        args = {"netlist_path": os.path.join(BASE, name + ".net"),
                "out": os.path.join(OUT, name + "_wired.asc"),
                "title": "wired " + desc, "mode": "wired",
                "verify": True, "strict_layout": True, "timeout_s": 120}
        args.update(extra)
        r = S.t_autolayout(args)
        chk = r.get("check") or {}
        sim = r.get("sim") or {}
        lay = r.get("layout") or {}
        cnt = r.get("counts") or {}
        ok = (bool(r.get("ok")) and bool(chk.get("ok")) and bool(chk.get("layout_ok"))
              and lay.get("crossings") == 0 and not lay.get("overlaps")
              and sim.get("returncode") == 0)
        all_ok = all_ok and ok
        print("%-18s %s 件=%2s 网=%2s WIRE=%3s 弯曲=%2s 拐点=%2s 交叉=%s rc=%s"
              % (name, "OK" if ok else "FAIL", cnt.get("symbols"), cnt.get("nets"),
                 cnt.get("wires"), lay.get("bends"), lay.get("wire_corners"),
                 lay.get("crossings"), sim.get("returncode")))
        if not ok:
            print("  error=%s layout_ok=%s check=%s" % (r.get("error"), chk.get("layout_ok"), chk.get("ok")))
    print("ALL", "OK" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
