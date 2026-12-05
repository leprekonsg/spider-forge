/* Spider Forge Local Workbench UI — strict DOM API only (zero innerHTML / eval). */
"use strict";

const state = {
  template: "cradle_shim",
  builds: [],
  trials: [],
  activeBuild: null,
  activeArtifactLabel: null,
  mesh: null,
  cam: { yaw: 0.65, pitch: 0.48, zoom: 1.0, dragging: false, lastX: 0, lastY: 0 },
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

function setBanner(kind, message) {
  const banner = document.getElementById("status-banner");
  banner.className = `banner ${kind}`;
  banner.textContent = message;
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

/* ---------- Binary STL Parser + Canvas 2D Isometric/Orbit Renderer ---------- */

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
    const nx = view.getFloat32(offset, true);
    const ny = view.getFloat32(offset + 4, true);
    const nz = view.getFloat32(offset + 8, true);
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
    tris.push({ n: [nx, ny, nz], v: verts });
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
  return {
    tris,
    bbox: [maxX - minX, maxY - minY, maxZ - minZ],
  };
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

function renderStl() {
  const canvas = document.getElementById("stl-canvas");
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  if (!state.mesh) {
    ctx.fillStyle = "#9aa7b8";
    ctx.font = "14px ui-monospace, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.fillText("No STL loaded yet — build a shim or knob to preview.", w / 2, h / 2);
    return;
  }

  const { yaw, pitch, zoom } = state.cam;
  const scale = Math.min(w, h) * 0.62 * zoom;
  const light = [0.4, -0.55, 0.73];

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

    const shade = Math.max(0.18, Math.min(1.0, Math.abs(nx * light[0] + ny * light[1] + nz * light[2]) * 0.85 + 0.18));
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
    const r = Math.round(45 + tri.shade * 95);
    const g = Math.round(130 + tri.shade * 95);
    const b = Math.round(185 + tri.shade * 65);
    ctx.fillStyle = `rgb(${r},${g},${b})`;
    ctx.strokeStyle = "rgba(8, 16, 26, 0.35)";
    ctx.lineWidth = 0.6;
    ctx.beginPath();
    ctx.moveTo(tri.pts[0][0], tri.pts[0][1]);
    ctx.lineTo(tri.pts[1][0], tri.pts[1][1]);
    ctx.lineTo(tri.pts[2][0], tri.pts[2][1]);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
  }
}

async function loadArtifactPreview(build, artifact) {
  state.activeBuild = build;
  state.activeArtifactLabel = artifact.label;
  document.getElementById("viewer-title").textContent = `${build.template_name} · ${artifact.label}`;
  const b = artifact.gate_report.mesh_check.bbox_mm;
  document.getElementById("viewer-meta").textContent =
    `BBox: ${b[0].toFixed(2)} × ${b[1].toFixed(2)} × ${b[2].toFixed(2)} mm · ` +
    `Volume: ${artifact.gate_report.mesh_check.volume_mm3.toFixed(1)} mm³ · ` +
    `Engine: ${artifact.gate_report.mesh_check.engine}`;

  renderArtifacts(build);
  renderGateDetails(artifact);

  if (artifact.stl_url) {
    const resp = await fetch(artifact.stl_url);
    if (resp.ok) {
      const buf = await resp.arrayBuffer();
      state.mesh = parseBinaryStl(buf);
      renderStl();
    }
  }
}

/* ---------- UI Rendering Helpers ---------- */

function badgeClass(readinessOrPass) {
  if (readinessOrPass === true || readinessOrPass === "PASS" || readinessOrPass === "READY_FROM_COUPON" || readinessOrPass === "READY_WORST_CASE_CLEAR") {
    return "badge ok";
  }
  if (readinessOrPass === "COUPON_REQUIRED" || readinessOrPass === "NEEDS_ADJUSTMENT") {
    return "badge warn";
  }
  return "badge err";
}

function renderPlanSummary(plan, templateName) {
  const box = document.getElementById("plan-summary");
  box.classList.remove("hidden");
  const rows = [
    el("div", { className: "kv-line", text: `Interface: ${plan.interface_name} (${plan.basis})` }),
    el("div", { className: "kv-line", text: plan.sign_convention }),
  ];
  if (templateName === "cradle_shim") {
    rows.push(
      el("div", { className: "kv-line", text: `Nominal shim: ${plan.nominal_shim_thickness_mm.toFixed(2)} mm | C_min=${plan.remaining_clearance_min_mm.toFixed(2)} mm | C_max=${plan.remaining_clearance_max_mm.toFixed(2)} mm` }),
      el("div", { className: "kv-line", text: `Width: ${plan.shim_width_mm.toFixed(2)} mm (L_min=${plan.lateral_clearance_min_mm.toFixed(2)} mm) | Height: ${plan.shim_height_mm.toFixed(2)} mm (M_min=${plan.depth_margin_min_mm.toFixed(2)} mm)` })
    );
  } else {
    rows.push(
      el("div", { className: "kv-line", text: `Nominal bore: ${plan.nominal_bore_diameter_mm.toFixed(2)} mm | flat: ${plan.nominal_bore_flat_thickness_mm.toFixed(2)} mm | C_min=${plan.bore_clearance_min_mm.toFixed(2)} mm` }),
      el("div", { className: "kv-line", text: `Bore depth: ${plan.bore_depth_mm.toFixed(2)} mm | Top cap: ${plan.top_cap_thickness_mm.toFixed(2)} mm | Min radial wall: ${plan.outer_wall_min_mm.toFixed(2)} mm` })
    );
  }
  for (const r of plan.blocking_reasons || []) {
    rows.push(el("div", { className: "banner err", text: `BLOCKED: ${r}` }));
  }
  for (const w of plan.warnings || []) {
    rows.push(el("div", { className: "banner warn", text: w }));
  }
  box.replaceChildren(...rows);
}

function renderArtifacts(build) {
  const list = document.getElementById("artifact-list");
  if (!build) {
    list.replaceChildren();
    return;
  }
  const nodes = build.artifacts.map((art) => {
    const dimText = art.shim_thickness_mm !== null
      ? `S=${art.shim_thickness_mm.toFixed(2)} mm`
      : `B=${art.bore_diameter_mm.toFixed(2)} mm, F=${art.bore_flat_thickness_mm.toFixed(2)} mm`;
    const links = [
      el("button", {
        type: "button",
        className: "btn small",
        text: "Preview 3D",
        onClick: () => loadArtifactPreview(build, art),
      }),
    ];
    if (art.stl_url) {
      links.push(el("a", { className: "dl-link", href: art.stl_url, download: "", text: ".stl" }));
    }
    if (art.step_url) {
      links.push(el("a", { className: "dl-link", href: art.step_url, download: "", text: ".step" }));
    }
    if (build.manifest_url) {
      links.push(el("a", { className: "dl-link", href: build.manifest_url, download: "", text: "manifest" }));
    }
    return el(
      "div",
      { className: `artifact-row ${state.activeArtifactLabel === art.label ? "selected" : ""}` },
      [
        el("div", {}, [
          el("span", { className: badgeClass(art.gate_report.passed), text: art.gate_report.passed ? "GATE PASS" : "GATE FAIL" }),
          " ",
          el("strong", { text: art.label }),
          " ",
          el("span", { className: "kv-line", text: `(${art.role}, ${dimText})` }),
        ]),
        el("div", { className: "artifact-links" }, links),
      ]
    );
  });
  list.replaceChildren(...nodes);
}

function renderGateDetails(artifact) {
  const box = document.getElementById("gate-details");
  box.classList.remove("hidden");
  const lines = [
    el("h3", { text: `CAD & Mesh Gate Checks — ${artifact.label}` }),
  ];
  for (const fc of artifact.gate_report.feature_checks) {
    lines.push(
      el("div", { className: "kv-line" }, [
        el("span", { className: badgeClass(fc.passed), text: fc.passed ? "PASS" : "FAIL" }),
        ` ${fc.name}: ${fc.actual} (expected ${fc.expected})`,
      ])
    );
  }
  const mc = artifact.gate_report.mesh_check;
  lines.push(
    el("div", {
      className: "kv-line",
      text: `Mesh (${mc.engine}): watertight=${mc.is_watertight}, volume=${mc.is_volume}, bbox_ok=${mc.bbox_within_tolerance}, tris=${mc.triangle_count}`,
    })
  );
  box.replaceChildren(...lines);
}

function syncTrialSelectors() {
  const buildSel = document.getElementById("trial-build-select");
  const varSel = document.getElementById("trial-variant-select");
  const orientInput = document.getElementById("trial-orientation");

  const prevBuild = buildSel.value;
  buildSel.replaceChildren(
    ...state.builds.map((b) =>
      el("option", { value: b.build_id, text: `${b.build_id} (${b.template_name})` })
    )
  );
  if (prevBuild && state.builds.some((b) => b.build_id === prevBuild)) {
    buildSel.value = prevBuild;
  }

  const chosen = state.builds.find((b) => b.build_id === buildSel.value);
  varSel.replaceChildren();
  if (chosen) {
    orientInput.placeholder = chosen.intended_print_orientation;
    for (const art of chosen.artifacts) {
      const short = art.role === "coupon" ? art.label.replace(/^coupon_/, "") : art.label;
      varSel.appendChild(
        el("option", {
          value: JSON.stringify({ role: art.role, variant: short }),
          text: `${art.role}: ${short}`,
        })
      );
    }
  }
}

function renderHistory(report) {
  const repBox = document.getElementById("trial-report-summary");
  repBox.replaceChildren(
    el("div", {
      className: "kv-line",
      text: `Builds: ${report.total_builds} · Coupon trials: ${report.total_coupon_trials} · Full-part trials: ${report.total_full_part_trials}`,
    }),
    el("div", {
      className: "kv-line",
      text: `Matched discrepancies: ${report.coupon_to_full_part_discrepancies} · Condition-drift failures: ${report.mismatched_condition_failures}`,
    })
  );

  const buildsBox = document.getElementById("builds-list");
  buildsBox.replaceChildren(
    el("h3", { text: "Recent Builds" }),
    ...state.builds.map((b) =>
      el("div", { className: "history-item" }, [
        el("div", {}, [
          el("span", { className: badgeClass(b.fit_readiness), text: b.fit_readiness }),
          " ",
          el("strong", { text: b.build_id }),
          ` · ${b.template_name} v${b.template_version}`,
        ]),
        el("div", { className: "kv-line", text: b.next_step }),
        el("div", { className: "actions" }, [
          el("button", {
            type: "button",
            className: "btn small",
            text: "Inspect Build",
            onClick: () => {
              if (b.artifacts.length > 0) {
                loadArtifactPreview(b, b.artifacts[0]);
              }
            },
          }),
        ]),
      ])
    )
  );

  const trialsBox = document.getElementById("trials-list");
  trialsBox.replaceChildren(
    el("h3", { text: "Recorded Print Trials" }),
    ...state.trials.slice().reverse().map((t) => {
      const children = [
        el("div", {}, [
          el("span", { className: badgeClass(t.verdict), text: t.verdict }),
          " ",
          el("strong", { text: `${t.artifact_role}:${t.variant_label}` }),
          ` (${t.id})`,
        ]),
        el("div", {
          className: "kv-line",
          text: `Build ${t.part_build_id} · ${t.material} · ${t.print_orientation} · seats=${t.seats_fully}, no_play=${t.play_removed}, hand_ok=${t.removable_by_hand}`,
        }),
      ];
      if (t.artifact_role === "coupon" && t.verdict === "PASS" && !t.legacy_unvalidated) {
        children.push(
          el("div", { className: "actions" }, [
            el("button", {
              type: "button",
              className: "btn small",
              text: "Promote Winning Coupon → Full Part",
              onClick: () => handlePromote(t.id),
            }),
          ])
        );
      }
      return el("div", { className: "history-item" }, children);
    })
  );

  syncTrialSelectors();
}

async function refreshState() {
  const data = await apiJson("/api/state");
  const p = data.printer_profile;
  document.getElementById("printer-pill").textContent =
    `${p.name} · nozzle ${p.nozzle_diameter_mm} mm · u_print ±${p.u_print_mm} mm · min wall ${Math.max(2 * p.nozzle_diameter_mm, p.min_wall_perimeters * p.nozzle_diameter_mm, p.min_wall_mm).toFixed(1)} mm`;
  state.builds = data.builds;
  state.trials = data.trials;
  renderHistory(data.trial_report);

  if (!state.activeBuild && state.builds.length > 0 && state.builds[0].artifacts.length > 0) {
    loadArtifactPreview(state.builds[0], state.builds[0].artifacts[0]);
  }
}

/* ---------- Form Parsing & Event Wiring ---------- */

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
  p.charging_required = Boolean(p.bottom_cable_cutout_width_mm);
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
  return readFormNumbers(form, fields);
}

async function handlePromote(trialId) {
  try {
    setBanner("warn", `Promoting coupon trial ${trialId}...`);
    const manifest = await apiJson("/api/promote", {
      method: "POST",
      body: JSON.stringify({ trial_id: trialId }),
    });
    setBanner(
      manifest.fit_readiness === "READY_FROM_COUPON" ? "ok" : "warn",
      `${manifest.build_id} (${manifest.fit_readiness}): ${manifest.next_step}`
    );
    await refreshState();
    if (manifest.artifacts.length > 0) {
      await loadArtifactPreview(manifest, manifest.artifacts[0]);
    }
  } catch (err) {
    setBanner("err", `Promote failed: ${err.message}`);
  }
}

function setupEvents() {
  for (const btn of [document.getElementById("tab-shim"), document.getElementById("tab-knob")]) {
    btn.addEventListener("click", () => {
      state.template = btn.dataset.template;
      document.getElementById("tab-shim").classList.toggle("active", state.template === "cradle_shim");
      document.getElementById("tab-knob").classList.toggle("active", state.template === "d_shaft_knob");
      document.getElementById("form-shim").classList.toggle("hidden", state.template !== "cradle_shim");
      document.getElementById("form-knob").classList.toggle("hidden", state.template !== "d_shaft_knob");
    });
  }

  document.getElementById("btn-plan-shim").addEventListener("click", async () => {
    try {
      const plan = await apiJson("/api/plan/shim", { method: "POST", body: JSON.stringify(shimPayload(false)) });
      renderPlanSummary(plan, "cradle_shim");
      setBanner(plan.feasible ? (plan.binding_risk ? "warn" : "ok") : "err", plan.feasible ? "Cradle shim clearance plan computed." : "Cradle shim blocked — see reasons below.");
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("form-shim").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      setBanner("warn", "Compiling cradle_shim via build123d & running cad_gate...");
      const manifest = await apiJson("/api/build/shim", { method: "POST", body: JSON.stringify(shimPayload(true)) });
      renderPlanSummary(manifest.clearance_plan, "cradle_shim");
      setBanner(manifest.all_gates_passed ? (manifest.fit_readiness === "COUPON_REQUIRED" ? "warn" : "ok") : "err", `${manifest.build_id} (${manifest.fit_readiness}): ${manifest.next_step}`);
      await refreshState();
      if (manifest.artifacts.length > 0) {
        await loadArtifactPreview(manifest, manifest.artifacts[0]);
      }
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("btn-plan-knob").addEventListener("click", async () => {
    try {
      const plan = await apiJson("/api/plan/knob", { method: "POST", body: JSON.stringify(knobPayload(false)) });
      renderPlanSummary(plan, "d_shaft_knob");
      setBanner(plan.feasible ? (plan.binding_risk ? "warn" : "ok") : "err", plan.feasible ? "D-shaft knob clearance plan computed." : "D-shaft knob blocked — see reasons below.");
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("form-knob").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      setBanner("warn", "Compiling d_shaft_knob via build123d & running cross-section bore gate...");
      const manifest = await apiJson("/api/build/knob", { method: "POST", body: JSON.stringify(knobPayload(true)) });
      renderPlanSummary(manifest.clearance_plan, "d_shaft_knob");
      setBanner(manifest.all_gates_passed ? (manifest.fit_readiness === "COUPON_REQUIRED" ? "warn" : "ok") : "err", `${manifest.build_id} (${manifest.fit_readiness}): ${manifest.next_step}`);
      await refreshState();
      if (manifest.artifacts.length > 0) {
        await loadArtifactPreview(manifest, manifest.artifacts[0]);
      }
    } catch (err) {
      setBanner("err", err.message);
    }
  });

  document.getElementById("trial-build-select").addEventListener("change", syncTrialSelectors);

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
      setBanner("ok", `Recorded ${trial.artifact_role} trial ${trial.id} (${trial.verdict}, ${trial.print_orientation}).`);
      await refreshState();
    } catch (err) {
      setBanner("err", `Trial rejected: ${err.message}`);
    }
  });

  const canvas = document.getElementById("stl-canvas");
  canvas.addEventListener("mousedown", (e) => {
    state.cam.dragging = true;
    state.cam.lastX = e.clientX;
    state.cam.lastY = e.clientY;
  });
  window.addEventListener("mouseup", () => { state.cam.dragging = false; });
  window.addEventListener("mousemove", (e) => {
    if (!state.cam.dragging) return;
    state.cam.yaw += (e.clientX - state.cam.lastX) * 0.01;
    state.cam.pitch = Math.max(-1.4, Math.min(1.4, state.cam.pitch + (e.clientY - state.cam.lastY) * 0.01));
    state.cam.lastX = e.clientX;
    state.cam.lastY = e.clientY;
    renderStl();
  });
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    state.cam.zoom = Math.max(0.4, Math.min(3.0, state.cam.zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
    renderStl();
  }, { passive: false });
  document.getElementById("btn-reset-cam").addEventListener("click", () => {
    state.cam.yaw = 0.65;
    state.cam.pitch = 0.48;
    state.cam.zoom = 1.0;
    renderStl();
  });
}

setupEvents();
refreshState().catch((err) => setBanner("err", `Failed to load workbench state: ${err.message}`));
