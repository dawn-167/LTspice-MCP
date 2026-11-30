#!/usr/bin/env python3
"""
ltspice-mcp - a dependency-free MCP (stdio, JSON-RPC 2.0) server that drives LTspice
on macOS (the CrossOver/Wine build shipped as /Applications/LTspice.app).

Tools
  ltspice_run          run a .asc/.cir in batch mode, return log + .meas results
  ltspice_netlist      show (and refresh) the SPICE netlist LTspice generates
  ltspice_measures     parse .meas results from a log
  ltspice_components   ref / value / per-pin net table of a schematic
  ltspice_set_value    change one component's Value in the .asc (with .bak)
  ltspice_waves        decimated samples from a .raw (ASCII or the Wine binary layout)
  ltspice_check        connectivity + layout audit (floating pins, off-grid, orphan wires,
                       wires hugging a symbol outline, labels buried inside a symbol)
  ltspice_snap_grid    snap a .asc onto the 16-unit grid (safe, keeps .bak)
  ltspice_add_symbol   place a component at an exact anchor (16-grid / pin landing checked)
  ltspice_add_wire     draw one axis-aligned wire (refuses pin-crossing wires)
  ltspice_add_flag     put a net label, never directly on a pin
  ltspice_delete       remove components + wires left orphaned
  ltspice_build        generate a whole .asc from a component/wire/flag spec + self-check
  ltspice_autolayout   SPICE netlist -> clean .asc (ladder / label-block / traditional wired)
  ltspice_text_layout  rewrite WINDOW text placement (global offsets -> symbol-local,
                       so rotated parts keep horizontal, non-overlapping text)
  ltspice_metrics      named numbers from a .raw at full resolution (overshoot, settle,
                       rise/fall, period/duty) instead of hand-written .meas TRIG/TARG
  ltspice_job          background batch run (start/status/result/list/cancel)
  ltspice_viewer       build SpiceView HTML; --pdf uses the real schematic page as background

Notes
  - binary .raw on this Wine build: record = 8-byte little-endian double (sweep axis)
    + (nvar-1) 4-byte float32; header is UTF-16LE. Complex (.ac) binary is not decoded.
  - WINDOW coordinates are symbol-local; use global offsets and let this server convert.
  - write tools accept expect_sha256 so a GUI edit invalidates a stale plan.

Run:  python3 server.py      (speaks JSON-RPC on stdin/stdout, logs to stderr)
"""
import hashlib
import heapq
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import struct
import sys
import tempfile
import time

try:                         # package import
    from .design import compile_netlists
except ImportError:          # direct `python3 server.py`
    from design import compile_netlists

WINE = "/Applications/LTspice.app/Contents/SharedSupport/ltspice/LTspice/wine"
WINEPREFIX = os.path.expanduser("~/Library/Application Support/LTspice/Bottles/ltspice")
LTSPICE_EXE = r"C:\Program Files\ADI\LTspice\LTspice.exe"
SERVER_NAME = "ltspice-mcp"
SERVER_VERSION = "0.9.43"
PROTOCOL = "2024-11-05"

PIN = {
    "res": {"A": (16, 16), "B": (16, 96)}, "cap": {"A": (16, 0), "B": (16, 64)},
    "npn": {"C": (64, 0), "B": (0, 48), "E": (64, 96)},
    "pnp": {"C": (64, 0), "B": (0, 48), "E": (64, 96)},
    "nmos": {"D": (48, 0), "G": (0, 80), "S": (48, 96)},
    "diode": {"A": (16, 0), "K": (16, 64)}, "zener": {"A": (16, 0), "K": (16, 64)},
    "voltage": {"P": (0, 16), "N": (0, 96)},
    "UniversalOpamp2": {"INP": (-32, 16), "INN": (-32, -16), "VP": (0, -32),
                        "VN": (0, 32), "OUT": (32, 0)},
}

# ---- 官方符号引脚表（LTspice 26.1 SCHEMATIC-REFERENCE，48 个符号）------------
# 只作兜底：PIN（实测）优先，其次 .asy，最后才用它。
_OFFICIAL_PINS = None
_ALIAS_2PIN = {"+": "A", "-": "K"}        # diode / zener / schottky / LED / polcap
_ALIAS_SRC = {"+": "P", "-": "N"}         # voltage / current / 受控源
_SRC_SYMS = {"voltage", "current", "bv", "bi", "bi2", "e", "e2", "f", "g", "g2", "h"}


def _official_table():
    global _OFFICIAL_PINS
    if _OFFICIAL_PINS is None:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "official_symbol_pins.json")) as fh:
                raw = json.load(fh)["symbols"]
            _OFFICIAL_PINS = {n: {k: (d["x"], d["y"]) for k, d in v["pins"].items()}
                              for n, v in raw.items()}
        except Exception:
            _OFFICIAL_PINS = {}
    return _OFFICIAL_PINS


def official_pins(name):
    """官方引脚坐标；极性名按我们的 A/K、P/N 口径改名。"""
    t = _official_table().get(name)
    if not t:
        return None
    if "+" in t and "-" in t:
        al = _ALIAS_SRC if name in _SRC_SYMS else _ALIAS_2PIN
        t = {al.get(k, k): v for k, v in t.items()}
    return dict(t)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# 引脚局部坐标 -> 图纸偏移。八个朝向均已逐引脚校验。
_TF = {
    "R0":   lambda x, y: (x, y),
    "R90":  lambda x, y: (-y, x),
    "R180": lambda x, y: (-x, -y),
    "R270": lambda x, y: (y, -x),
    "M0":   lambda x, y: (-x, y),
    "M90":  lambda x, y: (y, x),
    "M180": lambda x, y: (x, -y),
    "M270": lambda x, y: (-y, -x),
}


def tf(rot, x, y):
    fn = _TF.get(rot.strip().upper())
    if fn is None:
        raise ValueError("unknown orientation: %r" % rot)
    return fn(x, y)


def win_path(path):
    p = os.path.abspath(path)
    return "Z:" + p.replace("/", "\\")


def file_encoding(path):
    raw = open(path, "rb").read()
    try:
        raw.decode("utf-8")
        return "utf-8"
    except Exception:
        return "latin-1"


def write_text(path, text, enc=None):
    enc = enc or (file_encoding(path) if os.path.exists(path) else "utf-8")
    with open(path, "w", encoding=enc, newline="\n") as f:
        f.write(text)


def read_text(path):
    """读 .asc/.log：带 BOM 才按 UTF-16/UTF-8-BOM，否则先试 UTF-8，失败就按 latin-1。
    旧版把 utf-16-le 排在 latin-1 前面，而任意 ASCII 字节都能"成功"解成 UTF-16 乱码，
    结果 .asc 被读成没有 SYMBOL 的空文件。"""
    raw = open(path, "rb").read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "ignore")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw.decode("utf-8-sig", "ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


# ---------------------------------------------------------------- schematic model
def parse_asc(path, symbol_dirs=None):
    wires, flags, syms = [], [], []
    cur = None
    for ln in read_text(path).splitlines():
        t = ln.split()
        if not t:
            continue
        if t[0] == "WIRE":
            wires.append(tuple(int(v) for v in t[1:5]))
        elif t[0] == "FLAG":
            flags.append(((int(t[1]), int(t[2])), t[3]))
        elif t[0] == "SYMBOL":
            cur = {"sym": t[1], "x": int(t[2]), "y": int(t[3]), "rot": t[4],
                   "inst": "", "val": ""}
            syms.append(cur)
        elif t[0] == "SYMATTR" and cur is not None:
            if t[1] == "InstName":
                cur["inst"] = t[2]
            elif t[1] == "Value":
                cur["val"] = " ".join(t[2:])
            elif t[1] == "SpiceLine":
                cur["spice"] = " ".join(t[2:])
    for sym in syms:
        name = sym["sym"]
        if name not in PIN:
            pins, f = load_asy_pins(name, path, symbol_dirs)
            if pins:
                PIN[name] = pins
                sym["asy"] = f
    return wires, flags, syms


SYM_DIRS = [
    os.path.expanduser("~/Library/Application Support/LTspice/Bottles/ltspice/"
                       "drive_c/users/crossover/AppData/Local/LTspice/lib/sym"),
    "/Applications/LTspice.app/Contents/SharedSupport/ltspice/lib/sym",
    "/Applications/LTspice.app/Contents/SharedSupport/ltspice/support/ltspice/"
    "drive_c/users/crossover/AppData/Local/LTspice/lib/sym",
]
_SYMBOL_INDEX = None


def _symbol_library_index():
    """把 LTspice lib/sym 递归索引成 basename -> [.asy]。标准库的符号散落在
    OpAmps/、Misc/、PowerProducts/ 等子目录，不能只查根目录。"""
    global _SYMBOL_INDEX
    if _SYMBOL_INDEX is not None:
        return _SYMBOL_INDEX
    idx = {}
    seen = set()
    for root in SYM_DIRS:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.lower().endswith(".asy"):
                    continue
                p = os.path.join(dirpath, fn)
                if p in seen:
                    continue
                seen.add(p)
                idx.setdefault(os.path.splitext(fn)[0].lower(), []).append(p)
    _SYMBOL_INDEX = idx
    return idx


def _asy_candidates(name, asc_path=None, extra_dirs=None):
    """符号查找顺序：原理图同目录 -> 显式 symbol_dir -> LTspice 库递归索引。
    显式目录永远优先，避免输出目录里的旧符号盖掉源码目录的新版本。"""
    nm = str(name).strip()
    if nm.lower().endswith(".asy"):
        nm = nm[:-4]
    cands, seen = [], set()
    def add(p):
        p = os.path.abspath(p)
        if p not in seen:
            seen.add(p); cands.append(p)
    if asc_path:
        add(os.path.join(os.path.dirname(os.path.abspath(asc_path)), nm + ".asy"))
    for d in (extra_dirs or []):
        if d:
            add(os.path.join(os.path.abspath(d), nm + ".asy"))
    for p in _symbol_library_index().get(nm.lower(), []):
        add(p)
    return cands


def load_asy_pins(name, asc_path=None, extra_dirs=None):
    """读 .asy 的 PIN/PINATTR 定义，供自绘符号使用。
    先找原理图同目录，再找调用方给的符号目录，最后找 LTspice 符号库。"""
    for f in _asy_candidates(name, asc_path, extra_dirs):
        if not os.path.exists(f):
            continue
        pins, pend = {}, None
        for ln in read_text(f).splitlines():
            t = ln.split()
            if not t:
                continue
            if t[0] == "PIN" and len(t) >= 3:
                try:
                    pend = (int(t[1]), int(t[2]))
                except ValueError:
                    pend = None
            elif t[0] == "PINATTR" and len(t) >= 3 and t[1] == "PinName" and pend:
                pins[t[2]] = pend
                pend = None
        if pins:
            return pins, f
    return None, None


def asy_pin_order(name, asc_path=None, extra_dirs=None):
    """返回 .asy 按 SpiceOrder 排好的引脚名；读不到就返回 []。"""
    for f in _asy_candidates(name, asc_path, extra_dirs):
        if not os.path.exists(f):
            continue
        items = []
        pending = None
        pname = None
        porder = None
        for ln in read_text(f).splitlines():
            t = ln.split()
            if not t:
                continue
            if t[0] == "PIN" and len(t) >= 3:
                pending = True
                pname, porder = None, None
            elif t[0] == "PINATTR" and len(t) >= 3 and pending:
                if t[1] == "PinName":
                    pname = t[2]
                elif t[1] == "SpiceOrder":
                    try:
                        porder = int(t[2])
                    except ValueError:
                        porder = None
                    if pname and porder is not None:
                        items.append((porder, pname))
                        pending = False
            elif pending and pname and porder is not None and t[0] != "PINATTR":
                items.append((porder, pname))
                pending = False
                pname = porder = None
        if items:
            return [n for o, n in sorted(items)]
    return []


# ---- generic subcircuit symbol synthesis -----------------------------------
_LIB_SUBCKT_CACHE = None

def _logical_lines(text):
    """把 SPICE 的 '+' 续行合成逻辑行；.subckt 的引脚表经常拆成多行。"""
    out = []
    for raw in text.splitlines():
        t = raw.strip()
        if t.startswith("+"):
            if out:
                out[-1] += " " + t[1:].strip()
            continue
        if t:
            out.append(t)
    return out


def _subckt_pins_from_text(text):
    """netlist 内 .subckt 名称 -> 引脚顺序；不解析 subckt 内部器件。"""
    out = {}
    for line in _logical_lines(text):
        base = line.split(";", 1)[0].strip()
        if not base or base.startswith("*") or not re.match(r"(?i)^\.subckt\b", base):
            continue
        tok = base.split()
        if len(tok) < 2:
            continue
        name = tok[1]
        pins = []
        for x in tok[2:]:
            if x.lower() == "params:" or x.lower().startswith("params:"):
                break
            if "=" in x and not x.lower().startswith("params:"):
                # .subckt NAME IN OUT PARAMS: ... 之后不应再有引脚
                break
            if x.startswith("$"):
                continue
            pins.append(x)
        if pins:
            out.setdefault(name.lower(), pins)
    return out


def _subckt_pins_from_includes(text, base_dir=None):
    """解析 .include/.lib 指向的本地文件里的 .subckt 头（不受 LTspice 内置库限制）。"""
    out = {}
    for line in _logical_lines(text):
        m = re.match(r"(?i)^\.(?:lib|include)\s+(\S+)", line.strip())
        if not m:
            continue
        raw = m.group(1).strip().strip('"')
        if re.match(r"^[A-Za-z]:[\\/]", raw):
            path = raw[2:].replace("\\", "/")
        elif os.path.isabs(raw):
            path = raw
        else:
            path = os.path.join(base_dir or ".", raw.replace("\\", os.sep))
        if not os.path.exists(path):
            continue
        try:
            out.update(_subckt_pins_from_text(read_text(path)))
        except Exception:
            pass
    return out


def _library_subckt_pins(name, lib_roots=None):
    """从 LTspice lib/sub 的 .sub/.lib 文件找 .subckt 引脚。
    这是通用符号的最后一路来源；找不到就明确报 missing，不猜引脚。"""
    global _LIB_SUBCKT_CACHE
    if _LIB_SUBCKT_CACHE is None:
        _LIB_SUBCKT_CACHE = {}
        roots = []
        for base in SYM_DIRS:
            lib = os.path.join(os.path.dirname(os.path.dirname(base)), "sub")
            roots.append(lib)
        roots += [
            os.path.expanduser("~/Library/Application Support/LTspice/Bottles/ltspice/"
                               "drive_c/users/crossover/AppData/Local/LTspice/lib/sub"),
            "/Applications/LTspice.app/Contents/SharedSupport/ltspice/support/ltspice/"
            "drive_c/users/crossover/AppData/Local/LTspice/lib/sub",
        ]
        seen = set()
        for root in roots:
            root = os.path.abspath(root)
            if not os.path.isdir(root) or root in seen:
                continue
            seen.add(root)
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    if os.path.splitext(fn)[1].lower() not in (".sub", ".lib", ".cir", ".net"):
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        txt = read_text(p)
                    except Exception:
                        continue
                    # 只保留 .subckt 头，避免把整个库读进内存
                    for line in _logical_lines(txt):
                        base = line.split(";", 1)[0].strip()
                        if not re.match(r"(?i)^\.subckt\b", base):
                            continue
                        tok = base.split()
                        if len(tok) < 2:
                            continue
                        pins = []
                        for x in tok[2:]:
                            if x.lower() == "params:" or x.lower().startswith("params:") or "=" in x:
                                break
                            pins.append(x)
                        if pins:
                            _LIB_SUBCKT_CACHE.setdefault(tok[1].lower(), list(pins))
    return _LIB_SUBCKT_CACHE.get(str(name).strip().lower())



def _asy_has_32_pin_gap(text):
    """0.9.13：识别旧版 32 间距的自动符号；同名同引脚顺序也要重画成 48 间距。"""
    ys = [int(m.group(1)) for m in re.finditer(r"^PIN -?\d+ (-?\d+) ", text, re.M)]
    ys = sorted(set(ys))
    return any(b - a == 32 for a, b in zip(ys, ys[1:]))

def _generic_symbol_path(name, outdir):
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "_", str(name).strip()) or "GENERIC"
    return os.path.join(os.path.abspath(outdir), safe + ".asy")


def _generate_generic_symbol(name, pins, outdir):
    """按 .subckt 引脚表生成矩形 .asy；引脚全部落在左右两侧，SpiceOrder 保留
    netlist 顺序。若输出目录已有同名不同引脚的文件，先备份 .bak 再覆盖。"""
    path = _generic_symbol_path(name, outdir)
    old = None
    if os.path.exists(path):
        try:
            old = read_text(path)
        except Exception:
            old = ""
    if old is not None:
        oldpins = asy_pin_order(name, None, [outdir])
        if oldpins and list(oldpins) == list(pins) and not _asy_has_32_pin_gap(old):
            return path, False
        if not os.path.exists(path + ".bak"):
            shutil.copy2(path, path + ".bak")
    n = len(pins)
    rows = max(1, (n + 1) // 2)
    # 0.9.13：X 引脚标签从 32 拉到 48，避免 IN/OUT 这种三字母网名
    # 在不同侧但同一垂直列时压在一起（nested/通用 X 的黄色块尤其明显）。
    h = max(112, 48 * rows + 32)
    body = ["Version 4", "SymbolType CELL",
            "RECTANGLE Normal -64 -%d 64 %d" % (h, h)]
    for i, pin in enumerate(pins):
        left = i < (n + 1) // 2
        y = -h + 16 + i * 48
        x = -96 if left else 96
        body.append("LINE Normal %d %d %d %d" % (x, y, -64 if left else 64, y))
        body.append("PIN %d %d NONE 0" % (x, y))
        body.append("PINATTR PinName %s" % pin)
        body.append("PINATTR SpiceOrder %d" % (i + 1))
        body.append("TEXT %d %d Left 1 %s" % ((-56 if left else 56), y, pin))
    body += ["SYMATTR Prefix X", "SYMATTR Value %s" % str(name).strip(),
             "SYMATTR Description Auto-generated generic subcircuit symbol"]
    os.makedirs(os.path.abspath(outdir), exist_ok=True)
    write_text(path, "\n".join(body) + "\n", enc="latin-1")
    return path, True


def _hier_child_path(name, base_dir=None, extra_dirs=None):
    """X 的 Value 若对应一个本地 .asc，就当层次子图，而不是 .subckt。
    返回实际子图路径；找不到返回 None。"""
    raw = str(name).strip().strip('"')
    if re.match(r"^[A-Za-z]:[\\/]", raw):
        raw = raw[2:].replace("\\", "/")
    if raw.lower().endswith(".asc"):
        raw = raw[:-4]
    if os.path.isabs(raw):
        cand = [raw + ".asc"]
    else:
        cand = []
        for d in ([base_dir] if base_dir else []) + list(extra_dirs or []):
            if d:
                cand.append(os.path.join(d, raw.replace("\\", os.sep) + ".asc"))
    for p in cand:
        p = os.path.abspath(p)
        if os.path.exists(p):
            return p
    return None


def _hier_ports_from_asc(path):
    """层次图端口：IOPIN 给出位置，旁边的 FLAG 给出实际网络名。
    LTspice 生成的块符号通常用 FLAG 的大写网名，而不是 IOPIN 的显示标签。"""
    flags, iopins = {}, []
    for ln in _logical_lines(read_text(path)):
        t = ln.split()
        if not t:
            continue
        if t[0] == "FLAG" and len(t) >= 4:
            try:
                flags[(int(t[1]), int(t[2]))] = t[3]
            except ValueError:
                pass
        elif t[0] == "IOPIN" and len(t) >= 4:
            try:
                iopins.append((int(t[1]), int(t[2]), " ".join(t[3:])))
            except ValueError:
                pass
    ports = []
    for x, y, name in iopins:
        label = flags.get((x, y), name)
        label = re.sub(r"\s+", "_", str(label).strip())
        if label and label not in ports:
            ports.append(label)
    return ports


def _hier_flag_names(path):
    """子图里 FLAG 网名的集合；大小写不敏感，重复同名只保留第一个。"""
    names = {}
    for ln in _logical_lines(read_text(path)):
        t = ln.split()
        if t and t[0] == "FLAG" and len(t) >= 4:
            name = " ".join(t[3:]).strip().strip('"')
            name = re.sub(r"\s+", "_", name)
            if name:
                names.setdefault(_auto_key(name), name)
    return names


def _auto_hier_ports(nodes, child):
    """安全推断层次端口：父 X 的节点名逐个匹配子图 FLAG 名，顺序按父节点。
    只在子图没有 IOPIN、没有显式 hier_ports 时调用；匹配不上就拒绝，绝不猜。
    返回 (ports, error)。"""
    if _iopin_entries(child):
        return None, {"why": "child has IOPIN; auto not needed"}
    flags = _hier_flag_names(child)
    parents = [str(n).strip() for n in nodes]
    if not parents:
        return None, {"why": "X has no nodes"}
    if not flags:
        return None, {"why": "child has no FLAG labels"}
    chosen, missing = [], []
    for node in parents:
        hit = flags.get(_auto_key(node))
        if hit is None:
            missing.append(node)
        else:
            chosen.append(hit)
    if missing:
        return None, {"why": "parent node name(s) not found as child FLAG",
                      "missing_parent_nodes": missing,
                      "child_flags": sorted(set(flags.values()))}
    if len({_auto_key(x) for x in chosen}) != len(chosen):
        return None, {"why": "parent nodes map to duplicate child FLAG names",
                      "parent_nodes": parents, "ports": chosen}
    return chosen, None


def _generate_hier_symbol(name, ports, outdir, child_path=None, force=False):
    """按子图 IOPIN/FLAG 生成 LTspice 层次块 .asy（SymbolType BLOCK，无 Prefix）。"""
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "_", str(name).strip()) or "HIER"
    path = os.path.join(os.path.abspath(outdir), safe + ".asy")
    old = None
    if os.path.exists(path):
        try:
            old = read_text(path)
        except Exception:
            old = ""
    oldpins = asy_pin_order(safe, None, [outdir]) if old is not None else []
    if old is not None and not force and oldpins == list(ports) and not _asy_has_32_pin_gap(old):
        return path, False
    if old is not None and not os.path.exists(path + ".bak"):
        shutil.copy2(path, path + ".bak")
    n = len(ports)
    rows = max(1, (n + 1) // 2)
    # 0.9.13：层次块端口同样 48 间距，避免 OUT/IN 文字互相压住。
    h = max(64, 48 * rows + 16)
    body = ["Version 4", "SymbolType BLOCK",
            "RECTANGLE Normal -96 -%d 96 %d" % (h, h),
            "TEXT 0 0 Center 2 %s" % safe]
    for i, port in enumerate(ports):
        left = i < (n + 1) // 2
        y = -h + 16 + i * 48
        x = -128 if left else 128
        body += ["PIN %d %d %s 8" % (x, y, "LEFT" if left else "RIGHT"),
                 "PINATTR PinName %s" % str(port).replace(" ", "_"),
                 "PINATTR SpiceOrder %d" % (i + 1)]
    # 关键：层次块 .asy 不能有 SYMATTR Prefix X；有 Prefix 会被 LTspice 当成普通
    # subcircuit symbol，父图 netlist 里会生成 "This sub-circuit name is not defined"。
    if child_path:
        body.append("SYMATTR Description Hierarchical block from %s" % os.path.basename(child_path))
    os.makedirs(os.path.abspath(outdir), exist_ok=True)
    write_text(path, "\n".join(body) + "\n", enc="latin-1")
    return path, True


def _iopin_entries(path):
    out = []
    for ln in _logical_lines(read_text(path)):
        t = ln.split()
        if t and t[0] == "IOPIN" and len(t) >= 4:
            try:
                out.append((int(t[1]), int(t[2]), " ".join(t[3:])))
            except ValueError:
                pass
    return out


def _hier_ports_explicit(comp, hier_ports):
    """hier_ports={"CHILD":["IN","OUT"]} 的显式端口表；大小写和 .asc 扩展名都容忍。"""
    if not isinstance(hier_ports, dict):
        return None
    names = [str(comp.get("symbol") or ""), os.path.basename(str(comp.get("hier_child") or "")),
             os.path.splitext(os.path.basename(str(comp.get("hier_child") or "")))[0]]
    for key, val in hier_ports.items():
        for nm in names:
            if nm and str(key).strip().lower() in (nm.lower(), nm.lower() + ".asc"):
                if isinstance(val, str):
                    return [x.strip() for x in val.split(",") if x.strip()]
                if isinstance(val, (list, tuple)):
                    return [str(x).strip() for x in val if str(x).strip()]
    return None


def _inject_iopins(path, ports):
    """给没有 IOPIN 的层次子图补 IOPIN；端口必须能在 FLAG 坐标上找到。
    返回 (ok, missing, added)。"""
    lines = read_text(path).splitlines()
    existing = {n.lower() for _x, _y, n in _iopin_entries(path)}
    flags = {}
    for ln in lines:
        t = ln.split()
        if t and t[0] == "FLAG" and len(t) >= 4:
            try:
                flags[(int(t[1]), int(t[2]))] = t[3]
            except ValueError:
                pass
    added, missing = [], []
    for port in ports:
        if str(port).lower() in existing:
            continue
        hit = next(((xy, nm) for xy, nm in flags.items()
                    if nm.lower() == str(port).lower()), None)
        if hit is None:
            missing.append(port)
            continue
        xy = hit[0]
        lines.append("IOPIN %d %d %s" % (xy[0], xy[1], port))
        added.append(port)
    if added:
        write_text(path, "\n".join(lines) + "\n", enc=file_encoding(path))
    return not missing, missing, added


def _copy_hier_children(children, out, port_overrides=None):
    """把层次子图及其嵌套子图复制到父 .asc 同目录。
    LTspice 的层次解析不只看顶层：子图里还可能 SYMBOL 另一个块，必须递归带走
    对应的 .asc/.asy，否则父图能打开但仿真时才报 missing subcircuit。
    port_overrides={child_path/name: [ports]} 会为没有 IOPIN 的子图补 IOPIN。"""
    outdir = os.path.dirname(os.path.abspath(out))
    copied, conflicts, port_missing = [], [], []
    seen = set()
    walked = set()
    port_overrides = port_overrides or {}

    def copy_file(src, dst):
        src = os.path.abspath(src); dst = os.path.abspath(dst)
        if src == dst:
            return
        if dst in seen:
            return
        seen.add(dst)
        if os.path.exists(dst):
            try:
                same = read_text(dst) == read_text(src)
            except Exception:
                same = False
            if same:
                return
            if not os.path.exists(dst + ".bak"):
                shutil.copy2(dst, dst + ".bak")
            conflicts.append({"child": os.path.basename(src), "kept": dst,
                              "from": src, "backup": dst + ".bak"})
        shutil.copy2(src, dst)
        copied.append(dst)

    def inject_for(src_child, dst_child):
        for key, ports in port_overrides.items():
            nm = os.path.basename(str(key)).lower()
            stem = os.path.splitext(nm)[0]
            if nm in (os.path.basename(src_child).lower(), stem):
                ok, missing, added = _inject_iopins(dst_child, ports)
                if not ok:
                    port_missing.append({"child": src_child, "missing": missing})
                if added:
                    copied.append({"child": os.path.basename(dst_child),
                                  "injected_iopins": added})
                break  # 同一个子图只应用第一条匹配的端口表，显式表在 auto 前面

    def walk(child):
        child = os.path.abspath(child)
        if child in walked:
            return
        walked.add(child)
        dst_asc = os.path.join(outdir, os.path.basename(child))
        if os.path.abspath(dst_asc).lower() == os.path.abspath(out).lower():
            raise ValueError("hierarchy child basename collides with parent output: %s" % os.path.basename(child))
        copy_file(child, dst_asc)
        inject_for(child, dst_asc)
        # 子图里的 SYMBOL 依赖：同名 .asy 必须存在；同名 .asc 则是下一层子图。
        symbols = []
        includes = []
        for ln in _logical_lines(read_text(child)):
            t = ln.split()
            if t and t[0] == "SYMBOL" and len(t) >= 2:
                symbols.append(t[1])
            m = re.search(r"(?i)\.(?:include|lib)\s+(\"[^\"]+\"|\S+)", ln)
            if m:
                includes.append(m.group(1).strip().strip('"'))
        base = os.path.dirname(child)
        for inc in includes:
            if re.match(r"^[A-Za-z]:[\\/]", inc) or os.path.isabs(inc):
                continue
            src_inc = os.path.join(base, inc.replace("\\", os.sep))
            if os.path.exists(src_inc):
                dst_inc = os.path.join(outdir, inc.replace("\\", os.sep))
                os.makedirs(os.path.dirname(dst_inc), exist_ok=True)
                copy_file(src_inc, dst_inc)
        for sym in symbols:
            asc = os.path.join(base, sym + ".asc")
            asy = os.path.join(base, sym + ".asy")
            if os.path.exists(asc):
                # 嵌套层次块：如果源目录没有 .asy，就在输出目录按 IOPIN 生成一个。
                if os.path.exists(asy):
                    copy_file(asy, os.path.join(outdir, sym + ".asy"))
                else:
                    ports = _hier_ports_from_asc(asc)
                    if ports:
                        _generate_hier_symbol(sym, ports, outdir, child_path=asc, force=True)
                        copied.append(os.path.join(outdir, sym + ".asy"))
                walk(asc)
            elif os.path.exists(asy):
                copy_file(asy, os.path.join(outdir, sym + ".asy"))

    for c in children:
        walk(c)
    return copied, conflicts, port_missing


def _asc_directives(path):
    """从 .asc 的 TEXT !... 行提取模型/参数/包含指令；分析语句留给父图。"""
    out = []
    skip = (".tran", ".ac", ".dc", ".op", ".noise", ".four", ".meas", ".end", ".backanno")
    for ln in read_text(path).splitlines():
        m = re.search(r"!(\..*)$", ln)
        if not m:
            continue
        d = m.group(1).strip()
        if not d or d.lower().startswith(skip):
            continue
        out.append(d)
    return _resolve_auto_directives(out, os.path.dirname(os.path.abspath(path)))


def _prepare_child_symbols(child, symbol_dirs, scratch, hier_ports=None):
    """嵌套层次子图里的 SYMBOL HIERDIV 可能只有 .asc、没有 .asy；临时按 IOPIN
    合成一个符号，否则 parse_asc 拿不到引脚坐标，nets_of 也无法连网。"""
    names = []
    for ln in _logical_lines(read_text(child)):
        t = ln.split()
        if t and t[0] == "SYMBOL" and len(t) >= 2 and t[1] not in names:
            names.append(t[1])
    out = []
    for name in names:
        _pins, found = load_asy_pins(name, child, symbol_dirs)
        if found:
            continue
        asc = os.path.join(os.path.dirname(os.path.abspath(child)), name + ".asc")
        if not os.path.exists(asc):
            continue
        ports = _hier_ports_from_asc(asc)
        if not ports and isinstance(hier_ports, dict):
            for key, val in hier_ports.items():
                nm = os.path.basename(asc).lower()
                stem = os.path.splitext(nm)[0]
                if str(key).strip().lower() in (nm, stem):
                    ports = ([x.strip() for x in val.split(",") if x.strip()]
                             if isinstance(val, str) else [str(x).strip() for x in val])
                    break
        if ports:
            _generate_hier_symbol(name, ports, scratch, child_path=asc, force=False)
            if scratch not in out:
                out.append(scratch)
    return out


def _flatten_asc(child, prefix, port_map, symbol_dirs, ground, hier_ports, seen, warnings, scratch=None):
    """把一个层次子图 .asc 展开成平面 comps；端口网络通过 port_map 接回父图。"""
    child = os.path.abspath(child)
    if child in seen:
        raise ValueError("hierarchical cycle at " + child)
    seen = seen | {child}
    search = list(symbol_dirs)
    if scratch:
        search += _prepare_child_symbols(child, search, scratch, hier_ports)
    wires, flags, syms = parse_asc(child, search)
    iopins = _iopin_entries(child)
    explicit = None
    if isinstance(hier_ports, dict):
        names = [os.path.basename(child), os.path.splitext(os.path.basename(child))[0]]
        for key, val in hier_ports.items():
            if any(str(key).strip().lower() in (nm.lower(), nm.lower() + ".asc") for nm in names):
                explicit = ([x.strip() for x in val.split(",") if x.strip()]
                            if isinstance(val, str) else [str(x).strip() for x in val])
                break
    ports = explicit or [name for _x, _y, name in iopins]
    if not ports:
        raise ValueError("hierarchical .asc has no IOPIN ports: " + child)
    if len(ports) != len(port_map):
        raise ValueError("hierarchical port count mismatch for %s: child %d vs parent %d"
                         % (os.path.basename(child), len(ports), len(port_map)))
    # IOPIN 坐标旁没有 FLAG 时补一个临时标签，保证 nets_of 能给出端口名。
    for x, y, nm in iopins:
        if not any(xy == (x, y) for xy, _n in flags):
            flags.append(((x, y), nm))
    if explicit:
        for port in explicit:
            hit = next(((xy, nm) for xy, nm in flags if nm.lower() == port.lower()), None)
            if hit is None:
                raise ValueError("hier_ports %r not found as FLAG in %s" % (port, child))
            if not any((x, y, nm) for x, y, nm in iopins if nm.lower() == port.lower()):
                flags.append((hit[0], port))
    table, conflict = nets_of(wires, flags, syms)
    pin_net = {(inst, pin): net for inst, pin, net in table}
    p2p = {_auto_key(p): n for p, n in zip(ports, port_map)}
    ground_keys = {_auto_key(ground), "0", "gnd", "ground", "vss"}
    def mapnet(n):
        n = str(n).strip()
        if _auto_key(n) in p2p:
            return p2p[_auto_key(n)]
        if _auto_key(n) in ground_keys:
            return ground
        return prefix + "_" + re.sub(r"[^A-Za-z0-9_$]", "_", n)
    comps, directives = [], _asc_directives(child)
    for s in syms:
        ref = s["inst"] or s["sym"]
        typ = ref[0].upper()
        pins, _f = load_asy_pins(s["sym"], child, search)
        if not pins:
            pins = _get_pins(s["sym"], child, search)
        if not pins:
            raise ValueError("no pin table in child symbol %r (%s)" % (s["sym"], child))
        order = asy_pin_order(s["sym"], child, search) or list(pins.keys())
        nodes = [mapnet(pin_net.get((ref, p), "N$%02d" % i)) for i, p in enumerate(order)]
        # 子图内再嵌层次：继续递归，把它的端口接到当前父网络的映射里
        nested = None
        if typ == "X":
            nested = _hier_child_path(s.get("val") or s["sym"], os.path.dirname(child), search)
        if nested:
            sub_ports = _hier_ports_from_asc(nested)
            sub_explicit = None
            if isinstance(hier_ports, dict):
                for key, val in hier_ports.items():
                    nm = os.path.splitext(os.path.basename(nested))[0].lower()
                    if str(key).strip().lower() in (nm, nm + ".asc"):
                        sub_explicit = ([x.strip() for x in val.split(",") if x.strip()]
                                        if isinstance(val, str) else [str(x).strip() for x in val])
                        break
            sub_ports = sub_explicit or sub_ports
            if not sub_ports or len(sub_ports) != len(nodes):
                raise ValueError("nested hierarchy port count mismatch: " + nested)
            sub, sub_dirs = _flatten_asc(nested, prefix + ref + "_",
                                         {p: n for p, n in zip(sub_ports, nodes)},
                                         search, ground, hier_ports, seen, warnings, scratch)
            comps.extend(sub); directives.extend(sub_dirs)
            continue
        comps.append({"ref": prefix + ref, "type": typ, "nodes": nodes,
                      "value": s.get("val", ""), "symbol": s["sym"],
                      "params": shlex.split(s.get("spice", "")) if s.get("spice") else [],
                      "pin_names": order})
    return comps, directives


def _flatten_hierarchy_comps(comps, out, symbol_dirs, base_dir, hier_ports, ground):
    """父图里的 X 层次块替换为子图器件；返回扁平 comps + 子图指令 + 端口问题。"""
    flat, directives, flattened, errors = [], [], [], []
    scratch = tempfile.mkdtemp(prefix="ltspice_flat_")
    try:
        for c in comps:
            if c.get("type") != "X":
                flat.append(c); continue
            child = c.get("hier_child") or _hier_child_path(c["symbol"], base_dir, symbol_dirs)
            if not child:
                flat.append(c); continue
            if os.path.abspath(child).lower() == os.path.abspath(out).lower():
                errors.append({"ref": (c.get("raw_ref") or c["ref"]), "child": child,
                               "why": "output .asc would overwrite this hierarchy child; choose another out path"})
                continue
            ports = _hier_ports_explicit(c, hier_ports) or _hier_ports_from_asc(child)
            if not ports:
                errors.append({"ref": (c.get("raw_ref") or c["ref"]), "child": child,
                               "why": "no IOPIN ports; pass hier_ports={child:[port names]}"})
                continue
            if len(ports) != len(c["nodes"]):
                errors.append({"ref": (c.get("raw_ref") or c["ref"]), "child": child,
                               "why": "port count %d != X node count %d" % (len(ports), len(c["nodes"]))})
                continue
            try:
                sub, sub_dirs = _flatten_asc(child, (c.get("raw_ref") or c["ref"]) + "_",
                                             {p: n for p, n in zip(ports, c["nodes"])},
                                             symbol_dirs, ground, hier_ports, set(), [], scratch)
            except Exception as e:
                errors.append({"ref": (c.get("raw_ref") or c["ref"]), "child": child, "why": str(e)})
                continue
            flat.extend(sub); directives.extend(sub_dirs)
            flattened.append({"ref": (c.get("raw_ref") or c["ref"]), "child": child,
                              "ports": ports, "components": len(sub)})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if errors:
        return None, [], [], errors
    return flat, directives, flattened, []

def _generate_a_symbol(model, n, outdir):
    """A 特殊功能器件的通用 8 脚符号：保留 SpiceModel，节点按 1..n 排列。
    库里的 ota.asy 只画了 4 个有效脚，但 LTspice 网表仍按 8 个节点生成；
    统一成 8 脚符号才能不丢节点。"""
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "_", str(model).strip()) or "A"
    path = os.path.join(os.path.abspath(outdir), safe.lower() + ".asy")
    old = None
    if os.path.exists(path):
        try:
            old = read_text(path)
        except Exception:
            old = ""
    oldpins = asy_pin_order(safe.lower(), None, [outdir]) if old is not None else []
    expected = ["N%d" % (i + 1) for i in range(n)]
    if old is not None and oldpins == expected:
        # 已有同名通用 A 符号且就是 N1..Nn 顺序，直接复用
        if "SYMATTR SpiceModel" in old:
            return path, False
    if old is not None and not os.path.exists(path + ".bak"):
        shutil.copy2(path, path + ".bak")
    rows = max(1, (n + 1) // 2)
    h = max(64, 32 * rows + 16)
    body = ["Version 4", "SymbolType CELL",
            "RECTANGLE Normal -96 -%d 96 %d" % (h, h),
            "SYMATTR Prefix A",
            "SYMATTR SpiceModel %s" % str(model).upper(),
            "SYMATTR Description Auto-generated A-device symbol"]
    for i in range(n):
        left = i < (n + 1) // 2
        y = -h + 16 + i * 32
        x = -128 if left else 128
        body += ["PIN %d %d %s 8" % (x, y, "LEFT" if left else "RIGHT"),
                 "PINATTR PinName N%d" % (i + 1),
                 "PINATTR SpiceOrder %d" % (i + 1),
                 "TEXT %d %d Left 1 N%d" % ((-56 if left else 56), y, i + 1)]
    os.makedirs(os.path.abspath(outdir), exist_ok=True)
    write_text(path, "\n".join(body) + "\n", enc="latin-1")
    return path, True


def _ensure_x_symbols(comps, subckts, out, symbol_dirs, base_dir=None, hier_ports=None):
    """给没有 .asy 的 X 生成通用符号；有 .asy 就不动。返回 (generated, missing, hier)。
    hier_ports 可为层次子图显式端口表（子图没有 IOPIN 时用 FLAG 名补 IOPIN）。
    优先识别本地层次子图 .asc：生成 SymbolType BLOCK 的层次块符号并复制子图；
    否则按 .subckt/.include/库 引脚合成通用矩形符号。"""
    outdir = os.path.dirname(os.path.abspath(out))
    search = [d for d in symbol_dirs if os.path.abspath(d) != os.path.abspath(outdir)]
    search += [outdir]
    generated, missing, hier = [], [], []
    for c in comps:
        if c.get("type") == "A":
            pins, found = load_asy_pins(c["symbol"], None, search)
            if found and len(pins) == len(c["nodes"]):
                continue
            path, fresh = _generate_a_symbol(c.get("model") or c["symbol"],
                                             len(c["nodes"]), outdir)
            c["symbol"] = os.path.splitext(os.path.basename(path))[0]
            generated.append({"symbol": c["symbol"], "path": path,
                              "pins": ["N%d" % (i + 1) for i in range(len(c["nodes"]))],
                              "fresh": fresh, "kind": "A",
                              "reason": "generic A symbol for full node count"})
            continue
        if c.get("type") != "X":
            continue
        child = _hier_child_path(c["symbol"], base_dir, search)
        if child:
            ports = _hier_ports_explicit(c, hier_ports) or _hier_ports_from_asc(child)
            if not ports:
                missing.append({"ref": c["ref"], "symbol": c["symbol"],
                                "why": "hierarchical .asc has no IOPIN ports; pass hier_ports={child:[ports]}, set hier_ports_auto=true when X node names match FLAGs, or add IOPIN/FLAG pins"})
                continue
            if len(ports) != len(c["nodes"]):
                missing.append({"ref": c["ref"], "symbol": c["symbol"],
                                "why": "hier_ports count %d != X node count %d" % (len(ports), len(c["nodes"]))})
                continue
            c["hier_ports"] = ports
            c["hier_child"] = child
            c["hier"] = True
            # 父图的 InstName 必须是 X1；层次块符号没有 Prefix X，不能再把 X 剥掉
            c["ref"] = (c.get("raw_ref") or c["ref"]).replace("§", "")
            c["symbol"] = os.path.splitext(os.path.basename(child))[0]
            # 层次块的 Value 必须留空：LTspice 会把 Value 当成 subckt 参数追加
            # "params: <Value>"，导致 "X§X1 ... params: HIERDIV" 语法错误。
            c["value"] = ""
            c["params"] = []
            path, fresh = _generate_hier_symbol(c["symbol"], ports, outdir,
                                                child_path=child, force=True)
            c["hier_symbol"] = path
            generated.append({"symbol": c["symbol"], "path": path, "pins": ports,
                              "fresh": fresh, "kind": "hierarchy", "child": child})
            hier.append(child)
            continue
        pins, found = load_asy_pins(c["symbol"], None, search)
        subpins = (subckts.get(str(c.get("subckt") or c["symbol"]).lower())
                   or _library_subckt_pins(c.get("subckt") or c["symbol"]))
        if found:
            # 输出目录里的旧通用符号可能来自另一个网表；引脚顺序不一致时备份重生成。
            # 源码/显式目录的符号是用户资产，不覆盖；其不匹配留给布局阶段明确报错。
            if subpins and os.path.dirname(os.path.abspath(found)) == os.path.abspath(outdir):
                order = asy_pin_order(c["symbol"], None, [outdir])
                oldtxt = ""
                try:
                    oldtxt = read_text(found)
                except Exception:
                    pass
                if order and (order != list(subpins) or _asy_has_32_pin_gap(oldtxt)):
                    path, fresh = _generate_generic_symbol(c["symbol"], subpins, outdir)
                    generated.append({"symbol": c["symbol"], "path": path,
                                      "pins": subpins, "fresh": fresh,
                                      "reason": "stale generic symbol replaced"})
            continue
        if not subpins:
            missing.append({"ref": c["ref"], "symbol": c["symbol"],
                            "subckt": c.get("subckt"),
                            "why": "no .asy and no .subckt pin list; put its .asy next to the .asc, pass symbol_dir, or include a .subckt header"})
            continue
        path, fresh = _generate_generic_symbol(c["symbol"], subpins, outdir)
        generated.append({"symbol": c["symbol"], "path": path, "pins": subpins,
                          "fresh": fresh})
    return generated, missing, hier


def pin_map(sym):
    name = sym["sym"]
    table = PIN.get(name)
    if table is None:
        table = official_pins(name)
    if table is None:
        return {}
    out = {}
    for p, (lx, ly) in table.items():
        dx, dy = tf(sym["rot"], lx, ly)
        out[p] = (sym["x"] + dx, sym["y"] + dy)
    return out


def nets_of(wires, flags, syms):
    pts = set()
    for a, b, c, d in wires:
        pts.add((a, b)); pts.add((c, d))
    pins = []
    for s in syms:
        for p, xy in pin_map(s).items():
            pins.append((s["inst"] or s["sym"], p, xy)); pts.add(xy)
    for p, _ in flags:
        pts.add(p)
    par = {}

    def find(x):
        par.setdefault(x, x)
        while par[x] != x:
            par[x] = par[par[x]]; x = par[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[ra] = rb

    for a, b, c, d in wires:
        A, B = (a, b), (c, d)
        union(A, B)
        for q in pts:
            if q == A or q == B:
                continue
            if (a == c == q[0] and min(b, d) <= q[1] <= max(b, d)) or \
               (b == d == q[1] and min(a, c) <= q[0] <= max(a, c)):
                union(q, A)
    lab = {}
    conflict = []
    for p, n in flags:
        r = find(p)
        if r in lab and lab[r] != n:
            conflict.append((lab[r], n))
        lab[r] = n
    idx, name_of = {}, {}

    def net(xy):
        r = find(xy)
        if r in lab:
            return lab[r]
        if r not in idx:
            idx[r] = "N$%02d" % (len(idx) + 1)
        return idx[r]

    table = []
    for inst, pin, xy in pins:
        table.append((inst, pin, net(xy)))
    return table, conflict


# ---------------------------------------------------------------- LTspice runner
def _spice_time(token):
    """Parse an LTspice time token (80m, 500n, 1e-3, 2s) into seconds."""
    m = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-zµ]*)$", token)
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    suffix = m.group(2).lower()
    scale = {
        "": 1.0, "s": 1.0, "sec": 1.0,
        "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9,
        "ps": 1e-12, "fs": 1e-15,
        "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15,
        "k": 1e3, "meg": 1e6, "g": 1e9,
    }.get(suffix)
    if scale is None:
        return None
    return value * scale


def tran_stop_seconds(path_or_text):
    """Return the .tran stop time from an .asc path or its text.

    LTspice accepts ``.tran 0 80m 0 500n`` and ``.tran 80m``. The second
    token is normally Tstop; taking the larger of the first two handles both
    forms and tolerates a leading Tstart of 0.
    """
    if not isinstance(path_or_text, str):
        return None
    if os.path.exists(path_or_text):
        text = read_text(path_or_text)
    else:
        text = path_or_text
    for line in text.splitlines():
        m = re.search(r"!?\.tran\b(.*)$", line, re.I)
        if not m:
            continue
        vals = []
        for tok in m.group(1).split()[:2]:
            v = _spice_time(tok)
            if v is not None:
                vals.append(v)
        if vals:
            return max(vals)
    return None


def _raw_end_time(raw_path, max_points=200000):
    """Last time/sweep point in a .raw, using the tested reader."""
    try:
        r = read_raw_arrays(raw_path, [], max_points=max_points)
        t = r.get("time") or []
        return float(t[-1]) if t else None
    except Exception:
        return None


def _meas_windows(text):
    """Extract .meas FROM/TO windows so a short raw can name missing metrics."""
    out = []
    for line in text.splitlines():
        m = re.search(r"!?\.meas\b.*?\bFROM\s+(\S+)\s+TO\s+(\S+)", line, re.I)
        if not m:
            continue
        a, b = _spice_time(m.group(1)), _spice_time(m.group(2))
        if a is not None and b is not None:
            out.append({"from_s": a, "to_s": b})
    return out


def simulation_integrity(schematic, raw_path=None, raw_end=None, log_text=None):
    """Check that a transient .raw reaches the .tran stop time.

    This is deliberately independent of LTspice's return code: LTspice exits
    0 even when the user presses Stop, leaving a short but perfectly valid
    looking .raw.  A viewer or a "last value" read must never trust that data.
    """
    if os.path.exists(schematic):
        text = read_text(schematic)
    else:
        text = str(schematic)
    expected = tran_stop_seconds(text)
    actual = raw_end
    if actual is None and raw_path:
        actual = _raw_end_time(raw_path)
    if expected is None:
        return {"status": "unknown", "complete": None,
                "expected_stop_s": None, "actual_end_s": actual,
                "log_stopped": bool(log_text and "Simulation stopped by user" in log_text),
                "missing_measures": [], "reason": None}
    tol = max(1e-12, expected * 1e-3)
    complete = actual is not None and actual >= expected - tol
    stopped = bool(log_text and "Simulation stopped by user" in log_text)
    missing = [w for w in _meas_windows(text)
               if actual is not None and w["to_s"] > actual + tol]
    if actual is None:
        status, reason = "missing_raw", "raw not generated"
    elif complete:
        status, reason = "complete", None
    elif stopped:
        status, reason = "truncated", "Simulation stopped by user"
    else:
        status, reason = "truncated", "raw ends before .tran stop"
    return {
        "status": status,
        "complete": bool(complete),
        "expected_stop_s": expected,
        "actual_end_s": actual,
        "tolerance_s": tol,
        "log_stopped": stopped,
        "missing_measures": missing,
        "reason": reason,
    }


def run_ltspice(schematic, timeout=120, ascii_raw=False):
    schematic = os.path.abspath(schematic)
    if not os.path.exists(schematic):
        return {"ok": False, "status": "error", "error": "no such file: " + schematic}
    base = os.path.splitext(schematic)[0]
    backups = {}
    for ext in (".raw", ".log"):
        src = base + ext
        if os.path.exists(src):
            bak = src + ".prev"
            try:
                os.replace(src, bak)
            except OSError as e:
                return {"ok": False, "status": "error",
                        "error": "cannot preserve previous %s: %s" % (ext, e)}
            backups[ext] = bak
    try:
        os.remove(base + ".net")
    except OSError:
        pass

    def restore_previous():
        for ext, bak in backups.items():
            target = base + ext
            if os.path.exists(target):
                try:
                    os.replace(target, target + ".truncated")
                except OSError:
                    pass
            if os.path.exists(bak):
                os.replace(bak, target)

    cmd = [WINE, LTSPICE_EXE, "-b"] + (["-ascii"] if ascii_raw else []) + [win_path(schematic)]
    env = dict(os.environ, WINEPREFIX=WINEPREFIX)
    t0 = time.time()
    try:
        p = subprocess.run(cmd, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        restore_previous()
        return {"ok": False, "status": "timeout",
                "error": "LTspice timed out after %ss; previous .raw/.log restored" % timeout,
                "elapsed_s": round(time.time() - t0, 2)}
    elapsed = round(time.time() - t0, 2)
    out = (p.stdout + p.stderr).decode("utf-8", "ignore").strip()
    log_path = base + ".log"
    raw_path = base + ".raw"
    text = read_text(log_path) if os.path.exists(log_path) else out
    errs = [l for l in text.splitlines()
            if ("error" in l.lower() or "failed" in l.lower())
            and "Newton iteration failed" not in l
            and "Gmin stepping" not in l]
    integrity = simulation_integrity(schematic, raw_path=raw_path, log_text=text)
    bad = integrity.get("status") in ("truncated", "missing_raw")
    run_ok = p.returncode == 0 and not [e for e in errs if "Direct Newton" not in e
                                         and "Gmin stepping" not in e] and not bad
    if not run_ok:
        restore_previous()
        return {
            "ok": False,
            "status": "truncated" if integrity.get("status") == "truncated" else "error",
            "returncode": p.returncode,
            "elapsed_s": elapsed,
            "error": "simulation incomplete: %s" % (integrity.get("reason") or "LTspice failed"),
            "netlist": base + ".net",
            "raw": base + ".raw",
            "raw_truncated": base + ".raw.truncated" if os.path.exists(base + ".raw.truncated") else None,
            "log": log_path,
            "log_truncated": base + ".log.truncated" if os.path.exists(base + ".log.truncated") else None,
            "errors": errs,
            "measures": parse_measures(text),
            "integrity": integrity,
            "log_text": text[-4000:],
        }
    for bak in backups.values():
        try:
            os.remove(bak)
        except OSError:
            pass
    return {"ok": True, "status": "ok", "returncode": p.returncode,
            "elapsed_s": elapsed, "netlist": base + ".net",
            "raw": raw_path, "log": log_path, "errors": errs,
            "measures": parse_measures(text), "integrity": integrity,
            "log_text": text[-4000:]}


def parse_measures(text):
    out = {}
    for ln in text.splitlines():
        m = re.match(r"^(\w+):.*?=\s*([-\d.eE+]+)", ln.strip())
        if m:
            out[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^(\w+):\s+([-\d.eE+]+)\s*$", ln.strip())
        if m:
            out[m.group(1)] = m.group(2)
            continue
        # TRIG/TARG 形式的 .meas 输出是 "t_rise=0.000219 FROM ... TO ..."，没有冒号
        m = re.match(r"^(\w+)=([-\d.eE+]+)", ln.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


# ---------------------------------------------------------------- raw reader
def _raw_header(blob):
    """返回 (header_text, data_offset, is_binary)。这个 macOS/Wine 版的 .raw 头是 UTF-16LE，
    ASCII 版头是纯文本；二进制数据紧跟在 "Binary:" 行之后。

    坑：跳过换行时只能吃掉 \n\0 / \r\0 这一对 UTF-16 字节，不能吃掉裸 0x00 —
    数据区开头就是 float32 的 0.0（4 个 0 字节），按"遇到 0 就跳"会多吃 10 个字节。
    """
    u16_marker = "Binary:".encode("utf-16-le")
    k = blob.find(u16_marker)
    if k >= 0:
        hdr = blob[:k].decode("utf-16-le", "ignore")
        j = k + len(u16_marker)
        while j < len(blob) and blob[j] not in (10, 13):
            j += 1
        for seq in (b"\r\x00", b"\n\x00"):
            if blob[j:j + 2] == seq:
                j += 2
        return hdr, j, True
    k = blob.find(b"Binary:")
    if k >= 0:
        j = blob.find(b"\n", k) + 1
        return blob[:k].decode("utf-8", "ignore"), j, True
    k = blob.find(b"Values:")
    if k >= 0:
        j = blob.find(b"\n", k) + 1
        return blob[:j].decode("utf-8", "ignore"), j, False
    return blob.decode("utf-8", "ignore"), 0, False


def _decode_binary_raw(blob, off, nvar, npts):
    """解析这个 Wine 版 LTspice 的二进制 .raw。

    实测（rc2：7 变量 / 118 点 / 数据区 3776 字节 = 118×32）：
        每条记录 = 8 字节 little-endian double（扫描轴，即第 0 个变量 time）
                 + (nvar-1) 个 4 字节 little-endian float32
    全 double 的布局只在极老版本上出现，这里按文件长度自动择优。
    复数（Flags: complex）暂不支持，直接报错让调用方改用 ascii_raw。
    """
    avail = len(blob) - off
    if not nvar:
        return None, "binary raw: no variable count in header"
    rec = layout = None
    for size, kind in ((8 + 4 * (nvar - 1), "double+float32"), (8 * nvar, "all double")):
        if avail >= size * npts and avail - size * npts < size:
            rec, layout = size, kind
            break
    if rec is None:                       # 头部点数可疑：退化成按长度推点数
        size = 8 + 4 * (nvar - 1)
        npts = avail // size
        rec, layout = size, "double+float32 (npts inferred)"
    if npts <= 0:
        return None, "binary raw: zero points"
    step = max(1, npts // 2000)
    out = []
    idx = 0
    while idx < npts:
        base = off + idx * rec
        if base + rec > len(blob):
            break
        if layout.startswith("all double"):
            vals = list(struct.unpack_from("<%dd" % nvar, blob, base))
        else:
            t = struct.unpack_from("<d", blob, base)[0]
            vals = [t] + list(struct.unpack_from("<%df" % (nvar - 1), blob, base + 8))
        out.append(vals)
        idx += step
    return {"data": out, "layout": layout, "record_bytes": rec, "points": npts}, None


def read_raw(raw_path, signals=None, max_points=200):
    blob = open(raw_path, "rb").read()
    text, off, is_bin = _raw_header(blob)
    if is_bin and "complex" in text.lower():
        return {"error": "这个 .raw 是复数（.ac）二进制格式，暂不支持；"
                         "需要波形时用 ltspice_run 的 ascii_raw=true 重跑。",
                "time_or_sweep": [], "signals": {}}
    nvar = npts = 0
    var_names = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        ln = ln.strip()
        if ln.startswith("No. Variables:"):
            nvar = int(ln.split(":")[1])
        elif ln.startswith("No. Points:"):
            npts = int(ln.split(":")[1])
        elif ln.startswith("Variables:"):
            for k in range(nvar):
                if i + 1 + k < len(lines):
                    parts = lines[i + 1 + k].split()
                    if len(parts) >= 2:
                        var_names.append(parts[1])

    if is_bin:
        res, err = _decode_binary_raw(blob, off, nvar, npts)
        if err:
            return {"error": err, "time_or_sweep": [], "signals": {}}
        data = res["data"][::max(1, len(res["data"]) // max_points or 1)]
        bin_info = {"layout": res["layout"], "record_bytes": res["record_bytes"],
                    "points_total": res["points"]}
    else:
        data = []
        j = off
        row = []
        for ln in blob[off:].decode("utf-8", "ignore").splitlines():
            if not ln.strip():
                continue
            parts = ln.split()
            if len(parts) >= 2 and not ln[:1].isspace():
                row = [float(parts[1])]
            else:
                row.append(float(parts[0]))
            if len(row) == nvar:
                data.append(row); row = []
            if npts and len(data) >= npts:
                break

    sel = signals or ["V(n1)"]
    key = {n.lower(): k for k, n in enumerate(var_names)}
    cols = []
    for sg in sel:
        k = key.get(sg.lower())
        if k is None:
            k = next((v for n, v in key.items() if sg.lower() in n), None)
        cols.append((sg, k))
    out = {"time_or_sweep": [r[0] for r in data], "signals": {},
           "points": len(data), "variables": var_names,
           "raw_format": "binary" if is_bin else "ascii"}
    if is_bin:
        out.update(bin_info)
    for name, k in cols:
        out["signals"][name] = [] if k is None else [r[k] for r in data]
    return out


# ---------------------------------------------------------------- metrics / jobs
try:
    import numpy as _np
except Exception:                                   # pragma: no cover
    _np = None

JOB_DIR = os.path.join(os.path.expanduser("~"), ".ltspice_mcp_jobs")


def read_raw_arrays(raw_path, wanted, max_points=200000):
    """按完整分辨率读取 .raw（read_raw 只抽 2000 点，量指标不够用）。

    返回 {"time": [...], "signals": {name: [...]}, "points": n, "total": N, "stride": k}。
    二进制布局与 read_raw 相同：8 字节 double 扫描轴 + 每变量 4 字节 float32；
    ASCII raw 退回 read_raw 的抽样结果并标 resampled。
    """
    blob = open(raw_path, "rb").read()
    text, off, is_bin = _raw_header(blob)
    if is_bin and "complex" in text.lower():
        return {"error": ".ac 复数二进制 raw 暂不支持，ltspice_metrics 只做时域/直流扫描"}
    nvar = npts = 0
    var_names = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("No. Variables:"):
            nvar = int(s.split(":")[1])
        elif s.startswith("No. Points:"):
            npts = int(s.split(":")[1])
        elif s.startswith("Variables:"):
            for k in range(nvar):
                if i + 1 + k < len(lines):
                    parts = lines[i + 1 + k].split()
                    if len(parts) >= 2:
                        var_names.append(parts[1])
    key = {n.lower(): k for k, n in enumerate(var_names)}
    cols = {}
    for sg in wanted:
        k = key.get(sg.lower())
        if k is None:
            k = next((v for n, v in key.items() if sg.lower() in n), None)
        cols[sg] = k

    if not is_bin:
        d = read_raw(raw_path, wanted, max_points)
        return {"time": d.get("time_or_sweep", []), "signals": d.get("signals", {}),
                "points": d.get("points", 0), "total": d.get("points", 0),
                "stride": 1, "resampled": True}

    avail = len(blob) - off
    rec = layout = None
    for size, kind in ((8 + 4 * (nvar - 1), "double+float32"), (8 * nvar, "all double")):
        if nvar and avail >= size * npts and avail - size * npts < size:
            rec, layout = size, kind
            break
    if rec is None:
        rec, layout = 8 + 4 * (nvar - 1), "double+float32"
        npts = avail // rec if rec else 0
    npts = min(npts, avail // rec) if rec else 0
    stride = max(1, npts // max_points)

    out = {"time": [], "signals": {sg: [] for sg in wanted}, "points": 0,
           "total": npts, "stride": stride, "layout": layout}
    if npts < 2:
        d = read_raw(raw_path, wanted, max_points)
        out.update({"time": d.get("time_or_sweep", []), "signals": d.get("signals", {}),
                    "points": d.get("points", 0), "resampled": True})
        return out

    # Without numpy, read_raw() intentionally downsamples to 2000 points for
    # the metrics path.  The viewer needs the requested budget, so decode the
    # binary records directly with struct and the already-computed stride.
    if _np is None:
        times = []
        traces = {sg: [] for sg in wanted}
        idx = 0
        while idx < npts:
            base = off + idx * rec
            if base + rec > len(blob):
                break
            if layout.startswith("all double"):
                row = struct.unpack_from("<%dd" % nvar, blob, base)
                t = row[0]
                for sg, k in cols.items():
                    traces[sg].append(float(row[k]) if k is not None and k < nvar else 0.0)
            else:
                t = struct.unpack_from("<d", blob, base)[0]
                for sg, k in cols.items():
                    traces[sg].append(
                        float(struct.unpack_from("<f", blob, base + 8 + 4 * (k - 1))[0])
                        if k is not None and k > 0 else 0.0
                    )
            times.append(float(t))
            idx += stride
        out["time"] = times
        out["signals"] = traces
        out["points"] = len(times)
        return out

    if layout == "double+float32":
        dt = _np.dtype([("t", "<f8"), ("v", "<f4", (nvar - 1,))])
        arr = _np.frombuffer(blob, dtype=dt, count=npts, offset=off)
        t = arr["t"][::stride].astype(float)
        for sg, k in cols.items():
            if k is None or k < 1:
                out["signals"][sg] = [0.0] * len(t)
            else:
                out["signals"][sg] = arr["v"][::stride, k - 1].astype(float)
    else:
        dt = _np.dtype([("v", "<f8", (nvar,))])
        arr = _np.frombuffer(blob, dtype=dt, count=npts, offset=off)[::stride]
        t = arr["v"][:, 0].astype(float)
        for sg, k in cols.items():
            out["signals"][sg] = arr["v"][:, k].astype(float) if k is not None else _np.zeros(len(t))
    out["time"] = [float(x) for x in t]
    out["signals"] = {k: [float(x) for x in v] for k, v in out["signals"].items()}
    out["points"] = len(out["time"])
    return out


def _median(numbers):
    v = sorted(numbers)
    n = len(v)
    if not n:
        return 0.0
    return v[n // 2] if n % 2 else 0.5 * (v[n // 2 - 1] + v[n // 2])


def _cross_time(t, v, level, rising=True):
    """首次以指定方向穿过 level 的时刻（线性插值），没穿回 None。"""
    for i in range(1, len(v)):
        a, b = v[i - 1], v[i]
        hit = (a < level <= b) if rising else (a > level >= b)
        if hit:
            if b == a:
                return t[i]
            return t[i - 1] + (level - a) * (t[i] - t[i - 1]) / (b - a)
    return None


def _metrics_one(t, v, band=2.0, low=10.0, high=90.0):
    """一个信号在给定时段内的一套具名指标。"""
    n = len(v)
    if n < 5:
        return {"error": "点数太少（<5），把 t_from/t_to 放宽或调大 max_points"}
    head = max(3, n // 50)
    v0 = _median(v[:head])
    vf = _median(v[-head:])
    mean = sum(v) / n
    mn, mx = min(v), max(v)
    rms = math.sqrt(sum(x * x for x in v) / n)
    out = {"min": mn, "max": mx, "pp": mx - mn, "mean": mean, "rms": rms,
           "first": v0, "final": vf}
    if abs(vf) > 1e-12:
        if vf >= 0:
            out["overshoot_pct"] = (mx - vf) / abs(vf) * 100.0
        else:
            out["overshoot_pct"] = (vf - mn) / abs(vf) * 100.0
        thr = abs(vf) * band / 100.0
        last_bad = None
        for i in range(n):
            if abs(v[i] - vf) > thr:
                last_bad = i
        out["settle_time_s"] = (t[last_bad] - t[0]) if last_bad is not None else 0.0
        out["settled_in_window"] = (last_bad is None) or (last_bad < n - 1)
    swing = vf - v0
    if abs(swing) > 1e-9:
        rising = swing > 0
        lvl_lo = v0 + swing * low / 100.0
        lvl_hi = v0 + swing * high / 100.0
        t_lo = _cross_time(t, v, lvl_lo, rising)
        t_hi = _cross_time(t, v, lvl_hi, rising)
        if t_lo is not None and t_hi is not None:
            out["rise_time_s" if rising else "fall_time_s"] = abs(t_hi - t_lo)
    # 振荡/周期：只看窗口后段（前段是上电过程，容易被误判成低频振荡）
    seg = int(n * 0.75)
    tt, vv = t[seg:], v[seg:]
    if len(vv) > 8:
        m2 = sum(vv) / len(vv)
        crossings = [tt[i] for i in range(1, len(vv)) if vv[i - 1] < m2 <= vv[i]]
        if len(crossings) >= 4:
            per = sorted(crossings[i + 1] - crossings[i] for i in range(len(crossings) - 1))
            p = _median(per)
            lo_p, hi_p = per[len(per) // 10], per[(9 * len(per)) // 10]
            if p > 0 and (hi_p - lo_p) < 0.3 * p:          # 周期要稳定，否则不算振荡
                out["period_s"] = p
                out["freq_hz"] = 1.0 / p
                out["duty_pct"] = sum(1 for x in vv if x > m2) * 100.0 / len(vv)
    return out


def t_metrics(a):
    sigs = a.get("signals") or []
    if not sigs:
        return {"ok": False, "error": "signals 必填，例如 [\"V(+12V)\", \"V(+3.3V)\"]"}
    raw = a.get("raw")
    if not raw:
        sch = a.get("schematic")
        if not sch:
            return {"ok": False, "error": "给 schematic（取同名 .raw）或直接给 raw"}
        raw = os.path.splitext(os.path.abspath(sch))[0] + ".raw"
    if not os.path.exists(raw):
        return {"ok": False, "error": "没有 .raw，先跑 ltspice_run：%s" % raw}
    d = read_raw_arrays(raw, sigs, int(a.get("max_points") or 200000))
    if d.get("error"):
        return {"ok": False, "error": d["error"]}
    t = d["time"]
    t_from, t_to = a.get("t_from"), a.get("t_to")
    if not t:
        return {"ok": False, "error": "空 raw"}
    band = float(a.get("band") or 2.0)
    low = float(a.get("low") or 10.0)
    high = float(a.get("high") or 90.0)
    out = {"ok": True, "raw": raw, "points": d["points"], "total": d.get("total"),
           "stride": d.get("stride"), "resampled": d.get("resampled", False),
           "window": [t_from if t_from is not None else t[0],
                      t_to if t_to is not None else t[-1]], "metrics": {}}
    for name, vals in d["signals"].items():
        if not vals:
            out["metrics"][name] = {"error": "signal not found in .raw"}
            continue
        pairs = [(ti, vi) for ti, vi in zip(t, vals)
                 if (t_from is None or ti >= t_from) and (t_to is None or ti <= t_to)]
        if len(pairs) < 5:
            out["metrics"][name] = {"error": "window 内点数不足"}
            continue
        tw = [p[0] for p in pairs]
        vw = [p[1] for p in pairs]
        m = _metrics_one(tw, vw, band, low, high)
        out["metrics"][name] = {k: (round(v, 6) if isinstance(v, float) else v)
                                for k, v in m.items()}
    return out


# ---- background jobs -------------------------------------------------------
def _job_file(jid, suffix):
    return os.path.join(JOB_DIR, "%s.%s" % (jid, suffix))


def _job_load(jid):
    p = _job_file(jid, "json")
    if not os.path.exists(p):
        return None
    try:
        return json.loads(read_text(p))
    except Exception:
        return None


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def t_job(a):
    action = a.get("action") or "status"
    jid = a.get("job_id")
    if action == "list":
        os.makedirs(JOB_DIR, exist_ok=True)
        rows = []
        for f in sorted(os.listdir(JOB_DIR)):
            if not f.endswith(".json"):
                continue
            rec = _job_load(f[:-5]) or {}
            rc_file = _job_file(f[:-5], "rc")
            done = os.path.exists(rc_file)
            rows.append({"job_id": f[:-5], "schematic": rec.get("schematic"),
                         "started": rec.get("started"), "status": "done" if done else "running"})
        return {"ok": True, "dir": JOB_DIR, "jobs": rows}
    if action != "start" and not jid:
        return {"ok": False, "error": "job_id 必填（start 会在返回里给）"}
    rec = _job_load(jid) if jid else None
    if action == "start":
        sch = a.get("schematic")
        if not sch:
            return {"ok": False, "error": "schematic 必填"}
        sch = os.path.abspath(sch)
        if not os.path.exists(sch):
            return {"ok": False, "error": "no such file: " + sch}
        base = os.path.splitext(sch)[0]
        for ext in (".log", ".raw", ".net"):
            try:
                os.remove(base + ext)
            except OSError:
                pass
        os.makedirs(JOB_DIR, exist_ok=True)
        jid = time.strftime("%Y%m%d-%H%M%S-") + re.sub(r"[^A-Za-z0-9_]+", "_", os.path.basename(base))[:40]
        timeout_s = int(a.get("timeout_s") or 0)
        script = ("WINEPREFIX=%s %s %s -b %s > %s 2>&1; echo $? > %s; echo done >> %s" % (
            shlex.quote(WINEPREFIX), shlex.quote(WINE), shlex.quote(LTSPICE_EXE),
            shlex.quote(win_path(sch)), shlex.quote(_job_file(jid, "out")),
            shlex.quote(_job_file(jid, "rc")), shlex.quote(_job_file(jid, "out"))))
        p = subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        rec = {"job_id": jid, "schematic": sch, "base": base, "pid": p.pid,
               "started": time.time(), "timeout_s": timeout_s}
        with open(_job_file(jid, "json"), "w") as fh:
            fh.write(json.dumps(rec))
        return {"ok": True, "job_id": jid, "pid": p.pid, "dir": JOB_DIR}
    if action == "status":
        if not rec:
            return {"ok": False, "error": "unknown job: " + jid}
        rc_file = _job_file(jid, "rc")
        elapsed = round(time.time() - rec.get("started", 0), 1)
        if os.path.exists(rc_file):
            code = read_text(rc_file).strip()
            return {"ok": int(code or 0) == 0, "job_id": jid, "status": "done",
                    "returncode": int(code or 0), "elapsed_s": elapsed,
                    "raw": rec["base"] + ".raw", "log": rec["base"] + ".log"}
        if _pid_alive(rec.get("pid", 0)):
            return {"ok": True, "job_id": jid, "status": "running", "elapsed_s": elapsed,
                    "pid": rec.get("pid")}
        return {"ok": False, "job_id": jid, "status": "lost",
                "error": "进程已退出但没有 rc 文件，看 %s" % _job_file(jid, "out")}
    if action == "result":
        st = t_job({"action": "status", "job_id": jid})
        if st.get("status") != "done":
            return st
        log_path = rec["base"] + ".log"
        text_log = read_text(log_path) if os.path.exists(log_path) else ""
        bad = ("error", "failed", "undefined", "unknown", "syntax", "missing",
               "can't find", "cannot find", "fatal", "singular")
        errs = [l for l in text_log.splitlines()
                if any(b in l.lower() for b in bad)
                and "Newton iteration failed" not in l and "Gmin stepping" not in l]
        raw_size = os.path.getsize(rec["base"] + ".raw") if os.path.exists(rec["base"] + ".raw") else 0
        return {"ok": st["returncode"] == 0 and not errs, "job_id": jid, "elapsed_s": st["elapsed_s"],
                "measures": parse_measures(text_log), "errors": errs,
                "raw": rec["base"] + ".raw", "raw_mb": round(raw_size / 1e6, 1),
                "log": log_path}
    if action == "cancel":
        if not rec:
            return {"ok": False, "error": "unknown job: " + jid}
        if os.path.exists(_job_file(jid, "rc")):
            return {"ok": True, "job_id": jid, "status": "already done"}
        pid = rec.get("pid")
        try:
            os.killpg(os.getpgid(pid), 15)
            return {"ok": True, "job_id": jid, "status": "cancelled"}
        except Exception as exc:
            return {"ok": False, "error": "kill 失败: %s" % exc}
    return {"ok": False, "error": "unknown action: %s" % action}


# ---------------------------------------------------------------- grid (16 units)
GRID = 16
# LTspice 编辑器把鼠标放置的器件/导线吸附到 16；手工算出来的坐标若不落在 16 的整数倍上，
# 新画的线端点就会差几个单位而"连不上"。符号引脚局部坐标全是 16 的倍数，
# 因此 snap(anchor+off) == snap(anchor)+off，逐个点四舍五入天然保持连通。


def snap_to(v, g=GRID):
    return int(math.floor((v + g / 2.0) / g)) * g


def grid_offenders(wires, flags, syms, g=GRID):
    bad_sym = [(s["inst"] or s["sym"], s["x"], s["y"]) for s in syms
               if s["x"] % g or s["y"] % g]
    bad_wire = [w for w in wires if any(v % g for v in w)]
    bad_flag = [(xy, n) for xy, n in flags if xy[0] % g or xy[1] % g]
    return bad_sym, bad_wire, bad_flag


def snap_asc(src, dst, g=GRID):
    """把 SYMBOL 锚点、WIRE 两端、FLAG 全部吸附到 g 的整数倍。

    FLAG 特殊处理：先在原导线上找它所属的线段，再映射到该线段吸附后的位置，
    避免标签脱线。吸附后长度为零的退化导线段直接丢弃。
    """
    lines = read_text(src).splitlines()
    sym, wire, flag, out = [], [], [], {}
    for i, l in enumerate(lines):
        t = l.split()
        if not t:
            continue
        if t[0] == "SYMBOL":
            sym.append((i, t[1], int(t[2]), int(t[3]), " ".join(t[4:])))
        elif t[0] == "WIRE" and len(t) >= 5:
            wire.append((i, int(t[1]), int(t[2]), int(t[3]), int(t[4])))
        elif t[0] == "FLAG" and len(t) >= 4:
            flag.append((i, int(t[1]), int(t[2]), t[3]))

    seg_new = {i: (snap_to(x1, g), snap_to(y1, g), snap_to(x2, g), snap_to(y2, g))
               for (i, x1, y1, x2, y2) in wire}

    moved_sym = 0
    for (i, kind, x, y, rest) in sym:
        nx, ny = snap_to(x, g), snap_to(y, g)
        if (nx, ny) != (x, y):
            moved_sym += 1
        out[i] = "SYMBOL %s %d %d %s" % (kind, nx, ny, rest)

    moved_wire = dropped = 0
    for (i, x1, y1, x2, y2) in wire:
        a, b, c, d = seg_new[i]
        if (a, b) == (c, d):
            out[i] = None
            dropped += 1
            continue
        if (a, b, c, d) != (x1, y1, x2, y2):
            moved_wire += 1
        out[i] = "WIRE %d %d %d %d" % (a, b, c, d)

    def hosts(px, py):
        for (i, x1, y1, x2, y2) in wire:
            if x1 == x2 == px and min(y1, y2) - 1 <= py <= max(y1, y2) + 1:
                return i
            if y1 == y2 == py and min(x1, x2) - 1 <= px <= max(x1, x2) + 1:
                return i
        return None

    moved_flag = 0
    for (i, fx, fy, name) in flag:
        j = hosts(fx, fy)
        if j is not None and out.get(j) is not None:
            a, b, c, d = seg_new[j]
            if b == d:                       # 水平段
                nx = min(max(snap_to(fx, g), min(a, c)), max(a, c))
                ny = b
            else:                            # 竖直段
                nx = a
                ny = min(max(snap_to(fy, g), min(b, d)), max(b, d))
        else:
            nx, ny = snap_to(fx, g), snap_to(fy, g)
        if (nx, ny) != (fx, fy):
            moved_flag += 1
        out[i] = "FLAG %d %d %s" % (nx, ny, name)

    res = []
    for i, l in enumerate(lines):
        if i in out:
            if out[i] is not None:
                res.append(out[i])
        else:
            res.append(l)
    write_text(dst, "\n".join(res) + "\n", enc=file_encoding(src))
    return {"symbols_moved": moved_sym, "wires_moved": moved_wire,
            "wires_dropped": dropped, "flags_moved": moved_flag,
            "lines_before": len(lines), "lines_after": len(res)}


def flags_on_pins(flags, syms):
    """电源/地标签直接压在引脚上（没有引出线）——用户说"紧贴"的就是这种。"""
    pinmap = {}
    for s in syms:
        for p, xy in pin_map(s).items():
            pinmap.setdefault(xy, "%s.%s" % (s["inst"] or s["sym"], p))
    return [{"flag": n, "at": list(xy), "pin": pinmap[xy]}
            for xy, n in flags if xy in pinmap]


def pins_inside_wires(wires, syms):
    """引脚落在导线中段（不是端点）：导线从引脚正中穿过，视觉上"线贴着器件"。"""
    out = []
    for s in syms:
        for p, xy in pin_map(s).items():
            for (a, b, c, d) in wires:
                if (a, b) == xy or (c, d) == xy:
                    continue
                if a == c == xy[0] and min(b, d) < xy[1] < max(b, d):
                    out.append({"pin": "%s.%s" % (s["inst"] or s["sym"], p),
                                "at": list(xy), "wire": [a, b, c, d]})
                    break
                if b == d == xy[1] and min(a, c) < xy[0] < max(a, c):
                    out.append({"pin": "%s.%s" % (s["inst"] or s["sym"], p),
                                "at": list(xy), "wire": [a, b, c, d]})
                    break
    return out


def orphan_wires(wires, flags, syms):
    pins = set()
    for s in syms:
        pins.update(pin_map(s).values())
    flagpts = {p for p, _ in flags}
    ends = {}
    for w in wires:
        ends.setdefault((w[0], w[1]), []).append(w)
        ends.setdefault((w[2], w[3]), []).append(w)
    out = []
    for w in wires:
        a, b, c, d = w
        good = 0
        for (px, py) in ((a, b), (c, d)):
            if (px, py) in pins or (px, py) in flagpts:
                good += 1
                continue
            if len(ends.get((px, py), [])) > 1:
                good += 1
                continue
            for (x1, y1, x2, y2) in wires:
                if (x1, y1, x2, y2) == (a, b, c, d):
                    continue
                if x1 == x2 == px and min(y1, y2) <= py <= max(y1, y2):
                    good += 1
                    break
                if y1 == y2 == py and min(x1, x2) <= px <= max(x1, x2):
                    good += 1
                    break
        if good < 2:
            out.append(list(w))
    return out


_ASY_GEOM = {}


def load_asy_geom(name, asc_path=None):
    """读 .asy 的绘图图元（LINE/RECTANGLE/CIRCLE/ARC）求局部 bbox，含全部引脚端点。
    near_edge 检查靠它知道"元件在画面上到底占多大一块"。"""
    if name in _ASY_GEOM:
        return _ASY_GEOM[name]
    pins, f = load_asy_pins(name, asc_path)
    if not f:
        _ASY_GEOM[name] = None
        return None
    xs, ys = [], []
    for ln in read_text(f).splitlines():
        t = ln.split()
        if not t or t[0] not in ("LINE", "RECTANGLE", "CIRCLE", "ARC"):
            continue
        nums = []
        for tok in t[1:]:
            try:
                nums.append(float(tok))
            except ValueError:
                continue
        for i in range(0, len(nums) - 1, 2):
            xs.append(nums[i]); ys.append(nums[i + 1])
    for (px, py) in (pins or {}).values():
        xs.append(px); ys.append(py)
    if not xs:
        _ASY_GEOM[name] = None
        return None
    _ASY_GEOM[name] = (min(xs), min(ys), max(xs), max(ys))
    return _ASY_GEOM[name]


def sym_bbox(sym):
    """符号在当前旋转/镜像下的全局绘图 bbox（含引脚）。"""
    lb = load_asy_geom(sym["sym"])
    if lb is None:
        return None
    corners = [(lb[0], lb[1]), (lb[0], lb[3]), (lb[2], lb[1]), (lb[2], lb[3])]
    pts = []
    for lx, ly in corners:
        dx, dy = tf(sym["rot"], lx, ly)
        pts.append((sym["x"] + dx, sym["y"] + dy))
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def near_edge_wires(wires, syms, thresh=16, need=8, with_pins=True):
    """导线"沿元件外沿并排走"的观感问题（借第三方 ltspice-mcp 的 check_near 判据）。

    判据：导线是纯水平/垂直的；它到某个元件绘图 bbox 的左右（或上下）外沿距离
    ≤ thresh，且另一个轴上与 bbox 的重叠 ≥ need —— 就算"贴着走"。
    电气完全合法，纯粹难看。

    误报过滤：引脚本身落在 bbox 边上的短线（长度 ≤ 32 且一端正好是该元件引脚）
    属于符号固有几何（竖放电容顶板、运放输入脚），不报。
    """
    boxes = []
    for s in syms:
        b = sym_bbox(s)
        if b:
            pm = pin_map(s)
            boxes.append((s["inst"] or s["sym"], s["sym"], b, set(pm.values())))
    hits = []
    for w in wires:
        x1, y1, x2, y2 = w
        horiz = y1 == y2
        if not horiz and x1 != x2:
            continue
        for ref, sname, (bx0, by0, bx1, by1), pins in boxes:
            if horiz:
                lo, hi = min(x1, x2), max(x1, x2)
                ov = max(0.0, min(hi, bx1) - max(lo, bx0))
                if ov < need:
                    continue
                side = dist = None
                if by0 - thresh <= y1 <= by0:
                    side, dist = "top", by0 - y1
                elif by1 <= y1 <= by1 + thresh:
                    side, dist = "bottom", y1 - by1
                if side is None or dist <= 0:
                    continue
                stub = (hi - lo) <= 2 * GRID and any(
                    p[1] == y1 and min(lo, hi) <= p[0] <= max(lo, hi) and with_pins
                    for p in pins)
            else:
                lo, hi = min(y1, y2), max(y1, y2)
                ov = max(0.0, min(hi, by1) - max(lo, by0))
                if ov < need:
                    continue
                side = dist = None
                if bx0 - thresh <= x1 <= bx0:
                    side, dist = "left", bx0 - x1
                elif bx1 <= x1 <= bx1 + thresh:
                    side, dist = "right", x1 - bx1
                if side is None or dist <= 0:
                    continue
                stub = (hi - lo) <= 2 * GRID and any(
                    p[0] == x1 and min(lo, hi) <= p[1] <= max(lo, hi) and with_pins
                    for p in pins)
            if stub:
                continue
            hits.append({"ref": ref, "symbol": sname, "side": side,
                         "distance": round(dist, 1), "overlap": round(ov, 1),
                         "wire": [x1, y1, x2, y2],
                         "bbox": [bx0, by0, bx1, by1]})
    hits.sort(key=lambda h: h["distance"])
    return hits


def labels_in_symbols(flags, syms):
    """网络标签落在元件绘图 bbox 内部（不是压在引脚上，而是"塞进元件里"）。"""
    out = []
    for (x, y), n in flags:
        for s in syms:
            b = sym_bbox(s)
            if not b:
                continue
            if b[0] < x < b[2] and b[1] < y < b[3]:
                out.append({"flag": n, "at": [x, y], "inside": s["inst"] or s["sym"],
                            "bbox": list(b)})
                break
    return out


def net_signature(table):
    groups = {}
    for inst, pin, n in table:
        groups.setdefault(n, set()).add(inst + "." + pin)
    return sorted((n, tuple(sorted(v))) for n, v in groups.items()
                  if not n.startswith("N$")), \
           sorted(frozenset(v) for v in groups.values())


# ---------------------------------------------------------------- tools
def t_run(a):
    return run_ltspice(a["schematic"], int(a.get("timeout_s", 120)),
                       bool(a.get("ascii_raw")))


def t_netlist(a):
    r = run_ltspice(a["schematic"], 120) if a.get("force") else {"netlist": os.path.splitext(os.path.abspath(a["schematic"]))[0] + ".net"}
    p = r.get("netlist")
    if not p or not os.path.exists(p):
        r = run_ltspice(a["schematic"], 120)
        p = r.get("netlist")
    return {"netlist_path": p, "netlist": read_text(p) if os.path.exists(p) else ""}


def t_measures(a):
    p = a.get("log") or os.path.splitext(os.path.abspath(a["schematic"]))[0] + ".log"
    if not os.path.exists(p):
        return {"ok": False, "error": "log not found: " + p}
    return {"log": p, "measures": parse_measures(read_text(p))}


def _sheet_net_text(spec, refresh=False, timeout=120):
    """Return (net_text, asc_path, net_path, source, error)."""
    p = os.path.abspath(os.path.expanduser(str(spec)))
    if not os.path.exists(p):
        return None, None, None, None, "no such file: " + p
    ext = os.path.splitext(p)[1].lower()
    if ext in (".net", ".cir", ".spice", ".sp"):
        return read_text(p), None, p, "netlist", None
    if ext != ".asc":
        return None, p, p, None, "sheet must be .asc, .net, .cir or .spice: " + p
    net = os.path.splitext(p)[0] + ".net"
    stale = (not os.path.exists(net)) or os.path.getmtime(net) < os.path.getmtime(p)
    if refresh or stale:
        r = run_ltspice(p, int(timeout))
        if not r.get("ok"):
            return None, p, net, "ltspice", "sheet run failed: %s" % (r.get("error") or r.get("status"))
    if not os.path.exists(net):
        return None, p, net, None, "LTspice did not produce a .net for " + p
    return read_text(net), p, net, "ltspice", None


def _materialize_relative_includes(net_path, sheets):
    """Copy relative .lib/.include files next to the compiled netlist.

    LTspice resolves a bare .lib/.include against the .net directory (and its
    own library path).  When sheets live in different directories, the merged
    netlist must either use an absolute path or carry the dependency with it.
    """
    outdir = os.path.dirname(os.path.abspath(net_path))
    source_dirs = []
    for sheet in sheets.values():
        for key in ("asc", "net"):
            p = sheet.get(key)
            if p:
                d = os.path.dirname(os.path.abspath(p))
                if d not in source_dirs:
                    source_dirs.append(d)
    copied, warnings = [], []
    lines = read_text(net_path).splitlines()
    out_lines = []
    for line in lines:
        st = line.strip()
        if not (st.lower().startswith(".lib") or st.lower().startswith(".include")):
            out_lines.append(line)
            continue
        t = st.split()
        if len(t) < 2:
            out_lines.append(line)
            continue
        raw = t[-1].strip('"\'')
        if os.path.isabs(raw) or re.match(r"^[A-Za-z]:[\\/]", raw):
            out_lines.append(line)
            continue
        found = None
        for d in source_dirs:
            cand = os.path.join(d, raw)
            if os.path.exists(cand):
                found = cand
                break
        if not found:
            # Maybe the dependency already sits next to the output.
            cand = os.path.join(outdir, raw)
            if os.path.exists(cand):
                found = cand
        if not found:
            warnings.append({"code": "include_not_found", "line": st, "why": "relative dependency not found in sheet dirs"})
            out_lines.append(line)
            continue
        dest = os.path.join(outdir, os.path.basename(raw))
        if os.path.exists(dest):
            try:
                same = open(dest, "rb").read() == open(found, "rb").read()
            except OSError:
                same = False
            if not same:
                warnings.append({"code": "include_conflict", "file": os.path.basename(raw),
                                 "sources": [dest, found],
                                 "why": "same include basename has different content; first copy kept"})
            else:
                copied.append(dest)
        else:
            shutil.copy2(found, dest)
            copied.append(dest)
        # Rewrite the directive to the basename so the netlist is relocatable.
        prefix = ".lib" if st.lower().startswith(".lib") else ".include"
        out_lines.append(prefix + " " + os.path.basename(raw))
    text = "\n".join(out_lines) + "\n"
    write_text(net_path, text)
    return sorted(set(copied)), warnings


def t_compile_design(a):
    action = str(a.get("action") or "compile").lower()
    if action == "module":
        mp = a.get("manifest")
        if not mp or not os.path.exists(mp):
            return {"ok": False, "error": "module action needs an existing manifest path"}
        manifest = json.loads(read_text(mp))
        sid = str(a.get("sheet") or "")
        sheet = (manifest.get("sheets") or {}).get(sid)
        if not sheet:
            return {"ok": False, "error": "unknown sheet %r in %s" % (sid, mp)}
        return {"ok": True, "manifest": os.path.abspath(mp), "sheet": sid,
                "devices": sheet.get("devices") or [],
                "nets": sheet.get("nets") or [],
                "signals": sheet.get("signals") or [],
                "ref_map": sheet.get("ref_map") or {},
                "net_map": sheet.get("net_map") or {},
                "elements": sheet.get("elements") or [],
                "note": "view-only: use the same design raw for this sheet; do not run a fragment as a stand-alone design"}
    if action != "compile":
        return {"ok": False, "error": "action must be compile or module"}

    sheets_in = a.get("sheets")
    if not isinstance(sheets_in, dict) or not sheets_in:
        return {"ok": False, "error": "sheets must be an object: sheet id -> .asc or .net path"}
    refresh = bool(a.get("refresh_netlists", False))
    timeout = int(a.get("timeout_s", 120))
    sheets = {}
    errors = []
    for sid, spec in sheets_in.items():
        if not isinstance(spec, str):
            errors.append({"sheet": sid, "code": "bad_sheet_path", "why": "path must be a string"})
            continue
        net_text, asc, net, source, err = _sheet_net_text(spec, refresh, timeout)
        if err:
            errors.append({"sheet": sid, "code": "netlist_unavailable", "why": err})
            continue
        sheets[str(sid)] = {"net_text": net_text, "asc": asc, "net": net,
                            "source": source}
    if errors:
        return {"ok": False, "errors": errors, "sheets": {k: v.get("net") for k, v in sheets.items()}}

    shared = a.get("shared_nets") or ["0"]
    if isinstance(shared, str):
        shared = [shared]
    shared = [str(x) for x in shared]
    owner = a.get("source_owner") or {}
    drops = a.get("drop_sources") or {}
    out = a.get("out")
    if not out:
        first = next(iter(sheets.values()))
        base = os.path.splitext(first.get("asc") or first.get("net"))[0]
        out = base + "_design"
    out = os.path.abspath(os.path.expanduser(str(out)))
    if out.lower().endswith(".net"):
        net_out = out
        manifest_out = os.path.splitext(out)[0] + ".manifest.json"
    else:
        os.makedirs(out, exist_ok=True)
        net_out = os.path.join(out, "design.net")
        manifest_out = os.path.join(out, "manifest.json")

    try:
        result = compile_netlists(sheets, shared_nets=shared, source_owner=owner,
                                  drop_sources=drops,
                                  prefix_refs=str(a.get("prefix_refs") or "auto"),
                                  prefix_nets=str(a.get("prefix_nets") or "always"),
                                  tran=a.get("tran"),
                                  extra_directives=a.get("directives") or [],
                                  title=a.get("title"))
    except Exception as e:
        return {"ok": False, "error": "compile failed: %s: %s" % (type(e).__name__, e)}
    manifest = result["manifest"]
    manifest["netlist_path"] = net_out
    manifest["manifest_path"] = manifest_out
    write_text(net_out, result["netlist"])
    deps, dep_warnings = _materialize_relative_includes(net_out, sheets)
    manifest["dependencies"] = deps
    manifest["warnings"].extend(dep_warnings)
    write_text(manifest_out, json.dumps(manifest, ensure_ascii=False, indent=2) + chr(10))

    run_result = None
    if a.get("run"):
        # run_ltspice deletes <stem>.net before a run because LTspice normally
        # generates it.  Never hand it the compiled design.net directly:
        # copy the deck to a separate .cir stem so the authoritative .net stays.
        run_deck = os.path.join(os.path.dirname(net_out), "compiled_run.cir")
        write_text(run_deck, read_text(net_out))
        run_result = run_ltspice(run_deck, timeout)
        run_info = {k: run_result.get(k) for k in
                    ("ok", "status", "error", "elapsed_s", "raw", "log", "netlist",
                     "integrity", "errors", "measures")}
        if run_result.get("ok"):
            raw = run_result.get("raw")
            try:
                checks = {}
                for net in shared:
                    if net == "0":
                        continue
                    key = "V(%s)" % net
                    w = read_raw(raw, signals=[key], max_points=20000)
                    arr = (w.get("signals") or {}).get(key) or []
                    if arr:
                        checks[key] = {"points": len(arr), "end": arr[-1],
                                       "min": min(arr), "max": max(arr)}
                    else:
                        checks[key] = {"missing": True}
                run_info["shared_checks"] = checks
            except Exception as e:
                run_info["shared_checks_error"] = "%s: %s" % (type(e).__name__, e)
        manifest["run"] = run_info
        write_text(manifest_out, json.dumps(manifest, ensure_ascii=False, indent=2) + chr(10))

    ok = bool(result.get("ok")) and (not a.get("run") or bool(run_result and run_result.get("ok")))
    return {"ok": ok, "action": "compile", "netlist": net_out,
            "manifest": manifest_out, "sheets": {k: {"asc": v.get("asc"), "net": v.get("net"),
                                                       "source": v.get("source")}
                                                  for k, v in sheets.items()},
            "shared_nets": shared, "stats": manifest.get("stats"),
            "errors": result.get("errors", []), "warnings": result.get("warnings", []),
            "run": manifest.get("run")}


def t_components(a):
    wires, flags, syms = parse_asc(a["schematic"])
    table, conflict = nets_of(wires, flags, syms)
    comps = {}
    for s in syms:
        comps.setdefault(s["inst"], s["val"])
    per = {}
    for inst, pin, n in table:
        per.setdefault(inst, {})[pin] = n
    return {"components": [{"ref": k, "value": comps.get(k, ""), "pins": v}
                           for k, v in per.items()],
            "labels": sorted({f[1] for f in flags}),
            "conflicts": conflict}


def t_set_value(a):
    p = os.path.abspath(a["schematic"])
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    ref, val = a["ref"], a["value"]
    lines = read_text(p).splitlines()
    cur = None; changed = None
    for i, ln in enumerate(lines):
        t = ln.split()
        if t[:1] == ["SYMBOL"]:
            cur = None
        elif t[:1] == ["SYMATTR"] and len(t) > 2:
            if t[1] == "InstName" and t[2] == ref:
                cur = i
            elif t[1] == "Value" and cur is not None:
                changed = ln
                lines[i] = "SYMATTR Value " + val
                break
    if changed is None:
        return {"ok": False, "error": "ref %s not found (or has no Value)" % ref}
    shutil.copy2(p, p + ".bak")
    write_text(p, "\n".join(lines) + "\n")
    return {"ok": True, "ref": ref, "old": changed, "new": "SYMATTR Value " + val,
            "backup": p + ".bak"}


def t_waves(a):
    raw = a.get("raw")
    if not raw:
        raw = os.path.splitext(os.path.abspath(a["schematic"]))[0] + ".raw"
    if not os.path.exists(raw):
        return {"ok": False, "error": "raw not found: " + raw}
    return read_raw(raw, a.get("signals"), int(a.get("max_points", 200)))


def _pin_owner_map(syms):
    m = {}
    for s in syms:
        for p, xy in pin_map(s).items():
            m.setdefault(xy, "%s.%s" % (s["inst"] or s["sym"], p))
    return m


def short_stubs(wires, syms, min_len=48):
    """引脚外伸引线不足 48px（官方 Layout Quality Rules 第 2 条）。
    直接对接另一引脚、或存在一条超长引线的，不算违规。"""
    owners = _pin_owner_map(syms)
    out = []
    for xy, name in owners.items():
        segs = [w for w in wires if (w[0], w[1]) == xy or (w[2], w[3]) == xy]
        if not segs:
            continue
        best = 0
        for (a, b, c, d) in segs:
            other = (c, d) if (a, b) == xy else (a, b)
            if other in owners:
                best = max(best, 999)
            else:
                best = max(best, abs(other[0] - xy[0]) + abs(other[1] - xy[1]))
        if best < min_len:
            out.append({"pin": name, "at": list(xy), "stub": best})
    return out


def flags_too_close(flags, syms, net_of=None, min_len=48):
    """FLAG 压得太近：离**它自己这条网络**的引脚不足 48px（官方第 3 条）。"""
    owners = _pin_owner_map(syms)
    net_of = net_of or {}
    out = []
    for (xy, name) in flags:
        nearest, dist = None, None
        for pxy, pn in owners.items():
            if net_of and net_of.get(pn) not in (None, name):
                continue                      # 只管这条网络自己的引脚
            d = abs(pxy[0] - xy[0]) + abs(pxy[1] - xy[1])
            if dist is None or d < dist:
                nearest, dist = pn, d
        if nearest and dist < min_len:
            out.append({"flag": name, "at": list(xy), "pin": nearest, "gap": dist})
    return out


def tight_series_gaps(wires, syms, min_gap=48):
    """两引脚之间只用一段 <48px 的短线相连（官方第 5 条）。"""
    owners = _pin_owner_map(syms)
    out = []
    for (a, b, c, d) in wires:
        n1, n2 = owners.get((a, b)), owners.get((c, d))
        if not n1 or not n2 or n1.split(".")[0] == n2.split(".")[0]:
            continue
        gap = abs(a - c) + abs(b - d)
        if gap < min_gap:
            out.append({"a": n1, "b": n2, "gap": gap})
    return out


def adjacent_pins_close(syms, min_gap=96, cap=12):
    """不同元件的引脚在同一行/列且 <96px（官方第 4 条）。纯提示：正常并联也会命中。"""
    pts = [(s["inst"] or s["sym"], p, xy) for s in syms for p, xy in pin_map(s).items()]
    res = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            (na, pa, va), (nb, pb, vb) = pts[i], pts[j]
            if na == nb:
                continue
            axis = None
            if va[1] == vb[1]:
                axis, gap = "h", abs(va[0] - vb[0])
            elif va[0] == vb[0]:
                axis, gap = "v", abs(va[1] - vb[1])
            if axis and 0 < gap < min_gap:
                res.append({"a": na + "." + pa, "b": nb + "." + pb, "gap": gap, "axis": axis})
    res.sort(key=lambda r: r["gap"])
    return res[:cap]


def _seg_hits_box(x1, y1, x2, y2, box, pad=16):
    """轴对齐线段到符号 bbox（含 pad）是否相交。"""
    bx1, by1, bx2, by2 = box
    if x1 != x2:
        lo, hi = min(x1, x2), max(x1, x2)
        return (by1 - pad <= y1 <= by2 + pad) and not (hi < bx1 - pad or lo > bx2 + pad)
    lo, hi = min(y1, y2), max(y1, y2)
    return (bx1 - pad <= x1 <= bx2 + pad) and not (hi < by1 - pad or lo > by2 + pad)


def t_space_flags(a):
    """把贴得太近的网络标签沿引线推到 min_len，并把那根引线一起拉长。
    只处理「标签所在引线的另一端正好是引脚」的情况；可能碰到符号的、落不到栅格的只报告不改。"""
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    min_len = int(a.get("min_len", 48))
    wires, flags, syms = parse_asc(p)
    owners = _pin_owner_map(syms)
    pinpts = set(owners)
    boxes = []
    for s in syms:
        b = sym_bbox(s)
        if b:
            boxes.append((s["inst"] or s["sym"], b))
    lines = read_text(p).splitlines()
    widx = [i for i, l in enumerate(lines) if l.split() and l.split()[0] == "WIRE"]
    fidx = [i for i, l in enumerate(lines) if l.split() and l.split()[0] == "FLAG"]
    edits, moved, skipped = {}, [], []
    for k, (xy, name) in enumerate(flags):
        segs = [j for j, w in enumerate(wires) if (w[0], w[1]) == xy or (w[2], w[3]) == xy]
        if len(segs) != 1:
            skipped.append({"flag": name, "at": list(xy), "why": "引线不唯一"})
            continue
        j = segs[0]
        w = wires[j]
        other = (w[2], w[3]) if (w[0], w[1]) == xy else (w[0], w[1])
        if other not in pinpts:
            skipped.append({"flag": name, "at": list(xy), "why": "引线另一端不是引脚"})
            continue
        gap = abs(other[0] - xy[0]) + abs(other[1] - xy[1])
        if gap >= min_len:
            continue
        if other[0] == xy[0]:
            nx, ny = other[0], other[1] + (min_len if xy[1] > other[1] else -min_len)
        else:
            nx, ny = other[0] + (min_len if xy[0] > other[0] else -min_len), other[1]
        if not _on_grid(nx, ny):
            skipped.append({"flag": name, "at": list(xy), "why": "落点不在栅格"})
            continue
        if (nx, ny) in pinpts:
            skipped.append({"flag": name, "at": list(xy), "why": "落点压在别的引脚"})
            continue
        owner_ref = owners[other].split(".")[0]
        if any(_seg_hits_box(other[0], other[1], nx, ny, b) for r, b in boxes if r != owner_ref):
            skipped.append({"flag": name, "at": list(xy), "why": "拉长后会贴到符号"})
            continue
        nw = (nx, ny, w[2], w[3]) if (w[0], w[1]) == xy else (w[0], w[1], nx, ny)
        edits[widx[j]] = "WIRE %d %d %d %d" % nw
        edits[fidx[k]] = "FLAG %d %d %s" % (nx, ny, name)
        moved.append({"flag": name, "from": list(xy), "to": [nx, ny], "was": gap})

    if not moved:
        return {"ok": True, "moved": 0, "skipped": skipped}

    bak = p + ".bak"
    write_text(bak, read_text(p), enc=file_encoding(p))
    out = [edits.get(i, l) for i, l in enumerate(lines)]
    write_text(p, "\n".join(out) + "\n", enc=file_encoding(p))
    before = {n for (_, _, n) in nets_of(wires, flags, syms)[0]}
    w2, f2, s2 = parse_asc(p)
    after = {n for (_, _, n) in nets_of(w2, f2, s2)[0]}
    chk = t_check({"schematic": p})
    if before != after or chk["near_edge_wires"] or chk["pins_inside_wire"]:
        write_text(p, read_text(bak), enc=file_encoding(p))
        return {"ok": False, "error": "连通性或版式被破坏，已回滚", "moved": 0, "skipped": skipped}
    return {"ok": True, "moved": len(moved), "changes": moved, "skipped": skipped,
            "backup": bak, "spacing_ok": chk.get("spacing_ok")}


def t_check(a):
    allow = a.get("allow_single") or []
    wires, flags, syms = parse_asc(a["schematic"])
    table, conflict = nets_of(wires, flags, syms)
    per = {}
    for inst, pin, n in table:
        per.setdefault(n, []).append(inst + "." + pin)
    # 单脚网：有自己名字的（如 DIM+ / ADC1）当"对外端子"，只有自动名(N$) 的才算真悬空
    floating = {n: v for n, v in per.items() if len(v) == 1}
    allowed = set(allow) | {n for n in floating if not n.startswith("N$")}
    stubs = {n: v for n, v in floating.items() if n in allowed}
    floating = {n: v for n, v in floating.items() if n not in allowed}
    unnamed = sum(1 for n in per if n.startswith("N$"))
    bad_sym, bad_wire, bad_flag = grid_offenders(wires, flags, syms)
    off = {"symbols": len(bad_sym), "wires": len(bad_wire), "flags": len(bad_flag)}
    orphans = orphan_wires(wires, flags, syms)
    on_pins = flags_on_pins(flags, syms)
    inside = pins_inside_wires(wires, syms)
    near = near_edge_wires(wires, syms, float(a.get("near_thresh", GRID)), 8)
    labels_in = labels_in_symbols(flags, syms)
    stubs = short_stubs(wires, syms, float(a.get("stub_min", 48)))
    net_of = {inst + "." + pin: n for (inst, pin, n) in table}
    flaggap = flags_too_close(flags, syms, net_of, float(a.get("stub_min", 48)))
    gaps = tight_series_gaps(wires, syms, float(a.get("stub_min", 48)))
    crowded = adjacent_pins_close(syms, float(a.get("adjacent_min", 96)))
    layout_ok = not near and not labels_in
    spacing_ok = not stubs and not flaggap and not gaps
    return {"ok": (not floating and not conflict and not any(off.values())
                   and not orphans and not inside
                   and (layout_ok or not a.get("strict_layout"))
                   and (spacing_ok or not a.get("strict_layout"))),
            "orphan_wires": orphans,
            "flags_without_lead": on_pins,
            "pins_inside_wire": inside,
            # 下面两条是纯版式（电气不受影响），默认不计入 ok；要卡死时传 strict_layout=true
            "near_edge_wires": near,
            "labels_inside_symbol": labels_in,
            "layout_ok": layout_ok,
            "spacing_ok": spacing_ok,
            "short_stubs": stubs[:12],
            "flags_too_close": flaggap[:12],
            "tight_series_gaps": gaps[:12],
            "crowded_pins": crowded,
            "grid": GRID, "off_grid": off,
            "off_grid_samples": {"symbols": bad_sym[:6], "wires": bad_wire[:6],
                                 "flags": bad_flag[:6]},
            "nets": len(per), "allowed_stubs": stubs,
            "labels": sorted({f[1] for f in flags}),
            "single_pin_nets": floating, "conflicting_labels": conflict,
            "auto_named_nets": unnamed}


def t_snap_grid(a):
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    g = int(a.get("grid", GRID))
    wires, flags, syms = parse_asc(p)
    before_lab, before_part = net_signature(nets_of(wires, flags, syms)[0])
    bad_sym, bad_wire, bad_flag = grid_offenders(wires, flags, syms, g)
    if not (bad_sym or bad_wire or bad_flag):
        return {"ok": True, "changed": False, "grid": g,
                "note": "already on grid"}
    if a.get("dry_run"):
        return {"ok": True, "changed": False, "dry_run": True, "grid": g,
                "would_move": {"symbols": len(bad_sym), "wires": len(bad_wire),
                               "flags": len(bad_flag)}}
    tmp = p + ".snapping"
    stats = snap_asc(p, tmp, g)
    try:
        w2, f2, s2 = parse_asc(tmp)
        after_lab, after_part = net_signature(nets_of(w2, f2, s2)[0])
    except Exception as e:
        os.remove(tmp)
        return {"ok": False, "error": "snap produced an unparsable file: %s" % e}
    if after_lab != before_lab or after_part != before_part:
        os.remove(tmp)
        return {"ok": False, "rolled_back": True,
                "error": "connectivity would change; file left untouched",
                "labels_before": before_lab, "labels_after": after_lab}
    shutil.copy2(p, p + ".bak")
    os.replace(tmp, p)
    return {"ok": True, "changed": True, "grid": g, "backup": p + ".bak",
            "moved": {"symbols": stats["symbols_moved"],
                      "wires": stats["wires_moved"], "flags": stats["flags_moved"],
                      "wires_dropped": stats["wires_dropped"]},
            "connectivity": "unchanged (%d nets)" % len(before_part)}


# ---------------------------------------------------------------- write tools
def _file_sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _lock_error(path, expect):
    """乐观锁：调用方带上自己读到的那一版 sha256，文件在 GUI 里被改过就拒绝写。"""
    if not expect:
        return None
    cur = _file_sha(path)
    if str(expect).strip().lower() != cur:
        return {"ok": False, "error": "file changed on disk since it was read (sha256 mismatch)",
                "expected_sha256": str(expect), "current_sha256": cur,
                "hint": "re-read the schematic/check it, then retry with current_sha256"}
    return None


def _global_to_local(gx, gy, rot):
    """WINDOW 的坐标是符号局部坐标系。这里把"希望文字出现在 anchor 的全局偏移 (gx,gy)"
    换算回局部（y 轴向下为正，与 .asc 一致），四种旋转 + 镜像都覆盖。

    这是从第三方 ltspice-mcp 的 layout_windows.py 学来的一招：直接写全局坐标，
    旋转过的元件文字就会跑到莫名其妙的位置。
    """
    r = (rot or "R0").upper()
    mirror = r.startswith("M")
    deg = r.lstrip("RM") or "0"
    if deg == "0":
        lx, ly = gx, gy
    elif deg == "90":
        lx, ly = gy, -gx
    elif deg == "180":
        lx, ly = -gx, -gy
    elif deg == "270":
        lx, ly = -gy, gx
    else:
        raise ValueError("unsupported rotation " + r)
    if mirror:
        lx = -lx
    return int(round(lx)), int(round(ly))


# LTspice 自己（Ctrl+R 旋转后/放置元件时）写出来的 WINDOW 就是这套数：
#   横向元件：ref -> "32 56 VTop"；value -> "0 56 VBottom"
#   竖直元件：见下面 bbox 逻辑
# 抄它的规范值，比按几何猜坐标可靠得多。
CANON_H_REF = (32, 56)
CANON_H_VAL = (0, 56)

# ---------------------------------------------------------------------------
# 原生 WINDOW 表：从 LTspice 官方示例库 4262 个 .asc 里统计出来的众数值
# （_build/mine_asc.py，样本见括号内计数）。这是"作者本人怎么画"的分布，
# 直接照抄比任何几何推导都可靠。
#   键 = (符号名, 朝向)；值 = (ref(0) 的 WINDOW 参数, val(3) 的参数)
#   WINDOW 参数 = (lx, ly, 对齐, 字号)
#   没列出来的朝向 = 不写 WINDOW（LTspice 默认位置就是紧贴的）
# ---------------------------------------------------------------------------
NATIVE_WINDOW = {
    # 电阻：R0 有 11022 个实例，只有 1.8% 显式写 → 默认即可
    ("res", "90"):  ((0, 56, "VBottom", 2), (32, 56, "VTop", 2)),   # n=4855 全写
    ("res", "270"): ((32, 56, "VTop", 2), (0, 56, "VBottom", 2)),   # n=1144 全写
    ("res", "m180"): ((36, 76, "Left", 2), (36, 40, "Left", 2)),    # n=521 全写
    ("res", "180"): ((-36, 76, "Right", 2), (-36, 40, "Right", 2)),  # 镜像对称推定
    # 电容
    ("cap", "90"):  ((0, 32, "VBottom", 2), (32, 32, "VTop", 2)),   # n=2648 全写
    ("cap", "270"): ((32, 32, "VTop", 2), (0, 32, "VBottom", 2)),   # n=554 全写
    ("cap", "m180"): ((24, 56, "Left", 2), (24, 8, "Left", 2)),     # n=350 全写
    ("cap", "180"): ((-24, 56, "Right", 2), (-24, 8, "Right", 2)),
    # 电感（作者给 value 用的是 lx=5，不是 0）
    ("ind", "270"): ((32, 56, "VTop", 2), (5, 56, "VBottom", 2)),   # n=1599 全写
    ("ind", "90"):  ((5, 56, "VBottom", 2), (32, 56, "VTop", 2)),
    # 二极管族
    # 竖放朝下（R0）：默认文字贴在线上，语料里显式写 36/16 + 23/61 把它压到右侧
    ("diode", "0"):      ((36, 16, "Left", 2), (23, 61, "Left", 2)),
    ("schottky", "0"):   ((34, 16, "Left", 2), (32, 63, "Left", 2)),
    ("diode", "90"):    ((0, 32, "VBottom", 2), (32, 32, "VTop", 2)),
    ("diode", "270"):   ((32, 32, "VTop", 2), (0, 32, "VBottom", 2)),
    ("diode", "m180"):  ((24, 72, "Left", 2), (24, 0, "Left", 2)),
    ("schottky", "90"): ((0, 32, "VBottom", 2), (32, 32, "VTop", 2)),
    ("schottky", "270"): ((32, 32, "VTop", 2), (0, 32, "VBottom", 2)),
    ("schottky", "m180"): ((24, 72, "Left", 2), (24, 0, "Left", 2)),
    # 竖放但"朝上"（R180，阴极在上）：默认文字在**左**，实测要用 -24 + Right 才推到右边
    ("diode", "180"):   ((-24, 72, "Right", 2), (-24, 0, "Right", 2)),
    ("zener", "180"):   ((-24, 72, "Right", 2), (-24, 0, "Right", 2)),
    ("schottky", "180"): ((-24, 72, "Right", 2), (-24, 0, "Right", 2)),
    ("zener", "90"):    ((0, 32, "VBottom", 2), (32, 32, "VTop", 2)),
    ("zener", "270"):   ((32, 32, "VTop", 2), (0, 32, "VBottom", 2)),
    # 电压源：ref 用负 lx（贴到符号另一侧）
    ("voltage", "90"):  ((-32, 56, "VBottom", 2), (32, 56, "VTop", 2)),   # n=1135
    ("voltage", "270"): ((32, 56, "VTop", 2), (-32, 56, "VBottom", 2)),   # n=196
    ("voltage", "m180"): ((24, 96, "Left", 2), (24, 16, "Left", 2)),      # n=139
}


def _native_key(sym_name, rot):
    """把 (符号名, 朝向) 归一到 NATIVE_WINDOW 的键。"""
    name = (sym_name or "").lower()
    r = (rot or "R0").upper()
    if r in ("M0", "M180"):
        return (name, "m180" if r == "M180" else "m0")
    deg = r.lstrip("R") or "0"
    return (name, deg)


def _sym_name(sym):
    """取符号名：兼容 {"symbol":...} / {"name":...} / {"sym":...}。"""
    if not isinstance(sym, dict):
        return ""
    for k in ("symbol", "name", "sym"):
        v = sym.get(k)
        if v:
            return str(v)
    return ""


def _window_lines(rot, ref_at=None, val_at=None, align="Left", size=2, sym=None):
    """写 ref/value 的 WINDOW。

    LTspice 的规矩：横向摆放的元件（R90/R270/M90/M270）如果沿用 Left 对齐，
    文字会跟着元件一起转 90°（竖排、看着像倒的）。实测只有把对齐换成
    VTop（ref）/ VBottom（value），横向元件的文字才是正的、且自动分居上下两侧。
    竖直元件（R0/R180/M0/M180）仍用 Left，横排才正常。
    """
    key = _native_key(_sym_name(sym), rot)
    entry = NATIVE_WINDOW.get(key)
    if not entry:
        # 竖直件、或语料里没统计到的符号：不写 WINDOW，交给 LTspice 默认紧贴
        return []
    out = []
    for idx, spec in ((0, entry[0]), (3, entry[1])):
        lx, ly, a, sz = spec
        out.append("WINDOW %d %d %d %s %d" % (idx, int(lx), int(ly), a, int(sz)))
    return out


def auto_text_offsets(sym, flags, gap=32, neighbors=None):
    """给一个元件挑 ref/value 文字位置（全局偏移，相对 anchor）。

    规则：
      * 横向元件（R90/R270）：交给 VTop/VBottom，ref 自动在上、value 自动在下，
        这里只给一个很小的水平偏置；
      * 竖直元件：ref/value 放同一侧、上下错开 40，并比较左右两侧的拥挤程度
        （附近有没有别的元件、有没有网络标签）选空的一侧。
    """
    b = sym_bbox(sym)
    if not b:
        return {}
    rot = (sym.get("rot") or "R0").upper()
    if "90" in rot or "270" in rot:
        return {"ref": [8, -8], "value": [8, 24]}
    cy = (b[1] + b[3]) / 2.0
    cands = {"left": (b[0] - gap - sym["x"], cy - sym["y"]),
             "right": (b[2] + gap - sym["x"], cy - sym["y"])}

    def score(side):
        gx, gy = cands[side][0] + sym["x"], cands[side][1] + sym["y"]
        s = 0
        for pt, _nm in flags:
            fx, fy = pt[0], pt[1]
            if abs(fx - gx) < 64 and abs(fy - gy) < 48:
                s += 3
        if neighbors:
            for nb in neighbors:
                if nb.get("inst") == sym.get("inst"):
                    continue
                bb = sym_bbox(nb)
                if not bb:
                    continue
                if bb[0] < gx + 72 and bb[2] > gx - 72 and bb[1] < gy + 40 and bb[3] > gy - 40:
                    s += 5
        return s

    side = "left" if score("left") <= score("right") else "right"
    x = cands[side][0]
    y = cands[side][1]
    return {"ref": [int(round(x)), int(round(y - 20))],
            "value": [int(round(x)), int(round(y + 20))]}


def t_text_layout(a):
    """重排元件的 ref/value 文字：按全局坐标写 WINDOW，旋转元件也不会竖排错位。"""
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    align = a.get("align") or "Left"
    size = int(a.get("size", 2))
    refs = a.get("refs") or None
    plan = a.get("plan") or {}
    val_at = a.get("value_at")
    ref_at = a.get("ref_at")
    if not (plan or val_at or ref_at):
        mode = "auto"
    else:
        mode = "explicit"

    wires, flags, syms = parse_asc(p)
    offs = {}
    strip = set()
    for s in syms:
        ref = s["inst"] or s["sym"]
        if refs and ref not in refs:
            continue
        if ref in plan:
            item = plan[ref]
            if item.get("default"):
                offs[ref] = (None, None)
                strip.add(ref)
            else:
                offs[ref] = (item.get("ref"), item.get("value"))
        elif mode == "auto":
            au = auto_text_offsets(s, flags, neighbors=syms)
            offs[ref] = (au.get("ref"), au.get("value"))
        else:
            va = [int(val_at["dx"]), int(val_at["dy"])] if val_at else None
            ra = [int(ref_at["dx"]), int(ref_at["dy"])] if ref_at else None
            offs[ref] = (ra, va)

    lines = read_text(p).splitlines()
    out, changed, i = [], [], 0
    while i < len(lines):
        t = lines[i].split()
        if t and t[0] == "SYMBOL":
            block, j = [lines[i]], i + 1
            while j < len(lines) and lines[j].lstrip().startswith(("SYMATTR", "WINDOW")):
                block.append(lines[j]); j += 1
            rot = t[4] if len(t) > 4 else "R0"
            ref = ""
            for b_ in block:
                bt = b_.split()
                if len(bt) >= 3 and bt[0] == "SYMATTR" and bt[1] == "InstName":
                    ref = bt[2]
            if ref in offs:
                ra, va = offs[ref]
                body = [b_ for b_ in block if not b_.startswith("WINDOW ")]
                sdict = {"symbol": t[1], "x": int(t[2]), "y": int(t[3]), "rot": rot}
                win = _window_lines(rot, ra, va, align, size, sdict)
                if win or ref in strip:
                    changed.append({"ref": ref, "rot": rot, "window": win})
                    block = body + win
            out.extend(block); i = j; continue
        out.append(lines[i]); i += 1
    if not changed:
        return {"ok": True, "changed": 0, "note": "no matching symbols"}
    shutil.copy2(p, p + ".bak")
    write_text(p, "\n".join(out) + "\n", enc=file_encoding(p))
    return {"ok": True, "changed": len(changed), "backup": p + ".bak",
            "items": changed[:20], "sha256": _file_sha(p),
            "check": _shrink(t_check({"schematic": p}))}


def _append_lines(path, lines):
    txt = read_text(path)
    if not txt.endswith("\n"):
        txt += "\n"
    write_text(path, txt + "\n".join(lines) + "\n")


def _on_grid(*vals):
    return all(int(v) % GRID == 0 for v in vals)


_NETLIST_ELEM = set("RCLVIDQMJBEFGHKSTWXZOAU")

def _looks_like_netlist_line(t):
    """判断一行文本是否是合法的网表元件语句（如 'V2 SIGNAL 0 PULSE(...)'）。"""
    if not t or "\n" in t or t.startswith(("*", ".")):
        return False
    tok = t.split()
    if len(tok) < 3:
        return False
    head = tok[0]
    if head[0].upper() not in _NETLIST_ELEM:
        return False
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9_§]*$", head))


def _symbol_block(name, ref, value, x, y, rot, windows=None, spice_line=None):
    out = ["SYMBOL %s %d %d %s" % (name, x, y, rot)]
    if ref:
        out.append("SYMATTR InstName %s" % ref)
    if value not in (None, ""):
        out.append("SYMATTR Value %s" % value)
    if spice_line:
        out.append("SYMATTR SpiceLine %s" % " ".join(spice_line))
    if windows:
        out.extend(windows)
    return out


def _get_pins(name, path, extra_dirs=None):
    if name in PIN:
        return PIN[name]
    pins, f = load_asy_pins(name, path, extra_dirs)
    if pins:
        PIN[name] = pins
        return pins
    return official_pins(name)


def _shrink(chk):
    return {"ok": chk["ok"],
            "pins_inside_wire": chk["pins_inside_wire"],
            "flags_without_lead": chk["flags_without_lead"],
            "orphan_wires": chk["orphan_wires"],
            "single_pin_nets": chk["single_pin_nets"],
            "off_grid": chk["off_grid"],
            "layout_ok": chk["layout_ok"],
            "near_edge_wires": chk["near_edge_wires"][:8],
            "labels_inside_symbol": chk["labels_inside_symbol"],
            "spacing_ok": chk.get("spacing_ok"),
            "short_stubs": chk.get("short_stubs", [])[:8],
            "flags_too_close": chk.get("flags_too_close", [])[:8],
            "tight_series_gaps": chk.get("tight_series_gaps", [])[:8]}


def t_add_symbol(a):
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    name = a["symbol"]
    ref = a.get("ref") or ""
    value = a.get("value")
    x, y = int(a["x"]), int(a["y"])
    rot = (a.get("rot") or "R0").upper()
    pins = _get_pins(name, p)
    if not pins:
        return {"ok": False,
                "error": "unknown symbol %r: no built-in PIN table and no %s.asy found "
                         "(put the .asy next to the schematic or in LTspice lib/sym)" % (name, name)}
    if ref and any(s["inst"] == ref for s in parse_asc(p)[2]):
        return {"ok": False, "error": "ref %s already exists in the schematic" % ref}
    if not _on_grid(x, y):
        return {"ok": False, "error": "anchor (%d,%d) is not on the %d grid" % (x, y, GRID)}
    sym = {"sym": name, "x": x, "y": y, "rot": rot, "inst": ref, "val": value or ""}
    off = {k: list(v) for k, v in pin_map(sym).items() if not _on_grid(*v)}
    if off:
        return {"ok": False, "error": "pins would land off-grid at this anchor", "pins": off}
    text = a.get("text") or {}
    windows = _window_lines(rot,
                            text.get("ref"), text.get("value"),
                            text.get("align", "Left"), text.get("size", 2),
                            sym) if text else []
    block = _symbol_block(name, ref, value, x, y, rot, windows)
    shutil.copy2(p, p + ".bak")
    _append_lines(p, block)
    return {"ok": True, "written": block, "pins": {k: list(v) for k, v in pin_map(sym).items()},
            "backup": p + ".bak", "sha256": _file_sha(p),
            "check": _shrink(t_check({"schematic": p}))}


def t_add_wire(a):
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    x1, y1, x2, y2 = (int(a["x1"]), int(a["y1"]), int(a["x2"]), int(a["y2"]))
    if (x1, y1) == (x2, y2):
        return {"ok": False, "error": "wire has zero length"}
    if x1 != x2 and y1 != y2:
        return {"ok": False, "error": "only axis-aligned wires are supported; "
                                     "LTspice draws diagonal wires but they never connect to pins"}
    if not _on_grid(x1, y1, x2, y2):
        return {"ok": False, "error": "endpoints (%d,%d)-(%d,%d) not on the %d grid"
                                     % (x1, y1, x2, y2, GRID)}
    shutil.copy2(p, p + ".bak")
    _append_lines(p, ["WIRE %d %d %d %d" % (x1, y1, x2, y2)])
    chk = t_check({"schematic": p})
    if chk["pins_inside_wire"]:
        shutil.copy2(p + ".bak", p)
        return {"ok": False, "rolled_back": True,
                "error": "this wire would pass through a pin instead of ending on it",
                "pins_inside_wire": chk["pins_inside_wire"]}
    return {"ok": True, "written": [x1, y1, x2, y2], "backup": p + ".bak", "check": _shrink(chk)}


def t_add_flag(a):
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    name = a["name"]
    x, y = int(a["x"]), int(a["y"])
    if not _on_grid(x, y):
        return {"ok": False, "error": "flag point (%d,%d) is not on the %d grid" % (x, y, GRID)}
    wires, flags, syms = parse_asc(p)
    pins = {}
    for s in syms:
        for k, xy in pin_map(s).items():
            pins.setdefault(xy, "%s.%s" % (s["inst"] or s["sym"], k))
    if (x, y) in pins:
        return {"ok": False, "error": "that point is pin %s; a power/ground label must sit at the end "
                                     "of a lead, not on the pin itself" % pins[(x, y)],
                "hint": "put the flag %d units away and draw a WIRE from the pin to it" % (GRID * 2)}
    shutil.copy2(p, p + ".bak")
    _append_lines(p, ["FLAG %d %d %s" % (x, y, name)])
    return {"ok": True, "written": ["FLAG", x, y, name], "backup": p + ".bak",
            "check": _shrink(t_check({"schematic": p}))}


def _strip_symbol(lines, ref):
    out, i, removed = [], 0, 0
    while i < len(lines):
        t = lines[i].split()
        if t and t[0] == "SYMBOL":
            block, j = [lines[i]], i + 1
            while j < len(lines) and lines[j].lstrip().startswith(("SYMATTR", "WINDOW")):
                block.append(lines[j]); j += 1
            inst = ""
            for b in block:
                bt = b.split()
                if len(bt) >= 3 and bt[0] == "SYMATTR" and bt[1] == "InstName":
                    inst = bt[2]
            if inst == ref:
                removed += 1; i = j; continue
            out.extend(block); i = j; continue
        out.append(lines[i]); i += 1
    return out, removed


def t_delete(a):
    p = os.path.abspath(a["schematic"])
    if not os.path.exists(p):
        return {"ok": False, "error": "no such file: " + p}
    err = _lock_error(p, a.get("expect_sha256"))
    if err:
        return err
    refs = a.get("refs") or ([a["ref"]] if a.get("ref") else [])
    if not refs:
        return {"ok": False, "error": "give ref or refs"}
    shutil.copy2(p, p + ".bak")
    lines = read_text(p).splitlines()
    total = 0
    for r in refs:
        lines, n = _strip_symbol(lines, r)
        total += n
    write_text(p, "\n".join(lines) + "\n")
    dropped = []
    if a.get("drop_orphan_wires", True):
        for _ in range(3):
            wires, flags, syms2 = parse_asc(p)
            orph = orphan_wires(wires, flags, syms2)
            if not orph:
                break
            keep = [l for l in read_text(p).splitlines()
                    if not (l.split()[:5] and l.split()[0] == "WIRE"
                            and [int(v) for v in l.split()[1:5]] in orph)]
            dropped.extend(orph)
            write_text(p, "\n".join(keep) + "\n")
    return {"ok": total > 0, "removed_symbols": total, "refs": refs,
            "dropped_orphan_wires": dropped, "backup": p + ".bak",
            "check": _shrink(t_check({"schematic": p}))}

def t_build(a):
    """从一份器件+网表清单直接生成 .asc：16 栅格、轴线、标签不压引脚、
    导线不许穿过引脚；写完立刻自查，可选跑一次 LTspice 出网表。"""
    out = os.path.abspath(a["out"])
    spec = a.get("spec") or {}
    sheet = spec.get("sheet") or [2544, 1500]
    sw, sh = int(sheet[0]), int(sheet[1])
    if not _on_grid(sw, sh):
        return {"ok": False, "error": "sheet size must be a multiple of %d" % GRID}
    syms = spec.get("symbols") or []
    wires = spec.get("wires") or []
    flags = spec.get("flags") or []
    texts = spec.get("texts") or []
    directives = spec.get("directives") or []

    problems = []
    refs = set()
    for s in syms:
        name = s.get("symbol")
        if not name:
            problems.append({"symbol": s, "why": "missing 'symbol'"})
            continue
        if not _get_pins(name, out):
            problems.append({"symbol": name, "why": "no PIN table / .asy found"})
            continue
        r = s.get("ref") or ""
        if r:
            if r in refs:
                problems.append({"ref": r, "why": "duplicate ref"})
            refs.add(r)
        if not _on_grid(int(s.get("x", 0)), int(s.get("y", 0))):
            problems.append({"ref": r or name, "why": "anchor off grid"})
            continue
        probe = {"sym": name, "x": int(s["x"]), "y": int(s["y"]),
                 "rot": (s.get("rot") or "R0").upper(), "inst": r, "val": ""}
        bad = {k: list(v) for k, v in pin_map(probe).items() if not _on_grid(*v)}
        if bad:
            problems.append({"ref": r or name, "why": "pins off grid", "pins": bad})
    for w in wires:
        if len(w) != 4:
            problems.append({"wire": w, "why": "need [x1,y1,x2,y2]"})
            continue
        x1, y1, x2, y2 = (int(v) for v in w)
        if x1 != x2 and y1 != y2:
            problems.append({"wire": w, "why": "diagonal wire"})
        if not _on_grid(x1, y1, x2, y2):
            problems.append({"wire": w, "why": "off grid"})
    for f in flags:
        if not f.get("name"):
            problems.append({"flag": f, "why": "missing 'name'"})
        elif not _on_grid(int(f.get("x", 0)), int(f.get("y", 0))):
            problems.append({"flag": f["name"], "why": "off grid"})
    for dtxt in directives:
        t = str(dtxt).strip()
        if t.startswith((".", "!")):
            continue
        # 允许直接写一行网表元件语句（如 "V2 SIGNAL 0 PULSE(...)"），
        # 形如 <元件名> <节点...> <值...>，至少 3 个字段，首字符为字母
        if _looks_like_netlist_line(t):
            continue
        problems.append({"directive": dtxt,
                         "why": "should start with '.' (e.g. .tran), or be a netlist element line like 'V2 in 0 5'"})
    if problems:
        return {"ok": False, "error": "spec rejected before writing", "problems": problems}

    lines = ["Version 4.1", "SHEET 1 %d %d" % (sw, sh)]
    for w in wires:
        lines.append("WIRE %d %d %d %d" % tuple(int(v) for v in w))
    for s in syms:
        lines.extend(_symbol_block(s["symbol"], s.get("ref"), s.get("value"),
                                   int(s["x"]), int(s["y"]), (s.get("rot") or "R0").upper(),
                                   _window_lines((s.get("rot") or "R0").upper(),
                                                 (s.get("text") or {}).get("ref"),
                                                 (s.get("text") or {}).get("value"),
                                                 (s.get("text") or {}).get("align", "Left"),
                                                 (s.get("text") or {}).get("size", 2),
                                                 s)))
    for f in flags:
        lines.append("FLAG %d %d %s" % (int(f["x"]), int(f["y"]), f["name"]))
    for t in texts:
        lines.append("TEXT %d %d %s %d ;%s" % (int(t.get("x", 232)), int(t.get("y", 88)),
                                              t.get("just", "Left"), int(t.get("size", 2)),
                                              t["text"]))
    y0 = int(spec.get("directive_y", sh - 40 - 24 * len(directives)))
    for i, d in enumerate(directives):
        lines.append("TEXT 232 %d Left 1 !%s" % (y0 + i * 24, d))

    d = os.path.dirname(out)
    if d and not os.path.exists(d):
        os.makedirs(d)
    if os.path.exists(out):
        shutil.copy2(out, out + ".bak")
    write_text(out, "\n".join(lines) + "\n", enc="utf-8")

    chk = t_check({"schematic": out, "strict_layout": bool(a.get("strict_layout"))})
    res = {"ok": chk["ok"], "path": out, "sha256": _file_sha(out),
           "check": _shrink(chk),
           "counts": {"symbols": len(syms), "wires": len(wires), "flags": len(flags)}}
    if chk["near_edge_wires"] or chk["labels_inside_symbol"]:
        res["layout_warnings"] = {"near_edge_wires": chk["near_edge_wires"],
                                  "labels_inside_symbol": chk["labels_inside_symbol"],
                                  "hint": "shift those wires one grid outward or enter the pin "
                                          "orthogonally; pass strict_layout=true to make this fatal"}
    if a.get("verify"):
        r = run_ltspice(out, int(a.get("timeout_s", 120)))
        res["netlist"] = r.get("netlist")
        res["errors"] = r.get("errors")
        res["measures"] = r.get("measures")
        if r.get("errors"):
            res["ok"] = False
    return res


# ---------------------------------------------------------------- autolayout v1
# 只做 flat R/C/L/D + 独立 V/I 源。目标不是“替代人画”，而是把坐标/布线从模型手里拿走：
# SPICE 网表 -> 电源轨/地轨 + 左到右信号链 + 垂直旁路 + 正交导线 + 原生 WINDOW。
_AUTO_QUAD = ("R0", "R90", "R180", "R270")
_AUTO_2PIN = {"R": "res", "C": "cap", "L": "ind", "D": "diode",
              "V": "voltage", "I": "current"}
_AUTO_CTRL = {"F": "f", "H": "h", "W": "csw"}
_AUTO_MULTI = {
    "E": ("e", ["+", "-", "P", "N"]),
    "G": ("g", ["+", "-", "NC+", "NC-"]),
    "T": ("tline", ["I1", "R1", "I2", "R2"]),
    "S": ("sw", ["A", "B", "NC+", "NC-"]),
    "O": ("ltline", ["I1", "R1", "I2", "R2"]),
}


def _auto_key(n):
    return str(n).strip().lower()


def _auto_is_gnd(k):
    return k in ("0", "gnd", "ground", "vss")


def _auto_is_power(name):
    n = name.strip()
    return bool(n) and (n[0] in "+-" or n.upper().startswith(("VCC", "VDD", "VEE", "VBAT", "VBUS", "VIN", "V+")))


def _auto_model_types(directives):
    out = {}
    for line in directives:
        m = re.match(r"(?i)^\.model\s+([^\s]+)\s+([^\s(]+)", line.strip())
        if m:
            out[m.group(1).lower()] = m.group(2).upper()
    return out


def _auto_model_types_from_files(directives, base_dir=None):
    """读 .lib/.include 里的 .model，补全 Q/M 的 NPN/PNP/NMOS/PMOS 类型。"""
    types = {}
    for line in directives:
        m = re.match(r"(?i)^\.(?:lib|include)\s+(\S+)", line.strip())
        if not m:
            continue
        raw = m.group(1).strip().strip('"')
        if re.match(r"^[A-Za-z]:[\\/]", raw):
            path = raw[2:].replace("\\", "/")
        elif os.path.isabs(raw):
            path = raw
        else:
            path = os.path.join(base_dir or ".", raw.replace("\\", os.sep))
        if not os.path.exists(path):
            continue
        try:
            text = read_text(path)
        except Exception:
            continue
        for ln in text.splitlines():
            mm = re.match(r"(?i)^\.model\s+([^\s]+)\s+([^\s(]+)", ln.strip())
            if mm:
                types[mm.group(1).lower()] = mm.group(2).upper()
    return types


def _auto_split_nodes_model(tok, kind):
    """Q/M 的节点与模型分离：支持 3/4 节点和后置 area / W= / L= 参数。"""
    rest = tok[1:]
    if len(rest) < 4:
        return None
    def paramish(x):
        return ("=" in x or x.lower() in ("off", "ic")
                or re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", x))
    # rest = nodes + model [+ params...]
    if len(rest) == 4:
        return rest[:3], rest[3], []
    # 4 节点 + 模型：模型在 rest[4]；3 节点 + 模型 + 参数：模型在 rest[3]
    if not paramish(rest[4]):
        return rest[:4], rest[4], rest[5:]
    return rest[:3], rest[3], rest[4:]


def _auto_override(overrides, ref):
    if not isinstance(overrides, dict):
        return None
    for k, v in overrides.items():
        if str(k).strip().lower() == str(ref).strip().lower():
            return str(v).strip()
    return None


def _auto_pin_names(comp, symbol_pins=None, symbol_dirs=None, asc_path=None):
    """SPICE 节点顺序 -> 符号引脚名。X 用 .asy 的 SpiceOrder，其余用标准顺序。"""
    if comp.get("pin_names") and len(comp["pin_names"]) == len(comp["nodes"]):
        return list(comp["pin_names"])
    typ = comp["type"]
    if typ in ("R", "C", "L"):
        return ["A", "B"]
    if typ == "D":
        return ["A", "K"]
    if typ == "V":
        return ["P", "N"]
    if typ == "I":
        # LTspice 的 current 符号用 + / -，和 voltage 的 P/N 不同
        if symbol_pins and "+" in symbol_pins and "-" in symbol_pins:
            return ["+", "-"]
        return ["P", "N"]
    if typ == "B":
        return ["+", "-"]
    if typ == "Q":
        return ["C", "B", "E", "S"][:len(comp["nodes"])]
    if typ == "M":
        return ["D", "G", "S", "B"][:len(comp["nodes"])]
    if typ == "X":
        order = asy_pin_order(comp["symbol"], asc_path, symbol_dirs)
        if len(order) == len(comp["nodes"]):
            return order
        if symbol_pins and len(symbol_pins) == len(comp["nodes"]):
            return list(symbol_pins)
    if typ == "A":
        # A 是 LTspice 的 8 节点特殊功能器件；符号的 SpiceOrder 定义节点顺序。
        order = asy_pin_order(comp["symbol"], asc_path, symbol_dirs)
        if len(order) == len(comp["nodes"]):
            return order
        if symbol_pins and len(symbol_pins) == len(comp["nodes"]):
            return list(symbol_pins)
    return []


def _parse_spice_netlist(text, symbol_overrides=None, asc_path=None, extra_model_types=None):
    """平面网表 -> 元件。v2 起不再只认 R/C/L/D/V/I：
    Q/M 支持 3/4 引脚，X 用 .asy/generic .subckt 的 SpiceOrder，B 支持 BV/BI，
    J/Z/E/G/T/S/O/F/H/W 用 LTspice 标准符号，K 作为耦合指令。未知多端器件明确拒绝。"""
    comps, directives, unsupported = [], [], []
    model_types = _auto_model_types([ln.strip() for ln in text.splitlines() if ln.strip().startswith(".")])
    model_types.update(extra_model_types or {})
    in_subckt = False
    for raw in text.splitlines():
        line = raw.strip().split(";", 1)[0].strip()
        if not line or line.startswith("*"):
            continue
        if line.startswith("."):
            directives.append(line)
            low = line.lower()
            if low.startswith(".subckt"):
                in_subckt = True
            elif low.startswith(".ends"):
                in_subckt = False
            continue
        if in_subckt:
            # .subckt 体内的器件/模型不进布局，但必须原样保留到 .asc 的指令区
            directives.append(line)
            continue
        tok = line.split()
        if not tok:
            continue
        ref = tok[0]
        typ = ref[0].upper()
        if typ in _AUTO_2PIN:
            if len(tok) < 4:
                unsupported.append({"line": line, "why": "need ref n1 n2 value/model"})
                continue
            n1, n2 = tok[1], tok[2]
            value = " ".join(tok[3:])
            symbol = _AUTO_2PIN[typ]
            if typ == "D" and re.search(r"(?i)(zener|bzx|mmsz|bzt|tlz)", value):
                symbol = "zener"
            comps.append({"ref": ref, "type": typ, "nodes": [n1, n2],
                          "value": value, "symbol": symbol})
            continue
        if typ == "Q":
            if len(tok) < 5:
                unsupported.append({"line": line, "why": "Q needs C B E [S] model"})
                continue
            split = _auto_split_nodes_model(tok, "Q")
            if not split or len(split[0]) not in (3, 4):
                unsupported.append({"line": line, "why": "Q needs C B E [S] model [area/params]"})
                continue
            nodes, model, params = split
            ov = _auto_override(symbol_overrides, ref)
            mt = model_types.get(model.lower(), "")
            base = "pnp" if ("PNP" in mt or "pnp" in (ov or "").lower()) else "npn"
            symbol = ov or (base + ("4" if len(nodes) == 4 else ""))
            comps.append({"ref": ref, "type": "Q", "nodes": nodes, "value": model,
                          "symbol": symbol, "pin_names": ["C", "B", "E", "S"][:len(nodes)],
                          "model_type": mt, "params": params})
            continue
        if typ == "M":
            if len(tok) < 5:
                unsupported.append({"line": line, "why": "M needs D G S [B] model"})
                continue
            split = _auto_split_nodes_model(tok, "M")
            if not split or len(split[0]) not in (3, 4):
                unsupported.append({"line": line, "why": "M needs D G S [B] model [W=/L= params]"})
                continue
            nodes, model, params = split
            ov = _auto_override(symbol_overrides, ref)
            mt = model_types.get(model.lower(), "")
            base = "pmos" if ("PMOS" in mt or "pmos" in (ov or "").lower()) else "nmos"
            symbol = ov or (base + ("4" if len(nodes) == 4 else ""))
            comps.append({"ref": ref, "type": "M", "nodes": nodes, "value": model,
                          "symbol": symbol, "pin_names": ["D", "G", "S", "B"][:len(nodes)],
                          "model_type": mt, "params": params})
            continue
        if typ == "X":
            if len(tok) < 3:
                unsupported.append({"line": line, "why": "X needs pins subckt [params]"})
                continue
            tail = tok[1:]
            # X 的节点数由 .subckt 决定，不能简单把最后一个 token 当 subckt：
            # X1 A B SUB PARAM=1 里的 PARAM=1 是参数，不是模型名。
            cut = len(tail)
            for i, part in enumerate(tail):
                if "=" in part or part.lower().startswith("params:"):
                    cut = i
                    break
            if cut < 2:
                unsupported.append({"line": line, "why": "X needs at least two nodes plus subckt"})
                continue
            nodes, model = tail[:cut - 1], tail[cut - 1]
            params = tail[cut:]
            if params and params[0].lower().startswith("params:"):
                params = params[1:]
            # LTspice 的 X 实例名会带 X/§ 前缀；.asc 的 InstName 用 U5 这种本体名
            base_ref = ref[1:] if ref[:1].upper() == "X" else ref
            base_ref = base_ref.lstrip("§")
            symbol = _auto_override(symbol_overrides, base_ref) or model
            comps.append({"ref": base_ref, "raw_ref": ref, "type": "X",
                          "nodes": nodes, "value": model,
                          "symbol": symbol, "subckt": model, "pin_names": [],
                          "params": params})
            continue
        if typ == "A":
            # LTspice 特殊功能器件：Axx n1..n8 <SpiceModel> [params]。
            # 符号库 Digital/、SpecialFunctions/ 里同名 .asy 带 SpiceModel，实例 Value 必须留空。
            if len(tok) < 10:
                unsupported.append({"line": line, "why": "A needs n1..n8 + SpiceModel"})
                continue
            nodes = tok[1:9]
            model = tok[9]
            params = tok[10:]
            symbol = model.lower()
            comps.append({"ref": ref, "type": "A", "nodes": nodes,
                          "value": "", "symbol": symbol, "params": params,
                          "model": model, "pin_names": []})
            continue
        if typ == "U":
            # LTspice U 是 uniform RC line：3 个节点 + 模型 + L=/N= 参数。
            # 符号库里的 urc.asy 正好是 A/B/C 三脚；URC2 只是集总画法不同。
            if len(tok) < 3:
                unsupported.append({"line": line, "why": "U needs N1 N2 Ncom [model] [L= N=]"})
                continue
            nodes = tok[1:4]
            tail = tok[4:]
            model = "URC"
            params = []
            if tail:
                if "=" in tail[0] or tail[0].upper() in ("L", "N"):
                    params = tail
                else:
                    model = tail[0]
                    params = tail[1:]
            ov = _auto_override(symbol_overrides, ref)
            symbol = ov or ("urc2" if "URC2" in model.upper() else "urc")
            comps.append({"ref": ref, "type": "U", "nodes": nodes,
                          "value": model, "symbol": symbol,
                          "pin_names": ["A", "B", "C"], "params": params})
            continue
        if typ in _AUTO_CTRL:
            if len(tok) < 5:
                unsupported.append({"line": line, "why": "%s needs n+ n- control model/gain" % typ})
                continue
            symbol = _AUTO_CTRL[typ]
            comps.append({"ref": ref, "type": typ, "nodes": tok[1:3],
                          "value": " ".join(tok[3:]), "symbol": symbol,
                          "pin_names": ["+", "-"]})
            continue
        if typ in ("J", "Z"):
            if len(tok) < 5:
                unsupported.append({"line": line, "why": "%s needs D G S model" % typ})
                continue
            nodes = tok[1:4]
            model = tok[4]
            params = tok[5:]
            ov = _auto_override(symbol_overrides, ref)
            mt = model_types.get(model.lower(), "")
            if typ == "J":
                base = "pjf" if ("PJF" in mt or "pjf" in (ov or "").lower()) else "njf"
            else:
                base = "mesfet"
            symbol = ov or base
            comps.append({"ref": ref, "type": typ, "nodes": nodes, "value": model,
                          "symbol": symbol, "pin_names": ["D", "G", "S"],
                          "model_type": mt, "params": params})
            continue
        if typ in _AUTO_MULTI:
            if len(tok) < 5:
                unsupported.append({"line": line, "why": "%s needs four nodes + value/model" % typ})
                continue
            symbol, pin_names = _AUTO_MULTI[typ]
            nodes = tok[1:5]
            value = " ".join(tok[5:]) if typ in ("E", "G", "T", "O") else tok[4]
            params = tok[5:] if typ in ("S",) else []
            comps.append({"ref": ref, "type": typ, "nodes": nodes,
                          "value": value, "symbol": symbol, "pin_names": pin_names,
                          "params": params})
            continue
        if typ == "K":
            # K 是耦合系数指令，不在原理图里占器件；L1/L2 自己会画出来
            directives.append(line)
            continue
        if typ == "B":
            if len(tok) < 4:
                unsupported.append({"line": line, "why": "B needs n+ n- expression"})
                continue
            expr = " ".join(tok[3:])
            symbol = "bv" if re.search(r"(?i)\bV\s*=", expr) else "bi"
            comps.append({"ref": ref, "type": "B", "nodes": [tok[1], tok[2]],
                          "value": expr, "symbol": symbol, "pin_names": ["+", "-"]})
            continue
        unsupported.append({"line": line, "why": "unsupported device type %s (block mode needs a symbol/pin table)" % typ})
    return comps, directives, unsupported


class _AutoLay:
    def __init__(self, comps, top, ground, title="", directives=None):
        self.comps = comps
        self.top = _auto_key(top)
        self.ground = _auto_key(ground)
        self.title = title or "AUTO LAYOUT"
        self.directives = list(directives or [])
        self.out_hint = ""
        self.node_disp = {}
        for c in comps:
            for n in c["nodes"]:
                self.node_disp.setdefault(_auto_key(n), n.strip())
        self.edges = []
        for c in comps:
            if c["type"] in ("R", "C", "L", "D"):
                self.edges.append({"comp": c, "a": _auto_key(c["nodes"][0]),
                                   "b": _auto_key(c["nodes"][1])})
        self.adj = {}
        for i, e in enumerate(self.edges):
            self.adj.setdefault(e["a"], []).append((e["b"], i))
            self.adj.setdefault(e["b"], []).append((e["a"], i))
        self.used = set()
        self.node_x = {}
        self.pin_nets = {}
        self.dev_records = []
        self.wires = []
        self.flags = []
        self.bends = 0
        self.crossings = 0
        self.branch_count = {}
        self.warnings = []
        self.Y_TOP = 160
        self.Y_ROW = 256
        self.Y_GND = 768
        self.GAP = 128
        self.x_left = 192
        self.symbol_dirs = []

    # ---- geometry ---------------------------------------------------------
    def _pins(self, symbol):
        p = _get_pins(symbol, self.out_hint, self.symbol_dirs)
        if not p or len(p) < 2:
            raise ValueError("no usable pin table for " + symbol)
        return p

    def _place_two(self, symbol, pin1, pin2, target1, direction):
        """direction: h=pin1 left/pin2 right, v=pin1 top/pin2 bottom, up=pin1 bottom/pin2 top."""
        pins = self._pins(symbol)
        l1, l2 = pins[pin1], pins[pin2]
        for rot in _AUTO_QUAD:
            a = tf(rot, l1[0], l1[1])
            b = tf(rot, l2[0], l2[1])
            if direction == "h":
                ok = (a[1] == b[1] and b[0] > a[0])
            elif direction == "v":
                ok = (a[0] == b[0] and b[1] > a[1])
            else:
                ok = (a[0] == b[0] and b[1] < a[1])
            if not ok:
                continue
            x = int(target1[0]) - int(a[0])
            y = int(target1[1]) - int(a[1])
            if not _on_grid(x, y):
                continue
            p1 = (x + a[0], y + a[1])
            p2 = (x + b[0], y + b[1])
            if not _on_grid(*p1) or not _on_grid(*p2):
                continue
            return {"x": x, "y": y, "rot": rot, "p1": p1, "p2": p2,
                    "pin1": pin1, "pin2": pin2}
        return None

    def _add_dev(self, comp, placed, start_key, end_key):
        rec = {"ref": comp["ref"], "symbol": comp["symbol"], "value": comp["value"],
               "x": placed["x"], "y": placed["y"], "rot": placed["rot"],
               "pins": [(placed["p1"], placed["pin1"], start_key),
                        (placed["p2"], placed["pin2"], end_key)]}
        self.dev_records.append(rec)
        self.pin_nets.setdefault(start_key, []).append(
            (placed["p1"][0], placed["p1"][1], comp["ref"], placed["pin1"]))
        self.pin_nets.setdefault(end_key, []).append(
            (placed["p2"][0], placed["p2"][1], comp["ref"], placed["pin2"]))
        return rec

    def _pair_pin_names(self, comp, from_node):
        pins = list(self._pins(comp["symbol"]))
        if len(pins) < 2:
            return None
        a, b = pins[0], pins[1]
        if _auto_key(comp["nodes"][0]) == from_node:
            return a, b
        return b, a

    def _place_edge_at(self, edge, from_key, to_key, x, direction, y=None):
        comp = edge["comp"]
        names = self._pair_pin_names(comp, from_key)
        if not names:
            raise ValueError("no pins for " + comp["ref"])
        p1, p2 = names
        target = (x, self.Y_ROW if y is None else y)
        placed = self._place_two(comp["symbol"], p1, p2, target, direction)
        if not placed:
            raise ValueError("cannot orient %s %s for %s" % (comp["ref"], comp["symbol"], direction))
        self._add_dev(comp, placed, from_key, to_key)
        return placed

    # ---- graph / path -----------------------------------------------------
    def _bfs(self, start, goal=None):
        q = [start]
        seen = {start}
        par = {start: None}
        ped = {}
        # 地是汇流排，不应作为信号路径的中转点；否则 BFS 会先到地、
        # 再沿所有旁路件“反向”爬到输出，主链会选错。
        avoid = None if goal == self.ground else self.ground
        while q:
            u = q.pop(0)
            if goal is not None and u == goal:
                break
            for v, ei in self.adj.get(u, []):
                if v in seen or (avoid is not None and v == avoid):
                    continue
                seen.add(v)
                par[v] = u
                ped[v] = ei
                q.append(v)
        if goal is not None and goal not in seen:
            return None, None
        return par, ped

    def _path_from_par(self, par, ped, start, goal):
        nodes = [goal]
        eids = []
        cur = goal
        while cur != start:
            if cur not in par or par[cur] is None:
                return None, None
            eids.append(ped[cur])
            cur = par[cur]
            nodes.append(cur)
        nodes.reverse()
        eids.reverse()
        return nodes, eids

    def _pick_target(self):
        par, _ = self._bfs(self.top)
        dist = {}
        for k in par:
            d = 0
            cur = k
            while cur != self.top:
                cur = par[cur]
                d += 1
            dist[k] = d
        named = [k for k in dist if k not in (self.top, self.ground)
                 and any(w in k for w in ("out", "vout", "load", "adc", "fb", "sense"))]
        if named:
            named.sort(key=lambda k: (-dist[k], 0 if "out" in k else 1))
            return named[0]
        rest = [k for k in dist if k != self.top]
        if self.ground in rest and len(rest) == 1:
            return self.ground
        rest.sort(key=lambda k: (-dist[k], -len(self.adj.get(k, []))))
        return rest[0] if rest else self.top

    def _spine(self):
        target = self._pick_target()
        par, ped = self._bfs(self.top)
        if par is None or target not in par:
            raise ValueError("no path from top net %s" % self.node_disp.get(self.top, self.top))
        if target == self.top:
            return [self.top], []
        nodes, eids = self._path_from_par(par, ped, self.top, target)
        if not nodes or len(nodes) < 2:
            raise ValueError("nothing to place between %s and %s" % (self.top, target))
        # target 到地：把最后一段做竖直下拉，视觉上比“横着再拐到地”更像原生图
        if target != self.ground:
            for v, ei in self.adj.get(target, []):
                if v == self.ground and ei not in eids:
                    nodes.append(self.ground)
                    eids.append(ei)
                    break
        return nodes, eids

    def _layout_spine(self, nodes, eids):
        if not eids:
            return
        self.node_x[self.top] = 320
        x = 320
        for i, ei in enumerate(eids):
            e = self.edges[ei]
            u, v = nodes[i], nodes[i + 1]
            if u == v:
                continue
            if v == self.ground and i == len(eids) - 1:
                x = self.node_x.get(u, x) + 64
                self._place_edge_at(e, u, v, x, "v")
                self.node_x[v] = x
                self.branch_count[u] = 1  # 这条竖直件已占掉第一个旁路槽
                self.used.add(ei)
            else:
                # 相邻器件之间留 80，让引脚短线/标签有呼吸空间
                x = self.node_x.get(u, x) + (0 if u == self.top else self.GAP)
                placed = self._place_edge_at(e, u, v, x, "h")
                self.node_x[v] = placed["p2"][0]
                x = placed["p2"][0]
                self.used.add(ei)

    # ---- branches ---------------------------------------------------------
    def _branch_x(self, root_key):
        base = self.node_x.get(root_key)
        if base is None:
            k = self.branch_count.get(root_key, 0)
            self.branch_count[root_key] = k + 1
            return self.x_left - 64 * (k + 1)
        k = self.branch_count.get(root_key, 0)
        self.branch_count[root_key] = k + 1
        offsets = (64, 128, 192, 256, -64, -128)
        return base + offsets[k % len(offsets)]

    def _place_chain(self, edge_ids, root_key, other_key, direction):
        """从 root 向下/向上串一条竖直链，末端到地/电源轨。"""
        x = self._branch_x(root_key)
        cur = root_key
        y = self.Y_ROW
        for ei in edge_ids:
            e = self.edges[ei]
            if _auto_key(e["comp"]["nodes"][0]) == cur:
                nxt = _auto_key(e["comp"]["nodes"][1])
            else:
                nxt = _auto_key(e["comp"]["nodes"][0])
            placed = self._place_edge_at(e, cur, nxt, x, direction, y)
            self.used.add(ei)
            # 下一段接着这个器件的末端，留 GAP
            if direction == "v":
                y = placed["p2"][1] + self.GAP
            else:
                y = placed["p2"][1] - self.GAP
            cur = nxt
            self.node_x.setdefault(cur, x)
        return x

    def _layout_branches(self):
        for i, e in enumerate(self.edges):
            if i in self.used:
                continue
            a, b = e["a"], e["b"]
            # 电源轨到地的去耦件固定在主链左侧，不能占主链节点旁的旁路槽
            if {a, b} == {self.top, self.ground}:
                # 主链上还有别的信号件时，去耦件放源左侧；只有源-地负载时放源右侧
                has_signal = any((n not in (self.top, self.ground))
                                 for ee in self.edges
                                 for n in (ee["a"], ee["b"]))
                n_tg = self.branch_count.get(("top_gnd", self.top), 0)
                if has_signal:
                    x = self.x_left - 64 - 64 * n_tg
                else:
                    x = self.x_left + 128 + 64 * n_tg
                self._place_edge_at(e, self.top, self.ground, x, "v")
                self.branch_count[("top_gnd", self.top)] = n_tg + 1
                self.used.add(i)
                self.node_x.setdefault(self.top, 320)
                continue
            a_in, b_in = a in self.node_x, b in self.node_x
            if a_in and not b_in:
                root, other = a, b
            elif b_in and not a_in:
                root, other = b, a
            else:
                root = other = None
            # 两个端点都在主链上、但其中一个是地/电源：仍然是旁路件，不是“平行边”
            if a_in and b_in and (self.ground in (a, b) or self.top in (a, b)):
                root, other = (a, b) if b in (self.ground, self.top) else (b, a)
            if root is not None:
                if other == self.ground:
                    self._place_chain([i], root, other, "v")
                elif other == self.top:
                    self._place_chain([i], root, other, "up")
                else:
                    # other 不在主链上：看它是否直接/短路径通到地
                    par, ped = self._bfs(other, goal=self.ground)
                    if par and self.ground in par:
                        nodes, eids = self._path_from_par(par, ped, other, self.ground)
                        if eids and len(eids) <= 3:
                            self._place_chain([i] + eids, root, other, "v")
                            continue
                    self.warnings.append({"edge": [e["comp"]["ref"], a, b],
                                          "why": "branch to unplaced net skipped"})
            elif a_in and b_in:
                self.warnings.append({"edge": [e["comp"]["ref"], a, b],
                                      "why": "parallel edge between spine nodes skipped in v1"})
            else:
                self.warnings.append({"edge": [e["comp"]["ref"], a, b],
                                      "why": "edge outside main spine skipped in v1"})

    # ---- routing ----------------------------------------------------------
    def _wire(self, p1, p2):
        x1, y1 = int(p1[0]), int(p1[1])
        x2, y2 = int(p2[0]), int(p2[1])
        if x1 == x2 and y1 == y2:
            return
        w = (x1, y1, x2, y2)
        rev = (x2, y2, x1, y1)
        if w not in self.wires and rev not in self.wires:
            self.wires.append(w)

    def _route_pair(self, p1, p2):
        if p1[0] == p2[0]:
            self._wire(p1, p2)
            return
        if p1[1] == p2[1]:
            self._wire(p1, p2)
            return
        self._wire(p1, (p2[0], p1[1]))
        self._wire((p2[0], p1[1]), p2)
        self.bends += 1

    def _route(self):
        # 电源/地母线
        for key, bus in ((self.top, self.Y_TOP), (self.ground, self.Y_GND)):
            pins = self.pin_nets.get(key, [])
            if not pins:
                continue
            xs = [p[0] for p in pins]
            x0, x1 = min(xs), max(xs)
            if x0 != x1:
                self._wire((x0, bus), (x1, bus))
            for x, y, ref, pin in pins:
                if y != bus:
                    self._wire((x, y), (x, bus))
        # 内部网络
        for key, pins in self.pin_nets.items():
            if key in (self.top, self.ground):
                continue
            uniq = []
            for p in pins:
                if (p[0], p[1]) not in [(q[0], q[1]) for q in uniq]:
                    uniq.append(p)
            if len(uniq) < 2:
                continue
            # 一条网络有 3+ 引脚时，按像素顺序串成一条折线；不要从同一个 anchor
            # 向每个引脚拉直线，否则后拉的线会穿过中间引脚（LTspice 会判 pins_inside_wire）。
            if len({p[0] for p in uniq}) == 1:
                ordered = sorted(uniq, key=lambda q: q[1])
            elif len({p[1] for p in uniq}) == 1:
                ordered = sorted(uniq, key=lambda q: q[0])
            else:
                ordered = sorted(uniq, key=lambda q: (q[1], q[0]))
            for a_, b_ in zip(ordered, ordered[1:]):
                self._route_pair((a_[0], a_[1]), (b_[0], b_[1]))
        # 母线标签：放在母线左端，留一根 64 的引线
        for key, bus in ((self.top, self.Y_TOP), (self.ground, self.Y_GND)):
            pins = self.pin_nets.get(key, [])
            if not pins:
                continue
            x0 = min(p[0] for p in pins)
            fx = x0 - 64
            self._wire((fx, bus), (x0, bus))
            self.flags.append(((fx, bus), self.node_disp.get(key, key)))
        # 可读性：只给非自动名 (不是 N001 这种) 的内部网络挂标签
        for key, pins in self.pin_nets.items():
            if key in (self.top, self.ground):
                continue
            if re.match(r"^n\d+$", key):
                continue
            if not pins:
                continue
            px = max(pins, key=lambda q: q[0])
            x, y = px[0], px[1]
            fx = x + 64
            self._wire((x, y), (fx, y))
            self.flags.append(((fx, y), self.node_disp.get(key, key)))

    def _score(self):
        boxes = []
        for rec in self.dev_records:
            xs = [p[0][0] for p in rec["pins"]]
            ys = [p[0][1] for p in rec["pins"]]
            boxes.append((min(xs) - 32, min(ys) - 32, max(xs) + 32, max(ys) + 32, rec["ref"]))
        overlaps = []
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]:
                    overlaps.append([a[4], b[4]])
        # 线段交叉（共享端点不算；不同网络只做粗估，用于给模型一个可读性信号）
        cross = 0
        for i in range(len(self.wires)):
            x1, y1, x2, y2 = self.wires[i]
            for j in range(i + 1, len(self.wires)):
                a, b, c, d = self.wires[j]
                if len({(x1, y1), (x2, y2), (a, b), (c, d)}) < 4:
                    continue
                if x1 == x2 and b == d:
                    if min(y1, y2) < b < max(y1, y2) and min(a, c) < x1 < max(a, c):
                        cross += 1
                elif y1 == y2 and a == c:
                    if min(a, c) < x1 < max(a, c) and min(b, d) < y1 < max(b, d):
                        cross += 1
        return {"symbols": len(self.dev_records), "wires": len(self.wires),
                "flags": len(self.flags), "bends": self.bends,
                "crossings": cross, "overlaps": overlaps}

    def write(self, out):
        self.out_hint = out
        nodes, eids = self._spine()
        self._layout_spine(nodes, eids)
        self._layout_branches()
        self._route()
        # 左侧去耦件多时可能把总线推到 x<64；整张图右移，避免标签/导线被纸边裁掉
        minx = min([self.x_left] + [w[0] for w in self.wires] + [w[2] for w in self.wires]
                   + [d["x"] - 32 for d in self.dev_records] + [f[0][0] for f in self.flags])
        dx = 64 - minx if minx < 64 else 0
        if dx:
            self.wires = [(x1 + dx, y1, x2 + dx, y2) for x1, y1, x2, y2 in self.wires]
            for d in self.dev_records:
                d["x"] += dx
            self.flags = [((x + dx, y), n) for (x, y), n in self.flags]
        maxx = max([self.x_left + 256] + [w[2] for w in self.wires] + [d["x"] + 160 for d in self.dev_records])
        maxy = max([self.Y_GND + 96] + [w[3] for w in self.wires] + [d["y"] + 160 for d in self.dev_records])
        sw = int(max(1024, math.ceil((maxx + 240) / GRID) * GRID))
        sh = int(max(1024, math.ceil((maxy + 160) / GRID) * GRID))
        lines = ["Version 4.1", "SHEET 1 %d %d" % (sw, sh)]
        for w in self.wires:
            lines.append("WIRE %d %d %d %d" % w)
        for d in self.dev_records:
            lines.extend(_symbol_block(d["symbol"], d["ref"], d["value"], d["x"], d["y"], d["rot"],
                                       _window_lines(d["rot"], None, None, "Left", 2,
                                                     {"symbol": d["symbol"], "x": d["x"],
                                                      "y": d["y"], "rot": d["rot"]})))
        for (x, y), name in self.flags:
            lines.append("FLAG %d %d %s" % (int(x), int(y), name))
        lines.append("TEXT %d 96 Left 2 ;%s" % (232 + dx, self.title))
        y0 = sh - 40 - 24 * len(self.directives)
        for i, dtxt in enumerate(self.directives):
            lines.append("TEXT %d %d Left 1 !%s" % (232 + dx, y0 + i * 24, dtxt))
        d = os.path.dirname(os.path.abspath(out))
        if d and not os.path.exists(d):
            os.makedirs(d)
        if os.path.exists(out):
            shutil.copy2(out, out + ".bak")
        write_text(out, "\n".join(lines) + "\n", enc="latin-1")
        return sw, sh


def _resolve_auto_directives(directives, base_dir=None):
    """把 .lib/.include 的相对路径解析成 Wine 绝对路径；丢掉 .end/.backanno。
    这样从 netlist_path 读网表、在别的目录生成 .asc 时，模型库还找得到。"""
    out = []
    for line in directives:
        t = line.strip()
        low = t.lower()
        if low == ".end" or low.startswith(".backanno") or low.startswith(".end "):
            continue
        m = re.match(r"(?i)^\.(lib|include)\s+(\S+)", t)
        if m and base_dir:
            path = m.group(2).strip().strip('"')
            if not re.match(r"^[A-Za-z]:[\\/]", path) and not os.path.isabs(path):
                cand = os.path.join(base_dir, path.replace("\\", os.sep))
                if os.path.exists(cand):
                    t = "." + m.group(1) + " " + win_path(cand)
        out.append(t)
    return out


class _BlockLay:
    """通用“块 + 网络标签”布局：每个引脚引出一小段线并打同一网名标签。
    不画器件之间的长导线，因此任意 3/4/多引脚符号都不会出现 pins_inside_wire；
    适合 Q/M/X 等复杂网表，简单两脚件仍优先走 _AutoLay 的 ladder。"""
    PAD = 96
    GAP = 192
    LEAD = 64
    X0 = 256
    Y0 = 256

    def __init__(self, comps, ground, title, directives, out_hint, symbol_dirs=None):
        self.comps = comps
        self.ground = ground
        self.title = title or "BLOCK LAYOUT"
        self.directives = list(directives or [])
        self.out_hint = out_hint
        self.symbol_dirs = list(symbol_dirs or [])
        self.prefer_extra_dirs = False
        self.node_disp = {}
        for c in comps:
            for n in c["nodes"]:
                self.node_disp.setdefault(_auto_key(n), n.strip())
        self.dev_records = []
        self.wires = []
        self.flags = []
        self.warnings = []
        self._prepared = []

    def _pins(self, symbol, prefer_extra=False):
        if prefer_extra and getattr(self, "prefer_extra_dirs", False):
            pins, _f = load_asy_pins(symbol, None, self.symbol_dirs)
            if pins:
                return pins
        return _get_pins(symbol, self.out_hint, self.symbol_dirs)

    def _prepare(self):
        for c in self.comps:
            is_x = c["type"] == "X"
            pins = self._pins(c["symbol"], prefer_extra=is_x)
            if not pins:
                raise ValueError("no pin table for symbol %r (put the .asy next to the .asc or pass symbol_dir)" % c["symbol"])
            names = _auto_pin_names(c, list(pins), self.symbol_dirs,
                                    None if (is_x and getattr(self, "prefer_extra_dirs", False)) else self.out_hint)
            if len(names) != len(c["nodes"]):
                raise ValueError("%s: %d nodes but symbol %s has %s; pass symbol_overrides/pin order"
                                 % (c["ref"], len(c["nodes"]), c["symbol"], list(pins)))
            missing = [n for n in names if n not in pins]
            if missing:
                raise ValueError("%s: pins %r absent from symbol %r (%r)" % (c["ref"], missing, c["symbol"], list(pins)))
            loc = [pins[n] for n in names]
            minx = min(x for x, y in loc)
            maxx = max(x for x, y in loc)
            miny = min(y for x, y in loc)
            maxy = max(y for x, y in loc)
            self._prepared.append({"comp": c, "names": names, "loc": loc,
                                   "minx": minx, "maxx": maxx, "miny": miny, "maxy": maxy})

    @staticmethod
    def _dir(prep, px, py, name=None):
        # 有源器件的 G/B 控制脚在符号左边界时，优先向左水平引线。
        # 这样同一组控制脚可以直接落在一条竖直总线上，形成 T 型连接，
        # 不必先向下/向上绕一圈再拐回总线；实测会少掉每只管子 1~2 个拐点。
        typ = str(prep.get("comp", {}).get("type", "")).upper()
        nm = str(name).upper() if name is not None else ""
        if typ in ("M", "Q") and nm in ("G", "B") and px <= prep["minx"]:
            return (-1, 0)
        cx = (prep["minx"] + prep["maxx"]) / 2.0
        cy = (prep["miny"] + prep["maxy"]) / 2.0
        dx, dy = px - cx, py - cy
        if abs(dx) >= abs(dy):
            return (1, 0) if dx >= 0 else (-1, 0)
        return (0, 1) if dy >= 0 else (0, -1)

    def layout(self):
        self._prepare()
        if not self._prepared:
            raise ValueError("nothing to place")
        n = len(self._prepared)
        # 方形分布：6 列足够，35 个块约 6x6，避免 4 列时页面又窄又长
        ncol = min(6, max(1, int(math.ceil(math.sqrt(n)))))
        maxw = max((p["maxx"] - p["minx"] + 2 * self.PAD) for p in self._prepared)
        maxh = max((p["maxy"] - p["miny"] + 2 * self.PAD) for p in self._prepared)
        cw = int(math.ceil((maxw + self.GAP) / GRID) * GRID)
        ch = int(math.ceil((maxh + self.GAP) / GRID) * GRID)
        for i, prep in enumerate(self._prepared):
            col, row = i % ncol, i // ncol
            bw = prep["maxx"] - prep["minx"] + 2 * self.PAD
            bh = prep["maxy"] - prep["miny"] + 2 * self.PAD
            cell_l = self.X0 + col * cw
            cell_t = self.Y0 + row * ch
            ax = cell_l + (cw - bw) // 2 + self.PAD - prep["minx"]
            ay = cell_t + (ch - bh) // 2 + self.PAD - prep["miny"]
            ax = int(round(ax / GRID) * GRID)
            ay = int(round(ay / GRID) * GRID)
            c = prep["comp"]
            rec = {"ref": c["ref"], "symbol": c["symbol"], "value": c["value"],
                   "params": c.get("params") or [],
                   "x": int(ax), "y": int(ay), "rot": prep.get("rot", "R0"), "pins": []}
            for name, (lx, ly) in zip(prep["names"], prep["loc"]):
                px, py = int(ax) + lx, int(ay) + ly
                sx, sy = self._dir(prep, lx, ly, name)
                ex, ey = px + sx * self.LEAD, py + sy * self.LEAD
                node = _auto_key(c["nodes"][prep["names"].index(name)])
                label = "0" if node in ("0", "gnd", "ground", "vss") else self.node_disp.get(node, node)
                self.wires.append((px, py, ex, ey))
                self.flags.append(((ex, ey), label))
                rec["pins"].append(((px, py), name, node))
            self.dev_records.append(rec)
        return self._score()

    def _score(self):
        boxes = []
        for d in self.dev_records:
            xs = [p[0][0] for p in d["pins"]]
            ys = [p[0][1] for p in d["pins"]]
            boxes.append((min(xs) - self.PAD, min(ys) - self.PAD,
                          max(xs) + self.PAD, max(ys) + self.PAD, d["ref"]))
        overlaps = []
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]:
                    overlaps.append([a[4], b[4]])
        return {"symbols": len(self.dev_records), "wires": len(self.wires),
                "flags": len(self.flags), "bends": 0, "crossings": 0,
                "overlaps": overlaps}

    def write(self, out):
        self.layout()
        maxx = max([self.X0 + 256] + [w[2] for w in self.wires])
        maxy = max([self.Y0 + 256] + [w[3] for w in self.wires])
        sw = int(max(1024, math.ceil((maxx + 240) / GRID) * GRID))
        sh = int(max(1024, math.ceil((maxy + 240) / GRID) * GRID))
        lines = ["Version 4.1", "SHEET 1 %d %d" % (sw, sh)]
        for w in self.wires:
            lines.append("WIRE %d %d %d %d" % w)
        for d in self.dev_records:
            lines.extend(_symbol_block(d["symbol"], d["ref"], d["value"], d["x"], d["y"], d["rot"],
                                       _window_lines(d["rot"], None, None, "Left", 2,
                                                     {"symbol": d["symbol"], "x": d["x"],
                                                      "y": d["y"], "rot": d["rot"]}),
                                       d.get("params")))
        for (x, y), name in self.flags:
            lines.append("FLAG %d %d %s" % (int(x), int(y), name))
        lines.append("TEXT 232 96 Left 2 ;%s" % self.title)
        y0 = sh - 40 - 24 * len(self.directives)
        for i, dtxt in enumerate(self.directives):
            lines.append("TEXT 232 %d Left 1 !%s" % (y0 + i * 24, dtxt))
        d = os.path.dirname(os.path.abspath(out))
        if d and not os.path.exists(d):
            os.makedirs(d)
        if os.path.exists(out):
            shutil.copy2(out, out + ".bak")
        write_text(out, "\n".join(lines) + "\n", enc="latin-1")
        return sw, sh



def _reflow_sallen_supply(path):
    """0.9.16/0.9.17：Sallen-Key 的局部 ±5V 电源源收口与页宽重算。

    0.9.15 的 V2/V3 停在 X 右上方，靠 +5/-5 的全局 FLAG 连接；X 的电源脚
    被 OUT/N2 的竖向反馈包围，直接拉横线会穿反馈，直接贴上下会压 X 的
    VP/VN 引脚。这里只对 0.9.15 生成的 Sallen 版式做一次可控重排：

    - V2/V3 放到 X 右侧同一列，旋转 R180，让 0V 端朝外、±5V 端朝 X；
    - 把 OUT 反馈竖线和 INN 底反馈线向右/下让出电源源位置；
    - V2/V3 的 ±5V 端用真实 WIRE 水平接到 X 的 VP/VN；
    - ±5V 标签移到 X 左缘，不再在源侧重复；
    - 其它器件、节点和网表保持不变。

    坐标只在 0.9.15 的 Sallen 版式出现时生效；不是该版式直接返回 False，
    不做任何猜测式改动。改动后会比较改动前后的引脚-网络表，并跑一次
    t_check；任何电气/版式不一致都会原样回滚。
    """
    try:
        raw = read_text(path)
    except Exception:
        return False
    if "SYMBOL SK_OPAMP" not in raw or "SYMBOL voltage 1520 1152 R0" not in raw:
        return False
    required = [
        "SYMBOL voltage 1520 1344 R0",
        "WIRE 1424 704 1424 1232",
        "WIRE 1312 704 1424 704",
        "WIRE 1360 1232 1424 1232",
        "WIRE 1424 1232 1424 1392",
        "WIRE 1136 1392 1424 1392",
        "WIRE 1136 1280 1136 1392",
        "WIRE 1392 688 1440 688",
        "WIRE 1440 688 1440 1408",
        "WIRE 1120 1408 1440 1408",
        "WIRE 1120 1200 1120 1408",
    ]
    if any(x not in raw for x in required):
        return False
    try:
        before = sorted(nets_of(*parse_asc(path))[0])
    except Exception:
        return False

    feedback = {
        "WIRE 1424 704 1424 1232": "WIRE 1600 704 1600 1232",
        "WIRE 1312 704 1424 704": "WIRE 1312 704 1600 704",
        "WIRE 1360 1232 1424 1232": "WIRE 1360 1232 1600 1232",
        "WIRE 1424 1232 1424 1392": "WIRE 1600 1232 1600 1456",
        "WIRE 1136 1392 1424 1392": "WIRE 1136 1456 1600 1456",
        "WIRE 1136 1280 1136 1392": "WIRE 1136 1280 1136 1456",
        "WIRE 1392 688 1440 688": "WIRE 1392 688 1616 688",
        "WIRE 1440 688 1440 1408": "WIRE 1616 688 1616 1472",
        "WIRE 1120 1408 1440 1408": "WIRE 1120 1472 1616 1472",
        "WIRE 1120 1200 1120 1408": "WIRE 1120 1200 1120 1472",
    }
    drop = {
        "FLAG 1280 1104 +5",
        "WIRE 1280 1104 1280 1168",
        "FLAG 1280 1376 -5",
        "WIRE 1280 1312 1280 1376",
    }
    src_v2 = ["SYMBOL voltage 1520 1184 R180",
              "SYMATTR InstName V2",
              "SYMATTR Value 5"]
    src_v3 = ["SYMBOL voltage 1520 1408 R180",
              "SYMATTR InstName V3",
              "SYMATTR Value 5"]
    out = []
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("WIRE 1520 ") or ln.startswith("FLAG 1520 ") or ln in drop:
            i += 1
            continue
        if ln == "SYMBOL voltage 1520 1152 R0":
            out.extend(src_v2)
            i += 1
            while i < len(lines) and (lines[i].startswith("SYMATTR ") or
                                      lines[i].startswith("WINDOW ")):
                i += 1
            continue
        if ln == "SYMBOL voltage 1520 1344 R0":
            out.extend(src_v3)
            i += 1
            while i < len(lines) and (lines[i].startswith("SYMATTR ") or
                                      lines[i].startswith("WINDOW ")):
                i += 1
            continue
        out.append(feedback.get(ln, ln))
        i += 1
    if "TEXT " not in "\n".join(out):
        return False
    idx = next(i for i, ln in enumerate(out) if ln.startswith("TEXT "))
    additions = [
        "WIRE 1520 1168 1280 1168",
        "WIRE 1520 1312 1280 1312",
        "WIRE 1520 1088 1520 1024",
        "FLAG 1520 1024 0",
        "WIRE 1520 1392 1520 1440",
        "FLAG 1520 1440 0",
        "WIRE 1280 1168 1184 1168",
        "FLAG 1184 1168 +5",
        "WIRE 1280 1312 1184 1312",
        "FLAG 1184 1312 -5",
    ]
    out[idx:idx] = additions
    # 0.9.17：反馈右移后内容右边界超出了 0.9.15 tighten 时按旧内容算出的
    # SHEET 宽度，右侧会只剩 96。这里只扩页宽，不改任何几何，保证左/右边距
    # 重新回到 192；页高保持不变，底部 TEXT 指令区仍按原位置。
    max_x = 0
    sheet_i = None
    for i, ln in enumerate(out):
        if ln.startswith("SHEET "):
            sheet_i = i
            continue
        m = re.match(r"^(WIRE|FLAG|SYMBOL)\s+", ln)
        if not m:
            continue
        t = ln.split()
        if t[0] == "SYMBOL" and len(t) >= 3:
            max_x = max(max_x, int(t[2]))
        elif t[0] in ("WIRE", "FLAG") and len(t) >= 3:
            max_x = max(max_x, int(t[1]))
    if sheet_i is not None:
        t = out[sheet_i].split()
        if len(t) >= 4:
            old_w, old_h = int(t[2]), int(t[3])
            new_w = max(old_w, max_x + 192)
            out[sheet_i] = "SHEET 1 %d %d" % (new_w, old_h)
    try:
        write_text(path, "\n".join(out) + "\n", enc=file_encoding(path))
        after = sorted(nets_of(*parse_asc(path))[0])
        chk = t_check({"schematic": path})
        if after != before or not chk.get("ok") or not chk.get("layout_ok") or not chk.get("spacing_ok"):
            write_text(path, raw, enc=file_encoding(path))
            return False
    except Exception:
        write_text(path, raw, enc=file_encoding(path))
        return False
    return True


def _actual_wire_stats(path):
    """按最终 .asc 文件统计 WIRE 数、真实直角弯和不同网络的交叉数。

    `_WireLay` 内部 `self.wires` 是布线阶段列表；Sallen 的 0.9.16/0.9.17 reflow
    在写盘后还会动几何，所以测试报告需要再从文件读一遍，避免 WIRE/弯曲
    数字停在回写前快照。
    """
    try:
        wires, flags, syms = parse_asc(path)
    except Exception:
        return None
    pts = set()
    for x1, y1, x2, y2 in wires:
        pts.add((x1, y1))
        pts.add((x2, y2))
    for s in syms:
        for _p, xy in pin_map(s).items():
            pts.add(xy)
    for xy, _n in flags:
        pts.add(xy)
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for x1, y1, x2, y2 in wires:
        A, B = (x1, y1), (x2, y2)
        union(A, B)
        # 末端落在另一条 WIRE 中段时也要并入同组，否则大网表的 VCC
        # 轨道会把自己的竖直接头误判成跨网交叉。
        for q in pts:
            if q == A or q == B:
                continue
            if (x1 == x2 == q[0] and min(y1, y2) <= q[1] <= max(y1, y2)) or \
               (y1 == y2 == q[1] and min(x1, x2) <= q[0] <= max(x1, x2)):
                union(q, A)
    nodes = {}
    for x1, y1, x2, y2 in wires:
        g = find((x1, y1))
        if x1 == x2 and y1 == y2:
            continue
        for (px, py), (qx, qy) in (((x1, y1), (x2, y2)),
                                   ((x2, y2), (x1, y1))):
            dx = 1 if qx > px else -1 if qx < px else 0
            dy = 1 if qy > py else -1 if qy < py else 0
            nodes.setdefault((g, px, py), set()).add((dx, dy))
    bends = 0
    for dirs in nodes.values():
        if len(dirs) == 2:
            a, b = list(dirs)
            if a[0] * b[0] + a[1] * b[1] == 0:
                bends += 1
    horiz, vert = [], []
    for x1, y1, x2, y2 in wires:
        g = find((x1, y1))
        if y1 == y2 and x1 != x2:
            horiz.append((min(x1, x2), max(x1, x2), y1, g))
        elif x1 == x2 and y1 != y2:
            vert.append((min(y1, y2), max(y1, y2), x1, g))
    crossings = 0
    for hx1, hx2, hy, hg in horiz:
        for vy1, vy2, vx, vg in vert:
            if hg == vg:
                continue
            if hx1 <= vx <= hx2 and vy1 <= hy <= vy2:
                crossings += 1
    return len(wires), bends, crossings


def _join_large_power_rails(path):
    """0.9.18：大网表（>16 器件）里同一电源网有多个全局 FLAG 时，用一条
    真实横向电源轨 + 竖直下线把它们连起来，只留一个全局标签。

    适用条件是同一电源网的 FLAG 落在至少两个不同的 y；横向轨取最上面
    一排 FLAG 的 y，下面各排从轨上同 x 竖直落下。只处理 VCC/VDD/... 类
    电源名，不碰 0/GND。写完做网表签名、t_check 和真实交叉数校验，任何
    一项不过就原样回滚，避免为了“看起来少几个标签”改坏电气。
    """
    try:
        raw = read_text(path)
        wires, flags, syms = parse_asc(path)
    except Exception:
        return None
    groups = {}
    for (x, y), name in flags:
        if _auto_is_power(name) and not _auto_is_gnd(name):
            groups.setdefault(name, []).append((x, y))
    targets = {n: pts for n, pts in groups.items() if len(pts) >= 2}
    if not targets:
        return None
    before = tuple(sorted(nets_of(wires, flags, syms)[0]))
    add_wires = []
    remove_flags = set()
    for name, pts in targets.items():
        pts = sorted(set(pts))
        top_y = min(y for _x, y in pts)
        top = sorted((x, y) for x, y in pts if y == top_y)
        lower = sorted((x, y) for x, y in pts if y != top_y)
        # 顶部同排 FLAG 之间补横向 WIRE；只保留最左一个作全局标签。
        for i in range(len(top) - 1):
            xa, xb = top[i][0], top[i + 1][0]
            if xa != xb:
                add_wires.append((xa, top_y, xb, top_y))
        keep = top[0]
        for x, y in pts:
            if (x, y) != keep:
                remove_flags.add((x, y, name))
        # 下面各排 FLAG 从顶部轨同 x 竖直落下。FLAG 本身删掉，短引线保留。
        for x, y in lower:
            if y != top_y:
                add_wires.append((x, top_y, x, y))
    lines = raw.splitlines()
    kept = []
    for ln in lines:
        if ln.startswith("FLAG "):
            t = ln.split()
            if len(t) >= 4:
                try:
                    key = (int(t[1]), int(t[2]), t[3])
                except ValueError:
                    key = None
                if key in remove_flags:
                    continue
        kept.append(ln)
    text = "\n".join(kept)
    add_text = "\n".join("WIRE %d %d %d %d" % w for w in add_wires)
    if "TEXT " in text:
        text = text.replace("TEXT ", add_text + "\nTEXT ", 1)
    else:
        text = text + "\n" + add_text
    write_text(path, text.rstrip("\n") + "\n", enc=file_encoding(path))
    try:
        wires2, flags2, syms2 = parse_asc(path)
        after = tuple(sorted(nets_of(wires2, flags2, syms2)[0]))
        chk = t_check({"schematic": path})
        stats = _actual_wire_stats(path)
        if (after != before or not chk.get("ok") or not chk.get("layout_ok")
                or not chk.get("spacing_ok") or not stats or stats[2] != 0):
            write_text(path, raw, enc=file_encoding(path))
            return False
    except Exception:
        write_text(path, raw, enc=file_encoding(path))
        return False
    return True


def _tighten_asc_page(path, margin=192):
    """0.9.15：把 wired .asc 的几何整体左/上移到统一 margin，SHEET 按真实内容
    裁到内容 + margin。坐标整体平移，网络连接/符号相对位置完全不变；只改
    页面空白，不改电气。TEXT 的标题保留在页眉，指令移到新页底。"""
    try:
        raw = read_text(path)
    except Exception:
        return None
    lines = raw.splitlines()
    geo = []
    for i, ln in enumerate(lines):
        m = re.match(r"^(WIRE|FLAG|SYMBOL)\s+", ln)
        if not m:
            continue
        t = ln.split()
        if t[0] == "WIRE" and len(t) >= 5:
            geo.append((int(t[1]), int(t[2]))); geo.append((int(t[3]), int(t[4])))
        elif t[0] == "FLAG" and len(t) >= 3:
            geo.append((int(t[1]), int(t[2])))
        elif t[0] == "SYMBOL" and len(t) >= 4:
            geo.append((int(t[2]), int(t[3])))
    if not geo:
        return None
    minx, miny = min(x for x, y in geo), min(y for x, y in geo)
    maxx, maxy = max(x for x, y in geo), max(y for x, y in geo)
    dx, dy = margin - minx, margin - miny
    if dx == 0 and dy == 0:
        return None
    out = []
    directive_lines = []
    for ln in lines:
        if ln.startswith("SHEET "):
            continue
        t = ln.split()
        if t and t[0] == "WIRE" and len(t) >= 5:
            out.append("WIRE %d %d %d %d" % (int(t[1]) + dx, int(t[2]) + dy,
                                             int(t[3]) + dx, int(t[4]) + dy))
        elif t and t[0] == "FLAG" and len(t) >= 3:
            out.append("FLAG %d %d %s" % (int(t[1]) + dx, int(t[2]) + dy, " ".join(t[3:])))
        elif t and t[0] == "SYMBOL" and len(t) >= 4:
            out.append("SYMBOL %s %d %d %s" % (t[1], int(t[2]) + dx, int(t[3]) + dy, " ".join(t[4:])))
        elif t and t[0] == "TEXT" and "!" in ln:
            directive_lines.append(ln)
        elif t and t[0] == "TEXT":
            out.append(ln)  # 页眉标题保持原位置
        else:
            out.append(ln)
    # 页面尺寸：内容 + margin；保留 LTspice 的 16 栅格。
    sw = max(1024, int(math.ceil((maxx + dx + margin) / GRID) * GRID))
    sh = max(1024, int(math.ceil((maxy + dy + margin) / GRID) * GRID))
    # 指令统一放页底，避免裁页后被截掉。
    y0 = sh - 40 - 24 * len(directive_lines)
    for i, ln in enumerate(directive_lines):
        parts = ln.split("!", 1)
        text = parts[1] if len(parts) > 1 else ""
        out.append("TEXT 232 %d Left 1 !%s" % (y0 + i * 24, text))
    # SHEET 必须在第二行；插到 Version 后。
    if out and out[0].startswith("Version"):
        out.insert(1, "SHEET 1 %d %d" % (sw, sh))
    else:
        out.insert(0, "SHEET 1 %d %d" % (sw, sh))
    write_text(path, "\n".join(out) + "\n", enc="latin-1")
    return sw, sh


class _WireLay(_BlockLay):
    """传统长线布局：器件仍按块网格摆，但网络用正交 WIRE 实际连起来。
    每个引脚先拉 64 单位短线，再用 A* 在 16 栅格上把同网端点连成一棵树；
    线段避开符号体、别的网络和已有导线，因此不会出现线穿引脚/误连。
    """
    GAP = 192             # 0.9.10 视觉收口：列距从 256 收到 192
    LEAD = 64
    MARGIN = 512
    TURN_COST = 3
    CROSS_COST = 192
    SYMBOL_PAD = 32        # 0.9.10：走线离符号体更近，减少引脚短线外的空绕
    EDGE_COST = 0          # 硬禁区已保证不贴边；实验显示再加软代价会把弯数从 7 抬到 9

    def __init__(self, comps, ground, title, directives, out_hint, symbol_dirs=None):
        super().__init__(comps, ground, title, directives, out_hint, symbol_dirs)
        self.owners = {}          # (gx,gy) -> net key / "SYM"（兼容旧逻辑）
        self.cell_kind = {}       # "lead" / "route" / "symbol"
        self.cell_nets = {}       # cell -> {net}
        self.cell_dirs = {}       # cell -> {(dx,dy)} 已有走线方向
        self.terminals = {}       # net key -> [(x,y)] 引脚短线端点
        self.wire_nets = []       # 与 self.wires 一一对应的网络 key
        self.wire_corners = 0     # 最终 WIRE 图的全部直角拐点
        self.wires_before_postprocess = 0
        self.bends = 0
        self.crossings = 0
        self.failed_nets = []
        self._done = False
        self._maxgx = 0
        self._maxgy = 0
        self.edge_cells = set()   # 符号禁区外沿的一圈单元（只加代价，不封死）
        self.edge_normals = {}    # 外沿单元 -> {从符号指向该单元的法线}
        self.routing_passes = 0
        self.ripups = 0
        self._base_wires = []
        self._base_wire_nets = []
        self._base_owners = {}
        self._base_kind = {}
        self._base_nets = {}
        self._base_dirs = {}

    def _auto_rot(self, prep):
        """两脚件的方向由用途和信号流向共同决定：
        - 接电源/地的旁路件竖放（R0），地脚自然朝下；
        - 纯信号串联件横放，并让**上游节点**落在左边：
          A 上游 -> R270（A 左 B 右），B 上游 -> R90（B 左 A 右）。
        Q/M/X/V/I/B 保留原生方向，靠级列保证控制脚朝左。"""
        c = prep["comp"]; typ = c["type"].upper()
        if typ in ("Q", "M", "X", "V", "I", "B") or len(c["nodes"]) != 2:
            return "R0"
        nodes = [_auto_key(n) for n in c["nodes"]]
        has_p = any(_auto_is_power(n) and not _auto_is_gnd(n) for n in nodes)
        has_g = any(_auto_is_gnd(n) for n in nodes)
        if not has_p and not has_g and len(nodes) == 2:
            da = self.node_depth.get(nodes[0], 0)
            db = self.node_depth.get(nodes[1], 0)
            # 让深度浅的一端在左，走线不必从器件背面绕进来
            return "R90" if db < da else "R270"
        return "R0"

    def _apply_orientations(self):
        for prep in self._prepared:
            rot = prep.get("rot", "R0")
            if rot == "R0":
                prep["rot"] = "R0"
                continue
            loc = [tf(rot, lx, ly) for (lx, ly) in prep["loc"]]
            prep["loc"] = loc
            prep["minx"] = min(x for x, y in loc)
            prep["maxx"] = max(x for x, y in loc)
            prep["miny"] = min(y for x, y in loc)
            prep["maxy"] = max(y for x, y in loc)
            prep["rot"] = rot

    @staticmethod
    def _cell(x, y):
        return int(round(x / GRID)), int(round(y / GRID))

    def _mark_line(self, a, b, owner):
        x1, y1 = self._cell(*a); x2, y2 = self._cell(*b)
        dx = (1 if x2 > x1 else -1 if x2 < x1 else 0)
        dy = (1 if y2 > y1 else -1 if y2 < y1 else 0)
        x, y = x1, y1
        while True:
            self.owners.setdefault((x, y), owner)
            self.cell_kind.setdefault((x, y), "lead")
            self.cell_nets.setdefault((x, y), set()).add(owner)
            if (x, y) == (x2, y2):
                break
            x += dx; y += dy

    def _stage_map(self):
        """按信号流给器件分级：输入源是 0 级，有源器件的控制端往输出端推，
        无源两端件双向传播。只用于选列，不改变电气连接。"""
        power = set()
        for c in self.comps:
            for n in c["nodes"]:
                k = _auto_key(n)
                if _auto_is_gnd(k) or _auto_is_power(k):
                    power.add(k)
        incident = {}
        def link(a, b):
            if a == b or a in power or b in power:
                return
            incident.setdefault(a, []).append(b)
        for prep in self._prepared:
            c = prep["comp"]; typ = c["type"].upper()
            nodes = [_auto_key(n) for n in c["nodes"]]
            names = [str(n).upper() for n in prep["names"]]
            def idx(name):
                return names.index(name) if name in names else -1
            if typ == "Q":
                b = idx("B"); cc = idx("C"); e = idx("E")
                if b < 0: b = 1
                if cc < 0: cc = 0
                if e < 0: e = 2
                link(nodes[b], nodes[cc]); link(nodes[b], nodes[e])
            elif typ == "M":
                g = idx("G"); d = idx("D"); src = idx("S")
                if g < 0: g = 1
                if d < 0: d = 0
                if src < 0: src = 2
                link(nodes[g], nodes[d]); link(nodes[g], nodes[src])
            elif typ == "X":
                for i, a in enumerate(nodes):
                    for b in nodes[i + 1:]:
                        link(a, b); link(b, a)
            else:
                for i, a in enumerate(nodes):
                    for b in nodes[i + 1:]:
                        link(a, b); link(b, a)
        sources = set()
        for prep in self._prepared:
            c = prep["comp"]
            if c["type"].upper() in ("V", "I", "B"):
                for n in c["nodes"]:
                    k = _auto_key(n)
                    if k not in power:
                        sources.add(k)
        if not sources:
            # 没有独立源时，从扇出最大的信号网开始，至少保证有列可排
            deg = {}
            for n, outs in incident.items():
                deg[n] = len(outs)
            if deg:
                sources.add(max(deg, key=deg.get))
        depth = {n: 0 for n in sources}
        queue = list(sources)
        while queue:
            n = queue.pop(0)
            for m in incident.get(n, []):
                if m in depth and depth[m] <= depth[n] + 1:
                    continue
                depth[m] = depth[n] + 1
                queue.append(m)
        self.node_depth = dict(depth)
        stages = {}
        known = []
        for prep in self._prepared:
            c = prep["comp"]
            ds = [depth[_auto_key(n)] for n in c["nodes"] if _auto_key(n) in depth]
            st = max(ds) if ds else None
            stages[c["ref"]] = st
            if st is not None:
                known.append(st)
        fallback = (max(known) + 1) if known else 0
        for ref, st in list(stages.items()):
            if st is None:
                stages[ref] = 0
        return stages

    def _bias_dividers(self):
        """找“上臂接电源、下臂接地、中点接 Q 基极/M 栅极”的偏置分压对。"""
        rails = set()
        for c in self.comps:
            for n in c["nodes"]:
                k = _auto_key(n)
                if _auto_is_gnd(k) or _auto_is_power(k):
                    rails.add(k)
        r_by_net = {}
        ctrl = {}
        for prep in self._prepared:
            c = prep["comp"]; typ = c["type"].upper()
            nodes = [_auto_key(n) for n in c["nodes"]]
            names = [str(n).upper() for n in prep["names"]]
            if typ == "R":
                for n in nodes:
                    if n not in rails:
                        r_by_net.setdefault(n, []).append(prep)
            if typ in ("Q", "M"):
                for name, n in zip(names, nodes):
                    if (typ == "Q" and name == "B") or (typ == "M" and name == "G"):
                        ctrl[n] = (prep, name)
        out = {}
        for net, rs in r_by_net.items():
            if net not in ctrl or len(rs) != 2:
                continue
            upper = lower = None
            for r in rs:
                other = [n for n in [_auto_key(x) for x in r["comp"]["nodes"]] if n != net]
                if len(other) != 1:
                    upper = lower = None; break
                if _auto_is_power(other[0]) and not _auto_is_gnd(other[0]):
                    upper = r
                elif _auto_is_gnd(other[0]):
                    lower = r
            if upper is None or lower is None:
                continue
            active, pin_name = ctrl[net]
            out[active["comp"]["ref"]] = (net, upper, lower, pin_name)
        return out

    # ---- mixed-polarity BJT stage planner ---------------------------------
    def _qpin(self, prep, name):
        names = [str(x).upper() for x in prep["names"]]
        if name not in names:
            return None
        return _auto_key(prep["comp"]["nodes"][names.index(name)])

    def _passive_dist(self, seeds, block_rails=False):
        """沿两脚无源件传播的距离；用来判断 E/C 哪一端更靠近电源或地。
        不穿过晶体管，避免把 Q 的内部方向也算成一条通路。
        block_rails=True 时不允许经电源/地跳转，用于判断“输出链属于哪只 Q”，
        否则任何接地分压件都会显得离每只 Q 都很近。"""
        adj = {}
        for p in self._prepared:
            c = p["comp"]
            if c["type"].upper() not in ("R", "C", "L", "D", "V", "I", "B"):
                continue
            ns = [_auto_key(n) for n in c["nodes"]]
            if len(ns) != 2:
                continue
            if block_rails and any(_auto_is_power(n) or _auto_is_gnd(n) for n in ns):
                continue
            adj.setdefault(ns[0], []).append(ns[1])
            adj.setdefault(ns[1], []).append(ns[0])
        dist = {n: 0 for n in seeds}
        queue = list(seeds)
        while queue:
            n = queue.pop(0)
            for m in adj.get(n, []):
                if m not in dist:
                    dist[m] = dist[n] + 1
                    queue.append(m)
        return dist

    def _q_polarity(self, prep):
        sym = str(prep["comp"].get("symbol") or "").lower()
        val = str(prep["comp"].get("value") or "").upper()
        if "pnp" in sym or val.startswith(("BC857", "PZT", "MBTA92", "2SA")):
            return "PNP"
        if "npn" in sym or val.startswith(("BC846", "BC847", "MMBT", "MBTA42", "2SC")):
            return "NPN"
        e = self._qpin(prep, "E"); c = self._qpin(prep, "C")
        dp = self._passive_dist([n for n in self.node_all if _auto_is_power(n) and not _auto_is_gnd(n)])
        dg = self._passive_dist([n for n in self.node_all if _auto_is_gnd(n)])
        # PNP 的发射极更靠正电源；NPN 的发射极更靠地。
        if e is not None and c is not None:
            de = dp.get(e, 1 << 20); dc = dp.get(c, 1 << 20)
            ge = dg.get(e, 1 << 20); gc = dg.get(c, 1 << 20)
            if de < dc and de <= 3:
                return "PNP"
            if ge < gc and ge <= 1:
                return "NPN"
        return "NPN"

    def _active_rot(self, prep, base_side="left"):
        """Q 的方向：保证电源侧脚在符号上方、控制脚朝向信号来向。
        PNP 要发射极朝上；NPN 要集电极朝上。"""
        typ = self._q_polarity(prep)
        sym = str(prep["comp"].get("symbol") or "").lower()
        custom = sym not in ("npn", "pnp", "npn4", "pnp4", "nmos", "pmos", "nmos4", "pmos4")
        if typ == "PNP":
            return "R180" if base_side == "right" else "M180"
        if custom:
            return "M270" if base_side == "right" else "R270"
        return "M0" if base_side == "right" else "R0"

    def _set_mixed_rot(self, prep, rot):
        if prep.get("_mixed_rot"):
            return
        prep["rot"] = rot
        if rot != "R0":
            loc = [tf(rot, lx, ly) for (lx, ly) in prep["loc"]]
            prep["loc"] = loc
            prep["minx"] = min(x for x, y in loc)
            prep["maxx"] = max(x for x, y in loc)
            prep["miny"] = min(y for x, y in loc)
            prep["maxy"] = max(y for x, y in loc)
        prep["_mixed_rot"] = rot

    def _lead_rel(self, prep, name):
        names = [str(x).upper() for x in prep["names"]]
        idx = names.index(name)
        lx, ly = prep["loc"][idx]
        sx, sy = self._dir(prep, lx, ly, name)
        return lx + sx * self.LEAD, ly + sy * self.LEAD

    def _place_lead(self, prep, name, tx, ty, rot=None):
        """把某个引脚的短线端点放到 (tx,ty)，而不是把符号锚点硬塞过去。"""
        if rot:
            self._set_mixed_rot(prep, rot)
        rx, ry = self._lead_rel(prep, name)
        ax = int(round((tx - rx) / GRID) * GRID)
        ay = int(round((ty - ry) / GRID) * GRID)
        self._place_one(prep, ax, ay)
        rec = self.dev_records[-1]
        # 若符号体压到已有器件，沿 y 让开；连接仍由后面 A* 完成。
        for _k in range(8):
            bb = sym_bbox({"sym": rec["symbol"], "x": rec["x"], "y": rec["y"], "rot": rec["rot"]})
            if bb is None:
                break
            hit = False
            for r in self.dev_records[:-1]:
                rb = sym_bbox({"sym": r["symbol"], "x": r["x"], "y": r["y"], "rot": r["rot"]})
                if rb and bb[0] < rb[2] and bb[2] > rb[0] and bb[1] < rb[3] and bb[3] > rb[1]:
                    hit = True; break
            if not hit:
                break
            rec["y"] += 96
        return rec

    def _lead_global(self, prep, rec, name):
        rx, ry = self._lead_rel(prep, name)
        return rec["x"] + rx, rec["y"] + ry

    def _mixed_bjt(self):
        """混合极性 BJT 电路的分区布局。
        这不是给某张图写死坐标：先按拓扑识别互补/交叉耦合对，按信号流排簇，
        再把每个无源件分到最近的晶体管簇，簇内按“负载在上、发射极件在下、
        基极分压在控制脚侧、输出分压在集电极侧”摆位。"""
        qs = [p for p in self._prepared if str(p["comp"]["type"]).upper() == "Q"]
        if not (2 <= len(qs) <= 8):
            return False
        if any(str(p["comp"]["type"]).upper() in ("M", "J") for p in self._prepared):
            return False
        allowed = {"Q", "R", "C", "L", "D", "V", "I", "B", "X"}
        if any(str(p["comp"]["type"]).upper() not in allowed for p in self._prepared):
            return False
        self.node_all = {_auto_key(n) for p in self._prepared for n in p["comp"]["nodes"]}
        pols = [self._q_polarity(p) for p in qs]
        if "PNP" not in pols or "NPN" not in pols:
            return False

        # 共享两条非电源/地网络的 Q 视为一个交叉耦合对（电流镜、互补对、
        # 并联管都归并到同一簇，避免把配对管拆成上下两行）。
        parent = {p["comp"]["ref"]: p["comp"]["ref"] for p in qs}
        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra
        for i in range(len(qs)):
            for j in range(i + 1, len(qs)):
                sa = {_auto_key(n) for n in qs[i]["comp"]["nodes"]}
                sb = {_auto_key(n) for n in qs[j]["comp"]["nodes"]}
                shared = [n for n in (sa & sb)
                          if not _auto_is_gnd(n) and not _auto_is_power(n)]
                if len(shared) >= 2:
                    union(qs[i]["comp"]["ref"], qs[j]["comp"]["ref"])
        by_ref = {p["comp"]["ref"]: p for p in qs}
        groups = {}
        for ref in parent:
            groups.setdefault(find(ref), []).append(by_ref[ref])

        # 电压/电流源是仿真激励，不是晶体管簇里的无源件。它们单独放在
        # 左侧 source bay，靠同名 FLAG 接回主电路，避免把 V24 塞到 Q1
        # 集电极下面、把 VCTRL 压到 R8 上。
        sources = [p for p in self._prepared
                   if str(p["comp"]["type"]).upper() in ("V", "I", "B")]
        source_refs = {p["comp"]["ref"] for p in sources}

        # 信号流：A 的集电极经过一个无源件（或同网）到 B 的基极，则 A 在 B 左边。
        pass_links = {}
        for p in self._prepared:
            c = p["comp"]
            if c["type"].upper() not in ("R", "C", "L", "D"):
                continue
            ns = [_auto_key(n) for n in c["nodes"]]
            if len(ns) == 2:
                pass_links.setdefault(ns[0], set()).add(ns[1])
                pass_links.setdefault(ns[1], set()).add(ns[0])
        def reaches_one(a, b):
            return a == b or b in pass_links.get(a, set())
        edges = {}
        for ga, pa in groups.items():
            for gb, pb in groups.items():
                if ga == gb:
                    continue
                for qa in pa:
                    ca = self._qpin(qa, "C")
                    for qb in pb:
                        bb = self._qpin(qb, "B")
                        if ca and bb and reaches_one(ca, bb):
                            edges.setdefault(ga, set()).add(gb)
        order = []
        indeg = {g: 0 for g in groups}
        for a, bs in edges.items():
            for b in bs:
                indeg[b] = indeg.get(b, 0) + 1
        ready = sorted([g for g in groups if indeg.get(g, 0) == 0],
                       key=lambda g: min(qs.index(p) for p in groups[g]))
        while ready:
            g = ready.pop(0)
            order.append(g)
            for b in sorted(edges.get(g, []), key=lambda x: str(x)):
                indeg[b] -= 1
                if indeg[b] == 0:
                    ready.append(b)
        for g in groups:
            if g not in order:
                order.append(g)
        # 反了一个环时，按“基极带标签/无驱动”的簇优先，这里只做稳定兜底。
        self._mixed_groups = [groups[g] for g in order]
        self._mixed_order = [p["comp"]["ref"] for gg in self._mixed_groups for p in gg]

        # 每个簇的 C/B/E 网络集合，以及沿无源件到簇的距离。
        cluster_nets = []
        cluster_dist = []
        for grp in self._mixed_groups:
            ns = set()
            for p in grp:
                for pin in ("C", "B", "E"):
                    n = self._qpin(p, pin)
                    if n and not _auto_is_power(n) and not _auto_is_gnd(n):
                        ns.add(n)
            cluster_nets.append(ns)
            cluster_dist.append(self._passive_dist(list(ns), block_rails=True))
        owner = {}
        for p in self._prepared:
            c = p["comp"]
            if c["type"].upper() == "Q" or len(c["nodes"]) != 2:
                continue
            if c["ref"] in source_refs:
                continue
            ns = [_auto_key(n) for n in c["nodes"]]
            scores = []
            for ci, grp in enumerate(self._mixed_groups):
                s = 0
                for n in ns:
                    for q in grp:
                        if n == self._qpin(q, "C"):
                            s = max(s, 120)
                        elif n == self._qpin(q, "E"):
                            # 只有另一端是电源/地时才算发射极件；否则这只是
                            # 输出分压链里碰巧落到地的一个脚。
                            other = [x for x in ns if x != n]
                            if any(_auto_is_power(x) or _auto_is_gnd(x) for x in other):
                                s = max(s, 100)
                        elif n == self._qpin(q, "B"):
                            s = max(s, 90)
                    if n in cluster_nets[ci]:
                        s += 15
                d = min([cluster_dist[ci].get(n, 1 << 20) for n in ns] or [1 << 20])
                if d < (1 << 20):
                    s += max(0, 45 - 15 * d)
                scores.append(s)
            ci = max(range(len(scores)), key=lambda k: (scores[k], -k))
            if scores[ci] <= 0:
                ci = 0
            owner[c["ref"]] = ci
        # X/连接器：按与簇网络的接近程度归到输出簇，统一放到页面最右。
        xs = [p for p in self._prepared if str(p["comp"]["type"]).upper() == "X"]
        for xp in xs:
            ns = [_auto_key(n) for n in xp["comp"]["nodes"]]
            best, bi = -1, 0
            for ci in range(len(self._mixed_groups)):
                d = min([cluster_dist[ci].get(n, 1 << 20) for n in ns] or [1 << 20])
                s = 60 - 10 * d if d < (1 << 20) else 0
                if s > best:
                    best, bi = s, ci
            owner[xp["comp"]["ref"]] = bi

        self._mixed_parts = {i: [] for i in range(len(self._mixed_groups))}
        for p in self._prepared:
            ref = p["comp"]["ref"]
            if p["comp"]["type"].upper() == "X" or ref in source_refs:
                continue
            if ref in owner:
                self._mixed_parts[owner[ref]].append(p)
        self._mixed_place_clusters(xs, sources)
        return True

    def _mixed_place_clusters(self, xs, sources=None):
        self.Y_TOP = 256
        self.Y_GND = 1440
        self._mixed_base_y = 1024
        cursor = 256
        for ci, grp in enumerate(self._mixed_groups):
            parts = self._mixed_parts.get(ci, [])
            if len(grp) >= 2:
                pair = self._place_mixed_pair(grp, parts, cursor, self._mixed_base_y)
                cursor = pair + 320
            else:
                q = grp[0]
                self._place_mixed_single(q, parts, cursor, self._mixed_base_y)
                cursor += 640
        # 连接器统一右置，引脚保持朝左，不让它挤进输出分压链。
        x = cursor + 64
        for xp in xs:
            self._set_mixed_rot(xp, "R0")
            self._place_one(xp, x - xp["minx"], self._mixed_base_y + 128)
            x += 192
        self._mixed_cursor = x
        self._mixed_place_sources(sources or [])
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y_GND + 192] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))

    def _mixed_place_sources(self, sources):
        """把 V/I 仿真源放在左侧 source bay。
        电源源用 P 脚朝上的竖放符号，P 脚落 +VCC FLAG；信号源放在它驱动
        的那个网络最左端左侧 320，保证 A* 只需走一小段就能接上。"""
        bay_x = self.X0 + 160
        slot = 0
        for p in sources:
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            names = [str(x).upper() for x in p["names"]]
            if "P" not in names or "N" not in names:
                continue
            pwr = next((n for n in ns if _auto_is_power(n) and not _auto_is_gnd(n)), None)
            sig = next((n for n in ns if not _auto_is_power(n) and not _auto_is_gnd(n)), None)
            if pwr:
                # 电源源贴着该电源网最上面的一个负载引脚放，避免源孤零零
                # 漂在页面左上角；P 脚留 128 的竖直空间，靠同名电源 FLAG 连接。
                terms = list(dict.fromkeys(self.terminals.get(pwr, [])))
                if terms:
                    t = min(terms, key=lambda q: (q[1], q[0]))
                    tx, ty = t[0] - 64, t[1] - 128
                else:
                    t = None
                    tx, ty = bay_x, self.Y_TOP - 192 + slot * 192
                self._place_lead(p, "P", tx, ty, "R0")
                slot += 1
                continue
            if sig:
                terms = list(dict.fromkeys(self.terminals.get(sig, [])))
                if terms:
                    t = min(terms, key=lambda q: (q[0], q[1]))
                    # 符号体在 P 脚下方；放左 320，留 64 的走线空间。
                    tx = max(self.X0 + 64, t[0] - 320)
                    ty = t[1]
                else:
                    tx, ty = bay_x, self.Y_TOP + slot * 192
                self._place_lead(p, "P", tx, ty, "R0")
                slot += 1
                continue
            # 没有明确电源/信号端的源（少见）：放 source bay 最下方。
            tx, ty = bay_x, self.Y_TOP + slot * 192
            self._place_lead(p, "P", tx, ty, "R0")
            slot += 1

    def _pin_for_net(self, prep, net):
        names = [str(x).upper() for x in prep["names"]]
        for i, n in enumerate(prep["comp"]["nodes"]):
            if _auto_key(n) == net:
                return names[i]
        return None

    def _place_mixed_single(self, q, parts, origin, base_y):
        self._set_mixed_rot(q, self._active_rot(q, "left"))
        self._place_one(q, origin + 256, base_y)
        qb = self._lead_global(q, self.dev_records[-1], "B")
        qc = self._lead_global(q, self.dev_records[-1], "C")
        qe = self._lead_global(q, self.dev_records[-1], "E")
        bnet, cnet, enet = self._qpin(q, "B"), self._qpin(q, "C"), self._qpin(q, "E")
        ctrl, emit, out = [], [], []
        for p in parts:
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            if bnet in ns:
                ctrl.append(p)
            elif enet in ns:
                emit.append(p)
            elif cnet in ns:
                out.append(p)
            else:
                out.append(p)
        # 控制脚：分压上臂（非地）在基极上方，下臂（地）在基极下方。
        upper = [p for p in ctrl if not any(_auto_is_gnd(_auto_key(n)) for n in p["comp"]["nodes"])]
        lower = [p for p in ctrl if any(_auto_is_gnd(_auto_key(n)) for n in p["comp"]["nodes"])]
        for i, p in enumerate(upper):
            pin = self._pin_for_net(p, bnet) or "B"
            # 基极脚落在符号体下方 -> 符号体在上方；反之在下。
            rot = "R180" if pin == "A" else "R0"
            dx = 0 if i == 0 else (64 if i % 2 else -64) * ((i + 1) // 2)
            self._place_lead(p, pin, qb[0] + dx, qb[1], rot)
        for i, p in enumerate(lower):
            pin = self._pin_for_net(p, bnet) or "A"
            rot = "R0" if pin == "A" else "R180"
            dx = 0 if i == 0 else (64 if i % 2 else -64) * ((i + 1) // 2)
            self._place_lead(p, pin, qb[0] + dx, qb[1], rot)
        for i, p in enumerate(emit):
            pin = self._pin_for_net(p, enet) or "A"
            dx = 0 if i == 0 else (64 if i % 2 else -64) * ((i + 1) // 2)
            self._place_lead(p, pin, qe[0] + dx, qe[1], "R0")
        # 集电极件：负载在上方，并按 x 错开，避免两只上拉电阻叠一起。
        for i, p in enumerate(out):
            pin = self._pin_for_net(p, cnet) or "B"
            dx = 0 if i == 0 else (64 if i % 2 else -64) * ((i + 1) // 2)
            self._place_lead(p, pin, qc[0] + dx, qc[1], "R0")

    def _place_mixed_pair(self, grp, parts, origin, base_y):
        # 找出“输出独有”的下管和“控制共享”的上管；交叉耦合对按上下叠放。
        shared = set(_auto_key(n) for n in grp[0]["comp"]["nodes"])
        for q in grp[1:]:
            shared &= set(_auto_key(n) for n in q["comp"]["nodes"])
        shared = [n for n in shared if not _auto_is_power(n) and not _auto_is_gnd(n)]
        def uniq_out(q):
            c = self._qpin(q, "C")
            return c if c not in shared else None
        lowers = [q for q in grp if uniq_out(q)]
        lower = lowers[0] if lowers else grp[0]
        upper = next(q for q in grp if q is not lower)
        self._set_mixed_rot(lower, self._active_rot(lower, "left"))
        self._place_one(lower, origin + 256, base_y + 128)
        self._set_mixed_rot(upper, self._active_rot(upper, "right"))
        self._place_one(upper, origin + 256, base_y - 192)
        qb = self._lead_global(lower, self.dev_records[-2], "B")
        qc = self._lead_global(lower, self.dev_records[-2], "C")
        qe = self._lead_global(lower, self.dev_records[-2], "E")
        ue = self._lead_global(upper, self.dev_records[-1], "E")
        bnet, cnet, enet = self._qpin(lower, "B"), self._qpin(lower, "C"), self._qpin(lower, "E")
        # 上管的 C/B 与下管的 B/E 是同一对交叉节点，尽量对齐成两条短竖线。
        ux = upper["comp"]["ref"]
        rec_u = next(r for r in self.dev_records if r["ref"] == ux)
        uc = self._lead_global(upper, rec_u, "C")
        ub = self._lead_global(upper, rec_u, "B")
        ctrl, emit, out = [], [], []
        for p in parts:
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            if bnet in ns:
                ctrl.append(p)
            elif enet in ns:
                emit.append(p)
            elif cnet in ns:
                out.append(p)
            else:
                out.append(p)
        # 发射极/控制脚件放在下管左右外侧，不压住上管符号体。
        for i, p in enumerate(emit):
            pin = self._pin_for_net(p, enet) or "B"
            self._place_lead(p, pin, qe[0] - 192 - 64 * i, qe[1], "R0")
        for i, p in enumerate(ctrl):
            pin = self._pin_for_net(p, bnet) or "B"
            self._place_lead(p, pin, qb[0] - 64, qb[1] + 192 + 96 * i, "R0")
        # 输出链从下管 C 向右展开。先放“从 C 接到一个新内部网”的串联件，
        # 其余落在同一内部网上的对地/标签件并排挂在那个节点上，不能串成
        # 一条把地当前级的假链。
        chain_x = qc[0] + 144
        chain_y = qc[1]
        chain_net = cnet
        slot = 0
        series_done = False
        # 只有“另一端还有别的输出件也接”的网才继续串联；单脚测试点/标签
        # 不把链推到新网，否则会把标签件错当成下一级。
        out_net_count = {}
        for p in out:
            for n in [_auto_key(x) for x in p["comp"]["nodes"]]:
                if n != cnet:
                    out_net_count[n] = out_net_count.get(n, 0) + 1
        for p in out:
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            typ = str(p["comp"]["type"]).upper()
            if typ == "D" and (cnet in ns):
                # 二极管横放，A 左 K 右；放在集电极引线上方 64，避开右侧
                # R47 分压链的水平通道，A 端用一根短竖线接回集电极。
                self._place_lead(p, "A", qc[0] + 64, qc[1] - 96, "R270")
                continue
            if not series_done and cnet in ns:
                self._place_lead(p, "A", chain_x, chain_y, "R0")
                rec = self.dev_records[-1]
                chain_y = self._lead_global(p, rec, "B")[1]
                chain_net = next((n for n in ns if n != cnet), chain_net)
                series_done = True
                continue
            if chain_net in ns:
                other = next((n for n in ns if n != chain_net), None)
                if (other is not None and not (_auto_is_gnd(other) or _auto_is_power(other))
                        and out_net_count.get(other, 0) >= 2):
                    # 同网串联继续往下：接到新网才算下一级。
                    self._place_lead(p, "A", chain_x, chain_y, "R0")
                    rec = self.dev_records[-1]
                    chain_y = self._lead_global(p, rec, "B")[1]
                    chain_net = other
                else:
                    # 对地电容/分压下臂/测试点：并排挂在当前节点，不再串行。
                    px = chain_x + 96 * slot
                    self._place_lead(p, "A", px, chain_y, "R0")
                    slot += 1
                continue
            # 兜底：没有识别出关系的件仍挂到输出节点，避免丢件。
            self._place_lead(p, "A", chain_x + 96 * slot, chain_y, "R0")
            slot += 1
        return origin + 256 + 512

    def _place_one(self, prep, ax, ay):
        ax = int(round(ax / GRID) * GRID); ay = int(round(ay / GRID) * GRID)
        c = prep["comp"]
        rec = {"ref": c["ref"], "symbol": c["symbol"], "value": c["value"],
               "params": c.get("params") or [],
               "x": int(ax), "y": int(ay), "rot": prep.get("rot", "R0"), "pins": []}
        minx = ax + prep["minx"] - self.SYMBOL_PAD
        maxx = ax + prep["maxx"] + self.SYMBOL_PAD
        miny = ay + prep["miny"] - self.SYMBOL_PAD
        maxy = ay + prep["maxy"] + self.SYMBOL_PAD
        sym_cells = set()
        for gx in range(self._cell(minx, miny)[0], self._cell(maxx, maxy)[0] + 1):
            for gy in range(self._cell(minx, miny)[1], self._cell(maxx, maxy)[1] + 1):
                sym_cells.add((gx, gy))
                self.owners.setdefault((gx, gy), "SYM")
                self.cell_kind.setdefault((gx, gy), "symbol")
        # 符号禁区外沿的一圈：只加代价，不封死；把走线推到两列器件的缝中间
        for (gx, gy) in sym_cells:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nc = (gx + dx, gy + dy)
                if nc in sym_cells:
                    continue
                if self.owners.get(nc) == "SYM" or self.cell_kind.get(nc) == "lead":
                    continue
                self.edge_cells.add(nc)
                self.edge_normals.setdefault(nc, set()).add((dx, dy))
        for name, (lx, ly) in zip(prep["names"], prep["loc"]):
            px, py = int(ax) + lx, int(ay) + ly
            sx, sy = self._dir(prep, lx, ly, name)
            ex, ey = px + sx * self.LEAD, py + sy * self.LEAD
            node = _auto_key(c["nodes"][prep["names"].index(name)])
            self.wires.append((px, py, ex, ey))
            self.wire_nets.append(node)
            self._mark_line((px, py), (ex, ey), node)
            self.terminals.setdefault(node, []).append((ex, ey))
            rec["pins"].append(((px, py), name, node))
        self.dev_records.append(rec)
        return rec


    def _place_current_mirror(self):
        """BJT 电流镜：Q1/Q2 共基极、共地，左支 IREF、右支 RLOAD。
        按两条竖直支路左右对称摆，避免通用列布局把 Q1 放到 Q2 下方。
        只接管“两 Q + 一个电流源 + 一个负载电阻 + 一个 VCC 源”的标准结构。"""
        qs = [p for p in self._prepared if str(p["comp"]["type"]).upper() == "Q"]
        if len(qs) != 2:
            return False
        def node(p, name):
            names = [str(x).upper() for x in p["names"]]
            return _auto_key(p["comp"]["nodes"][names.index(name)]) if name in names else None
        q1, q2 = qs
        b1, b2 = node(q1, "B"), node(q2, "B")
        e1, e2 = node(q1, "E"), node(q2, "E")
        c1, c2 = node(q1, "C"), node(q2, "C")
        if not b1 or b1 != b2 or not c1 or not c2 or c1 == c2:
            return False
        if e1 != e2 or not _auto_is_gnd(e1):
            return False
        # Q1 侧是电流源 IREF，Q2 侧是电源到集电极的电阻 RLOAD
        src = load = None
        vcc = None
        for p in self._prepared:
            if p in (q1, q2):
                continue
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            typ = str(p["comp"]["type"]).upper()
            if typ in ("V", "I") and any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns) and any(_auto_is_gnd(n) for n in ns):
                vcc = p
                continue
            if typ == "I" and c1 in ns and any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns):
                src = p
            elif typ == "R" and c2 in ns and any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns):
                load = p
        if src is None or load is None or vcc is None:
            return False
        allowed_refs = {p["comp"]["ref"] for p in (q1, q2, src, load, vcc)}
        if len(allowed_refs) != len(self._prepared):
            return False
        maxw = max((p["maxx"] - p["minx"] + 2 * self.PAD) for p in self._prepared)
        cw = int(math.ceil((maxw + self.GAP) / GRID) * GRID)
        x1 = self.X0 + 2 * cw
        x2 = x1 + 384
        qy = self.Y0 + 1024
        load_y = qy - 512
        vcc_y = load_y - 256
        plan = [(vcc, x1, vcc_y), (src, x1, load_y), (load, x2, load_y),
                (q1, x1, qy), (q2, x2, qy)]
        for p, x, y in plan:
            self._place_one(p, x, y)
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y0 + 512] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))
        return True

    def _place_diff_pair(self):
        """专治差分对：两只同型 Q 共发射极/源极、各自有集电极负载，
        却共享同一个尾电流。按左右两条支路对称摆，而不是把 Q1/Q2 叠成一列。"""
        qs = [p for p in self._prepared if p["comp"]["type"].upper() == "Q"]
        if len(qs) != 2:
            return False
        q1, q2 = qs
        def nm(p): return [str(x).upper() for x in p["names"]]
        if "B" not in nm(q1) or "B" not in nm(q2):
            return False
        shared = set(_auto_key(n) for n in q1["comp"]["nodes"]) & set(_auto_key(n) for n in q2["comp"]["nodes"])
        shared = [n for n in shared if not _auto_is_power(n) and not _auto_is_gnd(n)]
        if len(shared) != 1:
            return False
        if nm(q1)[q1["names"].index("E")] != "E" or nm(q2)[q2["names"].index("E")] != "E":
            return False
        def one_node(p, name):
            names = [str(x).upper() for x in p["names"]]
            return _auto_key(p["comp"]["nodes"][names.index(name)]) if name in names else None
        b1, b2 = one_node(q1, "B"), one_node(q2, "B")
        c1, c2 = one_node(q1, "C"), one_node(q2, "C")
        if not b1 or not b2 or b1 == b2 or not c1 or not c2 or c1 == c2:
            return False
        def load_for(net):
            for p in self._prepared:
                if p["comp"]["type"].upper() != "R":
                    continue
                ns = [_auto_key(n) for n in p["comp"]["nodes"]]
                if net in ns and any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns):
                    return p
            return None
        def src_for(net):
            for p in self._prepared:
                if p["comp"]["type"].upper() not in ("V", "I"):
                    continue
                ns = [_auto_key(n) for n in p["comp"]["nodes"]]
                if net in ns and any(_auto_is_gnd(n) for n in ns):
                    return p
            return None
        r1, r2 = load_for(c1), load_for(c2)
        s1, s2 = src_for(b1), src_for(b2)
        tail = None
        for p in self._prepared:
            if p in (q1, q2, r1, r2, s1, s2):
                continue
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            if shared[0] in ns and any(_auto_is_gnd(n) or _auto_is_power(n) for n in ns):
                tail = p; break
        refs = {p["comp"]["ref"] for p in (q1, q2, r1, r2, s1, s2, tail) if p is not None}
        if None in (r1, r2, s1, s2, tail) or len(refs) != len(self._prepared):
            return False
        maxw = max((p["maxx"] - p["minx"] + 2 * self.PAD) for p in self._prepared)
        cw = int(math.ceil((maxw + self.GAP) / GRID) * GRID)
        qx = self.X0 + 2 * cw
        qx2 = qx + 320
        load_y = self.Y0 + 256
        qy = self.Y0 + 1024
        sx = self.X0 + 256
        sy1 = load_y + 64
        sy2 = qy + 384
        tail_x = (qx + qx2) // 2
        tail_y = qy + 384
        plan = [(s1, sx, sy1), (s2, sx, sy2),
                (r1, qx, load_y), (r2, qx2, load_y),
                (q1, qx, qy), (q2, qx2, qy),
                (tail, tail_x, tail_y)]
        for p, x, y in plan:
            self._place_one(p, x, y)
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y0 + 512] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))
        return True

    def _place_mos_diff_pair(self):
        """MOS 差分对（含 PMOS 镜像负载）：M1/M2 共用源极，各自漏极有
        上拉负载，栅极各有一个输入源，源极有尾电流。按左右对称摆，
        避免通用列布局把 M1/M2/M3/M4 竖着堆成一条 2700 高的长链。"""
        ms = [p for p in self._prepared if str(p["comp"]["type"]).upper() == "M"]
        if len(ms) < 2:
            return False
        def nm(p):
            return [str(x).upper() for x in p["names"]]
        def node(p, name):
            ns = [_auto_key(x) for x in p["comp"]["nodes"]]
            return ns[[str(x).upper() for x in p["names"]].index(name)]
        a = b = None
        for i in range(len(ms)):
            for j in range(i + 1, len(ms)):
                p, q = ms[i], ms[j]
                if any(n not in nm(p) for n in ("G", "D", "S")) or any(n not in nm(q) for n in ("G", "D", "S")):
                    continue
                shared0 = set(_auto_key(n) for n in p["comp"]["nodes"]) & set(_auto_key(n) for n in q["comp"]["nodes"])
                shared0 = [n for n in shared0 if not _auto_is_power(n) and not _auto_is_gnd(n)]
                if (len(shared0) == 1 and node(p, "S") == shared0[0]
                        and node(q, "S") == shared0[0]
                        and node(p, "G") != node(q, "G")
                        and node(p, "D") != node(q, "D")):
                    a, b = p, q
                    break
            if a is not None:
                break
        if a is None or b is None:
            return False
        shared = [node(a, "S")]
        g1, g2 = node(a, "G"), node(b, "G")
        d1, d2 = node(a, "D"), node(b, "D")
        used = {id(a), id(b)}
        def load_for(drain):
            for p in self._prepared:
                if id(p) in used:
                    continue
                ns = [_auto_key(n) for n in p["comp"]["nodes"]]
                if drain not in ns:
                    continue
                if any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns):
                    return p
            return None
        loads = [load_for(d1), load_for(d2)]
        if any(x is None for x in loads):
            return False
        used.update(id(x) for x in loads)
        def input_for(gate):
            for p in self._prepared:
                if id(p) in used or str(p["comp"]["type"]).upper() not in ("V", "I"):
                    continue
                ns = [_auto_key(n) for n in p["comp"]["nodes"]]
                if gate in ns and any(_auto_is_gnd(n) for n in ns):
                    return p
            return None
        inputs = [input_for(g1), input_for(g2)]
        if any(x is None for x in inputs):
            return False
        used.update(id(x) for x in inputs)
        tail = None
        for p in self._prepared:
            if id(p) in used:
                continue
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            if shared[0] in ns and any(_auto_is_gnd(n) or _auto_is_power(n) for n in ns):
                tail = p
                break
        if tail is None:
            return False
        used.add(id(tail))
        powers = []
        for p in self._prepared:
            if id(p) in used:
                continue
            ns = [_auto_key(n) for n in p["comp"]["nodes"]]
            if (str(p["comp"]["type"]).upper() in ("V", "I")
                    and any(_auto_is_power(n) and not _auto_is_gnd(n) for n in ns)
                    and any(_auto_is_gnd(n) for n in ns)):
                powers.append(p)
        extras = [p for p in self._prepared if id(p) not in used and id(p) not in {id(q) for q in powers}]
        # 只接管“标准差分对 + 负载 + 输入 + 尾电流 + 电源 + 至多一个输出负载”；
        # 其他混杂器件交回通用列布局，避免硬塞。
        if len(extras) > 1 or not powers:
            return False
        cw = int(math.ceil((max((p["maxx"] - p["minx"] + 2 * self.PAD) for p in self._prepared) + self.GAP) / GRID) * GRID)
        x1 = self.X0 + 2 * cw
        x2 = x1 + 384
        pair_y = self.Y0 + 1024
        load_y = pair_y - 512
        # 输入源分别放在两只输入管的外侧、与栅极同一高度：VINP 在 M1
        # 左边，VINN 在 M1/M2 之间靠 M2 侧，栅极线都是短水平线，不再
        # 从远处垂直穿过 D1/S 母线。
        input_x1 = x1 - 320
        input_x2 = x2 - 192
        input_y1 = pair_y + 64
        input_y2 = pair_y + 64
        tail_x = (x1 + x2) // 2
        tail_y = pair_y + 384
        power_x = self.X0 + 256
        power_y = self.Y0 + 128
        plan = [(inputs[0], input_x1, input_y1), (inputs[1], input_x2, input_y2),
                (loads[0], x1, load_y), (loads[1], x2, load_y),
                (a, x1, pair_y), (b, x2, pair_y),
                (tail, tail_x, tail_y), (powers[0], power_x, power_y)]
        if extras:
            plan.append((extras[0], x2 + 512, pair_y + 256))
        for p, x, y in plan:
            self._place_one(p, x, y)
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y0 + 512] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))
        return True

    def _component_anchor_plans(self):
        """把带 X 子电路边的两脚件贴到 X 对应端口：源（V/I）和单端接地
        无源件（R/C/L/D）都不留在第 0 列纵向堆一页。仅改变符号位置，
        不改变任何节点/引脚映射。"""
        xs = [p for p in self._prepared if str(p["comp"]["type"]).upper() == "X"]
        if not xs:
            return {}
        plans = {}
        slots = {}
        for prep in self._prepared:
            c = prep["comp"]
            typ = str(c["type"]).upper()
            if typ not in ("V", "I", "R", "C", "L", "D") or len(c["nodes"]) != 2:
                continue
            keys = [_auto_key(n) for n in c["nodes"]]
            if not any(_auto_is_gnd(k) for k in keys):
                continue
            other = next((k for k in keys if not _auto_is_gnd(k)), None)
            if not other:
                continue
            # 无源件只贴信号节点，不搬电源去耦/电源轨上的旁路件。
            if typ not in ("V", "I") and _auto_is_power(other):
                continue
            for xp in xs:
                hit = None
                for i, n in enumerate(xp["comp"]["nodes"]):
                    if _auto_key(n) == other:
                        hit = i
                        break
                if hit is None:
                    continue
                # 取 X 符号中心，按端口落在左半/右半边决定源放哪一侧。
                # 电源脚在 X 的右侧上下角，信号脚在左侧，因此不会把源塞进符号体。
                cx = (xp["minx"] + xp["maxx"]) / 2.0
                lx, ly = xp["loc"][hit]
                # 电源/地引脚一律放 X 的右侧；信号脚按实际左右半区。
                pname = str(xp["names"][hit]).upper()
                is_rail = (pname in ("VP", "VN", "V+", "V-", "VCC", "VDD", "VSS", "VEE")
                           or _auto_is_power(other))
                side = 1 if is_rail else (-1 if lx <= cx else 1)
                # 电源源共用一条右侧竖槽；无源件另用一条，避免 R1 被
                # V3/V4 的槽序推到页面最右边。
                slot_key = (xp["comp"]["ref"], side,
                            "rail" if (typ in ("V", "I") and is_rail) else "part")
                if typ in ("V", "I") and is_rail:
                    slot = 0
                else:
                    slot = slots.get(slot_key, 0)
                    slots[slot_key] = slot + 1
                plans[c["ref"]] = {"anchor": xp["comp"]["ref"],
                                    "net": other, "pin": xp["names"][hit],
                                    "side": side, "slot": slot,
                                    "rail": bool(is_rail),
                                    "load": bool(side > 0 and not is_rail
                                                 and typ in ("R", "C", "L")
                                                 and pname.upper().startswith("OUT"))}
                break
        return plans

    def _place_anchored_components(self, plans):
        recs = {rec["ref"]: rec for rec in self.dev_records}
        placed_refs = set(recs)
        for prep in self._prepared:
            c = prep["comp"]
            plan = plans.get(c["ref"])
            if not plan or c["ref"] in placed_refs:
                continue
            anchor = recs.get(plan["anchor"])
            if anchor is None:
                continue
            other = plan["net"]
            typ = str(c["type"]).upper()
            # 源的 + / - 引脚在本符号的 loc 中；对准 X 的对应引脚 y，
            # 左右方向留出 192 的走线通道。
            idx = next((i for i, n in enumerate(c["nodes"]) if _auto_key(n) == other), None)
            if idx is None:
                continue
            lx, ly = prep["loc"][idx]
            pin = next((p for p in anchor["pins"] if p[1] == plan["pin"]), None)
            if pin is None:
                continue
            # 不依赖 .asy 几何缓存（自定义 X 可能没有缓存）；以 X 引脚坐标为锚，
            # 源体离引脚 256/192 单位，足以避开符号体。
            tx, ty = pin[0]
            slot = int(plan.get("slot", 0))
            if plan.get("rail"):
                # 电源源统一放在 X 符号右侧的电源槽；若 OUT 有接地负载，
                # 就把电源槽再右移一槽，给输出线留出直线通道。
                has_load = any((pp.get("load") and pp.get("anchor") == anchor["ref"])
                               for pp in plans.values())
                ax = anchor["x"] + (512 if has_load else 320) + slot * 192
            elif plan["side"] < 0:
                # 左侧信号源按“远槽先占”排，槽距 288，保证 SIN(...) 文本
                # 不压到相邻源；第一个源在远槽，避免第二源的线穿过它。
                # 左侧接地电容（例如 Sallen-Key 的 C2）不需要留出源的
                # 文本宽度，贴到 X 左缘即可，避免把 N2 回路拉到页面左下。
                if typ == "C":
                    ax = tx - 256 + slot * 288
                elif typ in ("R", "L", "D"):
                    # 左侧 R/L/D 只是负载/去耦，不需要给源文本留 448；
                    # 贴到 X 左缘一个走线通道即可，避免 nested X 的 R1
                    # 被推到前一级 X 的符号体里。
                    ax = tx - 288 + slot * 192
                else:
                    ax = tx - 448 + slot * 288
            else:
                # 右侧无源件（例如运放负载 R1）紧贴 X 的右侧；电源源
                # 再放到它右边，输出线才能径直拉过去。
                ax = tx + 128 + slot * 192
            ay = ty - ly
            # 右侧两脚无源件的 A 脚引线默认朝上；把符号体再下移一个
            # LEAD，让 A 脚的引线端点正好落在 X 的 OUT 引线高度上，
            # 输出线可以直接水平过去，而不是先上翻 64 再折回来。
            if plan["side"] > 0 and typ in ("R", "C", "L"):
                ay += self.LEAD
            elif plan["side"] < 0 and typ == "C":
                # 左侧接地电容的 A 脚引线朝上；下移一个 LEAD，让 A 脚
                # 端点与 X 左缘引线端点同高，N2 可直接水平接过去。
                ay += self.LEAD
            ax = int(round(ax / GRID) * GRID)
            ay = int(round(ay / GRID) * GRID)
            # 0.9.13：锚定件不能压进 X 符号体。此前右侧 R/C 以 X 引脚
            # 端点为准 +128，遇到较宽的层次块时 R1 会压住 V+/10k 引脚文字。
            # 这里用真实符号 bbox 做一次外推，只沿 x 移动，保持引脚同高。
            ab = sym_bbox({"sym": anchor["symbol"], "x": anchor["x"],
                           "y": anchor["y"], "rot": anchor["rot"]})
            pb = sym_bbox({"sym": c["symbol"], "x": ax, "y": ay,
                           "rot": str(prep.get("rot", "R0"))})
            if ab and pb and pb[0] < ab[2] and pb[2] > ab[0] and pb[1] < ab[3] and pb[3] > ab[1]:
                gap = 128
                if plan["side"] > 0:
                    ax += ab[2] + gap - pb[0]
                else:
                    ax += ab[0] - gap - pb[2]
                ax = int(round(ax / GRID) * GRID)
            if plan.get("rail"):
                # 同一 X 的正负电源引脚间距可能小于符号体高度；沿 y
                # 错开 192，避免 V3/V4 两个圆圈叠在同一点。
                for r in self.dev_records:
                    if abs(r["x"] - ax) < 64 and abs(r["y"] - ay) < 160:
                        ay = r["y"] + 192
                        break
            # 同一侧两个源可能因引脚 y 太接近而叠在一起；向下错开 128。
            for r in self.dev_records:
                rb = sym_bbox({"sym": r["symbol"], "x": r["x"], "y": r["y"], "rot": r["rot"]})
                if rb is None:
                    continue
                sb = (ax - 48, ay, ax + 48, ay + 112)
                if sb[0] < rb[2] and sb[2] > rb[0] and sb[1] < rb[3] and sb[3] > rb[1]:
                    ay += 128
                    break
            self._place_one(prep, ax, ay)

    def _place_power_sources(self, refs):
        """0.9.14：把未锚定到 X 的 V 电源贴到它供电的第一个负载旁边。
        只选一个真实同网引脚，横向优先；电源引脚与目标引脚同高/同列时
        补一根无遮挡的短 WIRE，让 V2/VDD 不再孤零零留在第 0 列。
        只接管电源源，不碰输入信号源、I 源和 X 锚定源。"""
        refs = set(refs or [])
        if not refs:
            return
        placed = {rec["ref"] for rec in self.dev_records}
        boxes = []
        for rec in self.dev_records:
            bb = sym_bbox({"sym": rec["symbol"], "x": rec["x"], "y": rec["y"], "rot": rec["rot"]})
            if bb:
                boxes.append(bb)
        def free(bb):
            if not bb:
                return False
            return not any(bb[0] < b[2] and bb[2] > b[0] and bb[1] < b[3] and bb[3] > b[1]
                           for b in boxes)
        for prep in self._prepared:
            ref = prep["comp"]["ref"]
            if ref not in refs or ref in placed:
                continue
            c = prep["comp"]
            ns = [_auto_key(n) for n in c["nodes"]]
            pwr = next((n for n in ns if _auto_is_power(n) and not _auto_is_gnd(n)), None)
            if not pwr or not any(_auto_is_gnd(n) for n in ns):
                continue
            # 目标必须是引脚短线的端点，不是符号内部坐标；否则会
            # 补出一根起点落在符号体里的 orphan WIRE。
            targets = list(dict.fromkeys(self.terminals.get(pwr, [])))
            if not targets:
                continue
            pidx = next(i for i, n in enumerate(c["nodes"]) if _auto_key(n) == pwr)
            lx, ly = prep["loc"][pidx]
            sx, sy = self._dir(prep, lx, ly, prep["names"][pidx])
            elx, ely = lx + sx * self.LEAD, ly + sy * self.LEAD
            sb0 = sym_bbox({"sym": c["symbol"], "x": 0, "y": 0, "rot": prep.get("rot", "R0")})
            w = (sb0[2] - sb0[0]) if sb0 else 96
            h = (sb0[3] - sb0[1]) if sb0 else 112
            chosen = None
            # 0.9.14：同一供电网在同一 y 上有一组引脚时，把这组引脚
            # 铺成一条水平电源轨，源放最左侧。CMOS 的 +3.3 有 source 和
            # bulk 两排（y 不同），取数量最多的那一排，bulk 仍保留局部 FLAG。
            rail_targets = []
            rail_y = None
            groups = {}
            for p in targets:
                groups.setdefault(p[1], []).append(p)
            if groups:
                best = max(groups.values(), key=len)
                if len(best) >= 2:
                    rail_targets = sorted(best)
                    rail_y = rail_targets[0][1]
                    min_x = min(p[0] for p in rail_targets)
                    rail_x = max(self.X0 + 256, min_x - 448)
                    ax = rail_x - elx
                    ay = rail_y - ely
                    bb = sym_bbox({"sym": c["symbol"], "x": ax, "y": ay, "rot": prep.get("rot", "R0")})
                    if free(bb):
                        chosen = (ax, ay, (rail_x, rail_y), "rail")
            # 先靠近输入侧的同网引脚；横向优先，其次纵向。
            for pt in sorted(targets) if not chosen else []:
                gap = 128
                for side in (1, -1):
                    ax = pt[0] + side * (w + gap) - elx
                    ay = pt[1] - ely
                    bb = sym_bbox({"sym": c["symbol"], "x": ax, "y": ay, "rot": prep.get("rot", "R0")})
                    if free(bb):
                        chosen = (ax, ay, pt, "h")
                        break
                if chosen:
                    break
                for side in (1, -1):
                    ax = pt[0] - elx
                    ay = pt[1] + side * (h + gap) - ely
                    bb = sym_bbox({"sym": c["symbol"], "x": ax, "y": ay, "rot": prep.get("rot", "R0")})
                    if free(bb):
                        chosen = (ax, ay, pt, "v")
                        break
                if chosen:
                    break
            if not chosen:
                continue
            ax, ay, pt, axis = chosen
            ax = int(round(ax / GRID) * GRID); ay = int(round(ay / GRID) * GRID)
            self._place_one(prep, ax, ay)
            placed.add(ref)
            nb = sym_bbox({"sym": c["symbol"], "x": ax, "y": ay, "rot": prep.get("rot", "R0")})
            if nb:
                boxes.append(nb)
            # _place_one 刚把电源源的短线端点追加进 terminals；用它，
            # 不能用 rec["pins"] 里的符号内部坐标。
            src_pt = self.terminals[pwr][-1] if self.terminals.get(pwr) else None
            if not src_pt:
                continue
            if axis == "rail":
                # 逐段连接同一 y 上的源和所有负载端；每段端点都落在真实
                # 引脚端点上，不会出现 orphan WIRE，也没有拐点。
                xs = sorted({src_pt[0]} | {p[0] for p in rail_targets})
                for x1, x2 in zip(xs, xs[1:]):
                    a, b = (x1, rail_y), (x2, rail_y)
                    self.wires.append((a[0], a[1], b[0], b[1]))
                    self.wire_nets.append(pwr)
                    self._mark_line(a, b, pwr)
                continue
            if axis == "h" and src_pt[1] == pt[1]:
                a, b = src_pt, pt
            elif axis == "v" and src_pt[0] == pt[0]:
                a, b = src_pt, pt
            else:
                continue
            # 直线不能穿过已有的符号体
            clear = True
            for bx0, by0, bx1, by1 in boxes:
                if a[0] == b[0]:
                    if bx0 < a[0] < bx1 and min(a[1], b[1]) < by1 and max(a[1], b[1]) > by0:
                        clear = False; break
                elif a[1] == b[1]:
                    if by0 < a[1] < by1 and min(a[0], b[0]) < bx1 and max(a[0], b[0]) > bx0:
                        clear = False; break
            if clear:
                self.wires.append((a[0], a[1], b[0], b[1]))
                self.wire_nets.append(pwr)
                self._mark_line(a, b, pwr)
        return

    def _place_blocks(self):
        self._prepare()
        if not self._prepared:
            raise ValueError("nothing to place")
        # 先算信号级/节点深度，方向选择要用“上游在哪边”
        stages = self._stage_map()
        # 混合极性 BJT（含交叉耦合对/互补输出）单独走分区布局；命中时不再
        # 把同一 stage 的所有器件竖着塞进一列。其他电路保持原有策略。
        try:
            if self._mixed_bjt():
                self._mixed_strategy = "mixed_bjt"
                return
        except Exception as e:
            self.warnings.append({"warn": "mixed_bjt layout fallback", "reason": str(e)})
        for prep in self._prepared:
            prep["rot"] = self._auto_rot(prep)
        self._apply_orientations()
        if self._place_current_mirror():
            return
        if self._place_diff_pair():
            return
        if self._place_mos_diff_pair():
            return
        # 带 X 的源先不放进普通列，否则会跟输入源一起在第 0 列纵向堆叠；
        # 等 X 与无源件落位后，再贴到 X 的对应端口（不影响节点/引脚顺序）。
        anchored = self._component_anchor_plans()
        # 0.9.14：没有 X 电源脚的 V 源先不排普通列，交给 _place_power_sources
        # 贴到第一个同网负载；端子太多的全局轨（大网表）不强行改。
        power_refs = set()
        # 0.9.14 只接管中小型、电源网可读的布局；28 器件大网表的电源
        # 分布跨多行，强行拉轨会新增交叉，保持 0.9.13 的 FLAG 方案。
        for prep in (self._prepared if len(self._prepared) <= 16 else []):
            c = prep["comp"]
            if str(c["type"]).upper() != "V" or c["ref"] in anchored:
                continue
            ns = [_auto_key(n) for n in c["nodes"]]
            pw = [n for n in ns if _auto_is_power(n) and not _auto_is_gnd(n)]
            consumers = 0
            if pw:
                consumers = sum(1 for op in self._prepared
                                if op is not prep and pw[0] in [_auto_key(n) for n in op["comp"]["nodes"]])
            if pw and any(_auto_is_gnd(n) for n in ns) and 0 < consumers <= 8:
                power_refs.add(c["ref"])
        stage_cols = {st: i for i, st in enumerate(sorted(set(stages.values())))}
        dividers = self._bias_dividers()
        divider_refs = {p["comp"]["ref"] for info in dividers.values() for p in info[1:3]}
        def role(prep):
            c = prep["comp"]; typ = c["type"].upper()
            if typ in ("V", "I", "B"):
                return 0
            if typ in ("Q", "M", "X"):
                return 1
            nodes = [_auto_key(n) for n in c["nodes"]]
            has_p = any(_auto_is_power(n) and not _auto_is_gnd(n) for n in nodes)
            has_g = any(_auto_is_gnd(n) for n in nodes)
            # 纯信号的串联件（输入耦合电容、级间电容、串联电感/电阻）放上带，
            # 这样输入线和级间线能从上方走，不会被偏置电阻堵住。
            if typ in ("R", "C", "L", "D") and not has_p and not has_g:
                return 0
            if has_p and not has_g:
                return 0
            if has_g and not has_p:
                return 2
            return 1
        cols = {}
        orig = {prep["comp"]["ref"]: i for i, prep in enumerate(self._prepared)}
        for prep in self._prepared:
            if prep["comp"]["ref"] in divider_refs:
                continue
            if prep["comp"]["ref"] in anchored or prep["comp"]["ref"] in power_refs:
                continue
            col = stage_cols[stages[prep["comp"]["ref"]]]
            cols.setdefault(col, []).append(prep)
        ncol = max(cols) + 1
        maxw = max((p["maxx"] - p["minx"] + 2 * self.PAD) for p in self._prepared)
        maxh = max((p["maxy"] - p["miny"] + 2 * self.PAD) for p in self._prepared)
        cw = int(math.ceil((maxw + self.GAP) / GRID) * GRID)
        ch = int(math.ceil((maxh + self.GAP) / GRID) * GRID)
        # 每列自己排三个垂直带：上（电源/串联）、中（有源）、下（接地）。
        # 不强制跨列等高，避免为了对齐在中间留一整行空位。
        for col, items in cols.items():
            items.sort(key=lambda p: (role(p), orig[p["comp"]["ref"]]))
            counts = [sum(1 for p in items if role(p) == r) for r in range(3)]
            band_start = [0, counts[0], counts[0] + counts[1]]
            seen = [0, 0, 0]
            for prep in items:
                r = role(prep)
                row = band_start[r] + seen[r]
                seen[r] += 1
                bw = prep["maxx"] - prep["minx"] + 2 * self.PAD
                bh = prep["maxy"] - prep["miny"] + 2 * self.PAD
                cell_l = self.X0 + col * cw
                cell_t = self.Y0 + row * ch
                ax = cell_l + (cw - bw) // 2 + self.PAD - prep["minx"]
                ay = cell_t + (ch - bh) // 2 + self.PAD - prep["miny"]
                self._place_one(prep, ax, ay)
        # 偏置分压对放到有源器件控制脚左侧的旁路列，上臂/下臂共享脚对齐控制脚，
        # 这样 C1/C2 正下方不再压着 R1/R5，B1/B2 不会绕出 U 形。
        placed = {rec["ref"]: rec for rec in self.dev_records}
        for active_ref, (net, upper, lower, pin_name) in dividers.items():
            rec = placed.get(active_ref)
            if rec is None:
                continue
            base = next((p for p in rec["pins"] if p[1] == pin_name), None)
            if base is None:
                continue
            bx, by = base[0]
            side = -1 if bx <= rec["x"] else 1
            # 控制脚是 64 单位短线的端点；偏置对再往左让出 224，
            # 两者符号禁区之间留出可走线的通道。
            target_x = bx + side * 224
            for prep in (upper, lower):
                i = None
                for j, n in enumerate(prep["comp"]["nodes"]):
                    if _auto_key(n) == net:
                        i = j; break
                if i is None:
                    continue
                lx, ly = prep["loc"][i]
                # 上下臂共享脚不要贴在一起，中点留 32 单位给 B1/B2 总线
                # 上下臂的共享脚各离控制脚 64 单位，两个 64 长引线的端点
                # 正好在控制脚 y 上相遇；符号体之间留 128 单位，不叠压。
                gap = -64 if prep is upper else 64
                self._place_one(prep, target_x - lx, by - ly + gap)
        self._place_anchored_components(anchored)
        self._place_power_sources(power_refs)
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y0 + 512] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))

    def _astar(self, start, tree, net, turn_cost=None):
        sx, sy = self._cell(*start)
        targets = {self._cell(*p) for p in tree}
        if (sx, sy) in targets:
            return [start]
        heap = [(0, 0, sx, sy, None)]
        best = {(sx, sy): 0}
        parent = {}
        dirs = ((1, 0), (-1, 0), (0, 1), (0, -1))
        while heap:
            g, _, x, y, prev_dir = heapq.heappop(heap)
            if (x, y) in targets:
                path = []
                cur = (x, y)
                while True:
                    path.append((cur[0] * GRID, cur[1] * GRID))
                    if cur not in parent:
                        break
                    cur = parent[cur]
                path.reverse()
                return path
            if g != best.get((x, y)):
                continue
            for d in dirs:
                nx, ny = x + d[0], y + d[1]
                if nx < 0 or ny < 0 or nx > self._maxgx or ny > self._maxgy:
                    continue
                owner = self.owners.get((nx, ny))
                extra = 0
                if owner == "SYM" or self.cell_kind.get((nx, ny)) == "symbol":
                    continue
                if (nx, ny) in self.edge_cells and self.cell_kind.get((nx, ny)) != "lead":
                    # 只有走线方向平行于符号边才收“贴边费”；垂直穿过边沿用正常价
                    for (enx, eny) in self.edge_normals.get((nx, ny), ()):
                        if d[0] * enx + d[1] * eny == 0:
                            extra += self.EDGE_COST
                            break
                if owner and owner != net:
                    # 不同网络：只允许正交“交叉”，不允许同向重叠或穿别人的引脚短线
                    if self.cell_kind.get((nx, ny)) != "route":
                        continue
                    if net not in self.cell_nets.get((nx, ny), set()):
                        edirs = self.cell_dirs.get((nx, ny), set())
                        if not edirs or any(abs(d[0] * e[0] + d[1] * e[1]) != 0 for e in edirs):
                            continue
                        extra = self.CROSS_COST
                tc = self.TURN_COST if turn_cost is None else turn_cost
                ng = g + 1 + extra + (tc if prev_dir and d != prev_dir else 0)
                if ng < best.get((nx, ny), 1 << 60):
                    best[(nx, ny)] = ng
                    parent[(nx, ny)] = (x, y)
                    # Dijkstra: 目标树不是单一小集合，用 0 启发式保证可绕障碍
                    heapq.heappush(heap, (ng, ng, nx, ny, d))
        return None

    def _add_path(self, path, net):
        # 连续同方向合并成尽量长的 WIRE
        if len(path) < 2:
            return
        seg_start = path[0]
        prev_dir = None
        for i in range(1, len(path)):
            x1, y1 = path[i - 1]; x2, y2 = path[i]
            d = (1 if x2 > x1 else -1 if x2 < x1 else 0,
                 1 if y2 > y1 else -1 if y2 < y1 else 0)
            if prev_dir is not None and d != prev_dir:
                self.wires.append((seg_start[0], seg_start[1], path[i - 1][0], path[i - 1][1]))
                self.wire_nets.append(net)
                self.bends += 1
                seg_start = path[i - 1]
            prev_dir = d
        self.wires.append((seg_start[0], seg_start[1], path[-1][0], path[-1][1]))
        self.wire_nets.append(net)
        for i, (x, y) in enumerate(path):
            cell = self._cell(x, y)
            self.cell_nets.setdefault(cell, set()).add(net)
            self.owners.setdefault(cell, net)
            if cell not in self.cell_kind:
                self.cell_kind[cell] = "route"
            if i == 0:
                continue
            px, py = path[i - 1]
            d = (1 if x > px else -1 if x < px else 0,
                 1 if y > py else -1 if y < py else 0)
            edirs = self.cell_dirs.get(cell, set())
            other = self.cell_nets.get(cell, set()) - {net}
            if other and edirs and any(abs(d[0] * e[0] + d[1] * e[1]) == 0 for e in edirs):
                self.crossings += 1
            self.cell_dirs.setdefault(cell, set()).add(d)

    def _snapshot_base(self):
        """记录“器件+引脚短线”的布线前状态；rip-up 时从这里回滚。"""
        self._base_wires = list(self.wires)
        self._base_wire_nets = list(self.wire_nets)
        self._base_owners = dict(self.owners)
        self._base_kind = dict(self.cell_kind)
        self._base_nets = {k: set(v) for k, v in self.cell_nets.items()}
        self._base_dirs = {k: set(v) for k, v in self.cell_dirs.items()}

    def _restore_base(self):
        self.wires = list(self._base_wires)
        self.wire_nets = list(self._base_wire_nets)
        self.owners = dict(self._base_owners)
        self.cell_kind = dict(self._base_kind)
        self.cell_nets = {k: set(v) for k, v in self._base_nets.items()}
        self.cell_dirs = {k: set(v) for k, v in self._base_dirs.items()}
        self.bends = 0
        self.crossings = 0
        self.failed_nets = []

    def _route_snapshot(self):
        return (list(self.wires), list(self.wire_nets), dict(self.owners), dict(self.cell_kind),
                {k: set(v) for k, v in self.cell_nets.items()},
                {k: set(v) for k, v in self.cell_dirs.items()},
                self.bends, self.crossings)

    def _route_restore(self, snap):
        wires, wire_nets, owners, kind, nets, dirs, bends, crossings = snap
        self.wires = list(wires)
        self.wire_nets = list(wire_nets)
        self.owners = dict(owners)
        self.cell_kind = dict(kind)
        self.cell_nets = {k: set(v) for k, v in nets.items()}
        self.cell_dirs = {k: set(v) for k, v in dirs.items()}
        self.bends = bends
        self.crossings = crossings

    def _route_net_variant(self, net, terms, start, turn_cost=None):
        tree = [(start[0], start[1])]
        remaining = set(terms) - {start}
        while remaining:
            def dist(p):
                return min(abs(p[0] - q[0]) + abs(p[1] - q[1]) for q in tree)
            cands = sorted(remaining, key=dist)
            path = None
            chosen = None
            for p in cands:
                path = self._astar(p, tree, net, turn_cost)
                if path is not None:
                    chosen = p
                    break
                path = None
            if path is None:
                return False
            tree.extend(path)
            self._add_path(path, net)
            remaining.remove(chosen)
        return True

    def _route_net(self, net, terms):
        """事务式布一条网：任一候选起点失败都回滚，不留下半条线。"""
        terms = list(dict.fromkeys(terms))
        if len(terms) < 2:
            return True
        snap = self._route_snapshot()
        starts = []
        # 每个端点都试一次作为树根；两个端点的网没有区别，三端以上的树
        # 形状会因根不同而明显不同，多试几个根常能少一个弯。
        for p in sorted(terms, key=lambda q: (q[1], q[0])):
            if p not in starts:
                starts.append(p)
        if len(starts) > 8:
            starts = starts[:8]
        best = None
        # 每条网试几档转弯代价，按“交叉少、拐点少、弯少”选；失败候选回滚。
        for turn_cost in (2, 3, 4, 6, 8, 10):
            for start in starts:
                self._route_restore(snap)
                if self._route_net_variant(net, terms, start, turn_cost):
                    key = (self.crossings, self._net_corners(net), self.bends, len(self.wires))
                    if best is None or key < best[0]:
                        best = (key, self._route_snapshot())
        if best is not None:
            self._route_restore(best[1])
            return True
        self._route_restore(snap)
        return False

    def _route_all(self, order):
        history = []
        for net in order:
            if not self._route_net(net, self.terminals[net]):
                return False, history, net
            history.append(net)
        return True, history, None

    def _route_with_ripup(self, order):
        """先布短网；失败时把失败网挪到最前重布，再把它前面最近布过的
        1~2 条网拆掉一起重排（rip-up/reroute）。最多 6 轮。"""
        self.routing_passes = 0
        self.ripups = 0
        order = [n for n in order if n in self.terminals]
        base_order = list(order)
        failed = None
        for attempt in range(6):
            self._restore_base()
            self.routing_passes += 1
            ok, history, failed = self._route_all(order)
            if ok:
                self.failed_nets = []
                # 交叉/弯数不是失败，但值得“拆线重布”一次：换成长网优先，
                # 只有 (交叉, 弯数, 线数) 更小才保留，否则回滚到短网优先结果。
                best_key = (self.crossings, self._recount_bends(), self.bends, len(self.wires))
                best_snap = self._route_snapshot()
                def span2(net):
                    ts = list(dict.fromkeys(self.terminals[net]))
                    xs = [p[0] for p in ts]; ys = [p[1] for p in ts]
                    return abs(max(xs) - min(xs)) + abs(max(ys) - min(ys))
                alt = sorted(base_order, key=lambda k: (-len(set(self.terminals[k])),
                                                         -span2(k), k))
                self._restore_base()
                self.routing_passes += 1
                ok2, _h2, _f2 = self._route_all(alt)
                if ok2:
                    key2 = (self.crossings, self._recount_bends(), self.bends, len(self.wires))
                    if key2 < best_key:
                        best_key, best_snap = key2, self._route_snapshot()
                        self.ripups += 1
                self._route_restore(best_snap)
                self.failed_nets = []
                return True
            if failed is None:
                break
            self.ripups += 1
            if attempt == 0:
                new_order = [failed] + [n for n in order if n != failed]
            else:
                victims = history[-2:]
                new_order = [failed] + victims + [n for n in order
                                                  if n != failed and n not in victims]
            order = list(dict.fromkeys(new_order))
        self.failed_nets = [self.node_disp.get(failed, failed)] if failed else ["unknown"]
        return False

    def _merge_wires(self):
        """把同一网络、共线且相接的 WIRE 合并；不同网络绝不合并。
        关键：同网络的 T 型/十字交叉点是电气连接点，不能把交叉点两侧合成
        一条长线，否则 LTspice 会把“终点落在长线中段”当成不连接（实测
        two_stage 的 B1 偏置分压会断成 N001）。所以先在交叉点切开，再合并。"""
        if len(self.wire_nets) != len(self.wires):
            self.wire_nets = [None] * len(self.wires)
        groups = {}
        passthrough = []
        by_net = {}
        for w, net in zip(self.wires, self.wire_nets):
            try:
                x1, y1, x2, y2 = [int(v) for v in w]
            except Exception:
                passthrough.append((w, net)); continue
            if x1 == x2 and y1 == y2:
                continue
            if y1 == y2:
                by_net.setdefault(net, []).append(("H", min(x1, x2), max(x1, x2), y1))
                key = ("H", y1, net)
                groups.setdefault(key, []).append((min(x1, x2), max(x1, x2)))
            elif x1 == x2:
                by_net.setdefault(net, []).append(("V", min(y1, y2), max(y1, y2), x1))
                key = ("V", x1, net)
                groups.setdefault(key, []).append((min(y1, y2), max(y1, y2)))
            else:
                passthrough.append((w, net))
        out, out_nets = [], []
        for (orient, coord, net), intervals in groups.items():
            # 该网络在 coord 这条线上的交叉点：同网络的垂直/水平线穿过它，
            # 或同网络另一条线的端点正好落在它上面（T 型）。
            junc = set()
            for w2 in by_net.get(net, []):
                if orient == "H" and w2[0] == "V":
                    y0, y1, x0 = w2[1], w2[2], w2[3]
                    if y0 <= coord <= y1:
                        junc.add(x0)
                elif orient == "V" and w2[0] == "H":
                    x0, x1, y0 = w2[1], w2[2], w2[3]
                    if x0 <= coord <= x1:
                        junc.add(y0)
            # 在交叉点把 interval 切开，避免一根线穿过另一根线的中段。
            pieces = []
            for s0, e0 in intervals:
                cuts = [s0] + [j for j in junc if s0 < j < e0] + [e0]
                pieces.extend((cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1)
                              if cuts[i] < cuts[i + 1])
            pieces.sort()
            cur_s, cur_e = pieces[0]
            for s0, e0 in pieces[1:]:
                if s0 < cur_e:
                    # 重叠段：中间没有交叉点才安全并；有就分开保留
                    if not any(cur_s < j < max(cur_e, e0) for j in junc):
                        cur_e = max(cur_e, e0)
                        continue
                elif s0 == cur_e and s0 not in junc:
                    cur_e = e0
                    continue
                if orient == "H":
                    out.append((cur_s, coord, cur_e, coord))
                else:
                    out.append((coord, cur_s, coord, cur_e))
                out_nets.append(net)
                cur_s, cur_e = s0, e0
            if orient == "H":
                out.append((cur_s, coord, cur_e, coord))
            else:
                out.append((coord, cur_s, coord, cur_e))
            out_nets.append(net)
        for w, net in passthrough:
            out.append(w); out_nets.append(net)
        self.wires = out
        self.wire_nets = out_nets
    def _net_corners(self, net):
        """单条网络当前 WIRE 图的直角拐点数，用于多起点选树形。"""
        nodes = {}
        for w, wn in zip(self.wires, self.wire_nets):
            if wn != net:
                continue
            x1, y1, x2, y2 = [int(v) for v in w]
            if x1 == x2 and y1 == y2:
                continue
            for (px, py), (qx, qy) in (((x1, y1), (x2, y2)),
                                       ((x2, y2), (x1, y1))):
                dx = 1 if qx > px else -1 if qx < px else 0
                dy = 1 if qy > py else -1 if qy < py else 0
                nodes.setdefault((px, py), set()).add((dx, dy))
        n = 0
        for dirs in nodes.values():
            if len(dirs) == 2:
                a, b = list(dirs)
                if a[0] * b[0] + a[1] * b[1] == 0:
                    n += 1
        return n

    def _recount_bends(self):
        """按最终 WIRE 图重算弯：只有“恰好两条线、方向垂直”的节点算一个弯。
        T 型分叉（3+ 条线）不是弯；同一直线上的续接也不是弯。"""
        nodes = {}
        for w, net in zip(self.wires, self.wire_nets):
            x1, y1, x2, y2 = [int(v) for v in w]
            if x1 == x2 and y1 == y2:
                continue
            for (px, py), (qx, qy) in (((x1, y1), (x2, y2)),
                                       ((x2, y2), (x1, y1))):
                dx = 1 if qx > px else -1 if qx < px else 0
                dy = 1 if qy > py else -1 if qy < py else 0
                nodes.setdefault((net, px, py), set()).add((dx, dy))
        bends = 0
        for dirs in nodes.values():
            if len(dirs) == 2:
                a, b = list(dirs)
                if a[0] * b[0] + a[1] * b[1] == 0:
                    bends += 1
        return bends

    def _recount_crossings(self):
        """按最终 WIRE 图形统计不同网络的水平/垂直线交点。端点接触也算，
        因为不同网络端点相接在电气上同样危险；同网络拐角不算。"""
        horiz, vert = [], []
        for w, net in zip(self.wires, self.wire_nets):
            x1, y1, x2, y2 = [int(v) for v in w]
            if y1 == y2 and x1 != x2:
                horiz.append((min(x1, x2), max(x1, x2), y1, net))
            elif x1 == x2 and y1 != y2:
                vert.append((min(y1, y2), max(y1, y2), x1, net))
        n = 0
        for hx1, hx2, hy, hnet in horiz:
            for vy1, vy2, vx, vnet in vert:
                if hnet == vnet:
                    continue
                if hx1 <= vx <= hx2 and vy1 <= hy <= vy2:
                    n += 1
        return n

    def _postprocess_wires(self):
        self.wires_before_postprocess = len(self.wires)
        self._merge_wires()
        self.wire_corners = self._recount_bends()
        self.crossings = self._recount_crossings()
        # self.bends 保留布线过程中累计的“路径转弯数”，这样历史预算仍可比较；
        # wire_corners 是合并后整张图的真实直角拐点数。

    def _reset_wire_state(self):
        """清空器件/引线状态，用于“先摆、再对齐、统一重放”。"""
        self.owners = {}
        self.cell_kind = {}
        self.cell_nets = {}
        self.cell_dirs = {}
        self.terminals = {}
        self.wires = []
        self.wire_nets = []
        self.dev_records = []
        self.edge_cells = set()
        self.edge_normals = {}
        self.bends = 0
        self.crossings = 0
        self.failed_nets = []

    def _replay_placement(self, positions):
        self._reset_wire_state()
        by_ref = {p["comp"]["ref"]: p for p in self._prepared}
        for rec in positions:
            prep = by_ref.get(rec["ref"])
            if prep is None:
                continue
            self._place_one(prep, rec["x"], rec["y"])
        mx = max([self.X0 + 512] + [w[2] for w in self.wires] + [p[0] for v in self.terminals.values() for p in v])
        my = max([self.Y0 + 512] + [w[3] for w in self.wires] + [p[1] for v in self.terminals.values() for p in v])
        self._maxgx = int(math.ceil((mx + self.MARGIN) / GRID))
        self._maxgy = int(math.ceil((my + self.MARGIN) / GRID))

    def _align_source_leads(self):
        """把电压/电流源沿其引脚轴向平移，使 2 端信号网的源端短线端点
        与另一端（X 输入、R/C 引脚）对齐。只做平移，不改符号方向；
        目标是把“源端—竖直引脚—横向走线—输入”这种 3 拐点连接降为 2 拐点。
        移动后做实际符号包围盒碰撞检查，不安全就放弃该源。"""
        if not self.dev_records:
            return
        recs = {r["ref"]: r for r in self.dev_records}
        preps = {p["comp"]["ref"]: p for p in self._prepared}
        # 收集每个网的引脚记录（只考虑信号网；电源/地不参与）
        pins = {}
        for rec in self.dev_records:
            prep = preps.get(rec["ref"])
            if prep is None:
                continue
            for (pt, name, node) in rec["pins"]:
                if _auto_is_gnd(node) or _auto_is_power(node):
                    continue
                pins.setdefault(node, []).append((rec, prep, name, pt))
        moves = []
        for net, plist in pins.items():
            if len(plist) != 2:
                continue
            srcs = [x for x in plist if x[0]["symbol"].lower() in ("voltage", "current")]
            if len(srcs) != 1:
                continue
            src = srcs[0]
            other = plist[0] if plist[1] is src else plist[1]
            # 不把源往 Q/M 的基极/栅极上贴：有源器件的控制脚已经由左侧
            # 引脚方向统一处理，强行平移会破坏差分对/多管对称布局。
            if str(other[0].get("symbol", "")).lower() in ("npn", "pnp", "nmos", "pmos", "nmos4", "pmos4"):
                continue
            srec, sprep, sname, spt = src
            orec, oprep, oname, opt = other
            # 源端短线方向：取 _place_one 同一规则
            lx, ly = spt[0] - srec["x"], spt[1] - srec["y"]
            sx, sy = self._dir(sprep, lx, ly, sname)
            ox, oy = self._dir(oprep, opt[0] - orec["x"], opt[1] - orec["y"], oname)
            if sy != 0 and oy == 0:
                # 源端竖直、目标横向：把源端短线端点平移到目标引脚 y
                target = opt[1]
                delta = target - (spt[1] + sy * self.LEAD)
                if delta and abs(delta) <= 256:
                    moves.append((srec["ref"], 0, delta))
            elif sx != 0 and ox == 0:
                target = opt[0]
                delta = target - (spt[0] + sx * self.LEAD)
                if delta and abs(delta) <= 256:
                    moves.append((srec["ref"], delta, 0))
        if not moves:
            return
        # 合并同一器件（一个器件最多一个信号源脚），并检查碰撞
        move_map = {}
        for ref, dx, dy in moves:
            old = move_map.get(ref)
            if old is None:
                move_map[ref] = (dx, dy)
            else:
                # 两个方向冲突时只保留更小的单次平移
                move_map[ref] = (old[0] if abs(old[0]) <= abs(dx) else dx,
                                 old[1] if abs(old[1]) <= abs(dy) else dy)
        boxes = []
        for r in self.dev_records:
            b = sym_bbox({"sym": r["symbol"], "x": r["x"], "y": r["y"], "rot": r["rot"]})
            if b:
                boxes.append((r["ref"], b))
        def collides(ref, nx, ny):
            b = sym_bbox({"sym": recs[ref]["symbol"], "x": nx, "y": ny, "rot": recs[ref]["rot"]})
            if not b:
                return False
            for rref, ob in boxes:
                if rref == ref:
                    continue
                if b[0] < ob[2] and b[2] > ob[0] and b[1] < ob[3] and b[3] > ob[1]:
                    return True
            return False
        applied = False
        for ref, (dx, dy) in move_map.items():
            rec = recs[ref]
            nx = int(round((rec["x"] + dx) / GRID) * GRID)
            ny = int(round((rec["y"] + dy) / GRID) * GRID)
            if not collides(ref, nx, ny):
                rec["x"], rec["y"] = nx, ny
                applied = True
        if applied:
            self._replay_placement(self.dev_records)

    def _supply_flag_points(self, net, terms):
        """0.9.13：同一条已经被 WIRE 真正连通的电源分支只放一个 FLAG。
        未连通的独立分支仍各放一个，避免为了去重把电气连接改成靠标签。
        地网仍保留每个地脚，符合常规原理图画法。"""
        pts = list(dict.fromkeys(terms))
        if _auto_is_gnd(net) or len(pts) <= 1:
            return pts
        parent = {}
        def find(p):
            parent.setdefault(p, p)
            while parent[p] != p:
                parent[p] = parent[parent[p]]
                p = parent[p]
            return p
        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra
        for (x1, y1, x2, y2), wn in zip(self.wires, self.wire_nets):
            if wn != net:
                continue
            dx = 1 if x2 > x1 else -1 if x2 < x1 else 0
            dy = 1 if y2 > y1 else -1 if y2 < y1 else 0
            x, y = x1, y1
            prev = (x, y)
            while True:
                union(prev, (x, y))
                if (x, y) == (x2, y2):
                    break
                prev = (x, y)
                x += dx; y += dy
        for p in pts:
            find(p)
        groups = {}
        for p in pts:
            groups.setdefault(find(p), []).append(p)
        return [min(g) for g in groups.values()]

    def _connect_local_supply_straight(self):
        """局部电源轨（1 个源 + 1 个 X 电源脚）若两端恰好共线，直接补一根
        直线，不交给 A*；避免星形/绕行使电源脚看起来悬空。只处理两端的
        电源网，全局电源轨保持 FLAG。

        0.9.12：端点都是引脚短线的末端，水平线可能贴着符号的 PAD 外圈。
        只要不穿过符号实际绘图 bbox，就允许通过，不再因为 PAD 边线放弃
        这条直线。
        """
        boxes = []
        for r in self.dev_records:
            bb = sym_bbox({"sym": r["symbol"], "x": r["x"], "y": r["y"], "rot": r["rot"]})
            if bb:
                boxes.append(bb)

        def in_symbol_body(gx, gy):
            px, py = gx * GRID, gy * GRID
            for bx0, by0, bx1, by1 in boxes:
                # 端点可能正好落在 bbox 边缘；只禁止穿过内部。
                if bx0 < px < bx1 and by0 < py < by1:
                    return True
            return False

        def line_clear(a, b, net):
            x1, y1 = self._cell(*a); x2, y2 = self._cell(*b)
            dx = (1 if x2 > x1 else -1 if x2 < x1 else 0)
            dy = (1 if y2 > y1 else -1 if y2 < y1 else 0)
            x, y = x1, y1
            while True:
                if (x, y) != (x1, y1) and (x, y) != (x2, y2):
                    owner = self.owners.get((x, y))
                    if owner == "SYM" or self.cell_kind.get((x, y)) == "symbol":
                        if in_symbol_body(x, y):
                            return False
                        # PAD 外圈：本网电源直通，允许越过
                    elif owner not in (None, net):
                        return False
                if (x, y) == (x2, y2):
                    return True
                x += dx; y += dy
        supply = {n for n in self.terminals if _auto_is_gnd(n) or _auto_is_power(n)}
        for net in supply:
            if _auto_is_gnd(net):
                continue
            terms = list(dict.fromkeys(self.terminals.get(net, [])))
            if len(terms) != 2:
                continue
            a, b = terms
            if a[0] != b[0] and a[1] != b[1]:
                # 0.9.13：两端的局部电源若只差一个 L 形短折，也补成实线。
                # 只接受 320 以内的短距离，并确认不新增交叉，避免为“连上”
                # 把远处电源硬拉成长线。sallen 的 +5/-5 因被反馈线挡住，
                # 仍保持 FLAG。
                if max(abs(a[0] - b[0]), abs(a[1] - b[1])) > 320:
                    continue
                snap = self._route_snapshot()
                path = self._astar(a, [b], net)
                if path:
                    self._add_path(path, net)
                if not path or self.crossings > snap[7]:
                    self._route_restore(snap)
                continue
            if not line_clear(a, b, net):
                continue
            self.wires.append((a[0], a[1], b[0], b[1]))
            self.wire_nets.append(net)
            self._mark_line(a, b, net)

    def layout(self):
        if self._done:
            return self._score()
        self._place_blocks()
        self._align_source_leads()
        self._snapshot_base()
        supply = {n for n in self.terminals if _auto_is_gnd(n) or _auto_is_power(n)}
        def span(terms):
            xs = [p[0] for p in terms]; ys = [p[1] for p in terms]
            return abs(max(xs) - min(xs)) + abs(max(ys) - min(ys))
        def order_key(k):
            # 短网优先（用户要求的“先布短网”），同长度再看包围盒；电源/地最后
            terms = list(dict.fromkeys(self.terminals[k]))
            return (0 if k not in supply else 1, len(terms), span(terms), k)
        order = [k for k in sorted(self.terminals, key=order_key) if k not in supply]
        self._route_with_ripup(order)
        self._connect_local_supply_straight()
        self._postprocess_wires()
        # 信号网络在第一个端点放可读标签；电源/地在每个引脚端点放电源符号
        for net, terms in self.terminals.items():
            if not terms:
                continue
            disp = "0" if _auto_is_gnd(net) else self.node_disp.get(net, net)
            if net in supply:
                for p in self._supply_flag_points(net, terms):
                    self.flags.append((p, disp))
            else:
                self.flags.append(((terms[0][0], terms[0][1]), disp))
        self._done = True
        return self._score()

    def write(self, out):
        score = self.layout()
        if self.failed_nets:
            raise ValueError("wired routing failed: " + ", ".join(self.failed_nets))
        sw, sh = super().write(out)
        # 0.9.15：裁掉固定的 512 左边距/页脚空白，页面按真实内容收紧。
        tight = _tighten_asc_page(out, 192)
        # 0.9.16：Sallen-Key 的 ±5V 源从 FLAG 改成真实 WIRE；仅对 0.9.15
        # 的 Sallen 版式生效，失败会自动回滚。必须放在 tighten 之后，因为
        # 这里用的是收紧后的可见坐标。
        self._sallen_reflowed = _reflow_sallen_supply(out)
        # 0.9.18：>16 器件的大网表里同一电源网的多个 FLAG 收成一条真实
        # 电源轨。只处理电源名（VCC/VDD/...），失败自动回滚。
        self._large_rail_reflowed = False
        if len(self.dev_records) > 16:
            self._large_rail_reflowed = bool(_join_large_power_rails(out))
        if self._sallen_reflowed:
            # reflow 会扩右边距，返回最终 SHEET，而不是 tighten 的旧尺寸。
            try:
                m = re.search(r"^SHEET\s+\d+\s+(\d+)\s+(\d+)",
                              read_text(out), re.M)
                if m:
                    tight = (int(m.group(1)), int(m.group(2)))
            except Exception:
                pass
        if tight:
            return tight
        return sw, sh

    def _score(self):
        base = super()._score()
        # 真实符号体互相重叠才算 overlap；父类的 ±PAD 盒子只用于块布局的间距估算，
        # 会把“已经隔开 128 单位、但各自带 96 缓冲区”的上下臂误报成重叠。
        boxes = []
        for rec in self.dev_records:
            b = sym_bbox({"sym": rec["symbol"], "x": rec["x"], "y": rec["y"], "rot": rec["rot"]})
            if b:
                boxes.append((b[0], b[1], b[2], b[3], rec["ref"]))
        actual = []
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]:
                    actual.append([a[4], b[4]])
        base["overlaps"] = actual
        base["bends"] = self.bends
        base["wire_corners"] = self.wire_corners
        base["wires_before_postprocess"] = self.wires_before_postprocess
        base["crossings"] = self.crossings
        base["wired_nets"] = len(self.terminals) - len(self.failed_nets)
        base["failed_nets"] = list(self.failed_nets)
        base["routing_passes"] = self.routing_passes
        base["ripups"] = self.ripups
        return base


def _copy_x_symbols(comps, out, symbol_dirs):
    """X 的 .asy 复制到输出目录；输出目录里已有旧版时，以显式 symbol_dir 为准，
    把旧文件备份为 .bak 后覆盖，并报告 conflict。"""
    outdir = os.path.dirname(os.path.abspath(out))
    if not os.path.exists(outdir):
        os.makedirs(outdir)
    copied = []
    conflicts = []
    search = [d for d in symbol_dirs if os.path.abspath(d) != outdir] + [outdir]
    for c in comps:
        if c.get("type") not in ("X", "A"):
            continue
        pins, f = load_asy_pins(c["symbol"], None, search)
        if not f:
            continue
        src = os.path.abspath(f)
        dst = os.path.join(outdir, os.path.basename(src))
        if src == dst:
            continue
        old = None
        if os.path.exists(dst):
            try:
                old = read_text(dst)
            except Exception:
                old = ""
            if old == read_text(src):
                continue
            if not os.path.exists(dst + ".bak"):
                shutil.copy2(dst, dst + ".bak")
            conflicts.append({"symbol": c["symbol"], "kept": dst,
                              "from": src, "backup": dst + ".bak"})
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied, conflicts


def t_autolayout(a):
    """SPICE 网表 -> .asc。auto：平面单源走 ladder；Q/M/B/多源等有明显信号级的
    电路优先 wired；X 过密或 wired 失败时回退 block（保留 fallback 原因）。
    显式 wired 失败不会偷偷回退。"""
    t0 = time.time()
    out = os.path.abspath(a["out"])
    text = a.get("netlist") or ""
    npath = a.get("netlist_path")
    if npath:
        npath = os.path.abspath(npath)
        if not os.path.exists(npath):
            return {"ok": False, "error": "no such netlist: " + npath}
        text = read_text(npath)
    if not text.strip():
        return {"ok": False, "error": "give netlist text or netlist_path"}
    if npath and os.path.splitext(out)[0] == os.path.splitext(npath)[0]:
        return {"ok": False,
                "error": "output .asc would overwrite the source .net on verify; choose another out path",
                "out": out, "netlist_path": npath}
    symbol_dirs = []
    sd = a.get("symbol_dir") or []
    if isinstance(sd, str):
        sd = [sd]
    symbol_dirs += [os.path.abspath(x) for x in sd if x]
    symbol_dirs += [os.path.dirname(out)]
    if npath:
        symbol_dirs += [os.path.dirname(npath)]
    raw_dirs = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(".")]
    extra_models = _auto_model_types_from_files(
        raw_dirs, os.path.dirname(npath) if npath else os.path.dirname(out))
    comps, directives, unsupported = _parse_spice_netlist(
        text, a.get("symbol_overrides"), None, extra_models)
    subckts = _subckt_pins_from_text(text)
    subckts.update(_subckt_pins_from_includes(
        text, os.path.dirname(npath) if npath else os.path.dirname(out)))
    base_dir = os.path.dirname(npath) if npath else os.path.dirname(out)
    if unsupported:
        return {"ok": False, "error": "autolayout rejected unsupported elements",
                "unsupported": unsupported[:8],
                "hint": "supported: R/C/L/D/V/I/Q/M/J/Z/U/A/X/B/E/G/T/S/O/F/H/W plus K directives; for X put its .asy next to the .asc, pass symbol_dir, include its .subckt header, or put a hierarchical .asc with IOPIN ports next to the netlist"}
    hier_mode = (a.get("hier_mode") or "block").lower()
    if hier_mode not in ("block", "flatten"):
        return {"ok": False, "error": "hier_mode must be block or flatten", "hier_mode": hier_mode}
    hier_ports = a.get("hier_ports")
    if hier_ports is not None and not isinstance(hier_ports, dict):
        return {"ok": False, "error": "hier_ports must be an object: {child_name_or_file: [ports]}"}
    hier_ports_auto = a.get("hier_ports_auto", False)
    if not isinstance(hier_ports_auto, bool):
        return {"ok": False, "error": "hier_ports_auto must be a boolean"}
    effective_ports = dict(hier_ports or {})
    auto_ports, auto_port_errors = [], []
    if hier_ports_auto:
        for c in comps:
            if c.get("type") != "X":
                continue
            child = c.get("hier_child") or _hier_child_path(c["symbol"], base_dir, symbol_dirs)
            if not child:
                continue
            if _hier_ports_explicit(c, hier_ports) or _iopin_entries(child):
                continue
            ports, why = _auto_hier_ports(c["nodes"], child)
            if not ports:
                item = {"ref": c.get("raw_ref") or c.get("ref"), "child": child}
                item.update(why or {})
                auto_port_errors.append(item)
                continue
            key = os.path.basename(child)
            if key in effective_ports and list(effective_ports[key]) != list(ports):
                auto_port_errors.append({
                    "ref": c.get("raw_ref") or c.get("ref"), "child": child,
                    "why": "same child used with different parent node order/ports",
                    "previous_ports": list(effective_ports[key]), "ports": ports})
                continue
            effective_ports[key] = ports
            auto_ports.append({"ref": c.get("raw_ref") or c.get("ref"), "child": child,
                               "parent_nodes": [str(n).strip() for n in c["nodes"]],
                               "ports": ports})
        if auto_port_errors:
            return {"ok": False, "error": "hier_ports_auto could not infer child ports",
                    "auto_port_errors": auto_port_errors[:8],
                    "hint": "hier_ports_auto only matches child FLAG names that exactly match the X node names, in X node order; pass hier_ports explicitly for a different mapping"}
    keys = {_auto_key(x) for c in comps for x in c["nodes"]}
    ground = "0" if "0" in keys else next((k for k in keys if _auto_is_gnd(k)), None)
    if ground is None:
        return {"ok": False, "error": "no ground net (0 / GND / VSS)"}
    flattened = []
    if hier_mode == "flatten":
        comps, flat_directives, flattened, flat_errors = _flatten_hierarchy_comps(
            comps, out, symbol_dirs, base_dir, effective_ports, ground)
        if flat_errors:
            return {"ok": False, "error": "hierarchy flatten failed",
                    "flatten_errors": flat_errors[:8],
                    "hint": "give hier_ports={CHILD:[port names]} (or hier_ports_auto=true when X node names match FLAGs) for child .asc files without IOPIN, and make sure X node count equals child port count"}
        directives.extend(flat_directives)
    generated_symbols, missing_symbols, hier_children = _ensure_x_symbols(
        comps, subckts, out, symbol_dirs, base_dir, effective_ports)
    if missing_symbols:
        return {"ok": False, "error": "missing symbol geometry for X/A devices",
                "missing_symbols": missing_symbols[:8],
                "hint": "put the .asy next to the .asc, pass symbol_dir, include the .subckt pin header so a generic symbol can be generated, or provide a hierarchical .asc with IOPIN ports (or pass hier_ports={child:[ports]}, or set hier_ports_auto=true when X node names match child FLAGs)"}
    copied_symbols, symbol_conflicts = _copy_x_symbols(comps, out, symbol_dirs)
    copied_children, child_conflicts, port_missing = [], [], []
    if hier_mode == "block":
        for child in hier_children:
            if os.path.basename(child).lower() == os.path.basename(out).lower():
                return {"ok": False,
                        "error": "output .asc basename collides with hierarchy child on case-insensitive filesystem",
                        "out": out, "child": child,
                        "hint": "rename out (e.g. hier_parent_block.asc), not the child"}
        try:
            copied_children, child_conflicts, port_missing = _copy_hier_children(
                hier_children, out, effective_ports)
        except ValueError as e:
            return {"ok": False, "error": str(e),
                    "hint": "rename out or the child .asc so their basenames differ"}
        if port_missing:
            return {"ok": False, "error": "hier_ports listed pin(s) with no matching FLAG in child .asc",
                    "port_missing": port_missing[:8]}
    elif hier_mode == "flatten":
        if hier_children:
            return {"ok": False, "error": "flatten left unresolved hierarchical X blocks",
                    "hier_children": hier_children,
                    "hint": "give hier_ports for the missed child or check its IOPIN/FLAG ports"}
        hier_children = []
    # 不要用 dict.fromkeys 去重：.subckt 的每个 .ends 文本完全相同，
    # 去重会把中间层的 .ends 全部吃掉，LTspice 会报 “Expected a
    # sequence <directive ...>” 并把整个嵌套子电路读坏。只对非 .ends
    # 的指令做保守去重，.ends 永远逐条保留。
    uniq = []
    seen = set()
    for d in directives:
        key = d.strip().lower()
        if key == ".ends" or key not in seen:
            uniq.append(d)
            seen.add(key)
    directives = uniq
    directives = _resolve_auto_directives(
        directives, os.path.dirname(npath) if npath else os.path.dirname(out))
    if not comps:
        return {"ok": False, "error": "no supported elements found"}
    refs = [c["ref"] for c in comps]
    if len(refs) != len(set(refs)):
        return {"ok": False, "error": "duplicate refs", "refs": refs}
    keys = {_auto_key(x) for c in comps for x in c["nodes"]}
    ground = "0" if "0" in keys else next((k for k in keys if _auto_is_gnd(k)), None)
    if ground is None:
        return {"ok": False, "error": "no ground net (0 / GND / VSS)"}

    sources = [c for c in comps if c["type"] in ("V", "I")]
    mode = (a.get("mode") or "auto").lower()
    if mode not in ("auto", "ladder", "block", "wired"):
        return {"ok": False, "error": "mode must be auto/ladder/block/wired", "mode": mode}
    complex_part = any(c["type"] not in ("R", "C", "L", "D", "V", "I") for c in comps)
    if mode == "ladder" and complex_part:
        return {"ok": False, "error": "mode=ladder only accepts flat two-terminal R/C/L/D/V/I",
                "complex_refs": [c["ref"] for c in comps if c["type"] not in ("R", "C", "L", "D", "V", "I")]}
    auto_pick = None
    auto_candidate = False
    if mode == "auto":
        total_pins = sum(len(c["nodes"]) for c in comps)
        x_count = sum(1 for c in comps if c["type"] == "X")
        if len(comps) > 60 or total_pins > 64:
            auto_pick = "block(dense)"
        elif x_count and total_pins > 24:
            auto_pick = "block(dense X)"
        elif complex_part:
            auto_candidate = True; auto_pick = "wired(active signal stages)"
        elif len(sources) > 1:
            auto_candidate = True; auto_pick = "wired(multi-source)"
        else:
            auto_pick = "ladder(flat)"
    wire_mode = mode == "wired" or (mode == "auto" and auto_candidate)
    block_mode = wire_mode or mode == "block" or (mode == "auto" and not auto_candidate and (complex_part or len(sources) > 1))
    if mode == "ladder" and len(sources) > 1:
        return {"ok": False, "error": "ladder mode supports one independent source; use mode=block",
                "sources": [c["ref"] for c in sources]}

    top = None
    source = None
    if not block_mode:
        source = sources[0] if sources else None
        if source:
            pos, neg = _auto_key(source["nodes"][0]), _auto_key(source["nodes"][1])
            if neg != ground:
                return {"ok": False, "error": "source negative terminal must be ground for ladder mode",
                        "source": source["ref"], "nodes": source["nodes"]}
            top = pos
        else:
            deg = {}
            for c in comps:
                for n in c["nodes"]:
                    k = _auto_key(n)
                    if k != ground:
                        deg[k] = deg.get(k, 0) + 1
            if not deg:
                return {"ok": False, "error": "no non-ground net to lay out"}
            top = sorted(deg, key=lambda k: (-deg[k], 0 if _auto_is_power(k) else 1, k))[0]
        if top == ground:
            return {"ok": False, "error": "top net equals ground"}
        lay = _AutoLay(comps, top, ground, a.get("title") or os.path.basename(out), directives)
        lay.out_hint = out
        lay.symbol_dirs = symbol_dirs
        if source:
            pins = list(lay._pins(source["symbol"]))
            if len(pins) < 2:
                return {"ok": False, "error": "no two-terminal pin table for source"}
            placed = lay._place_two(source["symbol"], pins[0], pins[1],
                                    (lay.x_left, lay.Y_ROW), "v")
            if not placed:
                return {"ok": False, "error": "cannot place source " + source["ref"]}
            lay._add_dev(source, placed, top, ground)
        lay.node_x[top] = 320
        used_mode = "ladder"
    elif wire_mode:
        lay = _WireLay(comps, ground, a.get("title") or os.path.basename(out),
                       directives, out, symbol_dirs)
        lay.prefer_extra_dirs = True
        used_mode = "wired"
    else:
        lay = _BlockLay(comps, ground, a.get("title") or os.path.basename(out),
                        directives, out, symbol_dirs)
        lay.prefer_extra_dirs = True
        used_mode = "block"

    fallback = None
    try:
        sw, sh = lay.write(out)
    except Exception as e:
        # auto 只在 wired 失败时回退 block；显式 wired 仍然硬失败，方便定位
        if mode == "auto" and used_mode == "wired":
            fallback = {"from": "wired", "to": "block", "reason": str(e)}
            lay = _BlockLay(comps, ground, a.get("title") or os.path.basename(out),
                            directives, out, symbol_dirs)
            lay.prefer_extra_dirs = True
            used_mode = "block"
            try:
                sw, sh = lay.write(out)
            except Exception as e2:
                return {"ok": False, "error": "autolayout failed: wired=%s; block=%s" % (e, e2),
                        "placed": [d["ref"] for d in lay.dev_records],
                        "warnings": lay.warnings}
        else:
            return {"ok": False, "error": "autolayout failed: %s" % e,
                    "placed": [d["ref"] for d in lay.dev_records],
                    "warnings": lay.warnings}
    chk = t_check({"schematic": out, "strict_layout": bool(a.get("strict_layout"))})
    score = lay._score()
    counts = {"symbols": len(lay.dev_records), "wires": len(lay.wires),
              "flags": len(lay.flags), "nets": None}
    if (getattr(lay, "_sallen_reflowed", False)
            or getattr(lay, "_large_rail_reflowed", False)):
        # Sallen reflow / 大网表电源轨都在写盘后改了 WIRE/FLAG；内部
        # self.wires/self.flags 不是最终文件状态，这里用最终 .asc 校正报告。
        try:
            fw, ff, fs = parse_asc(out)
            stats = _actual_wire_stats(out)
            if stats:
                wcount, fbends, fcross = stats
                counts.update({"symbols": len(fs), "wires": len(fw),
                               "flags": len(ff)})
                score.update({"symbols": len(fs), "wires": len(fw),
                              "flags": len(ff), "wire_corners": fbends,
                              "crossings": fcross, "file_bends": fbends})
        except Exception:
            pass
    if used_mode == "ladder":
        nets = len(lay.pin_nets)
    elif used_mode == "wired":
        nets = len(lay.terminals)
    else:
        nets = len({n for _, n in lay.flags})
    counts["nets"] = nets
    res = {"ok": bool(chk["ok"]) and not lay.warnings,
           "path": out, "sha256": _file_sha(out),
           "mode": used_mode,
           "sheet": [sw, sh],
           "counts": counts,
           "layout": score,
           "requested_mode": mode,
           "auto_choice": auto_pick,
           "fallback": fallback,
           "warnings": lay.warnings,
           "copied_symbols": copied_symbols,
           "generated_symbols": generated_symbols,
           "missing_symbols": missing_symbols,
           "hier_children": hier_children,
           "hier_mode": hier_mode,
           "hier_ports_auto": hier_ports_auto,
           "auto_ports": auto_ports,
           "flattened": flattened,
           "port_missing": port_missing,
           "copied_children": copied_children,
           "child_conflicts": child_conflicts,
           "symbol_conflicts": symbol_conflicts,
           "check": _shrink(chk),
           "elapsed_ms": round((time.time() - t0) * 1000)}
    if a.get("verify"):
        r = run_ltspice(out, int(a.get("timeout_s", 120)))
        res["sim"] = {k: r.get(k) for k in ("ok", "returncode", "elapsed_s", "errors", "measures")}
        if not r.get("ok"):
            res["ok"] = False
    return res


def t_viewer(a):
    """Build SpiceView HTML; in --pdf mode the schematic picture is the real
    PDF page, never a redrawn SVG approximation."""
    from viewer.build import build as build_viewer

    schematic = a.get("schematic") or ""
    if not schematic:
        return {"ok": False, "error": "schematic is required"}
    schematic = os.path.abspath(os.path.expanduser(schematic))
    stem = os.path.splitext(os.path.basename(schematic))[0]
    out = a.get("out") or os.path.join(
        os.path.expanduser("~/.ltspice_mcp_viewer"), stem)
    raw = a.get("raw")
    if raw:
        raw = os.path.abspath(os.path.expanduser(raw))
    pdf = a.get("pdf")
    if pdf:
        pdf = os.path.abspath(os.path.expanduser(pdf))
    boxes = a.get("boxes")
    if boxes:
        boxes = os.path.abspath(os.path.expanduser(boxes))
    return build_viewer(
        schematic, raw, out,
        max_points=int(a.get("max_points", 20000)),
        standalone=bool(a.get("standalone", False)),
        allow_truncated=bool(a.get("allow_truncated", False)),
        pdf_path=pdf,
        pdf_page=int(a.get("pdf_page", 1)),
        clip=a.get("clip"),
        boxes_path=boxes,
    )


TOOLS = [
    ("ltspice_run", "Run a .asc/.cir in LTspice batch mode; returns log, errors and .meas results. Rejects a .tran .raw that stops before Tstop and restores the previous .raw/.log.",
     {"schematic": ("string", "path to .asc or .cir", True),
      "timeout_s": ("integer", "seconds, default 120", False),
      "ascii_raw": ("boolean", "write an ASCII .raw (needed by ltspice_waves; slow and huge for long runs), default false", False)}, t_run),
    ("ltspice_netlist", "Show the SPICE netlist LTspice generates for a schematic (runs it first unless force=false).",
     {"schematic": ("string", "path to .asc", True),
      "force": ("boolean", "re-run LTspice first, default true", False)}, t_netlist),
    ("ltspice_compile_design",
     "Compile several flat-sheet .asc/.net files into one authoritative design netlist + sheet manifest. "
     "Shared rails (e.g. 0, +24V) keep their names; local nets are namespaced per sheet; duplicate refs get a sheet prefix; "
     "drop_sources can remove a non-owner ideal source; with action=module read devices/nets/signals for one sheet from the same design. "
     "This prevents the old 'same +24V name, independent 24V source' failure.",
     {"action": ("string", "compile (default) or module", False),
      "sheets": ("object", "sheet id -> .asc/.net/.cir path; required for compile, omitted for module", False),
      "out": ("string", "output directory or .net path, default <first-sheet>_design", False),
      "shared_nets": ("array", "shared net names such as 0 and +24V; default 0", False),
      "source_owner": ("object", "shared net -> sheet id that owns its V/I source, e.g. +24V -> 03", False),
      "drop_sources": ("object", "sheet id -> list of refs to remove, e.g. 05 -> V24", False),
      "prefix_refs": ("string", "auto | always | never, default auto (prefix only collisions)", False),
      "prefix_nets": ("string", "always | collision | never, default always", False),
      "tran": ("string", "optional .tran override, e.g. .tran 0 80m 0 500n", False),
      "directives": ("array", "extra directives, e.g. .options allow_ambiguous_models", False),
      "title": ("string", "manifest title", False),
      "refresh_netlists": ("boolean", "regenerate a sheet .net if it is missing or older than .asc, default false", False),
      "run": ("boolean", "run the compiled netlist after writing, default false", False),
      "timeout_s": ("integer", "LTspice timeout for sheet/run, default 120", False),
      "manifest": ("string", "for action=module: path to manifest.json", False),
      "sheet": ("string", "for action=module: sheet id", False)}, t_compile_design),
    ("ltspice_measures", "Parse .meas results from a log file.",
     {"schematic": ("string", "path to .asc (log next to it)", False),
      "log": ("string", "path to .log instead of schematic", False)}, t_measures),
    ("ltspice_components", "Component list with value and per-pin net names, plus net labels.",
     {"schematic": ("string", "path to .asc", True)}, t_components),
    ("ltspice_set_value", "Change one component's Value inside the .asc (keeps a .bak).",
     {"schematic": ("string", "path to .asc", True),
      "ref": ("string", "instance name, e.g. R21", True),
      "value": ("string", "new value string", True)}, t_set_value),
    ("ltspice_waves", "Decimated samples from the ASCII .raw produced by the last run.",
     {"schematic": ("string", "path to .asc (raw next to it)", False),
      "raw": ("string", "explicit .raw path", False),
      "signals": ("array", "signal names, e.g. [\"V(n1)\",\"V(adc1)\"]", False),
      "max_points": ("integer", "decimation target, default 200", False)}, t_waves),
    ("ltspice_check", "Connectivity + layout audit: floating pins, conflicting labels, net count, wires hugging a symbol edge (near_edge_wires), labels buried inside a symbol.",
     {"schematic": ("string", "path to .asc", True),
      "allow_single": ("array", "net names that are expected to have one pin (external stubs)", False),
      "near_thresh": ("integer", "how close a parallel wire counts as 'hugging' an outline, default 16", False),
      "strict_layout": ("boolean", "make near-edge / label-inside findings fail ok, default false", False)}, t_check),
    ("ltspice_snap_grid", "Snap all SYMBOL anchors / WIRE ends / FLAGs onto the 16-unit grid; keeps a .bak and rolls back if connectivity would change.",
     {"schematic": ("string", "path to .asc", True),
      "grid": ("integer", "grid unit, default 16", False),
      "dry_run": ("boolean", "only report, do not write", False)}, t_snap_grid),
    ("ltspice_add_symbol", "Place one component at an exact anchor (enforces 16-grid, checks pin landing, keeps .bak).",
     {"schematic": ("string", "path to .asc", True),
      "symbol": ("string", "symbol name, e.g. res / cap / npn / voltage / custom", True),
      "ref": ("string", "instance name, e.g. R21", False),
      "value": ("string", "Value text, e.g. 1.4k / MMSZ5242BT1G", False),
      "x": ("integer", "anchor x", True),
      "y": ("integer", "anchor y", True),
      "rot": ("string", "R0/R90/R180/R270/M0/M90/M180/M270, default R0", False),
      "text": ("object", "object: ref dx,dy / value dx,dy / align / size - WINDOW offsets in GLOBAL units (server converts to symbol-local, so rotated parts keep readable text)", False),
      "expect_sha256": ("string", "optimistic lock: the sha256 you last read; refuse if the file changed", False)}, t_add_symbol),
    ("ltspice_add_wire", "Draw one axis-aligned wire (refuses off-grid or any wire that would pass through a pin).",
     {"schematic": ("string", "path to .asc", True),
      "x1": ("integer", "start x", True), "y1": ("integer", "start y", True),
      "x2": ("integer", "end x", True), "y2": ("integer", "end y", True),
      "expect_sha256": ("string", "optimistic lock: the sha256 you last read; refuse if the file changed", False)}, t_add_wire),
    ("ltspice_add_flag", "Put a net label (0 / +12V / -2V ...). Refuses to sit directly on a pin - draw a lead instead.",
     {"schematic": ("string", "path to .asc", True),
      "name": ("string", "net name, e.g. 0 or +12V", True),
      "x": ("integer", "x", True), "y": ("integer", "y", True),
      "expect_sha256": ("string", "optimistic lock: the sha256 you last read; refuse if the file changed", False)}, t_add_flag),
    ("ltspice_delete", "Remove one or more components (and the wires that become orphaned). Keeps .bak.",
     {"schematic": ("string", "path to .asc", True),
      "ref": ("string", "single instance name", False),
      "refs": ("array", "several instance names", False),
      "drop_orphan_wires": ("boolean", "also delete wires left dangling, default true", False),
      "expect_sha256": ("string", "optimistic lock: the sha256 you last read; refuse if the file changed", False)}, t_delete),

    ("ltspice_text_layout", "Rewrite ref/value text placement for components. Offsets are GLOBAL units; the server converts them to symbol-local WINDOW coords, so a rotated part no longer stacks its text vertically. mode=auto puts value left / ref right of the drawn body and flips side when a net label already sits there.",
     {"schematic": ("string", "path to .asc", True),
      "refs": ("array", "only these instance names, default all", False),
      "plan": ("object", "per-ref overrides like R21 -> ref dx,dy / value dx,dy, in global units", False),
      "ref_at": ("object", "object with dx,dy - InstName text for every listed ref", False),
      "value_at": ("object", "object with dx,dy - Value text for every listed ref", False),
      "align": ("string", "justification: Left / Right / Center, default Left", False),
      "size": ("integer", "text size 1..3, default 2", False),
      "expect_sha256": ("string", "optimistic lock: the sha256 you last read; refuse if the file changed", False)}, t_text_layout),
    ("ltspice_build", "Create a whole .asc from a component+wire+flag spec (16-grid enforced, label-on-pin and wire-through-pin rejected, self-check; optional verify runs LTspice).",
     {"out": ("string", "path of the .asc to create", True),
      "spec": ("object", "{\"sheet\":[w,h],\"symbols\":[{symbol,ref,value,x,y,rot}],\"wires\":[[x1,y1,x2,y2]],\"flags\":[{name,x,y}],\"texts\":[{x,y,text,just,size}],\"directives\":[.tran ..]}", True),
      "verify": ("boolean", "run LTspice after writing and return the netlist, default false", False),
      "timeout_s": ("integer", "seconds when verify=true, default 120", False)}, t_build),
    ("ltspice_autolayout",
     "SPICE netlist -> native-style .asc. Three layouts: ladder (R/C/L/D/V/I flat chain, rails + main "
     "chain), block (label blocks: every pin has a short lead and same-net FLAG), wired (traditional "
     "orthogonal WIRE routing: signals get real long wires; power/ground use power flags). "
     "mode=auto: ladder for flat one-source; wired for active/multi-source; dense X or wired failure "
     "falls back to block with fallback reason; explicit mode=wired never silently falls back. "
     "X uses .asy SpiceOrder and symbol_dir; if no .asy exists it synthesizes a generic symbol from the "
     ".subckt/.include pin header (or the LTspice lib/sub index), or a hierarchical BLOCK symbol from a "
     "local child .asc with IOPIN ports (or an explicit hier_ports list when the child has only FLAGs); "
     "hier_ports_auto uses parent X node names to match child FLAG names and only proceeds when every node matches, in X node order; pass explicit hier_ports when names differ. "
     "hier_mode=flatten inlines child devices into one independent flat .asc. Wires are merged when "
     "same-net segments are collinear and touch (same-net T/cross junctions are split first; different "
     "nets never merge); layout.wires_before_postprocess/wires/wire_corners report the result. Standard "
     "symbols are searched recursively under the LTspice lib/sym tree. Also parses J/Z/U/A/E/G/T/S/O/F/H/W and K "
     "directives; Q/M infer NPN/PNP/NMOS/PMOS from .model and .lib/.include.",
     {"netlist": ("string", "SPICE netlist text", False),
      "netlist_path": ("string", "path to a .cir/.net instead of netlist text", False),
      "out": ("string", "path of the .asc to create", True),
      "title": ("string", "text shown at top-left, default output filename", False),
      "mode": ("string", "auto | ladder | block | wired, default auto", False),
      "symbol_overrides": ("object", "ref -> symbol override, e.g. {\"Q8\":\"pnp4\",\"U5\":\"MC34063\"}", False),
      "symbol_dir": ("array", "directories to search for .asy files (X subcircuits, custom parts)", False),
      "hier_mode": ("string", "block (default): keep X as a hierarchical BLOCK .asy + copied child .asc; flatten: inline child devices into one flat .asc", False),
      "hier_ports": ("object", "explicit child port lists for .asc without IOPIN, e.g. {\"HIERFLAG\": [\"IN\",\"OUT\"]}", False),
      "hier_ports_auto": ("boolean", "opt-in safe auto ports: only when child has no IOPIN and every X node name exactly matches a child FLAG name; ports follow X node order, mismatches fail instead of guessing", False),
      "verify": ("boolean", "run LTspice after writing, default false", False),
      "strict_layout": ("boolean", "make near-edge / label-inside findings fail ok, default false", False),
      "timeout_s": ("integer", "seconds when verify=true, default 120", False)}, t_autolayout),
    ("ltspice_space_flags",
     "Push net labels that sit closer than min_len to the pin they serve out along their lead "
     "(and lengthen that lead). Only flags whose lead ends on a pin are touched; keeps a .bak.",
     {"schematic": ("string", "path to .asc", True),
      "min_len": ("integer", "minimum lead length in sheet units, default 48", False)}, t_space_flags),
    ("ltspice_metrics",
     "Named measurements from a .raw at full resolution: min/max/pp/mean/rms, overshoot %, "
     "settle time to a band %, rise/fall 10-90 %, period/freq/duty. Use it instead of hand-written .meas TRIG/TARG.",
     {"schematic": ("string", "path to .asc (reads its .raw)", False),
      "raw": ("string", "explicit .raw path", False),
      "signals": ("array", "signal names, e.g. [\"V(+12V)\", \"V(+3.3V)\"]", True),
      "t_from": ("number", "window start in seconds, default whole run", False),
      "t_to": ("number", "window end in seconds", False),
      "band": ("number", "settle band in percent of |final|, default 2", False),
      "low": ("number", "rise/fall low threshold percent, default 10", False),
      "high": ("number", "rise/fall high threshold percent, default 90", False),
      "max_points": ("integer", "samples kept after decimation, default 200000", False)}, t_metrics),
    ("ltspice_job",
     "Background LTspice run so a long .tran does not block the session: action=start|status|result|list|cancel. "
     "Records live in ~/.ltspice_mcp_jobs.",
     {"action": ("string", "start / status / result / list / cancel", True),
      "job_id": ("string", "job handle returned by start", False),
      "schematic": ("string", "path to .asc/.cir, required for start", False),
      "timeout_s": ("integer", "advisory timeout recorded with the job, default 0 = none", False)}, t_job),
    ("ltspice_viewer",
     "Build a SpiceView HTML page from .asc + .raw. Pass pdf/page/clip to use the real "
     "PDF schematic as the background (no redrawn SVG); boxes points at the old "
     "hotspot JSON for network hotspots. Refuses a .raw that stops before "
     ".tran Tstop unless allow_truncated=true. Returns html + out_dir.",
     {"schematic": ("string", "path to .asc", True),
      "raw": ("string", "optional .raw path; schematic-only if omitted", False),
      "out": ("string", "output directory, default ~/.ltspice_mcp_viewer/<stem>", False),
      "pdf": ("string", "optional PDF schematic to use as the real background", False),
      "pdf_page": ("integer", "1-based PDF page, default 1", False),
      "clip": ("string", "PDF crop x0,y0,x1,y1 in page points; default whole page", False),
      "boxes": ("string", "optional hotspot JSON", False),
      "max_points": ("integer", "waveform decimation target, default 20000", False),
      "standalone": ("boolean", "write one self-contained HTML, default false", False),
      "allow_truncated": ("boolean", "diagnostic only: allow a .raw that stops before .tran Tstop, default false", False)}, t_viewer),
]


def schema_for(params):
    props = {}
    for name, (typ, desc, req) in params.items():
        p = {"description": desc}
        if typ == "array":
            p.update({"type": "array", "items": {"type": "string"}})
        elif typ == "object":
            p.update({"type": "object", "additionalProperties": True})
        else:
            p["type"] = typ
        props[name] = p
    return {"type": "object", "properties": props,
            "required": [k for k, v in params.items() if v[2]]}


def tools_list():
    return {"tools": [{"name": n, "description": d,
                       "inputSchema": schema_for(p)} for n, d, p, _ in TOOLS]}


def tool_call(name, args):
    for n, _, _, fn in TOOLS:
        if n == name:
            return fn(args or {})
    raise KeyError("unknown tool: " + name)


# ---------------------------------------------------------------- JSON-RPC
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def handle(msg):
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": tools_list()}
    if method == "tools/call":
        try:
            out = tool_call(params.get("name"), params.get("arguments"))
            text = json.dumps(out, ensure_ascii=False, indent=2)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}],
                "isError": bool(isinstance(out, dict) and out.get("ok") is False)}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "error: %s" % e}], "isError": True}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "method not found: " + method}}


def main():
    log("%s %s ready (wine prefix %s)" % (SERVER_NAME, SERVER_VERSION, WINEPREFIX))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        resp = handle(msg)
        if resp is not None:
            send(resp)


if __name__ == "__main__":
    main()
