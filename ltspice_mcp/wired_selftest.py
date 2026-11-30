#!/usr/bin/env python3
"""传统长线布局自检：只用 _wired_test 里的全新电路，不复用历史工程样例。

跑法：/usr/bin/python3 ltspice_mcp/wired_selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST = os.path.join(ROOT, "_wired_test")
OUT = os.path.join(TEST, "results")
CASES = [
    ("two_stage_amp", "discrete two-stage NPN amp", [], 7, 16),
    ("cmos_ring", "three-stage CMOS inverter ring", [], 20, 18),
    ("mixed_b", "B-source + zener + LC", [], 6, 10),
    ("opamp_custom", "custom 5-pin X subckt", [TEST], 2, 7),
    ("diff_pair", "NPN differential pair", [], 11, 19),
    ("ce_feedback", "CE with collector feedback + emitter degeneration", [], 7, 15),
    ("sallen_key", "Sallen-Key low-pass", [TEST], 8, 12),
    ("cmos_two_stage", "two-stage CMOS inverter chain", [], 14, 14),
    ("generic_subckt", "generic X synthesized from .subckt pins", [], 1, 4),
]


def dev_lines(path):
    """只比较器件实例行；.subckt 体内的器件也保留，X 的 § 前缀归一掉。"""
    out = []
    in_sub = False
    for ln in open(path, encoding="utf8", errors="ignore").read().splitlines():
        s = ln.strip().split(";", 1)[0].strip()
        if not s or s.startswith("*"):
            continue
        if s.startswith("."):
            in_sub = s.lower().startswith(".subckt") or (in_sub and not s.lower().startswith(".ends"))
            continue
        if s.startswith(("X§", "X")):
            s = s.replace("X§", "X")
        t = s.split()
        if t and t[0][:1] in ("Q", "q") and len(t) == 5:
            s = " ".join(t[:4] + ["0", t[4]])
        s = s.replace("µ", "u").replace("μ", "u")
        out.append(s)
    return sorted(out)


def asc_title(path):
    """读 .asc 页眉标题；LTspice 文件用 latin-1 存非 ASCII。"""
    for ln in open(path, encoding="latin-1", errors="ignore").read().splitlines():
        if ln.startswith("TEXT 232 96 Left 2 ;"):
            return ln.split(";", 1)[1].strip()
    return None


def stale_asy():
    """放一个缺 VP/VN 的旧 SK_OPAMP.asy，专门测输出目录 .asy 冲突。"""
    path = os.path.join(OUT, "SK_OPAMP.asy")
    with open(path, "w", encoding="utf8") as f:
        f.write("Version 4\nSymbolType CELL\n"
                "PIN 0 32 NONE 0\nPINATTR PinName INP\nPINATTR SpiceOrder 2\n"
                "PIN 0 112 NONE 0\nPINATTR PinName INN\nPINATTR SpiceOrder 3\n"
                "PIN 160 64 NONE 0\nPINATTR PinName OUT\nPINATTR SpiceOrder 1\n"
                "SYMATTR Prefix X\nSYMATTR Value SK_OPAMP\n")


def run_case(name, desc, symbol_dirs, max_bends, max_corners):
    src = os.path.join(TEST, name + ".net")
    asc = os.path.join(OUT, name + "_wired.asc")
    if not os.path.exists(src):
        print("%-14s SKIP %s" % (name, src))
        return True
    r = S.t_autolayout({"netlist_path": src, "out": asc,
                        "title": "wired " + desc, "mode": "wired",
                        "symbol_dir": symbol_dirs, "verify": True, "timeout_s": 120})
    chk = r.get("check") or {}
    sim = r.get("sim") or {}
    layout = r.get("layout") or {}
    counts = r.get("counts") or {}
    net = asc[:-4] + ".net"
    same = dev_lines(src) == dev_lines(net) if os.path.exists(net) else False
    before = layout.get("wires_before_postprocess")
    wires_ok = before is None or int(before) >= int(counts.get("wires") or 0)
    sallen_lock = True
    if name == "sallen_key":
        # 0.9.17 的专用几何/页宽重算不能悄悄退回 0.9.15 的 FLAG 版；
        # 0.9.19 同时锁定页眉标题，防止 test_asy_conflict 之类的二次调用
        # 用默认文件名覆盖 canonical Sallen 输出。
        sallen_lock = (
            tuple(r.get("sheet") or []) == (1808, 1696)
            and counts.get("wires") == 30
            and counts.get("flags") == 10
            and layout.get("file_bends") == 12
            and layout.get("wire_corners") == 12
            and layout.get("crossings") == 0
            and asc_title(asc) == "wired Sallen-Key low-pass"
        )
    ok = (bool(r.get("ok")) and bool(chk.get("ok")) and bool(chk.get("layout_ok"))
          and layout.get("crossings") == 0 and layout.get("bends") is not None
          and layout.get("bends") <= max_bends
          and layout.get("wire_corners") is not None
          and layout.get("wire_corners") <= max_corners
          and wires_ok and sallen_lock
          and not layout.get("overlaps") and sim.get("returncode") == 0 and same)
    wire_txt = "%3s" % counts.get("wires")
    if before is not None:
        wire_txt = "%3s→%s" % (before, counts.get("wires"))
    print("%-14s %s  件=%2s 网=%2s WIRE=%s 交叉=%s 弯曲=%s 拐点=%s rc=%s 网表一致=%s"
          % (name, "OK" if ok else "FAIL", counts.get("symbols"), counts.get("nets"),
             wire_txt, layout.get("crossings"), layout.get("bends"),
             layout.get("wire_corners"), sim.get("returncode"), "是" if same else "否"))
    if name == "sallen_key":
        print("   lock=%s sheet=%s WIRE=%s FLAG=%s file_bends=%s title=%r"
              % ("OK" if sallen_lock else "FAIL", r.get("sheet"),
                 counts.get("wires"), counts.get("flags"), layout.get("file_bends"),
                 asc_title(asc)))
    if not ok:
        print("   error=%s check=%s sim=%s" % (r.get("error"), chk, sim))
    return ok


def test_auto():
    """auto 在信号级电路选 wired；密集 X 选 block；wired 失败回退 block。"""
    print("\n[auto]")
    # 明显信号级 -> wired
    r = S.t_autolayout({"netlist_path": os.path.join(TEST, "two_stage_amp.net"),
                        "out": os.path.join(OUT, "auto_two_stage.asc"),
                        "mode": "auto", "verify": False})
    ok1 = bool(r.get("ok")) and r.get("mode") == "wired" and not r.get("fallback") and (r.get("layout") or {}).get("crossings") == 0
    print("two-stage  %s  mode=%s choice=%s fallback=%s"
          % ("OK" if ok1 else "FAIL", r.get("mode"), r.get("auto_choice"), r.get("fallback")))

    # 密集 X -> block（不是 wired，也不是 ladder）
    r = S.t_autolayout({"netlist_path": os.path.join(TEST, "dense_x.net"),
                        "out": os.path.join(OUT, "auto_dense_x.asc"),
                        "mode": "auto", "verify": False, "symbol_dir": [TEST]})
    ok2 = bool(r.get("ok")) and r.get("mode") == "block" and r.get("auto_choice") == "block(dense X)"
    print("dense-x    %s  mode=%s choice=%s ok=%s"
          % ("OK" if ok2 else "FAIL", r.get("mode"), r.get("auto_choice"), r.get("ok")))

    # 故障注入：wired 抛错时必须回退 block
    orig = S._WireLay.write
    def boom(self, out):
        raise ValueError("wired routing failed: forced")
    S._WireLay.write = boom
    try:
        r = S.t_autolayout({"netlist_path": os.path.join(TEST, "two_stage_amp.net"),
                            "out": os.path.join(OUT, "auto_fallback.asc"),
                            "mode": "auto", "verify": False})
    finally:
        S._WireLay.write = orig
    fb = r.get("fallback") or {}
    ok3 = bool(r.get("ok")) and r.get("mode") == "block" and fb.get("from") == "wired" and "forced" in str(fb.get("reason"))
    print("fallback   %s  mode=%s fallback=%s" % ("OK" if ok3 else "FAIL", r.get("mode"), fb))
    return ok1 and ok2 and ok3


def test_asy_conflict():
    print("\n[asy]")
    stale_asy()
    src = os.path.join(TEST, "sallen_key.net")
    # 不能覆盖 canonical sallen_key_wired.asc：这里只测 .asy 冲突，
    # canonical 文件由 run_case 生成，标题也由那一轮锁定。
    out = os.path.join(OUT, "sallen_asy_conflict.asc")
    r = S.t_autolayout({"netlist_path": src, "out": out,
                        "title": "wired Sallen-Key low-pass", "mode": "wired",
                        "symbol_dir": [TEST], "verify": True, "timeout_s": 120})
    pins, _ = S.load_asy_pins("SK_OPAMP", None, [TEST])
    dst, _ = S.load_asy_pins("SK_OPAMP", None, [OUT])
    ok = (bool(r.get("ok")) and bool(r.get("symbol_conflicts"))
          and pins == dst and "VP" in pins and "VN" in pins
          and r.get("check", {}).get("layout_ok"))
    print("SK_OPAMP   %s  conflicts=%s ok=%s"
          % ("OK" if ok else "FAIL", len(r.get("symbol_conflicts") or []), r.get("ok")))
    return ok


def test_generic_symbol():
    """X 没有 .asy 时按 .subckt 头生成通用矩形符号；无符号/无 subckt 必须拒绝。"""
    print("\n[generic]")
    src = os.path.join(TEST, "generic_subckt.net")
    asc = os.path.join(OUT, "generic_block.asc")
    for f in (os.path.join(OUT, "GENAMP.asy"), os.path.join(OUT, "GENAMP.asy.bak")):
        if os.path.exists(f):
            os.remove(f)
    r = S.t_autolayout({"netlist_path": src, "out": asc, "mode": "block",
                        "verify": True, "timeout_s": 120})
    gen = r.get("generated_symbols") or []
    order = S.asy_pin_order("GENAMP", None, [OUT])
    ok1 = (bool(r.get("ok")) and bool(r.get("check", {}).get("layout_ok"))
           and r.get("sim", {}).get("returncode") == 0
           and gen and gen[0].get("pins") == ["IN", "OUT", "VCC", "VSS"]
           and order == ["IN", "OUT", "VCC", "VSS"])
    print("generic X  %s  generated=%s pins=%s rc=%s"
          % ("OK" if ok1 else "FAIL", bool(gen), order, r.get("sim", {}).get("returncode")))

    miss = S.t_autolayout({"netlist_path": os.path.join(TEST, "generic_missing.net"),
                           "out": os.path.join(OUT, "generic_missing.asc"),
                           "mode": "block", "verify": False})
    ok2 = (not miss.get("ok")) and bool(miss.get("missing_symbols"))
    print("missing    %s  refs=%s" % ("OK" if ok2 else "FAIL",
          [x.get("ref") for x in (miss.get("missing_symbols") or [])]))

    pins, f = S.load_asy_pins("UniversalOpAmp2")
    order2 = S.asy_pin_order("UniversalOpAmp2")
    ok3 = bool(pins) and "OpAmps" in (f or "") and len(order2) == 5
    print("library    %s  file=%s pins=%s" % ("OK" if ok3 else "FAIL", f, order2))
    lib_asy = os.path.join(OUT, "UniversalOpAmp2.asy")
    if os.path.exists(lib_asy):
        os.remove(lib_asy)
    lib = S.t_autolayout({"netlist_path": os.path.join(TEST, "library_x.net"),
                          "out": os.path.join(OUT, "library_x_block.asc"),
                          "mode": "block", "verify": False})
    ok5 = (bool(lib.get("ok")) and bool(lib.get("copied_symbols"))
           and bool(lib.get("check", {}).get("layout_ok"))
           and "UniversalOpAmp2" in (lib.get("copied_symbols") or [""])[0])
    print("library X  %s  copied=%s" % ("OK" if ok5 else "FAIL", lib.get("copied_symbols")))

    inc_asy = os.path.join(OUT, "INCAMP.asy")
    for f in (inc_asy, inc_asy + ".bak"):
        if os.path.exists(f):
            os.remove(f)
    inc = S.t_autolayout({"netlist_path": os.path.join(TEST, "generic_include.net"),
                          "out": os.path.join(OUT, "generic_include.asc"),
                          "mode": "block", "verify": True, "timeout_s": 120})
    ok4 = (bool(inc.get("ok")) and bool(inc.get("check", {}).get("layout_ok"))
           and inc.get("sim", {}).get("returncode") == 0
           and inc.get("generated_symbols"))
    print("include    %s  generated=%s rc=%s"
          % ("OK" if ok4 else "FAIL", bool(inc.get("generated_symbols")),
             inc.get("sim", {}).get("returncode")))
    return ok1 and ok2 and ok3 and ok4 and ok5


def test_primitive_mix():
    """J/Z/E/G/T/S 的符号表来自 LTspice 标准库，block 必须可打开并仿真。"""
    print("\n[primitive]")
    src = os.path.join(TEST, "primitive_mix.net")
    r = S.t_autolayout({"netlist_path": src, "out": os.path.join(OUT, "primitive_block.asc"),
                        "mode": "block", "verify": True, "timeout_s": 120})
    chk = r.get("check") or {}
    ok1 = (bool(r.get("ok")) and bool(chk.get("layout_ok"))
           and not (r.get("layout") or {}).get("overlaps")
           and r.get("sim", {}).get("returncode") == 0)
    print("block      %s  refs=%s rc=%s" % ("OK" if ok1 else "FAIL",
          r.get("error"), r.get("sim", {}).get("returncode")))
    r2 = S.t_autolayout({"netlist_path": src, "out": os.path.join(OUT, "primitive_auto.asc"),
                         "mode": "auto", "verify": True, "timeout_s": 120})
    ok2 = (bool(r2.get("ok")) and r2.get("mode") == "wired"
           and r2.get("sim", {}).get("returncode") == 0)
    print("auto       %s  mode=%s rc=%s" % ("OK" if ok2 else "FAIL",
          r2.get("mode"), r2.get("sim", {}).get("returncode")))
    return ok1 and ok2


def test_controlled_mix():
    """F/H/W 的 Value 里带控制源/模型名，必须原样落到 .asc 并 rc=0。"""
    print("\n[controlled]")
    src = os.path.join(TEST, "controlled_mix.net")
    r = S.t_autolayout({"netlist_path": src, "out": os.path.join(OUT, "controlled_block.asc"),
                        "mode": "block", "verify": True, "timeout_s": 120})
    chk = r.get("check") or {}
    ok = (bool(r.get("ok")) and bool(chk.get("layout_ok"))
          and r.get("sim", {}).get("returncode") == 0)
    print("F/H/W      %s  refs=%s rc=%s" % ("OK" if ok else "FAIL",
          r.get("error"), r.get("sim", {}).get("returncode")))
    return ok


def test_extended_devices():
    """U/A + X 参数 + 任意 7 脚 X：所有新增器件族必须能打开并仿真。"""
    print("\n[extended]")
    cases = [
        ("urc_test", "block", "U/URC"),
        ("urc_test", "auto", "U/URC auto"),
        ("a_test", "block", "A/AND"),
        ("a_test", "wired", "A/AND wired"),
        ("a_ota", "block", "A/OTA 8-pin"),
        ("generic_params", "block", "X params"),
        ("generic_7pin", "block", "7-pin X"),
    ]
    ok_all = True
    for name, mode, label in cases:
        out = os.path.join(OUT, "%s_%s_096.asc" % (name, mode))
        r = S.t_autolayout({"netlist_path": os.path.join(TEST, name + ".net"),
                            "out": out, "mode": mode, "verify": True, "timeout_s": 120})
        chk = r.get("check") or {}
        ok = (bool(r.get("ok")) and bool(chk.get("layout_ok"))
              and r.get("sim", {}).get("returncode") == 0)
        print("%-13s %s  mode=%s rc=%s" % (label, "OK" if ok else "FAIL",
              r.get("mode"), r.get("sim", {}).get("returncode")))
        ok_all = ok_all and ok
    return ok_all


def test_hierarchy():
    """X 指向本地 .asc 时生成 BLOCK 层次符号；一层和嵌套子图都要复制并仿真。"""
    print("\n[hierarchy]")
    for f in ("HIERDIV.asc", "HIERDIV.asy", "HIEROUTER.asc", "HIEROUTER.asy",
              "HIERFLAG.asc", "HIERFLAG.asy", "HIERPARAM.asc", "HIERFLAGWRAP.asc"):
        p = os.path.join(OUT, f)
        for q in (p, p + ".bak"):
            if os.path.exists(q):
                os.remove(q)
    r = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_parent.net"),
                        "out": os.path.join(OUT, "hier_parent_block_096.asc"),
                        "mode": "block", "verify": True, "timeout_s": 120})
    gen = r.get("generated_symbols") or []
    ok1 = (bool(r.get("ok")) and r.get("sim", {}).get("returncode") == 0
           and gen and gen[0].get("kind") == "hierarchy"
           and gen[0].get("pins") == ["IN", "OUT"]
           and bool(r.get("copied_children")))
    print("hier block   %s  gen=%s children=%s rc=%s"
          % ("OK" if ok1 else "FAIL", bool(gen), len(r.get("copied_children") or []),
             r.get("sim", {}).get("returncode")))

    for f in ("HIERDIV.asc", "HIERDIV.asy", "HIEROUTER.asc", "HIEROUTER.asy",
              "HIERFLAG.asc", "HIERFLAG.asy", "HIERPARAM.asc", "HIERFLAGWRAP.asc"):
        p = os.path.join(OUT, f)
        for q in (p, p + ".bak"):
            if os.path.exists(q):
                os.remove(q)
    r2 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_nested.net"),
                         "out": os.path.join(OUT, "hier_nested_block_096.asc"),
                         "mode": "block", "verify": True, "timeout_s": 120})
    gen2 = r2.get("generated_symbols") or []
    ok2 = (bool(r2.get("ok")) and r2.get("sim", {}).get("returncode") == 0
           and gen2 and gen2[0].get("kind") == "hierarchy"
           and len(r2.get("copied_children") or []) >= 2)
    print("hier nested  %s  gen=%s children=%s rc=%s"
          % ("OK" if ok2 else "FAIL", bool(gen2), len(r2.get("copied_children") or []),
             r2.get("sim", {}).get("returncode")))

    # 0.9.7：子图没有 IOPIN、只有 FLAG 时，hier_ports 显式端口表 + 自动补 IOPIN
    r3 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_flag.net"),
                         "out": os.path.join(OUT, "hier_flag_block_097.asc"),
                         "mode": "block", "hier_ports": {"HIERFLAG": ["IN", "OUT"]},
                         "verify": True, "timeout_s": 120})
    gen3 = r3.get("generated_symbols") or []
    child3 = os.path.join(OUT, "HIERFLAG.asc")
    ok3 = (bool(r3.get("ok")) and r3.get("sim", {}).get("returncode") == 0
           and gen3 and gen3[0].get("pins") == ["IN", "OUT"]
           and os.path.exists(child3)
           and sum(1 for ln in open(child3) if ln.startswith("IOPIN ")) >= 2)
    print("hier explicit %s  gen=%s rc=%s"
          % ("OK" if ok3 else "FAIL", bool(gen3),
             r3.get("sim", {}).get("returncode")))

    # 0.9.7：hier_mode=flatten 把子图器件内联到一个平面 .asc，不再依赖子图
    r4 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_parent.net"),
                         "out": os.path.join(OUT, "hier_parent_flat_097.asc"),
                         "mode": "block", "hier_mode": "flatten",
                         "verify": True, "timeout_s": 120})
    ok4 = (bool(r4.get("ok")) and r4.get("sim", {}).get("returncode") == 0
           and r4.get("hier_mode") == "flatten" and bool(r4.get("flattened"))
           and not r4.get("hier_children") and not r4.get("copied_children"))
    print("hier flatten  %s  flattened=%s children=%s rc=%s"
          % ("OK" if ok4 else "FAIL", len(r4.get("flattened") or []),
             len(r4.get("hier_children") or []), r4.get("sim", {}).get("returncode")))

    r5 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_nested.net"),
                         "out": os.path.join(OUT, "hier_nested_flat_097.asc"),
                         "mode": "auto", "hier_mode": "flatten",
                         "verify": True, "timeout_s": 120})
    ok5 = (bool(r5.get("ok")) and r5.get("sim", {}).get("returncode") == 0
           and r5.get("hier_mode") == "flatten" and bool(r5.get("flattened")))
    print("hier nested flat %s  flattened=%s rc=%s"
          % ("OK" if ok5 else "FAIL", len(r5.get("flattened") or []),
             r5.get("sim", {}).get("returncode")))

    # 两层都没有 IOPIN：靠 hier_ports 给每层端口，展开时临时合成两层符号
    r6 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_flagwrap.net"),
                         "out": os.path.join(OUT, "hier_flagwrap_flat_097.asc"),
                         "mode": "block", "hier_mode": "flatten",
                         "hier_ports": {"HIERFLAGWRAP": ["IN", "OUT"],
                                        "HIERFLAG": ["IN", "OUT"]},
                         "verify": True, "timeout_s": 120})
    ok6 = (bool(r6.get("ok")) and r6.get("sim", {}).get("returncode") == 0
           and bool(r6.get("flattened")))
    print("hier flagwrap flat %s  flattened=%s rc=%s"
          % ("OK" if ok6 else "FAIL", len(r6.get("flattened") or []),
             r6.get("sim", {}).get("returncode")))

    # 0.9.9：hier_ports_auto 只在父 X 节点名逐一同名匹配子图 FLAG 时自动推断
    for f in ("HIERFLAG.asc", "HIERFLAG.asy"):
        q = os.path.join(OUT, f)
        if os.path.exists(q):
            os.remove(q)
    r7 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_flag.net"),
                         "out": os.path.join(OUT, "hier_flag_auto_099.asc"),
                         "mode": "block", "hier_ports_auto": True,
                         "verify": True, "timeout_s": 120})
    auto7 = r7.get("auto_ports") or []
    gen7 = r7.get("generated_symbols") or []
    ok7 = (bool(r7.get("ok")) and r7.get("sim", {}).get("returncode") == 0
           and auto7 and auto7[0].get("ports") == ["IN", "OUT"]
           and auto7[0].get("parent_nodes") == ["IN", "OUT"]
           and gen7 and gen7[0].get("pins") == ["IN", "OUT"]
           and any(isinstance(x, dict) and x.get("injected_iopins") == ["IN", "OUT"]
                   for x in (r7.get("copied_children") or [])))
    print("hier auto block %s  ports=%s rc=%s"
          % ("OK" if ok7 else "FAIL", (auto7[0].get("ports") if auto7 else None),
             r7.get("sim", {}).get("returncode")))

    r8 = S.t_autolayout({"netlist_path": os.path.join(TEST, "hier_flag.net"),
                         "out": os.path.join(OUT, "hier_flag_auto_flat_099.asc"),
                         "mode": "block", "hier_mode": "flatten",
                         "hier_ports_auto": True,
                         "verify": True, "timeout_s": 120})
    auto8 = r8.get("auto_ports") or []
    ok8 = (bool(r8.get("ok")) and r8.get("sim", {}).get("returncode") == 0
           and r8.get("hier_mode") == "flatten" and bool(r8.get("flattened"))
           and auto8 and auto8[0].get("ports") == ["IN", "OUT"])
    print("hier auto flat  %s  ports=%s rc=%s"
          % ("OK" if ok8 else "FAIL", (auto8[0].get("ports") if auto8 else None),
             r8.get("sim", {}).get("returncode")))

    for f in ("HIERFLAG.asc", "HIERFLAG.asy"):
        q = os.path.join(OUT, f)
        if os.path.exists(q):
            os.remove(q)
    bad = "V1 A 0 1\nX1 A B HIERFLAG\nRLOAD B 0 1k\n.op\n.end\n"
    r9 = S.t_autolayout({"netlist": bad, "out": os.path.join(OUT, "hier_auto_bad_099.asc"),
                         "mode": "block", "symbol_dir": [TEST],
                         "hier_ports_auto": True, "verify": False})
    errs9 = r9.get("auto_port_errors") or []
    ok9 = (not r9.get("ok")) and "hier_ports_auto" in str(r9.get("error"))
    print("hier auto bad   %s  errs=%s"
          % ("OK" if ok9 else "FAIL", (errs9[0].get("missing_parent_nodes") if errs9 else None)))
    return ok1 and ok2 and ok3 and ok4 and ok5 and ok6 and ok7 and ok8 and ok9


def main():
    os.makedirs(OUT, exist_ok=True)
    all_ok = True
    print("[wired]")
    for name, desc, dirs, max_bends, max_corners in CASES:
        all_ok = run_case(name, desc, dirs, max_bends, max_corners) and all_ok
    all_ok = test_auto() and all_ok
    all_ok = test_asy_conflict() and all_ok
    all_ok = test_generic_symbol() and all_ok
    all_ok = test_primitive_mix() and all_ok
    all_ok = test_controlled_mix() and all_ok
    all_ok = test_extended_devices() and all_ok
    all_ok = test_hierarchy() and all_ok
    print("ALL", "OK" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
