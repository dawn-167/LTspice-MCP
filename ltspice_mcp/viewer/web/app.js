(() => {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const MAX_SIGNALS = 8;
  const TRACE_COLORS = {
    voltage: ["#67e8f9", "#60a5fa", "#a78bfa", "#2dd4bf", "#38bdf8",
      "#818cf8", "#c084fc", "#5eead4", "#93c5fd", "#22d3ee"],
    current: ["#fbbf24", "#fb7185", "#f97316", "#eab308", "#f472b6",
      "#f59e0b", "#ef4444", "#fb923c", "#facc15", "#f87171"],
  };

  const state = {
    viewer: null,
    waves: null,
    signals: new Map(),
    devices: new Map(),
    selected: [],
    traceOwners: new Map(),
    deviceOrder: [],
    selectedDevice: null,
    selectedNet: null,
    selectedPwm: null,
    pwmAutoTrace: null,
    pwmDraft: null,
    pwmRun: null,
    pwmStatus: { kind: "idle", text: "本地仿真 · 按需启动" },
    pwmBusy: false,
    view: null,
    fit: null,
    waveView: null,
    waveGeom: null,
    cursor: null,
    probeWheelAt: 0,
    activePane: "schematic",
    activeSide: "devices",
    suppressClick: false,
    viewAnim: 0,
    sheet: 0,
    eventsBound: false,
  };

  const sheetData = Array.isArray(window.__SHEETS__) ? window.__SHEETS__ : [];
  const sheetStateCache = new Map();
  let sheetSwitchTimer = 0;
  let sheetGhost = null;
  let sheetSwitchUntil = 0;
  let sheetWheelAt = 0;
  let sheetWheelSeen = 0;
  let sheetWheelPeak = 0;
  let sheetWheelSmall = 0;
  let sheetWheelStepped = false;
  let sheetWheelTail = false;
  let sheetWheelDir = 0;
  const SHEET_SWITCH_MS = 300;
  const SHEET_WHEEL_COOLDOWN = 380;
  const SHEET_WHEEL_GAP = 140;
  const SHEET_WHEEL_TAIL_RATIO = 0.35;

  const app = $("#app");
  const svg = $("#schematicSvg");
  const stage = $("#schematicStage");
  const waveStage = $("#waveStage");
  const canvas = $("#waveCanvas");
  const ctx = canvas.getContext("2d");
  let canvasDpr = 0;
  const loading = $("#loading");

  const fmtEng = (v, digits = 4) => {
    if (!Number.isFinite(v)) return "—";
    if (v === 0) return "0";
    const a = Math.abs(v);
    if (a >= 1e6 || a < 1e-4) return v.toExponential(2);
    return Number(v.toPrecision(digits)).toString();
  };

  const trimFixed = (text) => text.replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");

  const SI_PREFIX = { "9": "G", "6": "M", "3": "k", "0": "", "-3": "m", "-6": "µ", "-9": "n", "-12": "p", "-15": "f" };
  const fmtUnitValue = (v, unit, digits = 4) => {
    const u = String(unit || "").trim();
    if (!Number.isFinite(v)) return "—";
    if (!u) return fmtEng(v, digits);
    if (!["V", "A", "W"].includes(u)) return `${fmtEng(v, digits)} ${u}`;
    if (v === 0) return `0 ${u}`;
    let exp = clamp(Math.floor(Math.log10(Math.abs(v)) / 3) * 3, -15, 9);
    let scaled = v / (10 ** exp);
    // At most four digits after the decimal point, rounded; trailing zeros are
    // dropped because they carry no information (100.0000uA -> 100uA).
    let text = trimFixed(scaled.toFixed(4));
    if (Math.abs(Number(text)) >= 1000 && exp < 9) {
      exp += 3;
      scaled = v / (10 ** exp);
      text = trimFixed(scaled.toFixed(4));
    }
    if (Number(text) === 0) text = "0";
    return `${text} ${SI_PREFIX[exp]}${u}`;
  };

  const fmtTime = (t) => {
    if (!Number.isFinite(t)) return "—";
    const a = Math.abs(t);
    if (a > 0 && a < 1e-3) return `${(t * 1e6).toFixed(1)} µs`;
    if (a < 1) return `${(t * 1e3).toFixed(2)} ms`;
    return `${t.toFixed(3)} s`;
  };

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  // ------------------------------------------------------------------ loading
  async function loadData() {
    if (sheetData.length) {
      const entry = sheetData[state.sheet] || sheetData[0];
      return { viewer: entry.viewer, waves: entry.waves || { t: [], signals: {} } };
    }
    if (window.__VIEWER__) {
      return { viewer: window.__VIEWER__, waves: window.__WAVES__ || { t: [], signals: {} } };
    }
    const [viewerResponse, wavesResponse] = await Promise.all([
      fetch("viewer.json", { cache: "no-store" }),
      fetch("waveforms.json", { cache: "no-store" }),
    ]);
    if (!viewerResponse.ok) throw new Error(`viewer.json HTTP ${viewerResponse.status}`);
    const viewer = await viewerResponse.json();
    let waves = { t: [], signals: {} };
    if (wavesResponse.ok) waves = await wavesResponse.json();
    return { viewer, waves };
  }

  function fail(message) {
    loading.classList.remove("is-hidden");
    loading.innerHTML = `<div class="loading-card glass"><strong>打不开这个 viewer</strong><span>${esc(message)}</span></div>`;
    console.error(message);
  }

  // ------------------------------------------------------------------ boot
  function applyViewerData(data) {
    state.viewer = data.viewer;
    state.waves = data.waves;
    state.signals = new Map((data.viewer.signals || []).map((s) => [s.name, s]));
    state.devices = new Map((data.viewer.devices || []).map((d) => [d.ref, d]));
    // Each sheet starts clean: no probe, no trace, no inherited viewport.
    state.selected = [];
    state.traceOwners = new Map();
    state.deviceOrder = [];
    state.selectedDevice = null;
    state.selectedNet = null;
    state.selectedPwm = null;
    state.pwmAutoTrace = null;
    state.pwmDraft = null;
    state.pwmRun = null;
    state.pwmStatus = { kind: "idle", text: "本地仿真 · 按需启动" };
    state.pwmBusy = false;
    state.view = null;
    state.fit = null;
    state.waveView = null;
    state.waveGeom = null;
    state.cursor = null;
  }

  // Sheet-local UI state. Keep the probe, selected traces and waveform window
  // per sheet so switching back to a sheet restores the comparison setup.
  function captureSheetState() {
    if (!state.viewer) return;
    sheetStateCache.set(state.sheet, {
      selected: state.selected.slice(),
      traceOwners: new Map(state.traceOwners),
      deviceOrder: state.deviceOrder.slice(),
      selectedDevice: state.selectedDevice,
      selectedNet: state.selectedNet,
      selectedPwm: state.selectedPwm,
      pwmAutoTrace: state.pwmAutoTrace,
      pwmDraft: state.pwmDraft ? { ...state.pwmDraft } : null,
      view: state.view ? { ...state.view } : null,
      waveView: state.waveView ? { ...state.waveView } : null,
    });
  }

  function restoreSheetState(snapshot) {
    if (!snapshot) return;
    const signalNames = new Set(state.signals.keys());
    const deviceRefs = new Set(state.devices.keys());
    const netNames = new Set((state.viewer?.nets || []).map((n) => (
      typeof n === "string" ? n : n?.name
    )).filter(Boolean));
    state.selected = snapshot.selected.filter((name) => signalNames.has(name));
    state.traceOwners = new Map([...snapshot.traceOwners]
      .filter(([name]) => signalNames.has(name)));
    state.deviceOrder = snapshot.deviceOrder.filter((ref) => deviceRefs.has(ref));
    state.selectedDevice = deviceRefs.has(snapshot.selectedDevice)
      ? snapshot.selectedDevice : null;
    state.selectedNet = netNames.has(snapshot.selectedNet)
      ? snapshot.selectedNet : null;
    const pwmRefs = new Set(pwmSources().map((p) => p.ref));
    state.selectedPwm = pwmRefs.has(snapshot.selectedPwm) ? snapshot.selectedPwm : null;
    state.pwmAutoTrace = state.selectedPwm && snapshot.pwmAutoTrace
      && signalNames.has(snapshot.pwmAutoTrace) ? snapshot.pwmAutoTrace : null;
    state.pwmDraft = state.selectedPwm && snapshot.pwmDraft?.ref === state.selectedPwm
      ? { ...snapshot.pwmDraft } : null;
    if (snapshot.view) state.view = { ...snapshot.view };
    if (snapshot.waveView) {
      setWaveView(snapshot.waveView.t0, snapshot.waveView.t1);
    }
  }

  function renderSheetPager() {
    const host = $("#sheetPager");
    if (!host) return;
    host.innerHTML = sheetData.map((entry, i) => {
      const title = entry?.viewer?.meta?.title || `sheet ${i + 1}`;
      return `<button type="button" class="sheet-dot${i === state.sheet ? " is-on" : ""}" data-sheet="${i}" role="tab" aria-label="切换到 ${esc(title)}" aria-selected="${i === state.sheet ? "true" : "false"}"></button>`;
    }).join("");
    const right = $("#statusRight");
    if (right) right.textContent = `SpiceView 1.0 · ${sheetData.length} sheets`;
  }

  function switchSheet(index) {
    if (!sheetData.length || index < 0 || index >= sheetData.length) return;
    if (index === state.sheet && state.viewer) return;
    captureSheetState();
    state.sheet = index;
    const entry = sheetData[index];
    applyViewerData({ viewer: entry.viewer, waves: entry.waves || { t: [], signals: {} } });
    initViewer();
    const snapshot = sheetStateCache.get(index);
    restoreSheetState(snapshot);
    renderAll();
    renderSheetPager();
    requestAnimationFrame(() => {
      syncProbeHost();
      if (snapshot?.view) applyView();
      else fitSchematic();
      resizeWave();
      drawWave();
    });
  }

  function requestSheetSwitch(index) {
    if (!sheetData.length || index < 0 || index >= sheetData.length || index === state.sheet) return;
    const now = performance.now();
    if (now < sheetSwitchUntil) return;
    sheetSwitchUntil = now + SHEET_SWITCH_MS;
    const stage = $("#schematicStage");
    if (!stage) { switchSheet(index); return; }
    if (sheetGhost) { sheetGhost.remove(); sheetGhost = null; }
    clearTimeout(sheetSwitchTimer);
    const rect = stage.getBoundingClientRect();
    const ghost = stage.cloneNode(true);
    ghost.removeAttribute("id");
    ghost.querySelectorAll("[id]").forEach((el) => el.removeAttribute("id"));
    const ghostSvg = ghost.querySelector("svg");
    if (ghostSvg) {
      ghostSvg.style.width = "100%";
      ghostSvg.style.height = "100%";
      ghostSvg.style.display = "block";
    }
    ghost.style.margin = "0";
    ghost.style.width = "100%";
    ghost.style.height = "100%";
    const overlay = document.createElement("div");
    overlay.className = "sheet-crossfade";
    Object.assign(overlay.style, {
      left: `${rect.left}px`, top: `${rect.top}px`,
      width: `${rect.width}px`, height: `${rect.height}px`,
    });
    overlay.appendChild(ghost);
    document.body.appendChild(overlay);
    sheetGhost = overlay;
    requestAnimationFrame(() => overlay.classList.add("is-out"));
    switchSheet(index);
    sheetSwitchTimer = setTimeout(() => {
      if (sheetGhost === overlay) { overlay.remove(); sheetGhost = null; }
    }, SHEET_SWITCH_MS - 20);
  }

  async function boot() {
    try {
      const data = await loadData();
      applyViewerData(data);
      initViewer();
      renderAll();
      renderSheetPager();
      loading.classList.add("is-hidden");
      requestAnimationFrame(() => {
        syncProbeHost();
        fitSchematic();
        resizeWave();
        drawWave();
      });
    } catch (err) {
      fail(`载入失败：${err.message || err}。如果是本地文件，请用 HTTP 服务打开，而不是 file://。`);
    }
  }

  function visibleDevices(v = state.viewer) {
    // PWM sources are virtual simulation devices, but they are also real
    // clickable blocks in the schematic. Keep them in the netlist so the
    // left-hand row and the PWM hotspot behave like every other component.
    const pwmRefs = new Set((v?.pwm || []).map((p) => String(p.ref || "").toLowerCase()));
    return (v?.devices || []).filter((d) =>
      !d.sim_only || pwmRefs.has(String(d.ref || "").toLowerCase()));
  }

  function contentBox() {
    const v = state.viewer;
    const bg = v.schematic?.background;
    if (bg && bg.view_box) {
      const [x0, y0, x1, y1] = bg.view_box;
      return { x0, y0, x1, y1 };
    }
    if (bg && bg.kind === "image" && bg.width > 0 && bg.height > 0) {
      return { x0: 0, y0: 0, x1: bg.width, y1: bg.height };
    }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    const add = (x, y) => {
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      x0 = Math.min(x0, x); y0 = Math.min(y0, y); x1 = Math.max(x1, x); y1 = Math.max(y1, y);
    };
    for (const d of v.devices || []) {
      const b = d.bbox || [];
      add(b[0], b[1]); add(b[2], b[3]);
    }
    for (const w of v.schematic?.wires || []) { add(w[0], w[1]); add(w[2], w[3]); }
    for (const f of v.schematic?.flags || []) add(f.x, f.y);
    if (!Number.isFinite(x0)) {
      const s = v.sheet || { width: 1920, height: 1152 };
      return { x0: 0, y0: 0, x1: s.width, y1: s.height };
    }
    return { x0, y0, x1, y1 };
  }

  function initViewer() {
    const v = state.viewer;
    const sheet = v.sheet || { width: 1920, height: 1152 };
    const box = contentBox();
    const imageMode = v.schematic?.background?.kind === "image";
    const pad = imageMode ? 0 : 34;
    stage.classList.toggle("is-image", imageMode);
    app.classList.toggle("image-layout", imageMode);
    $("#expandSchematic").hidden = !imageMode;
    syncProbeHost();
    const w = Math.max(160, box.x1 - box.x0 + pad * 2);
    const h = Math.max(120, box.y1 - box.y0 + pad * 2);
    state.fit = { x: box.x0 - pad, y: box.y0 - pad, w, h };
    state.view = { ...state.fit };

    const wave = v.waveform || {};
    const t0 = Number.isFinite(wave.t0) ? wave.t0 : 0;
    const t1 = Number.isFinite(wave.t1) && wave.t1 > t0 ? wave.t1 : t0 + 1;
    state.waveView = { t0, t1 };
    setWaveView(t0, t1);

    $("#schematicTitle").textContent = v.meta?.title || "Untitled circuit";
    const deviceRows = visibleDevices(v);
    const count = deviceRows.length;
    $("#deviceCount").textContent = count;
    $("#sideMeta").textContent = `${count} devices`;
    $("#sideSource").textContent = v.provenance?.raw ? (v.provenance.raw.split("/").pop() || "raw") : "schematic-only";
    $("#statusSource").textContent = v.meta?.source || "schematic-only";
    $("#statusCounts").textContent = `${count} devices · ${v.nets?.length || 0} nets · ${v.signals?.length || 0} signals`;
    $("#wavePoints").textContent = `${state.waves?.points || state.waves?.t?.length || 0} pts`;

    $("#deviceList").innerHTML = deviceRows.map((d) => {
      const pins = d.pins?.length ? `${d.pins.length}p` : "";
      const search = `${d.ref} ${d.value || ""} ${d.symbol || ""}`.toLowerCase();
      return `<button class="device" type="button" data-ref="${esc(d.ref)}" data-search="${esc(search)}" role="listitem">
        <span class="device-kind kind-${esc(d.kind || "X")}">${esc(d.kind || "X")}</span>
        <span class="device-main"><span class="device-ref">${esc(d.ref)}</span><span class="device-value">${esc(d.value || d.symbol || "")}</span></span>
        <span class="device-pin-count">${esc(pins)}</span>
      </button>`;
    }).join("");

    $("#signalList").innerHTML = (v.signals || []).map((s) => {
      const search = `${s.name} ${s.kind} ${s.unit || ""}`.toLowerCase();
      return `<button class="signal-row" type="button" data-signal="${esc(s.name)}" data-search="${esc(search)}" role="listitem">
        <span class="signal-dot" style="background:${esc(s.color)};color:${esc(s.color)}"></span>
        <span class="signal-name">${esc(s.name)}</span>
        <span class="signal-kind">${esc(s.kind === "voltage" ? "V" : s.kind === "current" ? "I" : "—")}</span>
      </button>`;
    }).join("");

    if (!deviceRows.length) $("#stageEmpty").hidden = false;
    if (!v.signals?.length) {
      $("#signalEmpty").hidden = false;
      $("#signalEmpty").textContent = "这个文件没有 .raw，或 raw 没有向量";
    }

    if (!state.eventsBound) {
      bindEvents();
      syncSearchClear();
      state.eventsBound = true;
    }
  }

  function renderAll() {
    renderSvg();
    renderDeviceSelection();
    renderSignalSelection();
    renderLegend();
    renderProbe();
    drawWave();
  }

  // ------------------------------------------------------------------ schematic SVG
  function el(tag, attrs = {}, parent = null) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    if (parent) parent.appendChild(node);
    return node;
  }

  function renderSvg() {
    const v = state.viewer;
    const sch = v.schematic || {};
    const sheet = v.sheet || { width: 1920, height: 1152 };
    svg.innerHTML = "";
    svg.setAttribute("viewBox", `${state.view.x} ${state.view.y} ${state.view.w} ${state.view.h}`);

    const bg = sch.background;
    if (bg && bg.kind === "image") {
      el("rect", { x: 0, y: 0, width: bg.width, height: bg.height, fill: "#fff" }, svg);
      const image = el("image", {
        x: 0, y: 0, width: bg.width, height: bg.height,
        href: bg.src, preserveAspectRatio: "xMidYMid meet", class: "sch-image",
      }, svg);
      image.setAttributeNS("http://www.w3.org/1999/xlink", "xlink:href", bg.src);

      const hotLayer = el("g", { class: "sv-hotspots" }, svg);
      for (const h of sch.hotspots || []) {
        const netName = h.kind === "net" ? (h.net || h.name) : null;
        const selected = h.kind === "ref"
          ? state.selectedDevice === h.ref
          : h.kind === "pwm"
            ? (state.selectedPwm === h.ref || state.selectedDevice === h.ref)
            : state.selectedNet === netName;
        const attrs = {
          x: h.x, y: h.y, width: h.w, height: h.h,
          class: `hotspot${h.kind === "pwm" ? " is-pwm" : ""}${selected ? " is-selected" : ""}`,
          "data-ref": h.kind === "ref" ? (h.ref || null) : null,
          "data-net": netName,
          "data-pwm": h.kind === "pwm" ? (h.ref || null) : null,
        };
        const node = el("rect", attrs, hotLayer);
        if (h.kind === "pwm") {
          const title = document.createElementNS(SVG_NS, "title");
          title.textContent = `${h.name || "PWM"} · ${h.ref || ""}`;
          node.appendChild(title);
        }
      }
      updateZoomLabel();
      return;
    }

    const defs = el("defs", {}, svg);
    const pattern = el("pattern", { id: "dot-grid", width: 16, height: 16, patternUnits: "userSpaceOnUse" }, defs);
    el("circle", { cx: 8, cy: 8, r: 0.55, fill: "#c9c0b2", opacity: 0.28 }, pattern);

    el("rect", { x: -1000, y: -1000, width: sheet.width + 2000, height: sheet.height + 2000,
      fill: "#f4efe5" }, svg);
    el("rect", { x: 0, y: 0, width: sheet.width, height: sheet.height,
      fill: "url(#dot-grid)" }, svg);

    const wires = el("g", { class: "sv-wires" }, svg);
    for (const w of sch.wires || []) {
      el("line", { x1: w[0], y1: w[1], x2: w[2], y2: w[3], class: "sv-wire",
        "vector-effect": "non-scaling-stroke" }, wires);
    }
    for (const j of sch.junctions || []) {
      el("circle", { cx: j.x, cy: j.y, r: 2.4, class: "sv-junction" }, wires);
    }

    const symbolLayer = el("g", { class: "sv-symbols" }, svg);
    for (const sym of sch.symbols || []) {
      const g = el("g", { class: `sv-symbol${deviceHasWave(sym.ref) ? " is-selected" : ""}`,
        "data-ref": sym.ref }, symbolLayer);
      for (const shape of sym.shapes || []) {
        if (shape.type === "line") {
          el("line", { x1: shape.x1, y1: shape.y1, x2: shape.x2, y2: shape.y2,
            class: "shape", "vector-effect": "non-scaling-stroke" }, g);
        } else if (shape.type === "rect") {
          el("rect", { x: shape.x, y: shape.y, width: shape.w, height: shape.h,
            fill: "none", class: "shape", "vector-effect": "non-scaling-stroke" }, g);
        } else if (shape.type === "ellipse") {
          el("ellipse", { cx: shape.cx, cy: shape.cy, rx: shape.rx, ry: shape.ry,
            fill: "none", class: "shape", "vector-effect": "non-scaling-stroke" }, g);
        } else if (shape.type === "poly") {
          const pts = (shape.points || []).map((p) => `${p[0]},${p[1]}`).join(" ");
          el("polyline", { points: pts, fill: "none", class: "shape", "vector-effect": "non-scaling-stroke" }, g);
        }
      }
      for (const t of sym.texts || []) {
        if (!t.text || t.text.length > 42) continue;
        const text = el("text", { x: t.x, y: t.y, class: "sym-text",
          "text-anchor": t.align === "Right" ? "end" : t.align === "Center" ? "middle" : "start" }, g);
        text.textContent = t.text;
      }
      for (const pin of sym.pins || []) {
        el("circle", { cx: pin.x, cy: pin.y, r: 1.7, class: "pin" }, g);
      }
      const b = sym.bbox || [0, 0, 0, 0];
      const width = Math.max(8, b[2] - b[0]);
      const height = Math.max(8, b[3] - b[1]);
      const labelX = b[2] + 5;
      const labelY = b[1] + 10;
      const refText = el("text", { x: labelX, y: labelY, class: "ref" }, g);
      refText.textContent = sym.ref;
      if (sym.value) {
        const valueText = el("text", { x: labelX, y: labelY + 11, class: "value" }, g);
        valueText.textContent = sym.value;
      }
      el("rect", { x: b[0] - 2, y: b[1] - 2, width: width + 10, height: height + 15,
        class: "hit", "data-ref": sym.ref }, g);
      if (deviceHasWave(sym.ref)) {
        el("rect", { x: b[0] - 7, y: b[1] - 7, width: width + 14, height: height + 14,
          rx: 3, class: "select-ring" }, g);
      }
    }

    const netLayer = el("g", { class: "sv-nets" }, svg);
    for (const f of sch.flags || []) {
      const g = el("g", { class: `sv-net${state.selectedNet === f.net ? " is-selected" : ""}`,
        "data-net": f.net }, netLayer);
      el("circle", { cx: f.x, cy: f.y, r: 8, class: "net-halo" }, g);
      el("circle", { cx: f.x, cy: f.y, r: 2.4, class: "net-dot" }, g);
      const label = el("text", { x: f.x + 8, y: f.y - 4, class: "net-text" }, g);
      label.textContent = f.net;
      const bbox = { x: f.x + 5, y: f.y - 16, w: Math.max(28, f.net.length * 6), h: 20 };
      el("rect", { x: bbox.x, y: bbox.y, width: bbox.w, height: bbox.h,
        fill: "transparent", "data-net": f.net }, g);
    }

    const noteLayer = el("g", { class: "sv-notes" }, svg);
    for (const note of sch.labels || []) {
      if (!note.text || note.text.startsWith("!") || note.text.startsWith(".")) continue;
      if (note.text.length > 90) continue;
      const text = el("text", { x: note.x, y: note.y, class: "sv-note" }, noteLayer);
      text.textContent = note.text.replace(/^;+/, "");
    }
    updateZoomLabel();
  }

  function updateZoomLabel() {
    if (!state.fit || !state.view) return;
    const ratio = state.fit.w / state.view.w;
    $("#zoomLabel").textContent = `${Math.round(ratio * 100)}%`;
  }

  function fitSchematic() {
    if (!state.fit) return;
    cancelViewAnim();
    state.view = { ...state.fit };
    renderSvg();
  }

  function applyView() {
    if (!state.view) return;
    svg.setAttribute("viewBox", `${state.view.x} ${state.view.y} ${state.view.w} ${state.view.h}`);
    updateZoomLabel();
  }

  function cancelViewAnim() {
    if (state.viewAnim) cancelAnimationFrame(state.viewAnim);
    state.viewAnim = 0;
  }

  function animateViewTo(target, duration = 240) {
    cancelViewAnim();
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      state.view = { ...target };
      applyView();
      return;
    }
    const from = { ...state.view };
    const started = performance.now();
    const step = (now) => {
      const p = Math.min(1, (now - started) / duration);
      const e = 1 - Math.pow(1 - p, 3);
      state.view = {
        x: from.x + (target.x - from.x) * e,
        y: from.y + (target.y - from.y) * e,
        w: from.w + (target.w - from.w) * e,
        h: from.h + (target.h - from.h) * e,
      };
      applyView();
      if (p < 1) state.viewAnim = requestAnimationFrame(step);
      else state.viewAnim = 0;
    };
    state.viewAnim = requestAnimationFrame(step);
  }

  function focusBox(x, y, w, h) {
    if (!state.fit || !state.view) return;
    const fitW = state.fit.w;
    const fitH = state.fit.h;
    const aspect = fitW / fitH;
    const targetW = clamp(Math.max(w, h * aspect) * 4.5, fitW * 0.22, fitW * 0.32);
    const targetH = targetW / aspect;
    const cx = x + w / 2;
    const cy = y + h / 2;
    const nx = clamp(cx - targetW / 2, state.fit.x, state.fit.x + fitW - targetW);
    const ny = clamp(cy - targetH / 2, state.fit.y, state.fit.y + fitH - targetH);
    animateViewTo({ x: nx, y: ny, w: targetW, h: targetH });
  }

  function focusSelection(kind, value) {
    const sch = state.viewer?.schematic || {};
    const hotspots = sch.hotspots || [];
    let box = null;
    if (hotspots.length) {
      const h = hotspots.find((item) => kind === "ref"
        ? item.kind === "ref" && item.ref === value
        : kind === "net"
          ? item.kind === "net" && String(item.net || "").toLowerCase() === String(value).toLowerCase()
          : item.kind === "pwm" && item.ref === value);
      if (h) {
        if (kind === "ref") {
          // The PDF hotspot is only the reference text, not the symbol body.
          // Expand it into a small, kind-aware inspection box so auto-zoom
          // keeps the whole part and its pins in view.
          const d = state.devices.get(value);
          const k = String(d?.kind || "").toUpperCase();
          const wide = k === "X" || k === "U";
          const fw = h.w * (wide ? 3.2 : 3.0);
          const fh = h.h * (wide ? 4.2 : 4.0);
          box = { x: h.x - fw * 0.16, y: h.y - fh * 0.18, w: fw, h: fh };
        } else if (kind === "pwm") {
          box = { x: h.x - h.w * 0.8, y: h.y - h.h * 1.4, w: h.w * 2.6, h: h.h * 3.8 };
        } else {
          box = { x: h.x - h.w * 0.55, y: h.y - h.h * 0.55, w: h.w * 2.1, h: h.h * 2.1 };
        }
      }
    }
    if (!box && kind === "ref") {
      const d = state.devices.get(value);
      const b = d?.bbox;
      if (b && b.length === 4) box = { x: b[0], y: b[1], w: b[2] - b[0], h: b[3] - b[1] };
    }
    if (!box && kind === "net") {
      const f = (sch.flags || []).find((item) => String(item.net).toLowerCase() === String(value).toLowerCase());
      if (f) box = { x: f.x - 54, y: f.y - 16, w: 112, h: 32 };
    }
    if (box) focusBox(box.x, box.y, box.w, box.h);
  }

  function probeInRail() {
    return matchMedia("(min-width: 901px)").matches
      && app.classList.contains("image-layout")
      && !app.classList.contains("schematic-focus");
  }

  function syncProbeHost() {
    const card = $("#probeCard");
    const slot = $("#probeSlot");
    if (!card || !slot) return;
    const inRail = probeInRail();
    const host = inRail ? slot : stage;
    if (card.parentElement !== host) host.appendChild(card);
    card.classList.toggle("is-docked", inRail);
  }

  function zoomAt(factor, clientX, clientY) {
    if (!state.view) return;
    cancelViewAnim();
    const rect = svg.getBoundingClientRect();
    const px = (clientX - rect.left) / Math.max(1, rect.width);
    const py = (clientY - rect.top) / Math.max(1, rect.height);
    const wx = state.view.x + px * state.view.w;
    const wy = state.view.y + py * state.view.h;
    const minW = state.fit.w * 0.08;
    const maxW = state.fit.w * 8;
    const newW = clamp(state.view.w * factor, minW, maxW);
    const newH = newW * (state.fit.h / state.fit.w);
    state.view = { x: wx - px * newW, y: wy - py * newH, w: newW, h: newH };
    applyView();
  }

  function setPane(name) {
    state.activePane = name;
    app.dataset.pane = name;
    if (name !== "schematic") {
      app.classList.remove("schematic-focus");
      const expand = $("#expandSchematic");
      if (expand) {
        expand.setAttribute("aria-pressed", "false");
        expand.textContent = "全屏";
        expand.title = "全屏查看原理图";
      }
    }
    $$(".tab").forEach((b) => b.classList.toggle("is-active", b.dataset.pane === name));
    if (name === "schematic") requestAnimationFrame(fitSchematic);
    if (name === "wave") requestAnimationFrame(() => { resizeWave(); drawWave(); });
  }

  function setSide(name) {
    state.activeSide = name;
    $$(".side-tab").forEach((b) => b.classList.toggle("is-active", b.dataset.side === name));
    $("#devicePanel").hidden = name !== "devices";
    $("#signalPanel").hidden = name !== "signals";
    applyFilter($("#searchInput").value);
  }

  // ------------------------------------------------------------------ selection UI
  function traceOwner(name) {
    if (state.traceOwners.has(name)) return state.traceOwners.get(name);
    return state.signals.get(name)?.ref || null;
  }

  function ownedSelectedSignals(ref) {
    return state.selected.filter((name) => traceOwner(name) === ref);
  }

  function activeDeviceRefs() {
    const refs = new Set();
    for (const name of state.selected) {
      const owner = traceOwner(name);
      if (owner) refs.add(owner);
    }
    return refs;
  }

  function deviceHasWave(ref) {
    return ownedSelectedSignals(ref).length > 0;
  }

  function rememberDevice(ref) {
    if (!ref || state.deviceOrder.includes(ref)) return;
    state.deviceOrder.push(ref);
  }

  function forgetDevice(ref) {
    state.deviceOrder = state.deviceOrder.filter((item) => item !== ref);
  }

  function latestActiveDevice() {
    for (let i = state.deviceOrder.length - 1; i >= 0; i -= 1) {
      const ref = state.deviceOrder[i];
      if (deviceHasWave(ref)) return ref;
    }
    for (const ref of activeDeviceRefs()) {
      if (deviceHasWave(ref)) return ref;
    }
    return null;
  }

  function activeDevicesInOrder() {
    const out = state.deviceOrder.filter((ref) => deviceHasWave(ref));
    for (const ref of activeDeviceRefs()) {
      if (!out.includes(ref)) out.push(ref);
    }
    return out;
  }

  function netHasWave(net) {
    if (!net) return false;
    const key = String(net).toLowerCase();
    return state.selected.some((name) => {
      const sig = state.signals.get(name);
      return sig?.kind === "voltage" &&
        (String(sig.subject || "").toLowerCase() === key ||
         String(sig.net || "").toLowerCase() === key);
    });
  }

  function renderDeviceSelection() {
    const active = activeDeviceRefs();
    $$(".device").forEach((b) => b.classList.toggle("is-selected", active.has(b.dataset.ref)));
    $$(".signal-row").forEach((b) => b.classList.toggle("is-selected", state.selected.includes(b.dataset.signal)));
  }

  function renderSignalSelection() {
    $$(".signal-row").forEach((b) => b.classList.toggle("is-selected", state.selected.includes(b.dataset.signal)));
  }

  function deviceSignals(ref) {
    const sigs = state.viewer.signals || [];
    const device = state.devices.get(ref);
    const nets = new Set(device?.pins?.map((p) => p.net).filter(Boolean) || []);
    const current = sigs.filter((s) => s.ref === ref && s.kind === "current");
    const differential = sigs.filter((s) =>
      s.ref === ref && s.kind === "voltage" && s.differential);
    const byNet = sigs.filter((s) =>
      s.kind === "voltage" && !s.differential &&
      (nets.has(s.subject) || nets.has(s.net)));
    const out = [];
    const seen = new Set();
    for (const s of [...current, ...differential, ...byNet]) {
      if (!seen.has(s.name)) { seen.add(s.name); out.push(s); }
    }
    return out;
  }

  function animateProbeSwitch(previous, next) {
    const order = activeDevicesInOrder();
    const from = order.indexOf(previous);
    const to = order.indexOf(next);
    if (from < 0 || to < 0 || from === to) return;
    const card = $("#probeCard");
    card.classList.remove("swap-next", "swap-prev");
    void card.offsetWidth;
    card.classList.add(to > from ? "swap-next" : "swap-prev");
    clearTimeout(card._swapTimer);
    card._swapTimer = setTimeout(() => card.classList.remove("swap-next", "swap-prev"), 210);
  }

  function focusDeviceInspector(ref) {
    // The probe pager can point at Vpwm even though it is sim_only; route it
    // through the PWM editor rather than rendering a generic device card.
    if (pwmSourceByRef(ref)) {
      selectPwmSource(ref, { keep: true });
      return;
    }
    const previous = state.selectedDevice;
    state.selectedDevice = ref;
    state.selectedNet = null;
    state.selectedPwm = null;
    renderSvg();
    renderDeviceSelection();
    renderProbe();
    if (previous && previous !== ref) animateProbeSwitch(previous, ref);
    if (window.innerWidth <= 900 && state.activePane !== "schematic") setPane("schematic");
    requestAnimationFrame(() => focusSelection("ref", ref));
  }

  function cycleProbeDevice(step) {
    if (!state.selectedDevice) return false;
    const order = activeDevicesInOrder();
    if (order.length < 2) return false;
    let index = order.indexOf(state.selectedDevice);
    if (index < 0) index = step > 0 ? -1 : 0;
    const next = order[(index + step + order.length) % order.length];
    if (!next || next === state.selectedDevice) return false;
    focusDeviceInspector(next);
    return true;
  }

  function selectDevice(ref, options = {}) {
    const device = state.devices.get(ref);
    if (!device) return;
    if (pwmSourceByRef(ref)) {
      selectPwmSource(ref);
      return;
    }
    state.selectedPwm = null;
    const owned = ownedSelectedSignals(ref);
    const isCurrent = state.selectedDevice === ref;
    if (owned.length) {
      // A lit device that is not being inspected just switches the card.
      // Clicking the current one again removes its traces and dims it.
      if (options.inspectOnly || !isCurrent) {
        focusDeviceInspector(ref);
        return;
      }
      for (const name of owned) deselectSignal(name);
      forgetDevice(ref);
      state.selectedNet = null;
      state.selectedDevice = latestActiveDevice();
      renderSignalSelection();
      renderDeviceSelection();
      renderLegend();
      renderSvg();
      renderProbe();
      drawWave();
      return;
    }
    state.selectedDevice = ref;
    state.selectedNet = null;
    renderSvg();
    renderDeviceSelection();
    renderProbe();
    const candidates = deviceSignals(ref);
    const picked = [];
    const current = candidates.find((s) => s.kind === "current");
    if (current) picked.push(current.name);
    // A device is most useful with both its current and its voltage drop.
    // For two-pin parts that is V(ref); for multi-pin parts fall back to the
    // first available pin voltage.
    const voltage = candidates.find((s) => s.kind === "voltage" && s.differential)
      || candidates.find((s) => s.kind === "voltage");
    if (voltage) picked.push(voltage.name);
    if (picked.length) {
      for (const name of picked) addSignal(name, ref);
    } else if (!probeInRail()) {
      toast(`这个器件在 raw 里没有存电流/电压；在 .save 里加 I(${ref}) 再跑一次。`);
    }
    if (window.innerWidth <= 900 && state.activePane !== "schematic") setPane("schematic");
    requestAnimationFrame(() => focusSelection("ref", ref));
  }

  function selectNet(net) {
    const key = String(net || "").toLowerCase();
    const canonical = (state.viewer.nets || []).find((n) => n.name.toLowerCase() === key)?.name || net;
    state.selectedNet = canonical;
    state.selectedDevice = null;
    state.selectedPwm = null;
    renderSvg();
    renderProbe();
    const sig = (state.viewer.signals || []).find((s) =>
      s.kind === "voltage" && (String(s.subject || "").toLowerCase() === key ||
        String(s.net || "").toLowerCase() === key));
    if (sig) addSignal(sig.name);
    else if (!probeInRail()) toast(`raw 里没有 V(${canonical}) 这个向量。`);
    if (window.innerWidth <= 900 && state.activePane !== "schematic") setPane("schematic");
    requestAnimationFrame(() => focusSelection("net", canonical));
  }

  // ------------------------------------------------------------------ PWM source editor
  function parseSpiceScalar(token) {
    const m = String(token || "").trim().match(/^([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)([a-zA-Zµ]*)$/);
    if (!m) return null;
    const suffix = (m[2] || "").toLowerCase();
    const mul = { t: 1e12, g: 1e9, meg: 1e6, k: 1e3, m: 1e-3, u: 1e-6, "µ": 1e-6,
      n: 1e-9, p: 1e-12, f: 1e-15 }[suffix];
    if (suffix && mul === undefined) return null;
    const n = Number(m[1]);
    return Number.isFinite(n) ? n * (mul || 1) : null;
  }

  function parsePulseText(value) {
    const m = String(value || "").match(/\bPULSE\s*\(\s*([^)]*)\)/i);
    if (!m) return null;
    const parts = m[1].trim().split(/[\s,]+/).filter(Boolean);
    if (parts.length < 7) return null;
    const nums = parts.slice(0, 7).map(parseSpiceScalar);
    if (nums.some((v) => !Number.isFinite(v))) return null;
    const [low, high, delay, rise, fall, width, period] = nums;
    if (!(period > 0) || width < 0) return null;
    return { low, high, delay, rise, fall, width, period };
  }

  function normalizePulse(pulse, value) {
    const p = pulse && Number.isFinite(+pulse.period) ? pulse : parsePulseText(value);
    if (!p) return null;
    return {
      low: Number.isFinite(+p.low) ? +p.low : 0,
      high: Number.isFinite(+p.high) ? +p.high : 3.3,
      delay: Number.isFinite(+p.delay) ? +p.delay : 0,
      rise: Number.isFinite(+p.rise) ? +p.rise : 1e-6,
      fall: Number.isFinite(+p.fall) ? +p.fall : 1e-6,
      width: Number.isFinite(+p.width) ? +p.width : 0.5e-3,
      period: Number.isFinite(+p.period) && +p.period > 0 ? +p.period : 1e-3,
    };
  }

  function pwmSources() {
    if (!state.viewer) return [];
    const listed = Array.isArray(state.viewer.pwm) ? state.viewer.pwm : [];
    const out = [];
    for (const p of listed) {
      if (!p || !p.ref) continue;
      const d = state.devices.get(p.ref);
      const pulse = normalizePulse(p.pulse, p.value || d?.value);
      if (!pulse) continue;
      out.push({
        ...p,
        label: p.label || "PWM",
        net: p.net || (d?.pins || []).find((pin) => ["P", "+", "POS"].includes(String(pin.name).toUpperCase()))?.net || null,
        value: p.value || d?.value || "",
        pulse,
        bridge: p.bridge && typeof p.bridge === "object" ? p.bridge : {},
      });
    }
    if (out.length) return out;
    // Older viewer data had no explicit PWM metadata. Recognise a voltage
    // source with a literal PULSE() value so a rebuilt page still gets the card.
    for (const d of state.devices.values()) {
      const pulse = parsePulseText(d?.value);
      if (!pulse) continue;
      const plus = (d.pins || []).find((pin) => ["P", "+", "POS"].includes(String(pin.name).toUpperCase()));
      out.push({
        ref: d.ref, net: plus?.net || null, label: "PWM", value: d.value,
        pulse, bridge: {},
      });
    }
    return out;
  }

  function pwmSourceByRef(ref) {
    return pwmSources().find((p) => p.ref === ref) || null;
  }

  function pwmBridgeFor(source) {
    const bridge = source?.bridge || {};
    return {
      url: bridge.url || "http://127.0.0.1:8765/pwm/run",
      token: bridge.token || "",
    };
  }

  function pwmNetSignal(source) {
    if (!source) return null;
    const signals = state.viewer?.signals || [];
    // A PWM source usually has both a device voltage V(Vpwm) and a raw node
    // voltage V(N$xx). Prefer the named source voltage so clicking the block
    // does not expose LTspice's internal node name in the legend.
    const refKey = String(source.ref || "").toLowerCase();
    const byRef = signals.find((s) => s.kind === "voltage"
      && (String(s.subject || "").toLowerCase() === refKey
        || String(s.ref || "").toLowerCase() === refKey));
    if (byRef) return byRef;
    if (!source.net) return null;
    const key = String(source.net).toLowerCase();
    return signals.find((s) =>
      s.kind === "voltage" && (String(s.subject || "").toLowerCase() === key ||
        String(s.net || "").toLowerCase() === key)) || null;
  }

  function ensurePwmDraft(source) {
    if (state.pwmDraft?.ref === source.ref) return state.pwmDraft;
    const pulse = source.pulse || { low: 0, high: 3.3, width: 0.5e-3, period: 1e-3, rise: 1e-6, fall: 1e-6 };
    const period = pulse.period > 0 ? pulse.period : 1e-3;
    state.pwmDraft = {
      ref: source.ref,
      high: Number(pulse.high),
      low: Number(pulse.low),
      duty: clamp((Number(pulse.width) / period) * 100, 0, 100),
      period,
      rise: Number(pulse.rise) || 1e-6,
      fall: Number(pulse.fall) || 1e-6,
      dirty: false,
      baseline: {
        high: Number(pulse.high), low: Number(pulse.low),
        duty: clamp((Number(pulse.width) / period) * 100, 0, 100),
      },
    };
    return state.pwmDraft;
  }

  function formatPwmVoltage(v) {
    return trimFixed(Number(v).toFixed(3));
  }

  function setPwmStatus(kind, text) {
    state.pwmStatus = { kind, text };
    const el = $("#pwmStatus");
    if (!el) return;
    el.dataset.kind = kind;
    el.textContent = "";
    if (kind === "run") {
      const dot = document.createElement("span");
      dot.className = "pwm-spinner";
      el.appendChild(dot);
    }
    el.appendChild(document.createTextNode(text));
  }

  function drawPwmPreview() {
    const canvas = $("#pwmPreview");
    const editor = $("#pwmEditor");
    if (!canvas || !editor || editor.hidden) return;
    const draft = state.pwmDraft;
    if (!draft) return;
    const W = Math.max(40, canvas.clientWidth || 260);
    const H = Math.max(20, canvas.clientHeight || 52);
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }
    const ctx2 = canvas.getContext("2d");
    ctx2.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx2.clearRect(0, 0, W, H);
    const padX = 8, padTop = 8, padBottom = 7;
    const pW = Math.max(20, W - padX * 2);
    const pH = Math.max(16, H - padTop - padBottom);
    const low = Number(draft.low), high = Number(draft.high);
    let v0 = Math.min(low, high), v1 = Math.max(low, high);
    if (!(v1 > v0)) { const pad = Math.max(Math.abs(v1), 1) * 0.2; v0 -= pad; v1 += pad; }
    else { const pad = (v1 - v0) * 0.14; v0 -= pad; v1 += pad; }
    const yOf = (v) => padTop + (1 - (v - v0) / (v1 - v0)) * pH;
    const xOf = (u) => padX + u * pW;
    const duty = clamp(Number(draft.duty) || 0, 0, 100) / 100;
    const cycles = 2;
    ctx2.lineWidth = 1.6;
    ctx2.strokeStyle = "#67e8f9";
    ctx2.beginPath();
    for (let c = 0; c < cycles; c += 1) {
      const a = c / cycles, b = (c + 1) / cycles;
      const hiEnd = a + (b - a) * duty;
      if (c === 0) ctx2.moveTo(xOf(a), yOf(low));
      ctx2.lineTo(xOf(a), yOf(low));
      if (duty > 0) {
        ctx2.lineTo(xOf(a), yOf(high));
        ctx2.lineTo(xOf(hiEnd), yOf(high));
      }
      if (duty < 1) {
        ctx2.lineTo(xOf(hiEnd), yOf(low));
      }
      ctx2.lineTo(xOf(b), yOf(low));
    }
    ctx2.stroke();
    ctx2.font = "8px \"SF Mono\", ui-monospace, Menlo, monospace";
    ctx2.fillStyle = "rgba(190,220,232,0.64)";
    ctx2.textAlign = "right";
    ctx2.fillText(`${formatPwmVoltage(high)} V`, W - 7, 10);
    ctx2.fillStyle = "rgba(160,185,198,0.60)";
    ctx2.fillText(`${formatPwmVoltage(low)} V`, W - 7, H - 5);
  }

  function renderPwmEditor(source) {
    const editor = $("#pwmEditor");
    if (!editor) return;
    const draft = ensurePwmDraft(source);
    editor.hidden = false;
    $("#probeRef").textContent = source.label || "PWM";
    $("#probeMeta").textContent = [source.ref, source.net ? `net ${source.net}` : "", "PULSE"].filter(Boolean).join(" · ");
    $("#pwmDuty").value = String(Math.round(draft.duty));
    $("#pwmDutyValue").textContent = `${Math.round(draft.duty)}%`;
    $("#pwmPeriod").textContent = fmtTime(draft.period);
    $("#pwmEdge").textContent = fmtTime(Math.max(draft.rise, draft.fall));
    $("#pwmApply").disabled = state.pwmBusy;
    $("#pwmReset").disabled = state.pwmBusy;
    renderPwmMeasures();
    setPwmStatus(state.pwmStatus.kind, state.pwmStatus.text);
    requestAnimationFrame(drawPwmPreview);
  }

  function invalidatePwmResult(message = "参数已修改 · 尚未重跑") {
    state.pwmRun = null;
    renderPwmMeasures();
    setPwmStatus("idle", message);
  }

  function renderPwmMeasures() {
    const el = $("#pwmMeasures");
    if (!el) return;
    const measures = state.pwmRun?.measures;
    if (!measures || typeof measures !== "object") {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    const preferred = Object.entries(measures)
      .filter(([key]) => /_avg$/i.test(key))
      .slice(0, 4);
    if (!preferred.length) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.textContent = "MEAS · " + preferred.map(([key, value]) => {
      const label = key.replace(/_avg$/i, "").toUpperCase();
      const number = Number(value);
      return `${label} ${Number.isFinite(number) ? Number(number.toPrecision(4)).toString() : value}`;
    }).join(" · ");
  }

  function clearPwmSelection() {
    // If the trace was already selected before the PWM card was opened, there
    // is no auto-trace marker. Resolve the source's own V(REF) so a second
    // click still removes the waveform the user sees.
    const source = state.selectedPwm ? pwmSourceByRef(state.selectedPwm) : null;
    const sourceTrace = source ? (pwmNetSignal(source)?.name || null) : null;
    const oldTrace = state.pwmAutoTrace || sourceTrace;
    state.selectedPwm = null;
    state.pwmAutoTrace = null;
    state.pwmDraft = null;
    state.pwmRun = null;
    state.pwmStatus = { kind: "idle", text: "本地仿真 · 按需启动" };
    if (oldTrace && state.selected.includes(oldTrace)) {
      deselectSignal(oldTrace);
      state.selectedDevice = latestActiveDevice();
    }
    renderSvg();
    renderDeviceSelection();
    renderSignalSelection();
    renderLegend();
    renderProbe();
    drawWave();
  }

  function selectPwmSource(ref, options = {}) {
    const source = pwmSourceByRef(ref);
    if (!source) return;
    // Clicking the already selected PWM block again clears the source card and
    // its auto-added trace, matching the device-toggle behaviour.
    if (!options.keep && state.selectedPwm === source.ref) {
      clearPwmSelection();
      return;
    }
    if (state.selectedPwm && state.selectedPwm !== source.ref) {
      clearPwmSelection();
    }
    state.selectedPwm = source.ref;
    state.selectedDevice = null;
    state.selectedNet = null;
    state.pwmAutoTrace = null;
    ensurePwmDraft(source);
    renderSvg();
    renderDeviceSelection();
    renderProbe();
    const sig = pwmNetSignal(source);
    if (sig) {
      if (!state.selected.includes(sig.name)) {
        if (addSignal(sig.name)) state.pwmAutoTrace = sig.name;
      } else {
        // The user may have selected V(Vpwm) manually before opening the
        // source card. Remember it as the PWM trace so toggling the block off
        // removes it too.
        state.pwmAutoTrace = sig.name;
        renderSignalSelection();
        renderLegend();
        drawWave();
      }
    } else {
      renderSignalSelection();
      renderLegend();
      drawWave();
    }
    if (window.innerWidth <= 900 && state.activePane !== "schematic") setPane("schematic");
    requestAnimationFrame(() => focusSelection("pwm", source.ref));
  }

  function applyPwmResult(source, data, draft) {
    const t = data?.waves?.t || [];
    if (!t.length || !data?.waves?.signals) throw new Error("LTspice 没有返回完整波形");
    const entry = sheetData.length ? sheetData[state.sheet] : null;
    const viewer = entry?.viewer || state.viewer;
    if (!viewer) throw new Error("页面数据尚未载入");
    const signals = Array.isArray(data.signals) ? data.signals : (viewer.signals || []);
    const previousView = state.waveView ? { ...state.waveView } : null;
    const newWave = { ...(entry?.waves || state.waves || {}), ...data.waves };
    const waveMeta = { ...(viewer.waveform || {}), ...(data.waveform || {}) };
    waveMeta.file = viewer.waveform?.file || waveMeta.file || "waveforms.json";
    const oldPwmList = Array.isArray(viewer.pwm) ? viewer.pwm : [];
    const pwmList = Array.isArray(data.pwm)
      ? data.pwm.map((item) => {
        const previous = oldPwmList.find((old) => old.ref === item.ref);
        return previous?.bridge ? { ...item, bridge: previous.bridge } : item;
      })
      : oldPwmList;
    if (entry) {
      entry.waves = newWave;
      entry.viewer.signals = signals;
      entry.viewer.waveform = waveMeta;
      if (data.pwm) entry.viewer.pwm = pwmList;
    }
    if (state.viewer === viewer) {
      state.viewer.signals = signals;
      state.viewer.waveform = waveMeta;
      if (data.pwm) state.viewer.pwm = pwmList;
      state.waves = newWave;
      state.signals = new Map(signals.map((s) => [s.name, s]));
      state.selected = state.selected.filter((name) =>
        state.signals.has(name) && newWave.signals?.[name]?.length);
      state.traceOwners = new Map([...state.traceOwners].filter(([name]) => state.signals.has(name)));
      const d = state.devices.get(source.ref);
      if (d && data.source_value) d.value = data.source_value;
      const updated = pwmList.find((p) => p.ref === source.ref);
      if (updated) {
        state.pwmDraft = {
          ...draft, ref: source.ref, dirty: false,
          high: Number(updated.pulse?.high ?? draft.high),
          low: Number(updated.pulse?.low ?? draft.low),
          duty: updated.pulse ? clamp(Number(updated.pulse.width) / Number(updated.pulse.period) * 100, 0, 100) : draft.duty,
          period: Number(updated.pulse?.period ?? draft.period),
          rise: Number(updated.pulse?.rise ?? draft.rise),
          fall: Number(updated.pulse?.fall ?? draft.fall),
        };
      }
      const b = waveBounds();
      if (previousView) setWaveView(previousView.t0, previousView.t1);
      else setWaveView(b.t0, b.t1);
      state.cursor = null;
      $("#cursorTip").hidden = true;
      $("#wavePoints").textContent = `${newWave.points || t.length} pts`;
      $("#statusCounts").textContent = `${viewer.devices?.length || 0} devices · ${viewer.nets?.length || 0} nets · ${signals.length} signals`;
      renderAll();
    }
    state.pwmRun = {
      at: Date.now(), elapsed_s: data.elapsed_s, points: newWave.points || t.length,
      signals: signals.length, measures: data.measures || null,
    };
    const elapsed = Number.isFinite(+data.elapsed_s) ? `${(+data.elapsed_s).toFixed(1)} s` : "完成";
    setPwmStatus("ok", `已重跑 · ${elapsed} · ${signals.length} signals · 结果已驻留本页`);
    toast(`PWM 已应用：${Math.round(draft.duty)}% · ${fmtTime(draft.period)} 周期`);
    renderProbe();
  }

  async function runPwmSource() {
    const source = state.selectedPwm ? pwmSourceByRef(state.selectedPwm) : null;
    const draft = source ? ensurePwmDraft(source) : null;
    if (!source || !draft || state.pwmBusy) return;
    const bridge = pwmBridgeFor(source);
    if (!bridge.token) {
      setPwmStatus("error", "这个页面没有配置本地仿真服务");
      return;
    }
    state.pwmBusy = true;
    renderPwmEditor(source);
    setPwmStatus("run", "正在请求本地 LTspice…");
    const started = performance.now();
    const tick = setInterval(() => {
      if (state.pwmBusy) setPwmStatus("run", `LTspice 正在重跑整张 sheet · ${Math.round((performance.now() - started) / 1000)} s`);
    }, 1000);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 240000);
    let ok = false;
    try {
      const resp = await fetch(bridge.url, {
        method: "POST",
        mode: "cors",
        cache: "no-store",
        headers: { "Content-Type": "text/plain;charset=UTF-8" },
        body: JSON.stringify({
          token: bridge.token,
          source: source.ref,
          duty: Number(draft.duty),
        }),
        signal: controller.signal,
      });
      let json = null;
      try { json = await resp.json(); } catch (_) {}
      if (!resp.ok || !json || json.ok === false) {
        throw new Error(json?.error || `本地服务 HTTP ${resp.status}`);
      }
      const count = Array.isArray(json.signals) ? json.signals.length : 0;
      setPwmStatus("run", "仿真完成，正在载入全部 " + (count ? count + " 条" : "") + "信号…");
      applyPwmResult(source, json, draft);
      ok = true;
    } catch (err) {
      const message = err?.name === "AbortError"
        ? "本地仿真超时（240 s）"
        : String(err?.message || err || "本地服务未响应");
      setPwmStatus("error", `未完成：${message}`);
      toast(`PWM 重跑失败：${message}`, 4200);
    } finally {
      clearInterval(tick);
      clearTimeout(timer);
      state.pwmBusy = false;
      const current = state.selectedPwm ? pwmSourceByRef(state.selectedPwm) : null;
      if (current) {
        $("#pwmApply").disabled = false;
        $("#pwmReset").disabled = false;
        if (!ok && state.pwmStatus.kind === "run") setPwmStatus("error", "本地仿真未完成");
        drawPwmPreview();
      }
    }
  }

  function renderProbePager() {
    const pager = $("#probePager");
    const card = $("#probeCard");
    if (!pager) return;
    pager.innerHTML = "";
    const order = activeDevicesInOrder();
    if (!state.selectedDevice || order.length < 2) {
      pager.hidden = true;
      card.classList.remove("is-paged");
      return;
    }
    pager.hidden = false;
    card.classList.add("is-paged");
    for (const ref of order) {
      const dot = document.createElement("button");
      const active = ref === state.selectedDevice;
      dot.type = "button";
      dot.className = `probe-dot${active ? " is-on" : ""}`;
      dot.dataset.device = ref;
      dot.setAttribute("role", "tab");
      dot.setAttribute("aria-selected", String(active));
      dot.setAttribute("aria-label", `查看 ${ref}`);
      dot.title = ref;
      pager.appendChild(dot);
    }
  }

  function renderProbe() {
    const card = $("#probeCard");
    const pager = $("#probePager");
    const editor = $("#pwmEditor");
    const eyebrow = card?.querySelector(".probe-head .eyebrow");
    if (pager) {
      pager.hidden = true;
      pager.innerHTML = "";
    }
    card.classList.remove("is-paged");
    const pwmSource = state.selectedPwm ? pwmSourceByRef(state.selectedPwm) : null;
    card.classList.toggle("is-pwm", Boolean(pwmSource));
    if (eyebrow) eyebrow.textContent = pwmSource ? "PWM SOURCE" : "INSPECT";
    if (pwmSource) {
      card.hidden = false;
      if (editor) editor.hidden = false;
      renderPwmEditor(pwmSource);
      return;
    }
    if (editor) editor.hidden = true;
    if (!state.selectedDevice && !state.selectedNet) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    const pinsWrap = $("#probePins");
    const sigWrap = $("#probeSignals");
    pinsWrap.innerHTML = "";
    sigWrap.innerHTML = "";

    if (state.selectedDevice) {
      const d = state.devices.get(state.selectedDevice);
      $("#probeRef").textContent = d.ref;
      $("#probeMeta").textContent = [d.value, d.symbol, d.kind].filter(Boolean).join(" · ");
      const pins = d.pins || [];
      pinsWrap.innerHTML = pins.slice(0, 10).map((p) =>
        `<span class="probe-pin">${esc(p.name)}${p.net ? " → " + esc(p.net) : ""}</span>`).join("");
      const candidates = deviceSignals(d.ref);
      if (!candidates.length) {
        sigWrap.innerHTML = `<span class="probe-no-data">没有存这个器件的波形。可在 .save 里加入 I(${esc(d.ref)}) 后重跑。</span>`;
      } else {
        for (const s of candidates) {
          const b = document.createElement("button");
          b.type = "button";
          const on = state.selected.includes(s.name);
          b.className = `probe-signal${on ? " is-on" : ""}`;
          b.dataset.signal = s.name;
          b.setAttribute("aria-pressed", String(on));
          b.style.setProperty("--trace-color", s.color || "");
          b.textContent = s.name;
          sigWrap.appendChild(b);
        }
      }
    } else {
      const net = state.selectedNet;
      const n = (state.viewer.nets || []).find((x) => x.name.toLowerCase() === String(net).toLowerCase());
      $("#probeRef").textContent = net;
      $("#probeMeta").textContent = `网络 · ${n?.count || 0} 引脚`;
      pinsWrap.innerHTML = (n?.pins || []).slice(0, 10).map((p) =>
        `<span class="probe-pin">${esc(p.ref)} · ${esc(p.pin)}</span>`).join("");
      const sig = (state.viewer.signals || []).find((s) =>
        s.kind === "voltage" && (String(s.subject || "").toLowerCase() === String(net).toLowerCase() ||
          String(s.net || "").toLowerCase() === String(net).toLowerCase()));
      if (sig) {
        const b = document.createElement("button");
        b.type = "button";
        const on = state.selected.includes(sig.name);
        b.className = `probe-signal${on ? " is-on" : ""}`;
        b.dataset.signal = sig.name;
        b.setAttribute("aria-pressed", String(on));
        b.style.setProperty("--trace-color", sig.color || "");
        b.textContent = sig.name;
        sigWrap.appendChild(b);
      } else {
        sigWrap.innerHTML = `<span class="probe-no-data">raw 里没有 V(${esc(net)}) 向量。</span>`;
      }
    }
    if (state.selectedDevice) renderProbePager();
  }

  // ------------------------------------------------------------------ signal selection
  function updateSignalDot(name) {
    const sig = state.signals.get(name);
    if (!sig) return;
    for (const row of $$(".signal-row")) {
      if (row.dataset.signal !== name) continue;
      const dot = row.querySelector(".signal-dot");
      if (dot) {
        dot.style.background = sig.color;
        dot.style.color = sig.color;
      }
    }
  }

  function allocateTraceColor(name) {
    const sig = state.signals.get(name);
    if (!sig) return;
    const family = sig.kind === "current" ? TRACE_COLORS.current : TRACE_COLORS.voltage;
    const used = new Set(state.selected
      .map((n) => state.signals.get(n)?.color)
      .filter(Boolean));
    if (family.includes(sig.color) && !used.has(sig.color)) return;
    const free = family.find((color) => !used.has(color));
    sig.color = free || sig.color || family[0];
    updateSignalDot(name);
  }

  function addSignal(name, ownerRef = null) {
    if (!state.signals.has(name)) return false;
    if (!state.waves?.signals?.[name]?.length) {
      toast(`raw 里没有 ${name} 的采样；这个向量可能没保存。`);
      return false;
    }
    if (!state.selected.includes(name)) {
      if (state.selected.length >= MAX_SIGNALS) {
        toast(`最多同时显示 ${MAX_SIGNALS} 条曲线，先移除一条。`);
        return false;
      }
      allocateTraceColor(name);
      state.selected.push(name);
    }
    const sig = state.signals.get(name);
    const requested = ownerRef || sig?.ref || null;
    const ownerDevice = requested ? state.devices.get(requested) : null;
    const owner = ownerDevice && !ownerDevice.sim_only ? requested : null;
    if (owner) {
      state.traceOwners.set(name, owner);
      rememberDevice(owner);
    }
    state.cursor = null;
    renderSignalSelection();
    renderDeviceSelection();
    renderLegend();
    renderSvg();
    renderProbe();
    drawWave();
    return true;
  }

  function deselectSignal(name) {
    const i = state.selected.indexOf(name);
    if (i < 0) return false;
    state.selected.splice(i, 1);
    state.traceOwners.delete(name);
    state.cursor = null;
    return true;
  }

  function syncInspectorAfterRemoval(hadDevice, hadNet) {
    if (hadDevice && !deviceHasWave(hadDevice)) {
      forgetDevice(hadDevice);
      state.selectedNet = null;
      state.selectedDevice = latestActiveDevice();
    } else if (!hadDevice && hadNet && !netHasWave(hadNet)) {
      state.selectedNet = null;
    }
  }

  function toggleSignal(name, ownerRef = null) {
    const i = state.selected.indexOf(name);
    if (i >= 0) {
      const hadDevice = state.selectedDevice;
      const hadNet = state.selectedNet;
      deselectSignal(name);
      syncInspectorAfterRemoval(hadDevice, hadNet);
      renderSignalSelection();
      renderDeviceSelection();
      renderLegend();
      renderSvg();
      renderProbe();
      drawWave();
    } else {
      addSignal(name, ownerRef);
    }
  }

  function renderLegend() {
    const legend = $("#legend");
    legend.innerHTML = "";
    for (const name of state.selected) {
      const s = state.signals.get(name);
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "legend-chip";
      chip.dataset.signal = name;
      chip.innerHTML = `<span class="chip-dot" style="background:${esc(s?.color || "#67e8f9")}"></span>
        <span>${esc(name)}</span><span class="chip-x">×</span>`;
      chip.title = `移除 ${name}`;
      legend.appendChild(chip);
    }
  }

  function toast(message) {
    const node = $("#toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => { node.hidden = true; }, 3200);
  }

  // ------------------------------------------------------------------ waveform
  function resizeWave() {
    const rect = waveStage.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const width = Math.round(rect.width * dpr);
    const height = Math.round(rect.height * dpr);
    // Assigning canvas.width/height reallocates the backing store even when the
    // numbers are unchanged. drawWave runs on every wheel frame, so doing that
    // unconditionally made continuous zoom stutter. Resize only when the CSS
    // box or DPR really changed.
    if (width === canvas.width && height === canvas.height && dpr === canvasDpr) return;
    canvasDpr = dpr;
    canvas.width = width;
    canvas.height = height;
    canvas.style.width = `${rect.width}px`;
    canvas.style.height = `${rect.height}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function nearestIndex(times, t) {
    let lo = 0, hi = times.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (times[mid] < t) lo = mid + 1; else hi = mid;
    }
    if (lo > 0 && Math.abs(times[lo - 1] - t) < Math.abs(times[lo] - t)) return lo - 1;
    return lo;
  }

  function lowerBound(times, value) {
    let lo = 0, hi = times.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (times[mid] < value) lo = mid + 1; else hi = mid;
    }
    return lo;
  }

  function waveBounds() {
    const t = state.waves?.t || [];
    if (!t.length) return { t0: 0, t1: 1 };
    return { t0: t[0], t1: t[t.length - 1] };
  }

  function setWaveView(t0, t1) {
    const b = waveBounds();
    const full = b.t1 - b.t0;
    if (!(full > 0)) {
      state.waveView = { t0: b.t0, t1: b.t0 + 1 };
      return;
    }
    let span = Number.isFinite(t1 - t0) ? t1 - t0 : full;
    if (!(span > 0) || span >= full * 0.999999) {
      state.waveView = { t0: b.t0, t1: b.t1 };
      return;
    }
    span = Math.max(span, full * 1e-9);
    let start = Number.isFinite(t0) ? t0 : b.t0;
    start = clamp(start, b.t0, b.t1 - span);
    state.waveView = { t0: start, t1: start + span };
  }

  function drawWave() {
    if (!canvas || !ctx) return;
    resizeWave();
    const W = canvas.clientWidth || waveStage.clientWidth || 300;
    const H = canvas.clientHeight || waveStage.clientHeight || 220;
    if (W < 2 || H < 2) return;
    ctx.clearRect(0, 0, W, H);

    const times = state.waves?.t || [];
    const selectedData = state.selected
      .map((name) => ({ name, color: state.signals.get(name)?.color || "#67e8f9",
        values: state.waves?.signals?.[name] }))
      .filter((s) => s.values && s.values.length);
    if (!times.length || !selectedData.length) {
      $("#legend").innerHTML = "";
      renderLegend();
      $("#waveRange").textContent = "—";
      $("#waveWindow").textContent = "—";
      return;
    }

    const t0 = state.waveView.t0;
    const t1 = state.waveView.t1;
    const i0 = lowerBound(times, t0);
    const i1 = lowerBound(times, t1);

    // LTspice-style axes: voltages on the left, currents on the right. When a
    // plot only holds one kind, it takes the left axis alone.
    const unitOf = (s) => {
      const meta = state.signals.get(s.name);
      if (meta && (meta.unit === "V" || meta.unit === "A" || meta.unit === "W")) return meta.unit;
      if (meta && meta.kind === "voltage") return "V";
      if (meta && meta.kind === "current") return "A";
      const n = String(s.name || "").toUpperCase();
      if (n.startsWith("V(")) return "V";
      if (/^I[A-Z]?\(/.test(n)) return "A";
      return "";
    };
    const rangeOf = (traces) => {
      let lo = Infinity, hi = -Infinity;
      for (const s of traces) {
        for (let i = Math.max(0, i0); i < Math.min(s.values.length, i1 + 1); i += 1) {
          const y = s.values[i];
          if (!Number.isFinite(y)) continue;
          if (y < lo) lo = y;
          if (y > hi) hi = y;
        }
      }
      if (!Number.isFinite(lo) || !Number.isFinite(hi)) return { lo: 0, hi: 1 };
      if (hi - lo < 1e-12) { const pad = Math.max(Math.abs(hi), 1) * 0.05; lo -= pad; hi += pad; }
      else { const pad = (hi - lo) * 0.03; lo -= pad; hi += pad; }
      return { lo, hi };
    };

    const volts = selectedData.filter((s) => unitOf(s) === "V");
    const amps = selectedData.filter((s) => unitOf(s) === "A");
    const rest = selectedData.filter((s) => !["V", "A"].includes(unitOf(s)));
    let leftTraces = selectedData;
    let rightTraces = null;
    let leftUnit = "";
    if (volts.length && amps.length) {
      leftTraces = volts.concat(rest);
      rightTraces = amps;
      leftUnit = "V";
    } else if (amps.length) {
      leftTraces = amps.concat(rest);
      leftUnit = "A";
    } else if (volts.length) {
      leftTraces = volts.concat(rest);
      leftUnit = "V";
    }
    const left = { ...rangeOf(leftTraces), unit: leftUnit };
    const right = rightTraces && rightTraces.length
      ? { ...rangeOf(rightTraces), unit: "A" } : null;

    // Axis numbers follow LTspice: never more than 4 digits after the decimal
    // point, trimmed, with an engineering prefix so small values stay legible.
    const fmtAxis = (v, unit, zeroPrefix = "") => {
      if (!Number.isFinite(v)) return "—";
      if (Math.abs(v) < 1e-15) return `0${zeroPrefix}${unit || ""}`;
      const a = Math.abs(v);
      const exp = a >= 1e9 ? 9 : a >= 1e6 ? 6 : a >= 1e3 ? 3 : a >= 1 ? 0
        : a >= 1e-3 ? -3 : a >= 1e-6 ? -6 : a >= 1e-9 ? -9 : -12;
      let text = trimFixed((v / (10 ** exp)).toFixed(4));
      if (Number(text) === 0) text = "0";
      return `${text}${SI_PREFIX[exp] || ""}${unit || ""}`;
    };
    const ticksOf = (axis, target = 8) => {
      const span = axis.hi - axis.lo;
      if (!(span > 0)) return [axis.lo];
      const raw = span / target;
      const exp = Math.floor(Math.log10(raw));
      const base = 10 ** exp;
      const f = raw / base;
      const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * base;
      const ticks = [];
      const k0 = Math.ceil(axis.lo / step - 1e-9);
      const k1 = Math.floor(axis.hi / step + 1e-9);
      for (let k = k0; k <= k1 && ticks.length < 12; k += 1) ticks.push(k === 0 ? 0 : k * step);
      return ticks;
    };

    ctx.font = "10px \"SF Mono\", ui-monospace, Menlo, monospace";
    const leftTicks = ticksOf(left);
    const rightTicks = right ? ticksOf(right) : [];
    const prefixOf = (ticks) => {
      const m = Math.max(0, ...ticks.map((v) => Math.abs(v)));
      if (!(m > 0)) return "";
      const e = m >= 1e9 ? 9 : m >= 1e6 ? 6 : m >= 1e3 ? 3 : m >= 1 ? 0
        : m >= 1e-3 ? -3 : m >= 1e-6 ? -6 : m >= 1e-9 ? -9 : -12;
      return SI_PREFIX[e] || "";
    };
    const leftPrefix = prefixOf(leftTicks);
    const rightPrefix = prefixOf(rightTicks);
    const leftLabels = leftTicks.map((v) => fmtAxis(v, left.unit, leftPrefix));
    const rightLabels = rightTicks.map((v) => fmtAxis(v, right.unit, rightPrefix));
    const widest = (labels) => labels.reduce((m, t) => Math.max(m, ctx.measureText(t).width), 0);
    const plot = {
      left: Math.max(46, Math.ceil(widest(leftLabels)) + 16),
      right: Math.max(15, right ? Math.ceil(widest(rightLabels)) + 16 : 15),
      top: 10,
      bottom: 25,
    };
    if (plot.left + plot.right > W - 24) plot.left = Math.max(38, Math.min(plot.left, W - plot.right - 24));
    const pW = Math.max(20, W - plot.left - plot.right);
    const pH = Math.max(20, H - plot.top - plot.bottom);

    const xOf = (t) => plot.left + ((t - t0) / Math.max(1e-30, t1 - t0)) * pW;
    const yOfAxis = (axis, v) => plot.top + (1 - (v - axis.lo) / Math.max(1e-30, axis.hi - axis.lo)) * pH;
    const yOfLeft = (v) => yOfAxis(left, v);
    const yOfRight = right ? (v) => yOfAxis(right, v) : null;
    const axisOf = new Map();
    leftTraces.forEach((s) => axisOf.set(s.name, "left"));
    if (right) rightTraces.forEach((s) => axisOf.set(s.name, "right"));
    const yOfTrace = (s) => (axisOf.get(s.name) === "right" ? yOfRight : yOfLeft);
    state.waveGeom = { plot, pW, pH, t0, t1, lo: left.lo, hi: left.hi, xOf, yOf: yOfLeft, left, right };

    // background / border
    ctx.fillStyle = "#0d1520";
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = "rgba(87, 116, 140, 0.22)";
    ctx.lineWidth = 1;
    ctx.strokeRect(plot.left, plot.top, pW, pH);
    ctx.font = "10px \"SF Mono\", ui-monospace, Menlo, monospace";

    // left axis + horizontal grid
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i < leftTicks.length; i += 1) {
      const y = yOfLeft(leftTicks[i]);
      ctx.strokeStyle = "rgba(96, 126, 151, 0.12)";
      ctx.beginPath(); ctx.moveTo(plot.left, y); ctx.lineTo(plot.left + pW, y); ctx.stroke();
      ctx.fillStyle = "#9aacc0";
      ctx.fillText(leftLabels[i], plot.left - 8, Math.round(y));
    }

    // right axis: tick marks on the border, labels outside so they never sit
    // on top of the traces.
    if (right) {
      ctx.textAlign = "left";
      for (let i = 0; i < rightTicks.length; i += 1) {
        const y = yOfRight(rightTicks[i]);
        ctx.strokeStyle = "rgba(96, 126, 151, 0.35)";
        ctx.beginPath(); ctx.moveTo(plot.left + pW, y); ctx.lineTo(plot.left + pW + 5, y); ctx.stroke();
        ctx.fillStyle = "#9aacc0";
        ctx.fillText(rightLabels[i], plot.left + pW + 9, Math.round(y));
      }
      ctx.textAlign = "right";
    }

    if (left.lo < 0 && left.hi > 0) {
      ctx.strokeStyle = "rgba(255, 159, 67, 0.18)";
      ctx.beginPath(); ctx.moveTo(plot.left, yOfLeft(0)); ctx.lineTo(plot.left + pW, yOfLeft(0)); ctx.stroke();
    }
    if (right && right.lo < 0 && right.hi > 0) {
      ctx.strokeStyle = "rgba(255, 159, 67, 0.12)";
      ctx.beginPath(); ctx.moveTo(plot.left, yOfRight(0)); ctx.lineTo(plot.left + pW, yOfRight(0)); ctx.stroke();
    }

    // time axis; clamp the end labels so they never leave the canvas
    ctx.textAlign = "center";
    ctx.textBaseline = "alphabetic";
    for (let i = 0; i <= 6; i += 1) {
      const x = plot.left + pW * i / 6;
      const value = t0 + (t1 - t0) * i / 6;
      const label = fmtTime(value);
      const tw = ctx.measureText(label).width;
      ctx.strokeStyle = "rgba(96, 126, 151, 0.12)";
      ctx.beginPath(); ctx.moveTo(x, plot.top); ctx.lineTo(x, plot.top + pH); ctx.stroke();
      ctx.fillStyle = "#9aacc0";
      ctx.fillText(label, Math.round(clamp(x, 4 + tw / 2, W - 4 - tw / 2)), H - 9);
    }

    ctx.save();
    ctx.beginPath();
    ctx.rect(plot.left, plot.top, pW, pH);
    ctx.clip();
    for (const s of selectedData) {
      ctx.beginPath();
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 1.65;
      const yOf = yOfTrace(s);
      // Connect the actual samples in time order. The old digital-trace
      // shortcut snapped every transition to a vertical edge at the midpoint
      // between samples, which made an analog current look like a 1-bit step.
      let started = false;
      for (let i = Math.max(0, i0 - 1); i < Math.min(s.values.length, i1 + 2); i += 1) {
        const t = times[i];
        const v = s.values[i];
        if (!Number.isFinite(v)) { started = false; continue; }
        const x = xOf(t);
        const y = yOf(v);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
    ctx.restore();

    // cursor
    if (state.cursor && Number.isFinite(state.cursor.time)) {
      const x = xOf(state.cursor.time);
      if (x >= plot.left && x <= plot.left + pW) {
        ctx.strokeStyle = "rgba(255, 255, 255, 0.36)";
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(x, plot.top); ctx.lineTo(x, plot.top + pH); ctx.stroke();
        for (const s of selectedData) {
          const i = nearestIndex(times, state.cursor.time);
          const v = s.values[i];
          if (!Number.isFinite(v)) continue;
          ctx.fillStyle = s.color;
          ctx.beginPath(); ctx.arc(x, yOfTrace(s)(v), 3, 0, Math.PI * 2); ctx.fill();
        }
      }
    }

    $("#waveRange").textContent = `${fmtTime(t0)} — ${fmtTime(t1)}`;
    $("#waveWindow").textContent = `${fmtTime(t0)} → ${fmtTime(t1)}`;
  }

  function wavePointerMove(e) {
    if (!state.waveGeom || state.waveDrag) return;
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    const g = state.waveGeom;
    if (x < g.plot.left || x > g.plot.left + g.pW || y < g.plot.top - 6 || y > g.plot.top + g.pH + 6) {
      state.cursor = null;
      $("#cursorTip").hidden = true;
      drawWave();
      return;
    }
    const rawT = g.t0 + (x - g.plot.left) / g.pW * (g.t1 - g.t0);
    const bounds = waveBounds();
    if (rawT < bounds.t0 || rawT > bounds.t1) {
      state.cursor = null;
      $("#cursorTip").hidden = true;
      drawWave();
      return;
    }
    const t = clamp(rawT, bounds.t0, bounds.t1);
    // Snap the cursor to the nearest stored sample. Otherwise the vertical
    // line follows the mouse while the marker uses the nearest sample's y,
    // leaving the dot visibly off the rendered polyline on steep edges.
    const idx = nearestIndex(state.waves.t, t);
    const tSnap = state.waves.t[idx];
    const xSnap = g.xOf(tSnap);
    state.cursor = { time: tSnap, x: xSnap, y };
    drawWave();
    let text = `t = ${fmtTime(tSnap)}`;
    for (const name of state.selected) {
      const arr = state.waves.signals[name];
      if (arr) text += `\n${name} = ${fmtUnitValue(arr[idx], state.signals.get(name)?.unit || "")}`;
    }
    const tip = $("#cursorTip");
    tip.textContent = text;
    tip.hidden = false;
    const left = clamp(xSnap + 12, 8, Math.max(8, canvas.clientWidth - 165));
    const top = clamp(y - 35, 8, Math.max(8, canvas.clientHeight - 70));
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  let waveWheelRaf = 0;
  function waveWheel(e) {
    e.preventDefault();
    e.stopPropagation();
    if (!state.waveView || !state.waveGeom) return;
    // Normalise line/page wheels, but keep trackpad deltas continuous.  A
    // single fixed step per event made a mouse wheel feel laggy; applying the
    // old 0.84x to every trackpad inertia event collapsed the view.  Scale by
    // the actual delta, with no gesture-wide cap: the wheel must keep zooming
    // for as long as the user scrolls.  minSpan below is the only hard stop.
    const unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? canvas.clientHeight : 1);
    const delta = e.deltaY * unit;
    if (Math.abs(delta) < 0.5) return;
    const factor = clamp(Math.exp(delta * 0.0016), 0.86, 1.16);
    const rect = canvas.getBoundingClientRect();
    const g = state.waveGeom;
    const px = clamp((e.clientX - rect.left - g.plot.left) / g.pW, 0, 1);
    const span = state.waveView.t1 - state.waveView.t0;
    const b = waveBounds();
    const full = Math.max(1e-12, b.t1 - b.t0);
    // Never zoom tighter than a handful of stored samples. Otherwise the
    // window can contain a single point and canvas draws nothing at all.
    const times = state.waves && state.waves.t;
    const sampleDt = times && times.length > 1
      ? (times[times.length - 1] - times[0]) / (times.length - 1) : 0;
    const minSpan = Math.min(full, Math.max(sampleDt * 6, full * 1e-9));
    const next = clamp(span * factor, minSpan, full);
    const tAt = state.waveView.t0 + px * span;
    setWaveView(tAt - px * next, tAt + (1 - px) * next);
    state.cursor = null;
    $("#cursorTip").hidden = true;
    // Coalesce high-frequency wheel events into one canvas draw per frame.
    if (!waveWheelRaf) {
      waveWheelRaf = requestAnimationFrame(() => {
        waveWheelRaf = 0;
        drawWave();
      });
    }
  }

  function wavePointerDown(e) {
    if (e.button !== 0 || !state.waveGeom) return;
    state.waveDrag = { x: e.clientX, y: e.clientY, t0: state.waveView.t0, t1: state.waveView.t1, moved: false };
    canvas.setPointerCapture?.(e.pointerId);
  }

  function wavePointerUp(e) {
    if (!state.waveDrag) return;
    canvas.releasePointerCapture?.(e.pointerId);
    state.waveDrag = null;
  }

  function clearSearchAndShowAll(showDevices = false) {
    const input = $("#searchInput");
    if (input.value) input.value = "";
    syncSearchClear();
    if (showDevices) setSide("devices");
    applyFilter("");
  }

  function syncSearchClear() {
    const input = $("#searchInput");
    const clear = $("#searchClear");
    if (clear) clear.hidden = !input.value.length;
  }

  // ------------------------------------------------------------------ interactions
  function bindEvents() {
    $$(".tab").forEach((b) => b.addEventListener("click", () => setPane(b.dataset.pane)));
    $$(".side-tab").forEach((b) => b.addEventListener("click", () => setSide(b.dataset.side)));

    $("#deviceList").addEventListener("click", (e) => {
      const row = e.target.closest("[data-ref]");
      if (row) selectDevice(row.dataset.ref);
    });
    $("#signalList").addEventListener("click", (e) => {
      const row = e.target.closest("[data-signal]");
      if (row) toggleSignal(row.dataset.signal);
    });
    $("#legend").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-signal]");
      if (chip) toggleSignal(chip.dataset.signal);
    });
    $("#probeSignals").addEventListener("click", (e) => {
      const b = e.target.closest("[data-signal]");
      if (b) toggleSignal(b.dataset.signal, state.selectedDevice);
    });
    $("#probePager").addEventListener("click", (e) => {
      const dot = e.target.closest("[data-device]");
      if (dot) focusDeviceInspector(dot.dataset.device);
    });

    const pwmDuty = $("#pwmDuty");
    if (pwmDuty) {
      pwmDuty.addEventListener("input", () => {
        if (state.pwmBusy || !state.pwmDraft) return;
        const v = clamp(Number(pwmDuty.value) || 0, 0, 100);
        state.pwmDraft.duty = v;
        state.pwmDraft.dirty = true;
        $("#pwmDutyValue").textContent = `${Math.round(v)}%`;
        invalidatePwmResult();
        drawPwmPreview();
      });
    }
    $("#pwmReset")?.addEventListener("click", () => {
      if (state.pwmBusy || !state.pwmDraft?.baseline) return;
      const b = state.pwmDraft.baseline;
      state.pwmDraft.high = b.high;
      state.pwmDraft.low = b.low;
      state.pwmDraft.duty = b.duty;
      state.pwmDraft.dirty = true;
      $("#pwmDuty").value = String(Math.round(b.duty));
      $("#pwmDutyValue").textContent = `${Math.round(b.duty)}%`;
      invalidatePwmResult("已恢复默认 · 尚未重跑");
      drawPwmPreview();
    });
    $("#pwmApply")?.addEventListener("click", () => { runPwmSource(); });

    const probeCardEl = $("#probeCard");
    let probeDrag = null;
    const onProbeWheel = (e) => {
      const order = activeDevicesInOrder();
      if (!state.selectedDevice || order.length < 2) return;
      const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
      if (Math.abs(delta) < 4) return;
      e.preventDefault();
      const now = performance.now();
      if (now - state.probeWheelAt < 380) return;
      state.probeWheelAt = now;
      cycleProbeDevice(delta > 0 ? 1 : -1);
    };
    probeCardEl.addEventListener("wheel", onProbeWheel, { passive: false });
    // The pager dots live at the bottom of the rail; make the whole INSPECT
    // slot wheel-sensitive so hovering that row (or the padding around the
    // dots) cycles parts instead of doing nothing.
    const probeSlotEl = $("#probeSlot");
    if (probeSlotEl && probeSlotEl !== probeCardEl) {
      probeSlotEl.addEventListener("wheel", onProbeWheel, { passive: false });
    }

    probeCardEl.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || e.target.closest("button")) return;
      if (!state.selectedDevice || activeDevicesInOrder().length < 2) return;
      probeDrag = { x: e.clientX, y: e.clientY, id: e.pointerId };
      try { probeCardEl.setPointerCapture?.(e.pointerId); } catch (_) {}
    });
    probeCardEl.addEventListener("pointermove", (e) => {
      if (!probeDrag || e.pointerId !== probeDrag.id) return;
      const dx = e.clientX - probeDrag.x;
      const dy = e.clientY - probeDrag.y;
      if (Math.abs(dx) < 44 || Math.abs(dx) < Math.abs(dy) * 1.4) return;
      const drag = probeDrag;
      probeDrag = null;
      try { probeCardEl.releasePointerCapture?.(drag.id); } catch (_) {}
      cycleProbeDevice(dx < 0 ? 1 : -1);
    });
    const endProbeDrag = (e) => {
      if (!probeDrag) return;
      try { probeCardEl.releasePointerCapture?.(probeDrag.id); } catch (_) {}
      probeDrag = null;
    };
    probeCardEl.addEventListener("pointerup", endProbeDrag);
    probeCardEl.addEventListener("pointercancel", endProbeDrag);

    const sheetPager = $("#sheetPager");
    if (sheetPager) {
      sheetPager.addEventListener("click", (e) => {
        const dot = e.target.closest("[data-sheet]");
        if (dot) requestSheetSwitch(Number(dot.dataset.sheet));
      });
      // Listen on the whole title row, not only the tiny dot strip: hovering
      // beside the dots should still switch sheets.
      const sheetWheelHost = sheetPager.parentElement || sheetPager;
      sheetWheelHost.addEventListener("wheel", (e) => {
        if (sheetData.length < 2) return;
        e.preventDefault();
        // Trackpad inertia is not a deliberate step: drop it so the pager
        // cannot drift past the sheet the user meant.
        if (e.momentumPhase) return;
        const modeScale = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? window.innerHeight : 1);
        const delta = (Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY) * modeScale;
        const mag = Math.abs(delta);
        if (mag < 4) return;
        const now = performance.now();
        const dir = delta > 0 ? 1 : -1;
        if (now - sheetWheelSeen > SHEET_WHEEL_GAP || dir !== sheetWheelDir) {
          sheetWheelPeak = 0;
          sheetWheelSmall = 0;
          sheetWheelStepped = false;
          sheetWheelTail = false;
          sheetWheelDir = dir;
        }
        sheetWheelSeen = now;
        sheetWheelPeak = Math.max(sheetWheelPeak, mag);
        if (sheetWheelTail) return;
        // Chromium has no momentumPhase, so recognise the fading tail by its
        // magnitude: after a real step, three shrinking events mean the finger
        // is off, not that the user still wants more sheets.
        if (sheetWheelStepped && mag < sheetWheelPeak * SHEET_WHEEL_TAIL_RATIO) {
          sheetWheelSmall += 1;
          if (sheetWheelSmall >= 3) { sheetWheelTail = true; return; }
        } else {
          sheetWheelSmall = 0;
        }
        if (now < sheetSwitchUntil) return;
        // Fixed cooldown, like the probe pager: events inside the window are
        // dropped rather than queued, so a flick advances exactly one sheet and
        // a continuing scroll advances one sheet per window (no long dead lock).
        if (now - sheetWheelAt < SHEET_WHEEL_COOLDOWN) return;
        sheetWheelAt = now;
        sheetWheelStepped = true;
        requestSheetSwitch((state.sheet + dir + sheetData.length) % sheetData.length);
      }, { passive: false });
    }

    $("#searchInput").addEventListener("input", (e) => {
      syncSearchClear();
      applyFilter(e.target.value);
    });
    $("#searchInput").addEventListener("search", syncSearchClear);
    $("#searchClear")?.addEventListener("click", () => {
      const input = $("#searchInput");
      input.value = "";
      syncSearchClear();
      applyFilter("");
      input.focus();
    });
    $("#searchInput").addEventListener("keydown", (e) => {
      if (e.key === "Escape" && e.target.value) {
        e.preventDefault();
        const input = e.target;
        input.value = "";
        syncSearchClear();
        applyFilter("");
        return;
      }
      if (e.key !== "Enter") return;
      e.preventDefault();
      const query = e.target.value.trim().toLowerCase();
      if (!query) return;
      const devices = visibleDevices(state.viewer);
      const byRef = (pred) => devices.find((d) => pred(String(d.ref || "").toLowerCase()));
      const target = byRef((ref) => ref === query)
        || byRef((ref) => ref.startsWith(query))
        || byRef((ref) => ref.includes(query));
      if (target) {
        selectDevice(target.ref, { inspectOnly: true });
        clearSearchAndShowAll(true);
        return;
      }
      const net = (state.viewer?.nets || []).find((n) =>
        String(n.name || "").toLowerCase() === query);
      if (net) {
        selectNet(net.name);
        clearSearchAndShowAll(false);
      }
    });

    $("#fitInside").addEventListener("click", fitSchematic);
    $("#expandSchematic").addEventListener("click", () => {
      const on = app.classList.toggle("schematic-focus");
      $("#expandSchematic").setAttribute("aria-pressed", String(on));
      $("#expandSchematic").textContent = on ? "退出" : "全屏";
      $("#expandSchematic").title = on ? "退出全屏" : "全屏查看原理图";
      requestAnimationFrame(() => {
        syncProbeHost();
        fitSchematic();
        resizeWave();
        drawWave();
      });
    });
    $("#zoomIn").addEventListener("click", () => {
      const r = svg.getBoundingClientRect();
      zoomAt(0.84, r.left + r.width / 2, r.top + r.height / 2);
    });
    $("#zoomOut").addEventListener("click", () => {
      const r = svg.getBoundingClientRect();
      zoomAt(1.18, r.left + r.width / 2, r.top + r.height / 2);
    });

    svg.addEventListener("wheel", (e) => {
      e.preventDefault();
      cancelViewAnim();
      const factor = e.deltaY > 0 ? 1.16 : 0.86;
      zoomAt(factor, e.clientX, e.clientY);
    }, { passive: false });

    let drag = null;
    const activateHotspot = (target) => {
      const pwm = target?.closest?.("[data-pwm]");
      if (pwm) { selectPwmSource(pwm.dataset.pwm); return; }
      const ref = target?.closest?.("[data-ref]");
      if (ref) { selectDevice(ref.dataset.ref); return; }
      const net = target?.closest?.("[data-net]");
      if (net) selectNet(net.dataset.net);
    };
    svg.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      cancelViewAnim();
      drag = {
        x: e.clientX, y: e.clientY, view: { ...state.view }, moved: false,
        hit: e.target.closest?.("[data-pwm], [data-ref], [data-net]") || null,
      };
      svg.setPointerCapture?.(e.pointerId);
    });
    svg.addEventListener("pointermove", (e) => {
      if (!drag) return;
      const rect = svg.getBoundingClientRect();
      const scale = Math.min(rect.width / drag.view.w, rect.height / drag.view.h);
      const dx = (e.clientX - drag.x) / Math.max(1e-6, scale);
      const dy = (e.clientY - drag.y) / Math.max(1e-6, scale);
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) > 3) drag.moved = true;
      state.view = { ...drag.view, x: drag.view.x - dx, y: drag.view.y - dy };
      applyView();
    });
    svg.addEventListener("pointerup", (e) => {
      if (!drag) return;
      svg.releasePointerCapture?.(e.pointerId);
      // Pointer capture can retarget click at <svg> in Chromium. Activate the
      // hotspot captured at pointerdown, and suppress the retargeted click.
      const activate = !drag.moved && drag.hit;
      const hit = drag.hit;
      state.suppressClick = true;
      drag = null;
      setTimeout(() => { state.suppressClick = false; }, 0);
      if (activate) activateHotspot(hit);
    });
    svg.addEventListener("pointercancel", () => { drag = null; });
    svg.addEventListener("click", (e) => {
      if (state.suppressClick) return;
      activateHotspot(e.target);
    });

    canvas.addEventListener("pointermove", wavePointerMove);
    canvas.addEventListener("pointerleave", () => {
      state.cursor = null;
      $("#cursorTip").hidden = true;
      drawWave();
    });
    canvas.addEventListener("wheel", waveWheel, { passive: false });
    canvas.addEventListener("dblclick", () => {
      const b = waveBounds();
      state.waveView = { t0: b.t0, t1: b.t1 };
      state.cursor = null;
      $("#cursorTip").hidden = true;
      drawWave();
    });
    canvas.addEventListener("pointerdown", wavePointerDown);
    canvas.addEventListener("pointermove", (e) => {
      if (!state.waveDrag) return;
      const rect = canvas.getBoundingClientRect();
      const g = state.waveGeom;
      if (!g) return;
      const dx = e.clientX - state.waveDrag.x;
      if (Math.abs(dx) > 3) state.waveDrag.moved = true;
      const shift = dx / Math.max(1, g.pW) * (state.waveDrag.t1 - state.waveDrag.t0);
      const b = waveBounds();
      const span = state.waveDrag.t1 - state.waveDrag.t0;
      if (span >= (b.t1 - b.t0) * 0.999999) {
        state.waveView = { t0: b.t0, t1: b.t1 };
      } else {
        const start = clamp(state.waveDrag.t0 - shift, b.t0, b.t1 - span);
        state.waveView = { t0: start, t1: start + span };
      }
      drawWave();
    });
    canvas.addEventListener("pointerup", wavePointerUp);
    canvas.addEventListener("pointercancel", wavePointerUp);

    $("#waveReset").addEventListener("click", () => {
      const b = waveBounds();
      state.waveView = { t0: b.t0, t1: b.t1 };
      drawWave();
    });

    const ro = new ResizeObserver(() => {
      resizeWave();
      drawWave();
    });
    ro.observe(waveStage);

    // Safari does not always fire `resize` when a window is dragged between a
    // 1x and a 2x display: the CSS size is unchanged but devicePixelRatio flips.
    // Without this, the canvas keeps its old backing bitmap and every label is
    // bilinearly upscaled (the "suddenly blurry on iPad" symptom).
    let dprQuery = null;
    const watchDpr = () => {
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      if (dpr === canvasDpr) return;
      resizeWave();
      drawWave();
      bindDprQuery();
    };
    const bindDprQuery = () => {
      if (dprQuery) dprQuery.removeEventListener("change", watchDpr);
      dprQuery = window.matchMedia(`(resolution: ${window.devicePixelRatio}dppx)`);
      dprQuery.addEventListener("change", watchDpr);
    };
    bindDprQuery();
    window.addEventListener("focus", watchDpr);
    window.addEventListener("pageshow", watchDpr);
    if (window.visualViewport) window.visualViewport.addEventListener("resize", watchDpr);
    window.addEventListener("resize", () => { syncProbeHost(); resizeWave(); drawWave(); bindDprQuery(); });
  }

  function applyFilter(query) {
    const q = String(query || "").trim().toLowerCase();
    const rows = $$(".device");
    let visible = 0;
    rows.forEach((row) => {
      const hit = !q || (row.dataset.search || "").includes(q);
      row.hidden = !hit;
      if (hit) visible += 1;
    });
    $("#deviceEmpty").hidden = visible > 0 || !q;
    // signal list filtering
    const sigRows = $$(".signal-row");
    let sigVisible = 0;
    sigRows.forEach((row) => {
      const hit = !q || (row.dataset.search || "").includes(q);
      row.hidden = !hit;
      if (hit) sigVisible += 1;
    });
    $("#signalEmpty").hidden = sigVisible > 0 || !q;
  }

  // global drawWave references; define after all functions are parsed
  boot();
})();
