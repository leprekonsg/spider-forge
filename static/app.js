/* Spider Forge Local Workbench UI — strict DOM API only (zero innerHTML / eval). */
"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";

const FONT_SANS = '"IBM Plex Sans", "Helvetica Neue", Arial, sans-serif';
const FONT_MONO = '"IBM Plex Mono", Consolas, monospace';

const state = {
  view: "workbench",
  template: "cradle_shim",
  inputMode: "manual",
  printerProfiles: [],
  activePrinterProfileId: null,
  builds: [],
  trials: [],
  unsupportedRequests: [],
  report: null,
  evidenceBindings: { template: null, byField: {} },
  pendingMissingKeys: [],
  chargingRequired: false,
  lastIntake: null,
  lastSpecLookup: null,
  intakeSessionId: null,
  intakeTurnCount: 0,
  activePlan: null,
  activeBuild: null,
  activeArtifactLabel: null,
  stlLoadSeq: 0,
  judgeStreamSeq: 0,
  mesh: null,
  cam: { yaw: 0.68, pitch: 0.46, zoom: 1.0, preset: "iso", animFrame: 0, dragging: false, lastX: 0, lastY: 0 },
};

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "className") {
      node.className = v;
    } else if (k === "text") {
      node.textContent = v;
    } else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (v !== null && v !== undefined) {
      node.setAttribute(k, String(v));
    }
  }
  for (const child of children) {
    if (typeof child === "string") {
      node.appendChild(document.createTextNode(child));
    } else if (child) {
      node.appendChild(child);
    }
  }
  return node;
}

function svgEl(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "text") {
      node.textContent = v;
    } else if (v !== null && v !== undefined) {
      node.setAttribute(k, String(v));
    }
  }
  for (const child of children) {
    if (child) node.appendChild(child);
  }
  return node;
}

function iconDownload() {
  return svgEl("svg", { width: "13", height: "13", viewBox: "0 0 16 16", fill: "none", "aria-hidden": "true" }, [
    svgEl("path", { d: "M8 2v8m0 0l-3-3m3 3l3-3M3 13h10", stroke: "currentColor", "stroke-width": "1.6", "stroke-linecap": "round", "stroke-linejoin": "round" }),
  ]);
}

function setBanner(kind, message) {
  const banner = document.getElementById("status-banner");
  if (!message) {
    banner.className = "notice hidden";
    banner.textContent = "";
    return;
  }
  banner.className = `notice ${kind}`;
  banner.textContent = message;
}

function badgeClass(val) {
  if (val === true || val === "PASS" || val === "READY_FROM_COUPON" || val === "READY_WORST_CASE_CLEAR") {
    return "badge ok";
  }
  if (val === "COUPON_REQUIRED" || val === "NEEDS_ADJUSTMENT" || val === "PLANNING") {
    return "badge warn";
  }
  if (val === "NOT BUILT") {
    return "badge neutral";
  }
  return "badge err";
}

async function apiJson(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail || body);
    throw new Error(detail || `HTTP ${resp.status}`);
  }
  return body;
}

/* ---------- Binary STL Parser + Daylight Drafting 3D Renderer ---------- */

function parseBinaryStl(buffer) {
  if (buffer.byteLength < 84) {
    throw new Error("Binary STL too small");
  }
  const view = new DataView(buffer);
  const count = view.getUint32(80, true);
  const tris = [];
  let minX = Infinity, minY = Infinity, minZ = Infinity;
  let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;

  let offset = 84;
  for (let i = 0; i < count && offset + 50 <= buffer.byteLength; i++) {
    const verts = [];
    for (let v = 0; v < 3; v++) {
      const vo = offset + 12 + v * 12;
      const x = view.getFloat32(vo, true);
      const y = view.getFloat32(vo + 4, true);
      const z = view.getFloat32(vo + 8, true);
      if (x < minX) minX = x;
      if (y < minY) minY = y;
      if (z < minZ) minZ = z;
      if (x > maxX) maxX = x;
      if (y > maxY) maxY = y;
      if (z > maxZ) maxZ = z;
      verts.push([x, y, z]);
    }
    tris.push({ v: verts });
    offset += 50;
  }

  const cx = 0.5 * (minX + maxX);
  const cy = 0.5 * (minY + maxY);
  const cz = 0.5 * (minZ + maxZ);
  const span = Math.max(maxX - minX, maxY - minY, maxZ - minZ, 1e-3);

  for (const t of tris) {
    for (const v of t.v) {
      v[0] = (v[0] - cx) / span;
      v[1] = (v[1] - cy) / span;
      v[2] = (v[2] - cz) / span;
    }
  }
  return { tris, bbox: [maxX - minX, maxY - minY, maxZ - minZ], span };
}

function rotatePoint(p, yaw, pitch) {
  const cy = Math.cos(yaw), sy = Math.sin(yaw);
  const cp = Math.cos(pitch), sp = Math.sin(pitch);
  const x1 = p[0] * cy - p[1] * sy;
  const y1 = p[0] * sy + p[1] * cy;
  const z1 = p[2];
  const y2 = y1 * cp - z1 * sp;
  const z2 = y1 * sp + z1 * cp;
  return [x1, y2, z2];
}

function setActiveCamPreset(presetName) {
  state.cam.preset = presetName;
  const map = { iso: "cam-iso", top: "cam-top", front: "cam-front" };
  for (const [key, id] of Object.entries(map)) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    const isActive = key === presetName;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-pressed", isActive ? "true" : "false");
  }
}

function animateCameraTo(targetYaw, targetPitch, targetZoom, presetName) {
  if (state.cam.animFrame) {
    cancelAnimationFrame(state.cam.animFrame);
    state.cam.animFrame = 0;
  }
  setActiveCamPreset(presetName);
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (reduced) {
    state.cam.yaw = targetYaw;
    state.cam.pitch = targetPitch;
    state.cam.zoom = targetZoom;
    renderStl();
    return;
  }
  const startYaw = state.cam.yaw;
  const startPitch = state.cam.pitch;
  const startZoom = state.cam.zoom;
  const startTime = performance.now();
  const duration = 260;

  function tick(now) {
    const t = Math.min(1, (now - startTime) / duration);
    const ease = 1 - Math.pow(1 - t, 3);
    state.cam.yaw = startYaw + (targetYaw - startYaw) * ease;
    state.cam.pitch = startPitch + (targetPitch - startPitch) * ease;
    state.cam.zoom = startZoom + (targetZoom - startZoom) * ease;
    renderStl();
    if (t < 1) {
      state.cam.animFrame = requestAnimationFrame(tick);
    } else {
      state.cam.animFrame = 0;
    }
  }
  state.cam.animFrame = requestAnimationFrame(tick);
}

function renderStl() {
  const canvas = document.getElementById("stl-canvas");
  const ctx = canvas.getContext("2d");
  const rect = canvas.getBoundingClientRect();
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const w = Math.max(240, Math.round(rect.width || 880));
  const h = Math.max(180, Math.round(rect.height || 296));
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  // Drafted orthographic inspection plate reference marks & datum crosshair
  const gridStep = 28;
  ctx.strokeStyle = "#e8edf3";
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (let gx = (w / 2) % gridStep; gx < w; gx += gridStep) {
    ctx.moveTo(Math.round(gx) + 0.5, 0);
    ctx.lineTo(Math.round(gx) + 0.5, h);
  }
  for (let gy = (h / 2) % gridStep; gy < h; gy += gridStep) {
    ctx.moveTo(0, Math.round(gy) + 0.5);
    ctx.lineTo(w, Math.round(gy) + 0.5);
  }
  ctx.stroke();

  // Center datum hairline ticks
  ctx.strokeStyle = "#cbd5e1";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(w / 2 - 10, Math.round(h / 2) + 0.5);
  ctx.lineTo(w / 2 + 10, Math.round(h / 2) + 0.5);
  ctx.moveTo(Math.round(w / 2) + 0.5, h / 2 - 10);
  ctx.lineTo(Math.round(w / 2) + 0.5, h / 2 + 10);
  ctx.stroke();

  // Perimeter metrology corner ticks
  ctx.strokeStyle = "#adb7c5";
  ctx.beginPath();
  ctx.moveTo(10, 18); ctx.lineTo(10, 10); ctx.lineTo(18, 10);
  ctx.moveTo(w - 18, 10); ctx.lineTo(w - 10, 10); ctx.lineTo(w - 10, 18);
  ctx.moveTo(10, h - 18); ctx.lineTo(10, h - 10); ctx.lineTo(18, h - 10);
  ctx.moveTo(w - 18, h - 10); ctx.lineTo(w - 10, h - 10); ctx.lineTo(w - 10, h - 18);
  ctx.stroke();

  const emptyEl = document.getElementById("viewport-empty");
  if (!state.mesh) {
    emptyEl.classList.remove("hidden");
    return;
  }
  emptyEl.classList.add("hidden");

  const { yaw, pitch, zoom } = state.cam;
  const scale = Math.min(w, h) * 0.64 * zoom;
  const light = [0.42, -0.52, 0.74];

  const projected = [];
  for (const t of state.mesh.tris) {
    const r0 = rotatePoint(t.v[0], yaw, pitch);
    const r1 = rotatePoint(t.v[1], yaw, pitch);
    const r2 = rotatePoint(t.v[2], yaw, pitch);

    const ux = r1[0] - r0[0], uy = r1[1] - r0[1], uz = r1[2] - r0[2];
    const vx = r2[0] - r0[0], vy = r2[1] - r0[1], vz = r2[2] - r0[2];
    let nx = uy * vz - uz * vy;
    let ny = uz * vx - ux * vz;
    let nz = ux * vy - uy * vx;
    const nlen = Math.hypot(nx, ny, nz) || 1;
    nx /= nlen; ny /= nlen; nz /= nlen;

    const shade = Math.max(0.2, Math.min(1.0, Math.abs(nx * light[0] + ny * light[1] + nz * light[2]) * 0.78 + 0.24));
    const depth = (r0[1] + r1[1] + r2[1]) / 3.0;
    projected.push({
      depth,
      shade,
      pts: [
        [w / 2 + r0[0] * scale, h / 2 - r0[2] * scale],
        [w / 2 + r1[0] * scale, h / 2 - r1[2] * scale],
        [w / 2 + r2[0] * scale, h / 2 - r2[2] * scale],
      ],
    });
  }

  projected.sort((a, b) => b.depth - a.depth);
  for (const tri of projected) {
    const r = Math.round(115 + tri.shade * 88);
    const g = Math.round(145 + tri.shade * 78);
    const b = Math.round(188 + tri.shade * 52);
    ctx.fillStyle = `rgb(${r},${g},${b})`;
    ctx.strokeStyle = "rgba(24, 26, 29, 0.28)";
    ctx.lineWidth = 0.75;
    ctx.beginPath();
    ctx.moveTo(tri.pts[0][0], tri.pts[0][1]);
    ctx.lineTo(tri.pts[1][0], tri.pts[1][1]);
    ctx.lineTo(tri.pts[2][0], tri.pts[2][1]);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
  }

  // Calibrated orientation triad in bottom-left of build plate
  const ox = 44, oy = h - 38, axisLen = 22;
  const axes = [
    { vec: [1, 0, 0], label: "X", color: "#b91c1c" },
    { vec: [0, 1, 0], label: "Y", color: "#0f7b47" },
    { vec: [0, 0, 1], label: "Z", color: "#1d4ed8" },
  ];
  ctx.font = `600 10.5px ${FONT_MONO}`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  for (const ax of axes) {
    const rp = rotatePoint(ax.vec, yaw, pitch);
    const ex = ox + rp[0] * axisLen;
    const ey = oy - rp[2] * axisLen;
    ctx.strokeStyle = ax.color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(ox, oy);
    ctx.lineTo(ex, ey);
    ctx.stroke();
    ctx.fillStyle = ax.color;
    ctx.fillText(ax.label, ox + rp[0] * (axisLen + 10), oy - rp[2] * (axisLen + 10));
  }

  // Calibrated millimeter scale bar in bottom-right corner
  const pxPerMm = scale / (state.mesh.span || 1);
  const candidates = [1, 2, 5, 10, 20, 50, 100];
  let barMm = candidates[0];
  for (const c of candidates) {
    if (c * pxPerMm >= 42 && c * pxPerMm <= 112) {
      barMm = c;
      break;
    }
    if (c * pxPerMm <= 112) barMm = c;
  }
  const barPx = Math.max(24, Math.min(120, Math.round(barMm * pxPerMm)));
  const bx2 = w - 20;
  const bx1 = bx2 - barPx;
  const by = h - 22;
  ctx.strokeStyle = "#475569";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.moveTo(bx1, by - 4); ctx.lineTo(bx1, by);
  ctx.lineTo(bx2, by); ctx.lineTo(bx2, by - 4);
  ctx.stroke();
  ctx.fillStyle = "#475569";
  ctx.font = `500 10px ${FONT_MONO}`;
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  ctx.fillText(`${barMm} mm`, (bx1 + bx2) / 2, by - 5);
}

/* ---------- Signature Move: Inline SVG Signed Clearance-Band Gauge ---------- */

function renderToleranceGauge(plan, templateName) {
  const wrap = document.getElementById("tolerance-gauge-wrap");
  const metricsBox = document.getElementById("gauge-metrics");
  const sub = document.getElementById("gauge-subtitle");

  if (!plan) {
    wrap.replaceChildren();
    metricsBox.replaceChildren();
    return;
  }

  const isShim = templateName === "cradle_shim";
  const rows = (plan.coupon_variants || []).map((v) => {
    if (isShim) {
      return {
        label: v.label,
        dim: `S = ${v.shim_thickness_mm.toFixed(2)} mm`,
        min: v.remaining_clearance_min_mm,
        nom: v.remaining_clearance_nom_mm,
        max: v.remaining_clearance_max_mm,
        bind: v.binding_risk,
      };
    }
    return {
      label: v.label,
      dim: `B = ${v.bore_diameter_mm.toFixed(2)} mm`,
      min: v.bore_clearance_min_mm,
      nom: v.bore_clearance_nom_mm,
      max: v.bore_clearance_max_mm,
      bind: v.binding_risk,
    };
  });

  if (isShim) {
    sub.textContent = "Remaining depth clearance C = G − S (positive = free slip, < 0.00 mm = binding interference)";
    metricsBox.replaceChildren(
      el("span", { className: "metric-chip", text: `Gap G: ${plan.gap_nom_mm.toFixed(2)} mm [${plan.gap_min_mm.toFixed(2)}, ${plan.gap_max_mm.toFixed(2)}]` }),
      el("span", { className: "metric-chip", text: `Width: ${plan.shim_width_mm.toFixed(2)} mm (L_min +${plan.lateral_clearance_min_mm.toFixed(2)})` }),
      el("span", { className: "metric-chip", text: `Depth: ${plan.shim_height_mm.toFixed(2)} mm (M_min +${plan.depth_margin_min_mm.toFixed(2)})` })
    );
  } else {
    sub.textContent = "Internal bore clearance C = B − D_shaft (positive = slip clearance, < 0.00 mm = press bind)";
    metricsBox.replaceChildren(
      el("span", { className: "metric-chip", text: `Bore depth: ${plan.bore_depth_mm.toFixed(2)} mm` }),
      el("span", { className: "metric-chip", text: `Top cap: ${plan.top_cap_thickness_mm.toFixed(2)} mm` }),
      el("span", { className: "metric-chip", text: `Min wall: ${plan.outer_wall_min_mm.toFixed(2)} mm` })
    );
  }

  let lo = -0.8;
  let hi = 1.8;
  for (const r of rows) {
    lo = Math.min(lo, r.min - 0.25);
    hi = Math.max(hi, r.max + 0.25);
  }
  lo = Math.floor(lo * 5) / 5;
  hi = Math.ceil(hi * 5) / 5;

  const isNarrow = wrap.clientWidth > 0 && wrap.clientWidth < 520;
  const width = isNarrow ? 440 : 760;
  const padL = isNarrow ? 110 : 178;
  const padR = isNarrow ? 78 : 96;
  const plotW = width - padL - padR;
  const rowH = isNarrow ? 30 : 29;
  const topY = isNarrow ? 19 : 23;
  const height = topY + rows.length * rowH + (isNarrow ? 19 : 28);

  const toX = (val) => padL + ((val - lo) / (hi - lo)) * plotW;
  const xZero = toX(0);
  const safeMin = isShim ? plan.min_safe_clearance_mm : plan.min_safe_bore_clearance_mm;
  const maxPlay = isShim ? plan.max_acceptable_play_mm : plan.max_acceptable_bore_play_mm;
  const xSafeLo = toX(safeMin);
  const xSafeHi = toX(Math.min(hi, maxPlay));

  const children = [];

  // Shaded bind zone (< 0 mm) and target safe band
  if (xZero > padL) {
    children.push(
      svgEl("rect", {
        x: padL,
        y: topY - 4,
        width: Math.max(0, xZero - padL),
        height: rows.length * rowH + 4,
        fill: "#fdecec",
      })
    );
  }
  if (xSafeHi > xSafeLo) {
    children.push(
      svgEl("rect", {
        x: xSafeLo,
        y: topY - 4,
        width: xSafeHi - xSafeLo,
        height: rows.length * rowH + 4,
        fill: "#eef8f2",
      })
    );
  }

  // Tick gridlines
  const tickStep = isNarrow ? 1.0 : (hi - lo > 3 ? 0.5 : 0.25);
  for (let v = Math.ceil(lo / tickStep) * tickStep; v <= hi + 1e-6; v += tickStep) {
    const xv = toX(v);
    const isZero = Math.abs(v) < 1e-6;
    children.push(
      svgEl("line", {
        x1: xv,
        y1: topY - 4,
        x2: xv,
        y2: topY + rows.length * rowH,
        stroke: isZero ? "#b91c1c" : "#dce2ea",
        "stroke-width": isZero ? "1.6" : "1",
        "stroke-dasharray": isZero ? "4 3" : null,
      })
    );
    children.push(
      svgEl("text", {
        x: xv,
        y: topY + rows.length * rowH + 15,
        "text-anchor": "middle",
        fill: isZero ? "#b91c1c" : "#56606d",
        "font-family": FONT_MONO,
        "font-size": isNarrow ? "10" : "10.5",
        "font-weight": isZero ? "600" : "500",
        text: `${v >= 0 ? "+" : ""}${v.toFixed(2)}`,
      })
    );
  }

  // Top zone labels — BIND stays strictly left of 0.00 dashed line
  const bindSpace = xZero - padL;
  if (bindSpace > 36) {
    children.push(
      svgEl("text", {
        x: xZero - 6,
        y: topY - 9,
        "text-anchor": "end",
        fill: "#b91c1c",
        "font-family": FONT_MONO,
        "font-size": isNarrow ? "9.5" : "10",
        "font-weight": "600",
        text: bindSpace >= 82 ? "BIND (< 0 mm)" : "BIND < 0",
      })
    );
  }
  children.push(
    svgEl("text", {
      x: Math.max(xSafeLo + 4, xZero + 6),
      y: topY - 9,
      fill: "#0f7b47",
      "font-family": FONT_MONO,
      "font-size": isNarrow ? "9.5" : "10",
      "font-weight": "600",
      text: "TARGET CLEARANCE",
    })
  );

  // Interval bars per coupon variant
  rows.forEach((r, idx) => {
    const cy = topY + idx * rowH + rowH / 2;
    const x1 = toX(r.min);
    const x2 = toX(r.max);
    const xn = toX(r.nom);
    const strokeCol = r.bind ? "#b45309" : "#0f7b47";
    const fillCol = r.bind ? "#f59e0b" : "#16a34a";

    children.push(
      svgEl("text", {
        x: 4,
        y: isNarrow ? cy - 3 : cy - 1,
        fill: "#181a1d",
        "font-family": FONT_SANS,
        "font-size": isNarrow ? "10.5" : "11.5",
        "font-weight": "600",
        text: r.label,
      }),
      svgEl("text", {
        x: 4,
        y: isNarrow ? cy + 9 : cy + 11,
        fill: "#56606d",
        "font-family": FONT_MONO,
        "font-size": isNarrow ? "9" : "10",
        text: r.dim,
      }),
      svgEl("line", {
        x1,
        y1: cy,
        x2,
        y2: cy,
        stroke: strokeCol,
        "stroke-width": "5",
        "stroke-linecap": "round",
        opacity: "0.35",
      }),
      svgEl("circle", {
        cx: xn,
        cy,
        r: isNarrow ? "4.5" : "5",
        fill: fillCol,
        stroke: "#ffffff",
        "stroke-width": "1.5",
      }),
      svgEl("text", {
        x: x2 + 6,
        y: cy + 3.5,
        fill: "#2c3138",
        "font-family": FONT_MONO,
        "font-size": isNarrow ? "9.5" : "10",
        text: `[${r.min.toFixed(2)}, ${r.max.toFixed(2)}]`,
      })
    );
  });

  const svg = svgEl("svg", {
    class: "gauge-svg",
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": "Signed clearance interval chart showing nominal and worst-case bounds relative to zero millimeter bind line",
  }, children);
  wrap.replaceChildren(svg);
}

/* ---------- Workflow Stepper + Stage State ---------- */

function firstFailedGateCheck(build) {
  for (const art of (build && build.artifacts) || []) {
    const gr = art.gate_report;
    if (!gr || gr.passed) continue;
    const failedFeature = (gr.feature_checks || []).find((fc) => !fc.passed);
    if (failedFeature) {
      return { artifact: art.label, check: failedFeature.name };
    }
    const mc = gr.mesh_check;
    if (mc) {
      if (!mc.is_watertight) return { artifact: art.label, check: "watertight_mesh" };
      if (!mc.is_volume) return { artifact: art.label, check: "solid_volume" };
      if (!mc.bbox_within_tolerance) return { artifact: art.label, check: "mesh_bounding_box" };
    }
    return { artifact: art.label, check: (gr.failure_reasons && gr.failure_reasons[0]) || "cad_gate" };
  }
  return null;
}

function setViewportEmptyMessage(title, subtitle) {
  const emptyEl = document.getElementById("viewport-empty");
  if (!emptyEl) return;
  const titleEl = emptyEl.querySelector(".empty-title");
  const subEl = emptyEl.querySelector(".empty-sub");
  if (titleEl) titleEl.textContent = title;
  if (subEl) subEl.textContent = subtitle;
}

function latestPassingCouponTrial(buildId) {
  const winningCoupons = state.trials.filter(
    (t) =>
      t.part_build_id === buildId &&
      t.artifact_role === "coupon" &&
      t.verdict === "PASS" &&
      !t.legacy_unvalidated
  );
  return winningCoupons.length > 0 ? winningCoupons[winningCoupons.length - 1] : null;
}

function updateWorkflowStepper() {
  const s1 = document.getElementById("step-1");
  const s2 = document.getElementById("step-2");
  const s3 = document.getElementById("step-3");
  const s4 = document.getElementById("step-4");
  const all = [s1, s2, s3, s4];
  for (const s of all) {
    s.classList.remove("active", "done", "attention");
  }

  const build = state.activeBuild;
  if (!build) {
    s1.classList.add("active");
    document.getElementById("step-1-sub").textContent = state.activePlan ? "Plan computed — ready to build" : "Enter caliper measurements";
    document.getElementById("step-2-sub").textContent = "Compile & gate STL/STEP";
    document.getElementById("step-3-sub").textContent = "Log coupon bench test";
    document.getElementById("step-4-sub").textContent = "Lock verified dimensions";
    return;
  }

  s1.classList.add("done");
  document.getElementById("step-1-sub").textContent = `${humanTemplateName(build.template_name)} planned`;

  const passingCoupon = latestPassingCouponTrial(build.build_id);

  if (build.source_coupon_trial_id) {
    s2.classList.add("done");
    s3.classList.add("done");
    document.getElementById("step-2-sub").textContent = "Coupons verified";
    document.getElementById("step-3-sub").textContent = `Trial ${build.source_coupon_trial_id}`;
    if (!build.all_gates_passed || build.fit_readiness === "BLOCKED") {
      const failed = firstFailedGateCheck(build);
      s4.classList.add("attention");
      document.getElementById("step-4-sub").textContent = failed
        ? `Gate failed: ${failed.check} — inspect certificate`
        : "Full-part CAD gate failed — inspect certificate";
      return;
    }
    s4.classList.add(build.fit_readiness === "READY_FROM_COUPON" ? "done" : "attention");
    document.getElementById("step-4-sub").textContent = build.fit_readiness === "READY_FROM_COUPON" ? "Promoted & ready to print" : "Condition/geometry mismatch";
    return;
  }

  if (!build.all_gates_passed || build.fit_readiness === "BLOCKED") {
    const failed = firstFailedGateCheck(build);
    const passingArtifacts = (build.artifacts || []).filter((a) => a.gate_report && a.gate_report.passed);
    s2.classList.add("attention");
    document.getElementById("step-2-sub").textContent = failed
      ? `Gate failed: ${failed.check} (${failed.artifact})`
      : "CAD gate failed — inspect certificate";
    document.getElementById("step-3-sub").textContent = passingArtifacts.length > 0
      ? `Inspect failed check; only ${passingArtifacts.map((a) => a.label).join(", ")} passed`
      : "Blocked until CAD gates pass";
    document.getElementById("step-4-sub").textContent = "Blocked by failed CAD gate";
    return;
  }

  s2.classList.add("done");
  document.getElementById("step-2-sub").textContent = `${build.artifacts.length} gated artifacts`;

  if (passingCoupon) {
    s3.classList.add("done");
    s4.classList.add("active");
    document.getElementById("step-3-sub").textContent = `${passingCoupon.variant_label} PASS`;
    document.getElementById("step-4-sub").textContent = "Click Promote Winning Coupon";
  } else {
    s3.classList.add(build.fit_readiness === "COUPON_REQUIRED" ? "attention" : "active");
    document.getElementById("step-3-sub").textContent = "Print coupon & log fit below";
    document.getElementById("step-4-sub").textContent = "Awaiting passing coupon trial";
  }
}

function renderReadinessFromPlan(plan, templateName) {
  const title = templateName === "cradle_shim" ? "Cradle Shim — Clearance Plan" : "D-Shaft Knob — Clearance Plan";
  document.getElementById("stage-title").textContent = title;
  document.getElementById("stage-next").textContent = plan.feasible
    ? "Measurements are feasible. Compile gated fit-check coupons to inspect the 3D STL and slice for your printer."
    : "Blocked by geometric or minimum-wall constraints. Adjust measurements before compiling.";

  const gatePill = document.getElementById("pill-cad-gate");
  gatePill.className = "badge neutral";
  gatePill.textContent = "NOT BUILT";

  const fitPill = document.getElementById("pill-fit-readiness");
  if (!plan.feasible) {
    fitPill.className = "badge err";
    fitPill.textContent = "BLOCKED";
  } else if (plan.binding_risk) {
    fitPill.className = "badge warn";
    fitPill.textContent = "COUPON REQUIRED";
  } else {
    fitPill.className = "badge ok";
    fitPill.textContent = "WORST-CASE CLEAR";
  }

  const alerts = document.getElementById("plan-alerts");
  const nodes = [];
  for (const r of plan.blocking_reasons || []) {
    nodes.push(el("div", { className: "notice err", text: `Blocked: ${r}` }));
  }
  for (const w of plan.warnings || []) {
    nodes.push(el("div", { className: "notice warn", text: cleanProse(w) }));
  }
  alerts.replaceChildren(...nodes);
}

function humanTemplateName(slug) {
  if (slug === "cradle_shim") return "Cradle Shim";
  if (slug === "d_shaft_knob") return "D-Shaft Knob";
  return String(slug || "").replace(/_/g, " ");
}

function cleanProse(text) {
  return String(text || "")
    .replace(/`/g, "")
    .replace(/then run promote-coupon to generate the final full_shim/gi, "then promote it to generate the final full shim")
    .replace(/then run promote-coupon to generate the final full_knob/gi, "then promote it to generate the final full knob")
    .replace(/run promote-coupon on the winning trial/gi, "promote the winning trial")
    .replace(/log the full_part trial in SQLite/gi, "log the full-part physical trial on the left")
    .replace(/\bfull_shim\b/g, "full shim")
    .replace(/\bfull_knob\b/g, "full knob")
    .replace(/\bpromote-coupon\b/g, "Promote Winning Coupon");
}

function renderReadinessFromBuild(build) {
  document.getElementById("stage-title").textContent = `${humanTemplateName(build.template_name)} · ${build.build_id}`;
  const guidance = cleanProse(build.next_step);
  document.getElementById("stage-next").textContent = guidance;

  const gatePill = document.getElementById("pill-cad-gate");
  gatePill.className = badgeClass(build.all_gates_passed);
  gatePill.textContent = build.all_gates_passed ? "ALL GATES PASS" : "GATE FAILED";

  const fitPill = document.getElementById("pill-fit-readiness");
  fitPill.className = badgeClass(build.fit_readiness);
  fitPill.textContent = build.fit_readiness.replace(/_/g, " ");

  const alerts = document.getElementById("plan-alerts");
  const nodes = [];
  for (const m of build.print_condition_mismatches || []) {
    nodes.push(el("div", { className: "notice warn", text: cleanProse(`Print condition mismatch: ${m}`) }));
  }
  for (const g of build.geometry_mismatches || []) {
    nodes.push(el("div", { className: "notice warn", text: cleanProse(`Geometry mismatch: ${g}`) }));
  }
  const hasBindingGuidance = /binding risk/i.test(guidance);
  for (const w of (build.clearance_plan && build.clearance_plan.warnings) || []) {
    if (!build.source_coupon_trial_id) {
      if (hasBindingGuidance && /binding risk/i.test(w)) {
        continue;
      }
      nodes.push(el("div", { className: "notice warn", text: cleanProse(w) }));
    }
  }
  alerts.replaceChildren(...nodes);
}

function renderArtifacts(build) {
  const bar = document.getElementById("artifact-bar");
  if (!build || !build.artifacts.length) {
    bar.classList.add("hidden");
    bar.replaceChildren();
    return;
  }
  bar.classList.remove("hidden");

  const activeArt = build.artifacts.find((a) => a.label === state.activeArtifactLabel) || build.artifacts[0];
  const tabs = build.artifacts.map((art) => {
    const dimLabel = art.shim_thickness_mm !== null
      ? `${art.shim_thickness_mm.toFixed(2)} mm`
      : `Ø${art.bore_diameter_mm.toFixed(2)} mm`;
    return el(
      "button",
      {
        type: "button",
        className: `variant-tab ${art.label === activeArt.label ? "selected" : ""}`,
        onClick: () => loadArtifactPreview(build, art),
      },
      [
        el("span", { className: badgeClass(art.gate_report.passed), text: art.gate_report.passed ? "OK" : "FAIL" }),
        `${art.label} (${dimLabel})`,
      ]
    );
  });

  const downloads = [];
  if (activeArt.stl_url) {
    downloads.push(el("a", { className: "dl-btn", href: activeArt.stl_url, download: "" }, [iconDownload(), `${activeArt.label}.stl`]));
  }
  if (activeArt.step_url) {
    downloads.push(el("a", { className: "dl-btn", href: activeArt.step_url, download: "" }, [iconDownload(), `${activeArt.label}.step`]));
  }
  if (build.manifest_url) {
    downloads.push(el("a", { className: "dl-btn", href: build.manifest_url, download: "" }, [iconDownload(), "manifest.json"]));
  }

  bar.replaceChildren(
    el("div", { className: "variant-tabs" }, tabs),
    el("div", { className: "download-group" }, downloads)
  );
}

function breakableSlug(slug) {
  const parts = String(slug || "").split("_");
  const nodes = [];
  parts.forEach((p, idx) => {
    nodes.push(document.createTextNode(idx < parts.length - 1 ? `${p}_` : p));
    if (idx < parts.length - 1) {
      nodes.push(document.createElement("wbr"));
    }
  });
  return nodes;
}

function renderGateCertificate(artifact) {
  const sheet = document.getElementById("gate-sheet");
  const wrap = document.getElementById("gate-table-wrap");
  const meshStrip = document.getElementById("mesh-badge-strip");
  if (!artifact) {
    sheet.classList.add("hidden");
    return;
  }
  sheet.classList.remove("hidden");
  document.getElementById("gate-title").textContent = `Pre-Print Verification Certificate — ${artifact.label}`;

  const mc = artifact.gate_report.mesh_check;
  meshStrip.replaceChildren(
    el("span", { className: badgeClass(mc.is_watertight), text: mc.is_watertight ? "WATERTIGHT" : "OPEN MESH" }),
    el("span", { className: badgeClass(mc.is_volume), text: `${mc.volume_mm3.toFixed(1)} mm³` }),
    el("span", { className: "metric-chip", text: `${mc.triangle_count} tris (${mc.engine})` })
  );

  const thead = el("thead", {}, [
    el("tr", {}, [
      el("th", { text: "Check" }),
      el("th", { text: "Status" }),
      el("th", { text: "Measured / Actual" }),
      el("th", { text: "Required Specification" }),
    ]),
  ]);

  const rows = artifact.gate_report.feature_checks.map((fc) =>
    el("tr", {}, [
      el("td", { className: "mono cell-check" }, breakableSlug(fc.name)),
      el("td", { className: "cell-status" }, [el("span", { className: badgeClass(fc.passed), text: fc.passed ? "PASS" : "FAIL" })]),
      el("td", { className: "mono cell-actual", "data-label": "Actual", text: fc.actual }),
      el("td", { className: "mono cell-expected", "data-label": "Required", text: fc.expected }),
    ])
  );
  rows.push(
    el("tr", {}, [
      el("td", { className: "mono cell-check" }, breakableSlug("mesh_bounding_box")),
      el("td", { className: "cell-status" }, [el("span", { className: badgeClass(mc.bbox_within_tolerance), text: mc.bbox_within_tolerance ? "PASS" : "FAIL" })]),
      el("td", { className: "mono cell-actual", "data-label": "Actual", text: `${mc.bbox_mm[0].toFixed(2)} × ${mc.bbox_mm[1].toFixed(2)} × ${mc.bbox_mm[2].toFixed(2)} mm` }),
      el("td", { className: "mono cell-expected", "data-label": "Required", text: `${mc.expected_bbox_mm[0].toFixed(2)} × ${mc.expected_bbox_mm[1].toFixed(2)} × ${mc.expected_bbox_mm[2].toFixed(2)} mm` }),
    ])
  );

  wrap.replaceChildren(el("table", { className: "data-table" }, [thead, el("tbody", {}, rows)]));
  renderVirtualJudgePanel(artifact);
}

function renderVirtualJudgePanel(artifact) {
  const body = document.getElementById("virtual-judge-body");
  if (!body) return;
  const vc = artifact && artifact.gate_report ? artifact.gate_report.visual_critique : null;
  if (!vc) {
    body.replaceChildren(
      el("p", {
        className: "helper-text",
        text: "No virtual judge critique recorded for this artifact yet. Click Run Virtual Judge to render a 4-view cross-section plate and run synthetic mating checks.",
      })
    );
    return;
  }

  const vCls = vc.verdict === "PASS" ? "badge ok" : vc.verdict === "WARN" ? "badge warn" : "badge err";
  const nodes = [
    el("div", { className: "judge-header-strip" }, [
      el("span", { className: vCls, text: `VIRTUAL JUDGE: ${vc.verdict || "ADVISORY"}` }),
      el("span", { className: "badge neutral", text: "ADVISORY ONLY" }),
      vc.model ? el("span", { className: "metric-chip", text: vc.model }) : null,
      vc.assembly_passed !== null && vc.assembly_passed !== undefined
        ? el("span", {
            className: badgeClass(Boolean(vc.assembly_passed)),
            text: vc.assembly_passed ? "ASSEMBLY: CLEAR" : "ASSEMBLY: COLLISION",
          })
        : null,
    ]),
  ];

  if (vc.summary) {
    nodes.push(el("p", { className: "judge-summary", text: vc.summary }));
  }

  if (artifact.render_plate_url) {
    nodes.push(
      el("div", { className: "judge-plate-wrap" }, [
        el("img", {
          className: "judge-plate-img",
          src: `${artifact.render_plate_url}?v=${encodeURIComponent(vc.model || "plate")}`,
          alt: `4-view engineering inspection plate for ${artifact.label}`,
        }),
      ])
    );
  }

  const rubricEntries = vc.rubric ? Object.entries(vc.rubric) : [];
  if (rubricEntries.length) {
    nodes.push(
      el(
        "ul",
        { className: "judge-rubric-list" },
        rubricEntries.map(([k, v]) =>
          el("li", {}, [
            el("span", { className: "mono judge-rubric-key", text: k }),
            el("span", { text: ` — ${v}` }),
          ])
        )
      )
    );
  }

  if (vc.flags && vc.flags.length) {
    nodes.push(
      el("div", { className: "alert-stack" }, vc.flags.map((f) => el("div", { className: "notice warn", text: `Flag: ${f}` })))
    );
  }

  if (vc.cannot_verify_without_printer && vc.cannot_verify_without_printer.length) {
    nodes.push(
      el("p", {
        className: "helper-text judge-limits",
        text: `Still requires physical print: ${vc.cannot_verify_without_printer.join(" · ")}`,
      })
    );
  }

  body.replaceChildren(...nodes);
}

async function runVirtualJudgeForActiveArtifact() {
  if (!state.activeBuild || !state.activeArtifactLabel) {
    setBanner("warn", "Build and select an artifact before running Virtual Judge.");
    return;
  }
  const streamSeq = ++state.judgeStreamSeq;
  const buildId = state.activeBuild.build_id;
  const artifactLabel = state.activeArtifactLabel;
  const btn = document.getElementById("btn-run-judge");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Judging…";
  }

  const isStillViewing = () =>
    Boolean(
      state.activeBuild &&
        state.activeBuild.build_id === buildId &&
        state.activeArtifactLabel === artifactLabel
    );
  const isCurrentStream = () => streamSeq === state.judgeStreamSeq && isStillViewing();

  const body = document.getElementById("virtual-judge-body");
  const headerStrip = el("div", { className: "judge-header-strip" }, [
    el("span", { className: "badge warn", text: "VIRTUAL JUDGE: STREAMING…" }),
    el("span", { className: "badge neutral", text: "ADVISORY ONLY" }),
  ]);
  const plateSlot = el("div", { className: "judge-plate-slot" });
  const liveLog = el("pre", {
    className: "judge-live-log",
    "aria-live": "polite",
    text: `[start] Rendering 4-view plate & assembly check for ${artifactLabel}…\n`,
  });
  let thoughtNode = null;
  let textProgressNode = null;

  const appendLogLine = (line) => {
    thoughtNode = null;
    textProgressNode = null;
    liveLog.appendChild(document.createTextNode(`${line}\n`));
    liveLog.scrollTop = liveLog.scrollHeight;
  };

  if (body && isCurrentStream()) {
    body.replaceChildren(
      el("div", { className: "judge-stream-stage" }, [headerStrip, plateSlot, liveLog])
    );
  }

  let completedEvent = null;
  let latestAssemblyPassed = null;

  const mergeJudgedBuild = (existing, updated, judgedLabel) => {
    if (!existing || !existing.artifacts || !updated || !updated.artifacts) {
      return updated;
    }
    const prevByLabel = new Map(existing.artifacts.map((a) => [a.label, a]));
    return {
      ...updated,
      artifacts: updated.artifacts.map((art) => {
        if (art.label === judgedLabel) return art;
        const prev = prevByLabel.get(art.label);
        if (
          prev &&
          prev.gate_report &&
          prev.gate_report.visual_critique &&
          (!art.gate_report || !art.gate_report.visual_critique)
        ) {
          return {
            ...art,
            render_plate_url: art.render_plate_url || prev.render_plate_url,
            gate_report: {
              ...art.gate_report,
              visual_critique: prev.gate_report.visual_critique,
            },
          };
        }
        return art;
      }),
    };
  };

  const handleEvent = (ev) => {
    if (!ev || typeof ev !== "object") return;
    const evName = ev.event;
    if (evName === "plate_ready") {
      if (!isCurrentStream()) return;
      const assemblyPassed = Boolean(ev.assembly_report && ev.assembly_report.passed);
      latestAssemblyPassed = assemblyPassed;
      headerStrip.replaceChildren(
        el("span", { className: "badge warn", text: "VIRTUAL JUDGE: STREAMING…" }),
        el("span", { className: "badge neutral", text: "ADVISORY ONLY" }),
        el("span", {
          className: badgeClass(assemblyPassed),
          text: assemblyPassed ? "ASSEMBLY: CLEAR" : "ASSEMBLY: COLLISION",
        })
      );
      if (ev.render_plate_url) {
        plateSlot.replaceChildren(
          el("div", { className: "judge-plate-wrap" }, [
            el("img", {
              className: "judge-plate-img",
              src: `${ev.render_plate_url}?v=${Date.now()}`,
              alt: `4-view engineering inspection plate for ${artifactLabel}`,
            }),
          ])
        );
      }
      const asmSummary = (ev.assembly_report && ev.assembly_report.summary) || "Plate ready.";
      appendLogLine(`[plate_ready] ${asmSummary}`);
    } else if (evName === "status") {
      if (!isCurrentStream()) return;
      appendLogLine(`[status] ${ev.message || "Streaming visual rubric…"}`);
    } else if (evName === "thought_delta") {
      if (!isCurrentStream() || !ev.text) return;
      if (!thoughtNode) {
        liveLog.appendChild(document.createTextNode("[thought] "));
        thoughtNode = document.createTextNode("");
        liveLog.appendChild(thoughtNode);
        liveLog.appendChild(document.createTextNode("\n"));
      }
      thoughtNode.textContent += String(ev.text);
      liveLog.scrollTop = liveLog.scrollHeight;
    } else if (evName === "text_delta") {
      if (!isCurrentStream()) return;
      if (!textProgressNode) {
        textProgressNode = document.createTextNode("");
        liveLog.appendChild(textProgressNode);
        liveLog.appendChild(document.createTextNode("\n"));
      }
      textProgressNode.textContent = `[rubric] streaming JSON (${ev.chars || 0} chars)…`;
      liveLog.scrollTop = liveLog.scrollHeight;
    } else if (evName === "error") {
      throw new Error(ev.detail || "Virtual Judge stream failed.");
    } else if (evName === "completed") {
      completedEvent = ev;
      const updatedBuild = ev.build;
      const critique = ev.critique || (ev.result && ev.result.critique);
      let mergedBuild = updatedBuild;
      if (updatedBuild) {
        state.builds = state.builds.map((b) => {
          if (b.build_id !== updatedBuild.build_id) return b;
          mergedBuild = mergeJudgedBuild(b, updatedBuild, artifactLabel);
          return mergedBuild;
        });
        if (state.activeBuild && state.activeBuild.build_id === updatedBuild.build_id) {
          state.activeBuild = mergeJudgedBuild(state.activeBuild, mergedBuild, artifactLabel);
          if (isCurrentStream()) {
            renderReadinessFromBuild(state.activeBuild);
            const art =
              state.activeBuild.artifacts.find((a) => a.label === state.activeArtifactLabel) ||
              state.activeBuild.artifacts[0];
            if (art) {
              renderGateCertificate(art);
            }
          }
        }
      }
      if (critique && isCurrentStream()) {
        const modeNote = ev.offline_used
          ? "deterministic offline mode"
          : critique.model || "Gemini";
        setBanner(
          critique.verdict === "FAIL" ? "err" : critique.verdict === "WARN" ? "warn" : "ok",
          `Virtual Judge (${modeNote}) for ${artifactLabel}: ${critique.verdict} (advisory only).`
        );
      }
    }
  };

  try {
    const resp = await fetch(`/api/builds/${encodeURIComponent(buildId)}/judge/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify({ artifact_label: artifactLabel, offline: false }),
    });
    if (!resp.ok) {
      const errBody = await resp.json().catch(() => ({}));
      const detail =
        typeof errBody.detail === "string"
          ? errBody.detail
          : JSON.stringify(errBody.detail || errBody);
      throw new Error(detail || `HTTP ${resp.status}`);
    }
    if (!resp.body || typeof resp.body.getReader !== "function") {
      throw new Error("Streaming response body is unavailable in this browser.");
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    const processLine = (rawLine) => {
      const line = rawLine.replace(/\r$/, "");
      if (!line.startsWith("data:")) return;
      const jsonText = line.slice(5).trim();
      if (!jsonText) return;
      const parsed = JSON.parse(jsonText);
      handleEvent(parsed);
    };

    while (true) {
      const { value, done } = await reader.read();
      if (value) {
        buffer += decoder.decode(value, { stream: true });
        let idx = buffer.indexOf("\n");
        while (idx !== -1) {
          const line = buffer.slice(0, idx);
          buffer = buffer.slice(idx + 1);
          processLine(line);
          idx = buffer.indexOf("\n");
        }
      }
      if (done) {
        buffer += decoder.decode();
        if (buffer.trim()) {
          for (const rem of buffer.split("\n")) {
            processLine(rem);
          }
        }
        break;
      }
    }

    if (!completedEvent && isCurrentStream()) {
      throw new Error("Virtual Judge stream ended before completion.");
    }
  } catch (err) {
    if (isCurrentStream()) {
      const errBadges = [
        el("span", { className: "badge err", text: "VIRTUAL JUDGE: FAILED" }),
        el("span", { className: "badge neutral", text: "ADVISORY ONLY" }),
      ];
      if (latestAssemblyPassed !== null) {
        errBadges.push(
          el("span", {
            className: badgeClass(latestAssemblyPassed),
            text: latestAssemblyPassed ? "ASSEMBLY: CLEAR" : "ASSEMBLY: COLLISION",
          })
        );
      }
      headerStrip.replaceChildren(...errBadges);
      appendLogLine(`[error] ${err.message}`);
      setBanner("err", `Virtual Judge failed: ${err.message}`);
    }
  } finally {
    if (btn && streamSeq === state.judgeStreamSeq) {
      btn.disabled = false;
      btn.textContent = "Run Virtual Judge";
    }
  }
}

async function loadArtifactPreview(build, artifact) {
  const loadSeq = ++state.stlLoadSeq;
  state.judgeStreamSeq += 1;
  state.activeBuild = build;
  state.activePlan = build.clearance_plan;
  state.activeArtifactLabel = artifact.label;
  state.mesh = null;

  const btnJudge = document.getElementById("btn-run-judge");
  if (btnJudge) {
    btnJudge.disabled = false;
    btnJudge.textContent = "Run Virtual Judge";
  }

  renderReadinessFromBuild(build);
  renderToleranceGauge(build.clearance_plan, build.template_name);
  renderArtifacts(build);
  renderGateCertificate(artifact);
  updateWorkflowStepper();
  syncTrialRail();

  const b = artifact.gate_report.mesh_check.bbox_mm;
  document.getElementById("viewer-title").textContent = `3D Inspection Plate — ${artifact.label}`;
  document.getElementById("viewer-meta").textContent =
    `BBox ${b[0].toFixed(2)} × ${b[1].toFixed(2)} × ${b[2].toFixed(2)} mm · Orientation: ${build.intended_print_orientation} · Drag to orbit, scroll to zoom`;

  const isStillSelected = () =>
    loadSeq === state.stlLoadSeq &&
    state.activeBuild &&
    state.activeBuild.build_id === build.build_id &&
    state.activeArtifactLabel === artifact.label;

  if (!artifact.stl_url) {
    setViewportEmptyMessage(
      `No STL exported for ${artifact.label}`,
      "This artifact has no downloadable STL mesh attached."
    );
    renderStl();
    return;
  }

  setViewportEmptyMessage(
    `Loading ${artifact.label}.stl...`,
    "Fetching compiled binary STL geometry for inspection."
  );
  renderStl();

  try {
    const resp = await fetch(artifact.stl_url);
    if (!isStillSelected()) return;
    if (!resp.ok) {
      state.mesh = null;
      setViewportEmptyMessage(
        `Failed to load ${artifact.label}.stl`,
        `Server returned HTTP ${resp.status}. Select another artifact or rebuild.`
      );
      renderStl();
      return;
    }
    const buf = await resp.arrayBuffer();
    if (!isStillSelected()) return;
    state.mesh = parseBinaryStl(buf);
    renderStl();
  } catch (err) {
    if (!isStillSelected()) return;
    state.mesh = null;
    setViewportEmptyMessage(
      `Failed to load ${artifact.label}.stl`,
      err && err.message ? err.message : "Network error while fetching STL geometry."
    );
    renderStl();
  }
}

/* ---------- Contextual Stage-3 Trial Rail & Stage-4 Promotion ---------- */

function syncTrialRail() {
  const sec = document.getElementById("rail-trial-section");
  const buildSel = document.getElementById("trial-build-select");

  if (!state.builds.length) {
    sec.classList.add("hidden");
    const promoteBox = document.getElementById("promote-callout");
    promoteBox.classList.add("hidden");
    promoteBox.replaceChildren();
    return;
  }
  sec.classList.remove("hidden");

  const preferredId = state.activeBuild ? state.activeBuild.build_id : state.builds[0].build_id;
  buildSel.replaceChildren(
    ...state.builds.map((b) =>
      el("option", { value: b.build_id, text: `${b.build_id} (${b.template_name})` })
    )
  );
  if (state.builds.some((b) => b.build_id === preferredId)) {
    buildSel.value = preferredId;
  }
  syncTrialSelection(buildSel.value);
}

function syncTrialSelection(buildId) {
  const buildSel = document.getElementById("trial-build-select");
  const varSel = document.getElementById("trial-variant-select");
  const matInput = document.getElementById("trial-material");
  const orientInput = document.getElementById("trial-orientation");
  const contextNote = document.getElementById("trial-context-note");
  const promoteBox = document.getElementById("promote-callout");
  const targetId = buildId || buildSel.value;
  const chosen = state.builds.find((b) => b.build_id === targetId);

  varSel.replaceChildren();
  promoteBox.classList.add("hidden");
  promoteBox.replaceChildren();

  if (!chosen) {
    matInput.placeholder = "Auto from build";
    if (matInput.dataset.userEdited !== "true") matInput.value = "";
    orientInput.placeholder = "Auto from build";
    contextNote.textContent = "Select a compiled build to log a physical bench fit trial.";
    return;
  }

  for (const art of chosen.artifacts) {
    const short = art.role === "coupon" ? art.label.replace(/^coupon_/, "") : art.label;
    varSel.appendChild(
      el("option", {
        value: JSON.stringify({ role: art.role, variant: short }),
        text: `${art.role}: ${short}`,
      })
    );
  }

  const buildMaterial = (chosen.printer_profile && chosen.printer_profile.material) || "PLA";
  matInput.placeholder = `Auto (${buildMaterial})`;
  if (matInput.dataset.userEdited !== "true") {
    matInput.value = buildMaterial;
  }

  orientInput.placeholder = `Auto (${chosen.intended_print_orientation})`;
  contextNote.textContent = chosen.all_gates_passed
    ? `Log bench fit for ${chosen.build_id} (${buildMaterial}, ${chosen.intended_print_orientation}). Passing coupons unlock full-part promotion.`
    : `Build ${chosen.build_id} has failed CAD gates (${buildMaterial}, ${chosen.intended_print_orientation}). Inspect the verification certificate before printing.`;

  const latestWin = latestPassingCouponTrial(chosen.build_id);
  if (chosen.all_gates_passed && latestWin) {
    promoteBox.classList.remove("hidden");
    promoteBox.replaceChildren(
      el("div", {
        text: `Winning coupon recorded for ${chosen.build_id}: ${latestWin.variant_label} (${latestWin.id}, ${latestWin.material}, ${latestWin.print_orientation}).`,
      }),
      el("button", {
        type: "button",
        className: "btn primary full",
        "data-trial-id": latestWin.id,
        "data-build-id": chosen.build_id,
        text: `Promote ${latestWin.variant_label} → Full Part`,
        onClick: () => handlePromote(latestWin.id),
      })
    );
  }
}

/* ---------- Secondary Fit History View ---------- */

function renderHistoryView() {
  const report = state.report || {
    total_builds: 0,
    total_coupon_trials: 0,
    total_full_part_trials: 0,
    coupon_to_full_part_discrepancies: 0,
    mismatched_condition_failures: 0,
    paired_outcomes: [],
  };

  document.getElementById("history-count").textContent = String(state.builds.length + state.trials.length);

  const kpis = [
    ["Saved Builds", report.total_builds],
    ["Coupon Trials", report.total_coupon_trials],
    ["Full-Part Trials", report.total_full_part_trials],
    ["Matched Discrepancies", report.coupon_to_full_part_discrepancies],
    ["Condition-Drift Failures", report.mismatched_condition_failures],
  ];
  document.getElementById("history-kpi-row").replaceChildren(
    ...kpis.map(([label, val]) =>
      el("div", { className: "kpi-cell" }, [
        el("div", { className: "kpi-label", text: label }),
        el("div", { className: "kpi-value", text: String(val) }),
      ])
    )
  );

  const pairedWrap = document.getElementById("paired-table-wrap");
  if (!report.paired_outcomes || !report.paired_outcomes.length) {
    pairedWrap.replaceChildren(
      el("p", {
        className: "helper-text",
        text: "No paired full-part trials recorded yet. Promote a passing coupon and record the installed full-part outcome to populate this table.",
      })
    );
  } else {
    const thead = el("thead", {}, [
      el("tr", {}, [
        el("th", { text: "Full-Part Trial" }),
        el("th", { text: "Source Coupon" }),
        el("th", { text: "Verdict" }),
        el("th", { text: "Condition / Geometry Drift" }),
      ]),
    ]);
    const rows = report.paired_outcomes.map((p) => {
      const drifts = [
        ...(p.recorded_trial_condition_mismatches || []),
        ...(p.geometry_mismatches || []),
      ];
      return el("tr", {}, [
        el("td", { className: "mono", text: `${p.full_part_trial_id} (${p.full_part_build_id})` }),
        el("td", { className: "mono", text: p.source_coupon_trial_id ? `${p.source_coupon_variant} (${p.source_coupon_trial_id})` : "None" }),
        el("td", {}, [el("span", { className: badgeClass(p.full_part_verdict), text: p.full_part_verdict })]),
        el("td", { className: "mono", text: drifts.length ? drifts.join("; ") : "Matched" }),
      ]);
    });
    pairedWrap.replaceChildren(el("table", { className: "data-table" }, [thead, el("tbody", {}, rows)]));
  }

  const trialsBox = document.getElementById("trials-list");
  if (!state.trials.length) {
    trialsBox.replaceChildren(el("p", { className: "helper-text", text: "No print trials recorded yet." }));
  } else {
    trialsBox.replaceChildren(
      ...state.trials.slice().reverse().map((t) => {
        const actions = [];
        if (t.artifact_role === "coupon" && t.verdict === "PASS" && !t.legacy_unvalidated) {
          actions.push(
            el("button", {
              type: "button",
              className: "btn tiny",
              text: "Promote",
              onClick: async () => {
                setView("workbench");
                await handlePromote(t.id);
              },
            })
          );
        }
        return el("div", { className: "record-row" }, [
          el("div", { className: "record-main" }, [
            el("div", {}, [
              el("span", { className: badgeClass(t.verdict), text: t.verdict }),
              " ",
              el("strong", { text: `${t.artifact_role}: ${t.variant_label}` }),
            ]),
            el("div", {
              className: "record-meta",
              text: `${t.id} · ${t.part_build_id} · ${t.material} · ${t.print_orientation}`,
            }),
          ]),
          el("div", {}, actions),
        ]);
      })
    );
  }

  const buildsBox = document.getElementById("builds-list");
  if (!state.builds.length) {
    buildsBox.replaceChildren(el("p", { className: "helper-text", text: "No builds compiled yet." }));
  } else {
    buildsBox.replaceChildren(
      ...state.builds.map((b) =>
        el("div", { className: "record-row" }, [
          el("div", { className: "record-main" }, [
            el("div", {}, [
              el("span", { className: badgeClass(b.fit_readiness), text: b.fit_readiness.replace(/_/g, " ") }),
              " ",
              el("strong", { text: `${b.build_id} (${b.template_name} v${b.template_version})` }),
            ]),
            el("div", { className: "record-meta", text: b.next_step }),
          ]),
          el("button", {
            type: "button",
            className: "btn tiny",
            text: "Open in Workbench",
            onClick: () => {
              setView("workbench");
              if (b.artifacts.length > 0) loadArtifactPreview(b, b.artifacts[0]);
            },
          }),
        ])
      )
    );
  }

  const unsupList = document.getElementById("unsupported-list");
  if (unsupList) {
    if (!state.unsupportedRequests.length) {
      unsupList.replaceChildren(
        el("p", {
          className: "helper-text",
          text: "No unsupported geometry requests logged yet. Out-of-template rigid parts routed via Photo Intake appear here.",
        })
      );
    } else {
      unsupList.replaceChildren(
        ...state.unsupportedRequests.map((u) =>
          el("div", { className: "record-row" }, [
            el("div", { className: "record-main" }, [
              el("div", {}, [
                el("span", { className: "badge neutral", text: u.part_type || "unspecified" }),
                " ",
                el("strong", { text: u.description || "(no description)" }),
              ]),
              el("div", { className: "record-meta", text: u.reason }),
            ]),
            el("span", { className: "record-meta", text: u.logged_at || "" }),
          ])
        )
      );
    }
  }
}

function activePrinterProfile() {
  return (
    state.printerProfiles.find((p) => p.id === state.activePrinterProfileId) ||
    state.printerProfiles[0] ||
    null
  );
}

function renderPrinterProfiles() {
  const p = activePrinterProfile();
  const pill = document.getElementById("printer-pill");
  const sel = document.getElementById("profile-select");
  const note = document.getElementById("profile-effective-note");
  if (!p) return;
  const effWall =
    typeof p.effective_min_wall_mm === "number"
      ? p.effective_min_wall_mm
      : Math.max(2 * p.nozzle_diameter_mm, p.min_wall_perimeters * p.nozzle_diameter_mm, p.min_wall_mm);
  pill.textContent = `${p.material} · ${p.nozzle_diameter_mm} mm nozzle · u_print ±${p.u_print_mm} mm · min wall ${effWall.toFixed(1)} mm`;
  if (note) {
    note.textContent = `Effective min wall: ${effWall.toFixed(2)} mm (${p.slicer_profile})`;
  }
  if (sel) {
    sel.replaceChildren(
      ...state.printerProfiles.map((prof) =>
        el("option", {
          value: prof.id,
          text: `${prof.name} (${prof.material}, ${prof.nozzle_diameter_mm} mm, ±${prof.u_print_mm} mm)`,
        })
      )
    );
    sel.value = p.id;
  }
}

function setInputMode(mode) {
  state.inputMode = mode === "intake" ? "intake" : "manual";
  const isIntake = state.inputMode === "intake";
  document.getElementById("mode-manual").classList.toggle("active", !isIntake);
  document.getElementById("mode-manual").setAttribute("aria-selected", String(!isIntake));
  document.getElementById("mode-intake").classList.toggle("active", isIntake);
  document.getElementById("mode-intake").setAttribute("aria-selected", String(isIntake));
  document.getElementById("panel-intake").classList.toggle("hidden", !isIntake);
  document.getElementById("form-shim").classList.toggle("hidden", isIntake || state.template !== "cradle_shim");
  document.getElementById("form-knob").classList.toggle("hidden", isIntake || state.template !== "d_shaft_knob");
}

function renderIntakeSessionBar() {
  const bar = document.getElementById("intake-session-bar");
  const badge = document.getElementById("intake-session-badge");
  if (!bar || !badge) return;
  if (!state.intakeSessionId) {
    bar.classList.add("hidden");
    badge.textContent = "";
    return;
  }
  bar.classList.remove("hidden");
  badge.textContent = `Session ${state.intakeSessionId} · Turn ${state.intakeTurnCount || 1}`;
}

function resetIntakeSession() {
  state.intakeSessionId = null;
  state.intakeTurnCount = 0;
  state.lastIntake = null;
  state.lastSpecLookup = null;
  renderIntakeSessionBar();
  renderIntakeResult(null);
  renderSpecLookupResult(null);
}

function clearEvidenceBindings() {
  state.evidenceBindings = { template: null, byField: {} };
  state.pendingMissingKeys = [];
  state.chargingRequired = false;
  state.intakeSessionId = null;
  state.intakeTurnCount = 0;
  clearMissingInputHighlights();
  renderIntakeSessionBar();
  renderEvidenceBanner();
}

function activeEvidenceBindingsForTemplate(tpl) {
  if (state.evidenceBindings.template !== tpl) return [];
  const form = document.getElementById(tpl === "cradle_shim" ? "form-shim" : "form-knob");
  if (!form) return [];
  const active = [];
  for (const [fieldName, binding] of Object.entries(state.evidenceBindings.byField)) {
    const fieldEl = form.elements[fieldName];
    if (!fieldEl || fieldEl.value === "") continue;
    const val = Number(fieldEl.value);
    if (Number.isFinite(val) && Math.abs(val - binding.acceptedValue) <= 1e-6) {
      active.push(binding);
    }
  }
  return active;
}

function activeEvidenceIdsForTemplate(tpl) {
  return activeEvidenceBindingsForTemplate(tpl).map((b) => b.evidenceId);
}

function renderEvidenceBanner() {
  const box = document.getElementById("evidence-banner");
  if (!box) return;
  const activeBindings = activeEvidenceBindingsForTemplate(state.template);
  const activeIds = activeBindings.map((b) => b.evidenceId);
  const hasEvidence = activeIds.length > 0;
  const hasMissing = state.evidenceBindings.template === state.template && state.pendingMissingKeys.length > 0;
  if (!hasEvidence && !hasMissing) {
    box.classList.add("hidden");
    box.replaceChildren();
    return;
  }
  box.classList.remove("hidden");
  box.classList.toggle("warn", hasMissing);
  const specCount = activeBindings.filter((b) => b.source === "MANUFACTURER_SPEC").length;
  const photoCount = activeBindings.length - specCount;
  let summaryLabel = `Photo evidence attached (${activeIds.length} verified readings)`;
  if (hasMissing) {
    summaryLabel = specCount > 0
      ? `Photo + MANUFACTURER_SPEC evidence (${activeIds.length}) — measure highlighted missing fields`
      : `Photo evidence (${activeIds.length}) — measure highlighted missing fields`;
  } else if (specCount > 0 && photoCount > 0) {
    summaryLabel = `Photo + MANUFACTURER_SPEC evidence attached (${activeIds.length} verified readings)`;
  } else if (specCount > 0) {
    summaryLabel = `MANUFACTURER_SPEC evidence attached (${specCount} verified readings)`;
  }
  const topRow = el("div", { className: "evidence-banner-row" }, [
    el("strong", { text: summaryLabel }),
    el("button", {
      type: "button",
      className: "btn tiny",
      text: "Clear",
      onClick: () => clearEvidenceBindings(),
    }),
  ]);
  const children = [topRow];
  if (hasMissing) {
    children.push(
      el("div", {
        text: `Missing: ${state.pendingMissingKeys.join(", ")}`,
      })
    );
  }
  box.replaceChildren(...children);
}

function clearMissingInputHighlights() {
  for (const node of document.querySelectorAll(".input-missing")) {
    node.classList.remove("input-missing");
  }
}

const REQUIRED_FIELDS_BY_TEMPLATE = {
  cradle_shim: [
    ["usable_opening_mm", "usable_opening_mm"],
    ["device_thickness_mm", "device_thickness_mm"],
    ["slot_width_mm", "slot_width_mm"],
    ["insertion_depth_mm", "insertion_depth_mm"],
  ],
  d_shaft_knob: [
    ["shaft_diameter_mm", "shaft_diameter_mm"],
    ["shaft_flat_thickness_mm", "shaft_flat_thickness_mm"],
    ["shaft_length_mm", "shaft_length_mm"],
    ["knob_outer_diameter_mm", "knob_outer_diameter_mm"],
    ["knob_height_mm", "knob_height_mm"],
  ],
};

function validateTemplateInputsBeforeAction(tpl) {
  const form = document.getElementById(tpl === "cradle_shim" ? "form-shim" : "form-knob");
  const required = [...(REQUIRED_FIELDS_BY_TEMPLATE[tpl] || [])];
  if (tpl === "cradle_shim" && state.chargingRequired) {
    required.push(["bottom_cable_cutout_width_mm", "bottom_cable_cutout_width_mm"]);
  }
  const missing = [];
  let firstMissingEl = null;
  for (const [key, fieldName] of required) {
    const fieldEl = form.elements[fieldName];
    if (!fieldEl) continue;
    const raw = fieldEl.value.trim();
    const num = Number(raw);
    if (raw === "" || !Number.isFinite(num) || num <= 0) {
      missing.push(key);
      fieldEl.classList.add("input-missing");
      if (!firstMissingEl) firstMissingEl = fieldEl;
    }
  }
  if (missing.length > 0) {
    if (state.evidenceBindings.template === tpl) {
      state.pendingMissingKeys = missing;
      renderEvidenceBanner();
    }
    if (firstMissingEl) firstMissingEl.focus();
    setBanner("err", `Measure and enter required fields before continuing: ${missing.join(", ")}.`);
    return false;
  }
  return true;
}

function handleTemplateFormInput(tpl, fieldName) {
  const form = document.getElementById(tpl === "cradle_shim" ? "form-shim" : "form-knob");
  const fieldEl = form.elements[fieldName];
  if (!fieldEl) return;

  // Invalidate photo evidence binding immediately if user edits an accepted value
  if (state.evidenceBindings.template === tpl && state.evidenceBindings.byField[fieldName]) {
    const binding = state.evidenceBindings.byField[fieldName];
    const num = Number(fieldEl.value);
    if (fieldEl.value.trim() === "" || !Number.isFinite(num) || Math.abs(num - binding.acceptedValue) > 1e-6) {
      delete state.evidenceBindings.byField[fieldName];
    }
  }

  // Update missing-field highlight & pendingMissingKeys live
  const num = Number(fieldEl.value);
  const valid = fieldEl.value.trim() !== "" && Number.isFinite(num) && num > 0;
  if (valid) {
    fieldEl.classList.remove("input-missing");
    const mapping = INTAKE_KEY_TO_INPUT[tpl] || {};
    const matchedKey = Object.keys(mapping).find((k) => mapping[k][0] === fieldName);
    if (matchedKey) {
      state.pendingMissingKeys = state.pendingMissingKeys.filter((k) => k !== matchedKey);
    }
  }
  renderEvidenceBanner();
}

const INTAKE_KEY_TO_INPUT = {
  cradle_shim: {
    usable_opening_mm: ["usable_opening_mm", "opening_u_mm"],
    device_thickness_mm: ["device_thickness_mm", "device_u_mm"],
    slot_width_mm: ["slot_width_mm", "slot_width_u_mm"],
    insertion_depth_mm: ["insertion_depth_mm", "insertion_depth_u_mm"],
    bottom_cable_cutout_width_mm: ["bottom_cable_cutout_width_mm", null],
  },
  d_shaft_knob: {
    shaft_diameter_mm: ["shaft_diameter_mm", "shaft_diameter_u_mm"],
    shaft_flat_thickness_mm: ["shaft_flat_thickness_mm", "shaft_flat_u_mm"],
    shaft_length_mm: ["shaft_length_mm", "shaft_length_u_mm"],
    knob_outer_diameter_mm: ["knob_outer_diameter_mm", null],
    knob_height_mm: ["knob_height_mm", null],
  },
};

function renderMissingEvidenceStage(tpl, decision) {
  document.getElementById("stage-title").textContent = `${humanTemplateName(tpl)} — Missing Measurements`;
  document.getElementById("stage-next").textContent =
    "Measure and enter the highlighted missing fields on the left before calculating clearance or compiling coupons.";
  const gatePill = document.getElementById("pill-cad-gate");
  gatePill.className = "badge neutral";
  gatePill.textContent = "NOT BUILT";
  const fitPill = document.getElementById("pill-fit-readiness");
  fitPill.className = "badge warn";
  fitPill.textContent = "MISSING EVIDENCE";

  const alerts = document.getElementById("plan-alerts");
  const qs = decision.questions || [];
  alerts.replaceChildren(
    ...qs.map((q) => el("div", { className: "notice warn", text: `${q.key}: ${q.text}` }))
  );

  state.activePlan = null;
  document.getElementById("tolerance-gauge-wrap").replaceChildren();
  document.getElementById("gauge-metrics").replaceChildren();
  document.getElementById("artifact-bar").classList.add("hidden");
  document.getElementById("gate-sheet").classList.add("hidden");
  updateWorkflowStepper();
}

function applyIntakeToInputs(result) {
  const decision = result.route_decision || {};
  const tpl = decision.template_name;
  if (tpl !== "cradle_shim" && tpl !== "d_shaft_knob") {
    setBanner("warn", "No verified template matched this intake result.");
    return;
  }
  const preservedSessionId = result.session_id || state.intakeSessionId;
  const preservedTurnCount = result.turn_count || state.intakeTurnCount;
  setTemplate(tpl);
  state.intakeSessionId = preservedSessionId;
  state.intakeTurnCount = preservedTurnCount;
  renderIntakeSessionBar();
  setInputMode("manual");
  clearMissingInputHighlights();

  const form = document.getElementById(tpl === "cradle_shim" ? "form-shim" : "form-knob");
  const mapping = INTAKE_KEY_TO_INPUT[tpl] || {};
  const accepted = result.merged_measurements || result.accepted_from_photo || {};
  const uncertainties = result.merged_uncertainties_mm || result.accepted_uncertainties_mm || {};
  const evidenceByKey = result.evidence_by_key || {};
  const specKeys = new Set(Object.keys(result.accepted_from_spec || {}));

  const byField = {};
  for (const [key, val] of Object.entries(accepted)) {
    const pair = mapping[key];
    if (!pair) continue;
    const [valField, uField] = pair;
    if (form.elements[valField]) {
      form.elements[valField].value = String(val);
      if (evidenceByKey[key]) {
        byField[valField] = {
          key,
          evidenceId: evidenceByKey[key],
          acceptedValue: Number(val),
          source: specKeys.has(key) ? "MANUFACTURER_SPEC" : "PHOTO_INTAKE",
        };
      }
    }
    if (uField && form.elements[uField] && uncertainties[key] !== undefined) {
      form.elements[uField].value = String(uncertainties[key]);
    }
  }

  const missingKeys = decision.missing_keys || [];
  let firstMissingEl = null;
  for (const key of missingKeys) {
    const pair = mapping[key];
    if (!pair) continue;
    const fieldEl = form.elements[pair[0]];
    if (fieldEl) {
      fieldEl.value = "";
      fieldEl.placeholder = "Measure (mm)";
      fieldEl.classList.add("input-missing");
      if (!firstMissingEl) firstMissingEl = fieldEl;
    }
  }

  state.evidenceBindings = { template: tpl, byField };
  state.pendingMissingKeys = [...missingKeys];
  state.chargingRequired =
    tpl === "cradle_shim" &&
    Boolean(result.charging_required || missingKeys.includes("bottom_cable_cutout_width_mm"));
  renderEvidenceBanner();

  state.stlLoadSeq += 1;
  state.activeBuild = null;
  state.activeArtifactLabel = null;
  state.mesh = null;
  setViewportEmptyMessage(
    "No compiled STL loaded yet",
    missingKeys.length > 0
      ? "Enter the highlighted missing bench measurements on the left before compiling coupons."
      : "Click Build & Gate Coupons on the left to compile real STEP + STL files and verify every feature check."
  );
  renderStl();

  if (missingKeys.length > 0) {
    renderMissingEvidenceStage(tpl, decision);
    if (firstMissingEl) firstMissingEl.focus();
    setBanner("warn", `Cleared missing fields — measure before building: ${missingKeys.join(", ")}.`);
  } else {
    runPlan(tpl).catch((err) => setBanner("err", err.message));
    setBanner("ok", "Applied verified photo measurements with attached evidence provenance.");
  }
}

function routeOutcomeBadgeClass(outcome) {
  if (outcome === "TEMPLATE_MATCH") return "badge ok";
  if (outcome === "MISSING_EVIDENCE") return "badge warn";
  if (outcome === "OUT_OF_SCOPE") return "badge err";
  return "badge neutral";
}

function isSafeHttpUrl(url) {
  return typeof url === "string" && /^https?:\/\//i.test(url.trim());
}

function applySpecLookupToInputs(specResult, { switchToManual = false } = {}) {
  const specs = (specResult && specResult.accepted_specs) || [];
  if (!specs.length) return 0;

  let targetTpl = state.template;
  const activeMap = INTAKE_KEY_TO_INPUT[targetTpl] || {};
  const matchesActive = specs.some((s) => Boolean(activeMap[s.key]));
  if (!matchesActive) {
    for (const candidateTpl of ["cradle_shim", "d_shaft_knob"]) {
      const m = INTAKE_KEY_TO_INPUT[candidateTpl] || {};
      if (specs.some((s) => Boolean(m[s.key]))) {
        targetTpl = candidateTpl;
        const preservedSessionId = state.intakeSessionId;
        const preservedTurnCount = state.intakeTurnCount;
        setTemplate(targetTpl);
        state.intakeSessionId = preservedSessionId;
        state.intakeTurnCount = preservedTurnCount;
        renderIntakeSessionBar();
        break;
      }
    }
  }

  const form = document.getElementById(targetTpl === "cradle_shim" ? "form-shim" : "form-knob");
  const mapping = INTAKE_KEY_TO_INPUT[targetTpl] || {};
  const evidenceByKey = (specResult && specResult.evidence_by_key) || {};
  if (state.evidenceBindings.template !== targetTpl) {
    state.evidenceBindings = { template: targetTpl, byField: {} };
  }

  let applied = 0;
  for (const spec of specs) {
    const pair = mapping[spec.key];
    if (!pair) continue;
    const [valField, uField] = pair;
    const fieldEl = form.elements[valField];
    if (!fieldEl) continue;
    fieldEl.value = String(spec.value_mm);
    fieldEl.classList.remove("input-missing");
    state.pendingMissingKeys = state.pendingMissingKeys.filter((k) => k !== spec.key);
    if (evidenceByKey[spec.key]) {
      state.evidenceBindings.byField[valField] = {
        key: spec.key,
        evidenceId: evidenceByKey[spec.key],
        acceptedValue: Number(spec.value_mm),
        source: "MANUFACTURER_SPEC",
      };
    }
    if (uField && form.elements[uField] && spec.uncertainty_mm !== undefined && spec.uncertainty_mm !== null) {
      form.elements[uField].value = String(spec.uncertainty_mm);
    }
    applied += 1;
  }

  renderEvidenceBanner();
  if (switchToManual) {
    setInputMode("manual");
    if (state.pendingMissingKeys.length === 0) {
      runPlan(targetTpl).catch((err) => setBanner("err", err.message));
    }
  }
  return applied;
}

function renderSpecLookupResult(specResult) {
  const box = document.getElementById("intake-spec-result");
  state.lastSpecLookup = specResult;
  if (!box) return;
  if (!specResult) {
    box.classList.add("hidden");
    box.replaceChildren();
    return;
  }
  box.classList.remove("hidden");
  const accepted = specResult.accepted_specs || [];
  const rejected = specResult.rejected_specs || [];
  const nodes = [
    el("div", { className: "intake-result-head" }, [
      el("span", {
        className: accepted.length > 0 ? "badge ok" : "badge warn",
        text: accepted.length > 0 ? "MANUFACTURER_SPEC" : "NO VERIFIED SPECS",
      }),
      el("span", { className: "metric-chip", text: `${accepted.length} accepted` }),
    ]),
    el("div", { text: `Datasheet query: ${specResult.hardware_query || ""}` }),
  ];

  if (accepted.length > 0) {
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        accepted.map((s) => {
          const itemChildren = [
            el("span", {
              text: `${s.key}: ${Number(s.value_mm).toFixed(2)} mm (±${Number(s.uncertainty_mm || 0.3).toFixed(2)})`,
            }),
            el("span", { className: "spec-quote", text: `“${s.verbatim_quote}”` }),
          ];
          if (isSafeHttpUrl(s.source_url)) {
            itemChildren.push(
              el("a", {
                className: "spec-source-link",
                href: s.source_url,
                target: "_blank",
                rel: "noopener noreferrer",
                text: s.source_title || s.source_url,
              })
            );
          }
          return el("li", {}, itemChildren);
        })
      )
    );
    nodes.push(
      el("button", {
        id: "btn-apply-specs",
        type: "button",
        className: "btn ink full",
        text: "View Applied Manufacturer Specs",
        onClick: () => applySpecLookupToInputs(specResult, { switchToManual: true }),
      })
    );
  }

  if (rejected.length > 0) {
    nodes.push(el("div", { className: "intake-subhead", text: `Rejected spec candidates (${rejected.length})` }));
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        rejected.map((r) => el("li", { text: `${r.key || "(empty)"} — ${r.reason}` }))
      )
    );
  }

  box.replaceChildren(...nodes);
}

async function runSpecLookup() {
  const input = document.getElementById("intake-hardware-query");
  const query = input ? input.value.trim() : "";
  if (!query) {
    setBanner("warn", "Enter a hardware model or datasheet query first.");
    if (input) input.focus();
    return null;
  }
  const btn = document.getElementById("btn-spec-lookup");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Looking up…";
  }
  try {
    setBanner("warn", `Looking up grounded manufacturer specs for "${query}"…`);
    const res = await apiJson("/api/spec-lookup", {
      method: "POST",
      body: JSON.stringify({
        hardware_query: query,
        part_type: state.template,
      }),
    });
    renderSpecLookupResult(res);
    const applied = applySpecLookupToInputs(res, { switchToManual: false });
    const count = (res.accepted_specs || []).length;
    setBanner(
      count > 0 ? "ok" : "warn",
      count > 0
        ? `Verified ${count} MANUFACTURER_SPEC reading(s) (${applied} applied to ${humanTemplateName(state.template)}).`
        : "No datasheet dimensions passed verbatim quote + URL verification."
    );
    return res;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Lookup Datasheet";
    }
  }
}

function renderIntakeResult(result) {
  const box = document.getElementById("intake-result");
  state.lastIntake = result;
  if (!result) {
    box.classList.add("hidden");
    box.replaceChildren();
    return;
  }
  if (result.session_id) {
    state.intakeSessionId = result.session_id;
    if (typeof result.turn_count === "number" && result.turn_count > 0) {
      state.intakeTurnCount = result.turn_count;
    }
    renderIntakeSessionBar();
  }
  box.classList.remove("hidden");
  const decision = result.route_decision || {};
  const outcome = decision.outcome || "UNSUPPORTED_GEOMETRY";
  const nodes = [
    el("div", { className: "intake-result-head" }, [
      el("span", { className: routeOutcomeBadgeClass(outcome), text: outcome.replace(/_/g, " ") }),
      decision.template_name
        ? el("span", { className: "metric-chip", text: humanTemplateName(decision.template_name) })
        : null,
    ]),
    el("div", { text: decision.reason || "" }),
  ];

  const preGateWarnings = (result.pre_gate && result.pre_gate.warnings) || [];
  if (preGateWarnings.length > 0) {
    nodes.push(
      el(
        "div",
        { className: "alert-stack" },
        preGateWarnings.map((w) => el("div", { className: "notice warn", text: w }))
      )
    );
  }

  const discrepancies = result.discrepancies || [];
  if (discrepancies.length > 0) {
    nodes.push(
      el(
        "div",
        { className: "alert-stack" },
        discrepancies.map((d) => {
          const kept = Number(d.preserved_value_mm);
          const incoming = Number(d.incoming_value_mm);
          const keptStr = Number.isFinite(kept) ? `${kept.toFixed(2)} mm` : String(d.preserved_value_mm || "");
          const incomingStr = Number.isFinite(incoming) ? `${incoming.toFixed(2)} mm` : String(d.incoming_value_mm || "");
          return el("div", {
            className: "notice warn",
            text: `Measurement conflict on ${d.key}: kept direct measurement ${keptStr} (${d.preserved_source || "USER_MEASUREMENT"}) over conflicting photo reading ${incomingStr} (${d.incoming_source || "PHOTO_INTAKE"}).`,
          });
        })
      )
    );
  }

  const acceptedEntries = Object.entries(result.accepted_from_photo || {});
  if (acceptedEntries.length > 0) {
    nodes.push(el("div", { className: "intake-subhead", text: `Accepted from photo (${acceptedEntries.length})` }));
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        acceptedEntries.map(([k, v]) => {
          const u = (result.accepted_uncertainties_mm || {})[k];
          return el("li", { text: `${k}: ${Number(v).toFixed(2)} mm${u ? ` (±${Number(u).toFixed(2)})` : ""}` });
        })
      )
    );
  }

  const specAccepted = (result.spec_lookup && result.spec_lookup.accepted_specs) || [];
  if (specAccepted.length > 0) {
    nodes.push(
      el("div", {
        className: "intake-subhead",
        text: `Accepted from datasheet · MANUFACTURER_SPEC (${specAccepted.length})`,
      })
    );
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        specAccepted.map((s) =>
          el("li", { text: `${s.key}: ${Number(s.value_mm).toFixed(2)} mm — “${s.verbatim_quote}”` })
        )
      )
    );
  }

  const rejected = result.rejected_from_photo || [];
  if (rejected.length > 0) {
    nodes.push(el("div", { className: "intake-subhead", text: `Refused / abstained (${rejected.length})` }));
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        rejected.map((r) => el("li", { text: `${r.key || "(empty)"} — ${r.reason}` }))
      )
    );
  }

  const questions = decision.questions || [];
  if (questions.length > 0) {
    nodes.push(el("div", { className: "intake-subhead", text: "Required bench measurements" }));
    nodes.push(
      el(
        "ul",
        { className: "intake-list" },
        questions.map((q) => el("li", { text: `${q.key}: ${q.text}` }))
      )
    );
  }

  if (decision.template_name === "cradle_shim" || decision.template_name === "d_shaft_knob") {
    nodes.push(
      el("button", {
        id: "btn-apply-intake",
        type: "button",
        className: "btn ink full",
        text: "Apply to Caliper Inputs",
        onClick: () => applyIntakeToInputs(result),
      })
    );
  }

  box.replaceChildren(...nodes);
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const raw = String(reader.result || "");
      const idx = raw.indexOf(",");
      resolve(idx >= 0 ? raw.slice(idx + 1) : raw);
    };
    reader.onerror = () => reject(new Error("Failed to read selected photo."));
    reader.readAsDataURL(file);
  });
}

async function runPhotoIntake({ useSampleReplay = false } = {}) {
  const form = document.getElementById("form-intake");
  const desc = form.elements["description"].value.trim();
  const fileInput = form.elements["photo"];
  const file = fileInput && fileInput.files && fileInput.files[0] ? fileInput.files[0] : null;
  const hwQuery = form.elements["hardware_query"] ? form.elements["hardware_query"].value.trim() : "";
  const enableCodeExec = form.elements["enable_code_execution"]
    ? Boolean(form.elements["enable_code_execution"].checked)
    : false;
  const payload = {
    description: desc,
    use_sample_replay: Boolean(useSampleReplay),
    enable_code_execution: enableCodeExec,
  };
  if (state.intakeSessionId) {
    payload.session_id = state.intakeSessionId;
  } else {
    payload.start_session = true;
  }
  if (!useSampleReplay && hwQuery) {
    payload.hardware_query = hwQuery;
  }
  if (!useSampleReplay && file) {
    payload.image_base64 = await readFileAsBase64(file);
    payload.image_mime_type = file.type || "application/octet-stream";
    payload.run_pre_gate = true;
  }
  setBanner("warn", useSampleReplay ? "Running offline photo intake replay..." : "Inspecting input through evidence gate & router...");
  const result = await apiJson("/api/intake", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  renderIntakeResult(result);
  const outcome = (result.route_decision && result.route_decision.outcome) || "UNSUPPORTED_GEOMETRY";
  setBanner(
    outcome === "TEMPLATE_MATCH" ? "ok" : outcome === "OUT_OF_SCOPE" ? "err" : "warn",
    `Intake routed: ${outcome.replace(/_/g, " ")}.`
  );
  if (result.unsupported_request_id) {
    const st = await apiJson("/api/state");
    state.unsupportedRequests = st.unsupported_requests || [];
    renderHistoryView();
  }
  return result;
}

function setView(viewName) {
  state.view = viewName;
  document.getElementById("view-workbench").classList.toggle("hidden", viewName !== "workbench");
  document.getElementById("view-history").classList.toggle("hidden", viewName !== "history");
  document.getElementById("nav-workbench").classList.toggle("active", viewName === "workbench");
  document.getElementById("nav-history").classList.toggle("active", viewName === "history");
}

function setTemplate(tpl) {
  const changed = state.template !== tpl;
  state.template = tpl;
  if (changed && state.evidenceBindings.template && state.evidenceBindings.template !== tpl) {
    clearEvidenceBindings();
  }
  const isShim = tpl === "cradle_shim";
  const isIntake = state.inputMode === "intake";
  document.getElementById("tab-shim").classList.toggle("active", isShim);
  document.getElementById("tab-shim").setAttribute("aria-selected", String(isShim));
  document.getElementById("tab-knob").classList.toggle("active", !isShim);
  document.getElementById("tab-knob").setAttribute("aria-selected", String(!isShim));
  document.getElementById("form-shim").classList.toggle("hidden", isIntake || !isShim);
  document.getElementById("form-knob").classList.toggle("hidden", isIntake || isShim);
  document.getElementById("sign-rule-box").textContent = isShim
    ? "Remaining clearance C = gap − shim thickness. Thicker shim tightens fit."
    : "Bore clearance C = printed bore − shaft diameter. Larger bore loosens fit.";
  renderEvidenceBanner();
}

/* ---------- API Payload & Action Handlers ---------- */

function readFormNumbers(form, fields) {
  const out = {};
  for (const name of fields) {
    const input = form.elements[name];
    if (!input) continue;
    if (input.type === "checkbox") {
      out[name] = Boolean(input.checked);
    } else if (input.value !== "") {
      out[name] = Number(input.value);
    }
  }
  return out;
}

function shimPayload(includeCouponsOnly) {
  const form = document.getElementById("form-shim");
  const fields = [
    "usable_opening_mm", "opening_u_mm", "device_thickness_mm", "device_u_mm",
    "slot_width_mm", "slot_width_u_mm", "insertion_depth_mm", "insertion_depth_u_mm",
    "target_clearance_mm", "bottom_cable_cutout_width_mm", "retainer_lip",
  ];
  if (includeCouponsOnly) fields.push("coupons_only");
  const p = readFormNumbers(form, fields);
  p.charging_required = Boolean(state.chargingRequired || p.bottom_cable_cutout_width_mm);
  if (state.activePrinterProfileId) {
    p.printer_profile_id = state.activePrinterProfileId;
  }
  if (includeCouponsOnly) {
    const eids = activeEvidenceIdsForTemplate("cradle_shim");
    if (eids.length > 0) p.evidence_ids = eids;
  }
  return p;
}

function knobPayload(includeCouponsOnly) {
  const form = document.getElementById("form-knob");
  const fields = [
    "shaft_diameter_mm", "shaft_diameter_u_mm", "shaft_flat_thickness_mm", "shaft_flat_u_mm",
    "shaft_length_mm", "shaft_length_u_mm", "knob_outer_diameter_mm", "knob_height_mm",
    "target_bore_clearance_mm",
  ];
  if (includeCouponsOnly) fields.push("coupons_only");
  const p = readFormNumbers(form, fields);
  if (state.activePrinterProfileId) {
    p.printer_profile_id = state.activePrinterProfileId;
  }
  if (includeCouponsOnly) {
    const eids = activeEvidenceIdsForTemplate("d_shaft_knob");
    if (eids.length > 0) p.evidence_ids = eids;
  }
  return p;
}

async function runPlan(templateName) {
  const url = templateName === "cradle_shim" ? "/api/plan/shim" : "/api/plan/knob";
  const body = templateName === "cradle_shim" ? shimPayload(false) : knobPayload(false);
  const plan = await apiJson(url, { method: "POST", body: JSON.stringify(body) });
  state.activePlan = plan;
  if (!state.activeBuild || state.activeBuild.template_name !== templateName) {
    renderReadinessFromPlan(plan, templateName);
  }
  renderToleranceGauge(plan, templateName);
  updateWorkflowStepper();
  return plan;
}

async function handlePromote(trialId) {
  try {
    setBanner("warn", `Promoting winning coupon trial ${trialId}...`);
    const manifest = await apiJson("/api/promote", {
      method: "POST",
      body: JSON.stringify({ trial_id: trialId }),
    });
    setBanner(
      manifest.fit_readiness === "READY_FROM_COUPON" ? "ok" : "warn",
      `Promoted ${manifest.build_id} (${manifest.fit_readiness.replace(/_/g, " ")}).`
    );
    await refreshState(manifest.build_id);
  } catch (err) {
    setBanner("err", `Promotion failed: ${err.message}`);
  }
}

async function refreshState(focusBuildId = null) {
  const data = await apiJson("/api/state");
  state.printerProfiles = data.printer_profiles && data.printer_profiles.length
    ? data.printer_profiles
    : [data.printer_profile];
  if (
    !state.activePrinterProfileId ||
    !state.printerProfiles.some((p) => p.id === state.activePrinterProfileId)
  ) {
    state.activePrinterProfileId = data.printer_profile.id;
  }
  renderPrinterProfiles();

  state.builds = data.builds;
  state.trials = data.trials;
  state.report = data.trial_report;
  state.unsupportedRequests = data.unsupported_requests || [];

  renderHistoryView();
  syncTrialRail();

  const target = focusBuildId
    ? state.builds.find((b) => b.build_id === focusBuildId)
    : (state.activeBuild
      ? state.builds.find((b) => b.build_id === state.activeBuild.build_id)
      : state.builds[0]);

  if (target && target.artifacts.length > 0) {
    const art = target.artifacts.find((a) => a.label === state.activeArtifactLabel) || target.artifacts[0];
    await loadArtifactPreview(target, art);
  } else {
    await runPlan(state.template);
    renderStl();
  }
}

function setupEvents() {
  document.getElementById("nav-workbench").addEventListener("click", () => setView("workbench"));
  document.getElementById("nav-history").addEventListener("click", () => setView("history"));
  document.getElementById("btn-back-workbench").addEventListener("click", () => setView("workbench"));

  // Topbar printer profile calibration drawer
  document.getElementById("printer-pill").addEventListener("click", () => {
    const drawer = document.getElementById("profile-drawer");
    const isOpen = drawer.classList.toggle("hidden") === false;
    document.getElementById("printer-pill").setAttribute("aria-expanded", String(isOpen));
  });
  document.getElementById("profile-select").addEventListener("change", async (e) => {
    state.activePrinterProfileId = e.currentTarget.value;
    renderPrinterProfiles();
    try {
      if (state.pendingMissingKeys.length === 0) {
        await runPlan(state.template);
      }
      setBanner("ok", `Switched active printer profile to ${state.activePrinterProfileId}.`);
    } catch (err) {
      setBanner("err", err.message);
    }
  });
  document.getElementById("form-profile").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    try {
      const payload = {
        id: form.elements["id"].value.trim().toLowerCase(),
        name: form.elements["name"].value.trim(),
        material: form.elements["material"].value.trim(),
        nozzle_diameter_mm: Number(form.elements["nozzle_diameter_mm"].value),
        u_print_mm: Number(form.elements["u_print_mm"].value),
        min_wall_mm: Number(form.elements["min_wall_mm"].value),
      };
      const saved = await apiJson("/api/printer-profiles", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.activePrinterProfileId = saved.id;
      const listData = await apiJson("/api/printer-profiles");
      state.printerProfiles = listData.printer_profiles || [saved];
      renderPrinterProfiles();
      if (state.pendingMissingKeys.length === 0) {
        await runPlan(state.template);
      }
      setBanner("ok", `Saved and activated printer profile ${saved.id} (effective min wall ${saved.effective_min_wall_mm.toFixed(2)} mm).`);
    } catch (err) {
      setBanner("err", `Profile rejected: ${err.message}`);
    }
  });

  // Stage-1 Manual Calipers vs Photo Intake mode switcher
  document.getElementById("mode-manual").addEventListener("click", () => setInputMode("manual"));
  document.getElementById("mode-intake").addEventListener("click", () => setInputMode("intake"));
  document.getElementById("btn-intake-replay").addEventListener("click", async () => {
    try {
      await runPhotoIntake({ useSampleReplay: true });
    } catch (err) {
      setBanner("err", err.message);
    }
  });
  const btnSpecLookup = document.getElementById("btn-spec-lookup");
  if (btnSpecLookup) {
    btnSpecLookup.addEventListener("click", async () => {
      try {
        await runSpecLookup();
      } catch (err) {
        setBanner("err", err.message);
      }
    });
  }
  const btnResetSession = document.getElementById("btn-intake-reset-session");
  if (btnResetSession) {
    btnResetSession.addEventListener("click", () => {
      resetIntakeSession();
      setBanner("ok", "Intake session reset.");
    });
  }
  document.getElementById("form-intake").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await runPhotoIntake({ useSampleReplay: false });
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  // Workflow rail click jumps cleanly to the right section
  document.getElementById("step-1").addEventListener("click", () => {
    setView("workbench");
    document.getElementById(state.template === "cradle_shim" ? "shim-opening" : "knob-shaft-d").focus();
  });
  document.getElementById("step-2").addEventListener("click", () => {
    setView("workbench");
    if (state.activeBuild && !state.activeBuild.all_gates_passed) {
      const failed = firstFailedGateCheck(state.activeBuild);
      const failedArt = failed
        ? (state.activeBuild.artifacts || []).find((a) => a.label === failed.artifact)
        : null;
      if (failedArt && state.activeArtifactLabel !== failedArt.label) {
        loadArtifactPreview(state.activeBuild, failedArt);
      }
      document.getElementById("gate-sheet").scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    document.getElementById("stl-canvas").scrollIntoView({ behavior: "smooth", block: "center" });
  });
  document.getElementById("step-3").addEventListener("click", () => {
    setView("workbench");
    const sec = document.getElementById("rail-trial-section");
    if (!sec.classList.contains("hidden")) {
      sec.scrollIntoView({ behavior: "smooth", block: "center" });
    } else {
      setBanner("warn", "Build coupons in Step 2 first so you have a build ID to log a physical trial against.");
    }
  });
  document.getElementById("step-4").addEventListener("click", () => {
    setView("history");
  });

  for (const btn of [document.getElementById("tab-shim"), document.getElementById("tab-knob")]) {
    btn.addEventListener("click", async () => {
      setTemplate(btn.dataset.template);
      state.stlLoadSeq += 1;
      state.activeBuild = null;
      state.activeArtifactLabel = null;
      state.mesh = null;
      document.getElementById("artifact-bar").classList.add("hidden");
      document.getElementById("gate-sheet").classList.add("hidden");
      setViewportEmptyMessage(
        "No compiled STL loaded yet",
        "Click Build & Gate Coupons on the left to compile real STEP + STL files and verify every feature check."
      );
      renderStl();
      try {
        await runPlan(state.template);
        setBanner("", "");
      } catch (err) {
        setBanner("err", err.message);
      }
    });
  }

  // Update primary build button label when coupons_only toggles
  document.getElementById("shim-coupons-only").addEventListener("change", (e) => {
    document.getElementById("btn-build-shim").textContent = e.target.checked
      ? "Build & Gate Coupons"
      : "Build Coupons + Full Shim";
  });
  document.getElementById("knob-coupons-only").addEventListener("change", (e) => {
    document.getElementById("btn-build-knob").textContent = e.target.checked
      ? "Build & Gate Coupons"
      : "Build Coupons + Full Knob";
  });

  document.getElementById("form-shim").addEventListener("input", (e) => {
    if (e.target && e.target.name) handleTemplateFormInput("cradle_shim", e.target.name);
  });
  document.getElementById("form-knob").addEventListener("input", (e) => {
    if (e.target && e.target.name) handleTemplateFormInput("d_shaft_knob", e.target.name);
  });

  document.getElementById("btn-plan-shim").addEventListener("click", async () => {
    if (!validateTemplateInputsBeforeAction("cradle_shim")) return;
    try {
      state.stlLoadSeq += 1;
      state.activeBuild = null;
      state.activeArtifactLabel = null;
      state.mesh = null;
      document.getElementById("artifact-bar").classList.add("hidden");
      document.getElementById("gate-sheet").classList.add("hidden");
      setViewportEmptyMessage(
        "No compiled STL loaded yet",
        "Click Build & Gate Coupons on the left to compile real STEP + STL files and verify every feature check."
      );
      renderStl();
      const plan = await runPlan("cradle_shim");
      setBanner(plan.feasible ? "ok" : "err", plan.feasible ? "Updated signed clearance intervals." : "Plan blocked — see details below.");
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("form-shim").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!validateTemplateInputsBeforeAction("cradle_shim")) return;
    const btn = document.getElementById("btn-build-shim");
    btn.disabled = true;
    try {
      setBanner("warn", "Compiling cradle_shim B-rep geometry and running cad_gate...");
      const manifest = await apiJson("/api/build/shim", { method: "POST", body: JSON.stringify(shimPayload(true)) });
      clearEvidenceBindings();
      setBanner(manifest.all_gates_passed ? "ok" : "err", `Built ${manifest.build_id} (${manifest.artifacts.length} artifacts).`);
      await refreshState(manifest.build_id);
    } catch (err) {
      setBanner("err", err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btn-plan-knob").addEventListener("click", async () => {
    if (!validateTemplateInputsBeforeAction("d_shaft_knob")) return;
    try {
      state.stlLoadSeq += 1;
      state.activeBuild = null;
      state.activeArtifactLabel = null;
      state.mesh = null;
      document.getElementById("artifact-bar").classList.add("hidden");
      document.getElementById("gate-sheet").classList.add("hidden");
      setViewportEmptyMessage(
        "No compiled STL loaded yet",
        "Click Build & Gate Coupons on the left to compile real STEP + STL files and verify every feature check."
      );
      renderStl();
      const plan = await runPlan("d_shaft_knob");
      setBanner(plan.feasible ? "ok" : "err", plan.feasible ? "Updated signed D-bore clearance intervals." : "Plan blocked — see details below.");
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("form-knob").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!validateTemplateInputsBeforeAction("d_shaft_knob")) return;
    const btn = document.getElementById("btn-build-knob");
    btn.disabled = true;
    try {
      setBanner("warn", "Compiling d_shaft_knob B-rep geometry and running cross-section bore gate...");
      const manifest = await apiJson("/api/build/knob", { method: "POST", body: JSON.stringify(knobPayload(true)) });
      clearEvidenceBindings();
      setBanner(manifest.all_gates_passed ? "ok" : "err", `Built ${manifest.build_id} (${manifest.artifacts.length} artifacts).`);
      await refreshState(manifest.build_id);
    } catch (err) {
      setBanner("err", err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("trial-build-select").addEventListener("change", (e) => {
    syncTrialSelection(e.currentTarget.value);
  });

  document.getElementById("trial-material").addEventListener("input", (e) => {
    const elInput = e.currentTarget;
    const chosen = state.builds.find((b) => b.build_id === document.getElementById("trial-build-select").value);
    const defaultMat = (chosen && chosen.printer_profile && chosen.printer_profile.material) || "PLA";
    const typed = elInput.value.trim();
    elInput.dataset.userEdited = typed !== "" && typed !== defaultMat ? "true" : "false";
  });

  document.getElementById("form-trial").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    try {
      const sel = JSON.parse(form.elements["variant_label"].value);
      const body = {
        part_build_id: form.elements["part_build_id"].value,
        artifact_role: sel.role,
        variant_label: sel.variant,
        material: form.elements["material"].value.trim() || null,
        print_orientation: form.elements["print_orientation"].value.trim() || null,
        slicer_estimate_seconds: form.elements["slicer_estimate_seconds"].value
          ? Number(form.elements["slicer_estimate_seconds"].value)
          : null,
        seats_fully: form.elements["seats_fully"].checked,
        play_removed: form.elements["play_removed"].checked,
        removable_by_hand: form.elements["removable_by_hand"].checked,
        notes: form.elements["notes"].value.trim(),
      };
      const trial = await apiJson("/api/trials", { method: "POST", body: JSON.stringify(body) });
      form.elements["material"].dataset.userEdited = "false";
      setBanner("ok", `Recorded ${trial.artifact_role} trial ${trial.id} (${trial.verdict}, ${trial.print_orientation}).`);
      await refreshState(trial.part_build_id);
    } catch (err) {
      setBanner("err", `Trial rejected: ${err.message}`);
    }
  });

  // 3D viewport camera controls & presets
  const canvas = document.getElementById("stl-canvas");
  canvas.addEventListener("mousedown", (e) => {
    state.cam.dragging = true;
    state.cam.lastX = e.clientX;
    state.cam.lastY = e.clientY;
  });
  window.addEventListener("mouseup", () => { state.cam.dragging = false; });
  window.addEventListener("mousemove", (e) => {
    if (!state.cam.dragging) return;
    if (state.cam.animFrame) {
      cancelAnimationFrame(state.cam.animFrame);
      state.cam.animFrame = 0;
    }
    setActiveCamPreset(null);
    state.cam.yaw += (e.clientX - state.cam.lastX) * 0.01;
    state.cam.pitch = Math.max(-1.45, Math.min(1.45, state.cam.pitch + (e.clientY - state.cam.lastY) * 0.01));
    state.cam.lastX = e.clientX;
    state.cam.lastY = e.clientY;
    renderStl();
  });
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    state.cam.zoom = Math.max(0.4, Math.min(3.0, state.cam.zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
    renderStl();
  }, { passive: false });

  document.getElementById("cam-iso").addEventListener("click", () => {
    animateCameraTo(0.68, 0.46, 1.0, "iso");
  });
  document.getElementById("cam-top").addEventListener("click", () => {
    animateCameraTo(0.0, 1.56, 1.0, "top");
  });
  document.getElementById("cam-front").addEventListener("click", () => {
    animateCameraTo(0.0, 0.0, 1.0, "front");
  });
  document.getElementById("btn-reset-cam").addEventListener("click", () => {
    animateCameraTo(0.68, 0.46, 1.0, "iso");
  });

  const btnJudge = document.getElementById("btn-run-judge");
  if (btnJudge) {
    btnJudge.addEventListener("click", () => {
      runVirtualJudgeForActiveArtifact();
    });
  }

  window.addEventListener("resize", () => {
    renderStl();
    if (state.activePlan) {
      renderToleranceGauge(state.activePlan, state.template);
    }
  });
}

setupEvents();
refreshState().catch((err) => setBanner("err", `Failed to load workbench state: ${err.message}`));
