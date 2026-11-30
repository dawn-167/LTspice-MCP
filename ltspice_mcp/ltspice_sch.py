#!/usr/bin/env python3
"""把 .asc 画成可点击的 SVG/HTML：点网络标签看电压，点元件看电流。

只做静态几何（LINE/CIRCLE/ARC/TEXT），不追求和 LTspice 像素级一致；
目的是“在浏览器里看电路 + 点哪出哪条波形”，不是替代 LTspice 编辑器。

用法: python3 ltspice_sch.py foo.asc foo.raw out.html
"""
import argparse, json, math, os, re, sys
import server as S

SYM_DIR = os.path.expanduser(
    "~/Library/Application Support/LTspice/Bottles/ltspice/drive_c/users/crossover/"
    "AppData/Local/LTspice/lib/sym")


def parse_asy(name):
    path = os.path.join(SYM_DIR, name + ".asy")
    if not os.path.exists(path):
        return None
    shapes, pins = [], []
    for ln in open(path, errors="ignore").read().splitlines():
        p = ln.split()
        if not p:
            continue
        k = p[0].upper()
        if k == "LINE" and len(p) >= 6:
            shapes.append(("line", *map(float, p[2:6])))
        elif k == "CIRCLE" and len(p) >= 6:
            shapes.append(("circle", *map(float, p[2:6])))
        elif k == "ARC" and len(p) >= 8:
            shapes.append(("arc", *map(float, p[2:8])))
        elif k == "PIN" and len(p) >= 3:
            pins.append((float(p[1]), float(p[2])))
    return {"shapes": shapes, "pins": pins}


def xf(orient, x, y, sx, sy):
    """symbol 局部坐标(y 向上) -> 图纸坐标(y 向下)。"""
    o = orient.upper()
    m = o.startswith("M")
    r = int(re.sub(r"[^0-9]", "", o) or 0)
    if m:
        sx = -sx
    if r == 90:
        sx, sy = -sy, sx
    elif r == 180:
        sx, sy = -sx, -sy
    elif r == 270:
        sx, sy = sy, -sx
    return x + sx, y - sy


def parse_asc(path):
    syms, wires, flags, texts = [], [], [], []
    cur = None
    for ln in open(path, errors="ignore").read().splitlines():
        p = ln.split()
        if not p:
            continue
        k = p[0]
        if k == "SYMBOL":
            cur = {"name": p[1], "x": float(p[2]), "y": float(p[3]),
                   "orient": p[4] if len(p) > 4 else "R0", "ref": "", "value": ""}
            syms.append(cur)
        elif k == "SYMATTR" and cur is not None:
            if p[1] == "InstName":
                cur["ref"] = p[2]
            elif p[1] == "Value":
                cur["value"] = " ".join(p[2:])
        elif k == "WIRE":
            wires.append(tuple(map(float, p[1:5])))
        elif k == "FLAG":
            flags.append((float(p[1]), float(p[2]), p[3]))
        elif k == "TEXT":
            texts.append((" ".join(p[3:]) if len(p) > 3 else ""))
    return syms, wires, flags, texts


def render(asc):
    syms, wires, flags, texts = parse_asc(asc)
    shapes = []
    for s in syms:
        a = parse_asy(s["name"])
        if not a:
            continue
        for sh in a["shapes"]:
            if sh[0] == "line":
                x1, y1 = xf(s["orient"], s["x"], s["y"], sh[1], sh[2])
                x2, y2 = xf(s["orient"], s["x"], s["y"], sh[3], sh[4])
                shapes.append(("line", x1, y1, x2, y2, s.get("ref")))
            elif sh[0] == "circle":
                cx, cy = xf(s["orient"], s["x"], s["y"], (sh[1] + sh[3]) / 2, (sh[2] + sh[4]) / 2)
                r = abs(sh[3] - sh[1]) / 2
                shapes.append(("circle", cx, cy, r, s.get("ref")))
            elif sh[0] == "arc":
                pts = []
                for t in range(0, 101, 5):
                    ang = math.radians(t * 1.8)
                    px = sh[1] + (sh[3] - sh[1]) / 2 + (sh[3] - sh[1]) / 2 * math.cos(ang)
                    py = sh[2] + (sh[4] - sh[2]) / 2 + (sh[4] - sh[2]) / 2 * math.sin(ang)
                    pts.append(xf(s["orient"], s["x"], s["y"], px, py))
                shapes.append(("poly", pts, s.get("ref")))
        # 引脚点，用于点元件时判定
    all_x = [v for sh in shapes for v in _xs(sh)] + [w[0] for w in wires] + [w[2] for w in wires] \
        + [f[0] for f in flags]
    all_y = [v for sh in shapes for v in _ys(sh)] + [w[1] for w in wires] + [w[3] for w in wires] \
        + [f[1] for f in flags]
    x0, x1 = min(all_x) - 60, max(all_x) + 120
    y0, y1 = min(all_y) - 40, max(all_y) + 60
    W, H = x1 - x0, y1 - y0
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W:.0f}" height="{H:.0f}" '
           f'viewBox="{x0:.0f} {y0:.0f} {W:.0f} {H:.0f}" font-family="-apple-system,Helvetica">']
    out.append(f'<rect x="{x0:.0f}" y="{y0:.0f}" width="{W:.0f}" height="{H:.0f}" fill="#fff"/>')
    for w in wires:
        out.append(f'<line x1="{w[0]:.0f}" y1="{w[1]:.0f}" x2="{w[2]:.0f}" y2="{w[3]:.0f}" '
                   f'stroke="#1a1a1a" stroke-width="2"/>')
    for sh in shapes:
        if sh[0] == "line":
            out.append(f'<line x1="{sh[1]:.0f}" y1="{sh[2]:.0f}" x2="{sh[3]:.0f}" y2="{sh[4]:.0f}" '
                       f'stroke="#1a1a1a" stroke-width="2"/>')
        elif sh[0] == "circle":
            out.append(f'<circle cx="{sh[1]:.0f}" cy="{sh[2]:.0f}" r="{sh[3]:.0f}" fill="none" stroke="#1a1a1a" stroke-width="2"/>')
        elif sh[0] == "poly":
            pts = " ".join(f"{p[0]:.0f},{p[1]:.0f}" for p in sh[1])
            out.append(f'<polyline points="{pts}" fill="none" stroke="#1a1a1a" stroke-width="2"/>')
    # 元件可点击热区：以元件原点为中心的小方块
    for s in syms:
        out.append(f'<rect x="{s["x"]-34:.0f}" y="{s["y"]-52:.0f}" width="68" height="104" fill="transparent" '
                   f'data-ref="{s["ref"]}" data-val="{s["value"]}" class="dev" style="cursor:pointer"/>')
        out.append(f'<text x="{s["x"]+22:.0f}" y="{s["y"]-18:.0f}" font-size="13" fill="#333">{s["ref"]}</text>')
        out.append(f'<text x="{s["x"]+22:.0f}" y="{s["y"]-2:.0f}" font-size="12" fill="#666">{s["value"]}</text>')
    for fx, fy, name in flags:
        out.append(f'<g data-net="{name}" class="net" style="cursor:pointer">'
                   f'<circle cx="{fx:.0f}" cy="{fy:.0f}" r="9" fill="#1f77b4" opacity="0.25"/>'
                   f'<text x="{fx+10:.0f}" y="{fy-6:.0f}" font-size="13" fill="#1f77b4">{name}</text></g>')
    out.append("</svg>")
    return "".join(out), [s["ref"] for s in syms], [f[2] for f in flags]


def _xs(sh):
    if sh[0] == "line":
        return [sh[1], sh[3]]
    if sh[0] == "circle":
        return [sh[1] - sh[3], sh[1] + sh[3]]
    if sh[0] == "poly":
        return [p[0] for p in sh[1]]
    return [0]


def _ys(sh):
    if sh[0] == "line":
        return [sh[2], sh[4]]
    if sh[0] == "circle":
        return [sh[2] - sh[3], sh[2] + sh[3]]
    if sh[0] == "poly":
        return [p[1] for p in sh[1]]
    return [0]


HTML = """<!doctype html><html><head><meta charset="utf-8"><title>__T__</title><style>
body{margin:0;background:#f0f2f5;font:13px -apple-system;display:flex;flex-direction:column;height:100vh}
#top{flex:1;overflow:auto;padding:12px}
#bot{height:46%;border-top:1px solid #ddd;background:#fff;position:relative;padding:8px 12px;box-sizing:border-box}
canvas{width:100%;height:calc(100% - 8px);border-radius:8px}
#hint{position:absolute;left:12px;top:8px;color:#888}
svg{background:#fff;border-radius:10px;box-shadow:0 2px 10px rgba(0,0,0,.08)}
</style></head><body>
<div id="top">__SVG__</div>
<div id="bot"><div id="hint">点蓝色网络名看电压；点元件看电流（没存的会提示）</div><canvas id="cv"></canvas></div>
<script>
const D=__DATA__; const names=Object.keys(D).filter(k=>k!=='t');
const COLORS=['#1f77b4','#d62728','#2ca02c','#ff7f0e','#9467bd'];
let sel=names.filter(n=>/^V\(\+12/i.test(n)).slice(0,1); if(!sel.length) sel=names.slice(0,1);
const cv=document.getElementById('cv'),ctx=cv.getContext('2d');
let T0=D.t[0],T1=D.t[D.t.length-1];
function pick(namesN){ if(!names.includes(namesN)) return false; const i=sel.indexOf(namesN); i<0?sel.push(namesN):sel.splice(i,1); draw(); return true }
document.querySelectorAll('.net').forEach(g=>g.onclick=()=>{const n=g.dataset.net; const c=[/^V\\(/i.test('x')?null:null];
 let name=names.find(x=>x.toLowerCase()==='v('+n.toLowerCase()+')')||names.find(x=>x.toLowerCase().includes(n.toLowerCase()));
 if(!pick(name||'')) alert('这张 raw 里没有 '+n+' 的电压（节点可能没存或名字不同）')});
document.querySelectorAll('.dev').forEach(g=>g.onclick=()=>{const r=g.dataset.ref; let name=names.find(x=>x.toLowerCase()==='i('+r.toLowerCase()+')');
 if(!pick(name||'')) alert('这张 raw 里没有 I('+r+')。LTspice 默认不存元件电流，需在 .save 里加 I('+r+') 再跑')});
function draw(){const W=cv.clientWidth,H=cv.clientHeight;cv.width=W*2;cv.height=H*2;ctx.setTransform(2,0,0,2,0,0);
 ctx.clearRect(0,0,W,H);const ML=64,MR=16,MT=14,MB=26,pw=W-ML-MR,ph=H-MT-MB;
 let lo=1e30,hi=-1e30;for(const n of sel)for(const y of D[n]){if(y<lo)lo=y;if(y>hi)hi=y}if(!sel.length){lo=0;hi=1}
 const pad=(hi-lo)*.08||.1;lo-=pad;hi+=pad;
 ctx.strokeStyle='#eee';ctx.fillStyle='#666';ctx.font='12px -apple-system';
 for(let i=0;i<=5;i++){const y=MT+ph*i/5,v=hi-(hi-lo)*i/5;ctx.beginPath();ctx.moveTo(ML,y);ctx.lineTo(ML+pw,y);ctx.stroke();ctx.fillText(v.toPrecision(3),4,y+4)}
 for(let i=0;i<=10;i++){const x=ML+pw*i/10,t=T0+(T1-T0)*i/10;ctx.beginPath();ctx.moveTo(x,MT);ctx.lineTo(x,MT+ph);ctx.stroke();ctx.fillText(t.toPrecision(2),x-10,MT+ph+16)}
 ctx.strokeStyle='#bbb';ctx.strokeRect(ML,MT,pw,ph);
 for(const n of sel){const v=D[n];ctx.strokeStyle=COLORS[names.indexOf(n)%COLORS.length];ctx.lineWidth=1.6;ctx.beginPath();
  for(let i=0;i<v.length;i++){const x=ML+(D.t[i]-T0)/((T1-T0)||1)*pw,y=MT+ph-(v[i]-lo)/((hi-lo)||1)*ph;i?ctx.lineTo(x,y):ctx.moveTo(x,y)}ctx.stroke()}
 ctx.font='12px -apple-system';let ly=MT+14;for(const n of sel){ctx.fillStyle=COLORS[names.indexOf(n)%COLORS.length];ctx.fillRect(ML+pw-150,ly-9,9,9);ctx.fillStyle='#333';ctx.fillText(n.slice(0,20),ML+pw-136,ly);ly+=15}
}
window.addEventListener('resize',draw);draw();
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("asc"); ap.add_argument("raw"); ap.add_argument("out")
    ap.add_argument("--max", type=int, default=4000)
    a = ap.parse_args()
    svg, refs, nets = render(a.asc)
    blob = open(a.raw, "rb").read()
    text, _, _ = S._raw_header(blob)
    m = re.search(r"Variables:\n((?:.*\n)*?)(?:Binary:|\Z)", text)
    rows = [r.split("\t") for r in (m.group(1).splitlines() if m else [])]
    nm = [(r[2] if len(r) >= 3 else r[1]).strip() for r in rows if len(r) >= 2]
    r = S.read_raw_arrays(a.raw, nm)
    t = r["time"]; step = max(1, len(t) // a.max)
    data = {"t": [round(x, 7) for x in t[::step]]}
    for n in nm:
        if r["signals"].get(n):
            data[n] = [round(y, 5) for y in r["signals"][n][::step]]
    html = HTML.replace("__SVG__", svg).replace("__DATA__", json.dumps(data)).replace("__T__", os.path.basename(a.asc))
    open(a.out, "w").write(html)
    print("wrote", a.out, "devices", len(refs), "nets", len(nets), "signals", len(nm))


if __name__ == "__main__":
    main()
