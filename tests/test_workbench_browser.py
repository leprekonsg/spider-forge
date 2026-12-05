"""Real headless-Chrome regression tests for workbench UI interactions.

Covers:
  - P1: Switching #trial-build-select syncs orientation hint, context note,
        variant list, and #promote-callout (never promoting the wrong build's trial).
  - P2: Async STL fetch race discards out-of-order responses and clears stale
        meshes on selection change or fetch failure.
  - P2: Workflow rail halts on failed CAD gates instead of directing the user
        to print, pointing to the failed verification certificate check.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from spider_forge.web import create_app


CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]


def _find_chrome() -> str | None:
    for path in CHROME_CANDIDATES:
        if path and Path(path).is_file():
            return path
    return None


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveWorkbenchServer:
    def __init__(self, data_dir: Path):
        self.port = _find_free_port()
        self.app = create_app(data_dir=data_dir)
        self.config = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
        )
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> _LiveWorkbenchServer:
        self.thread.start()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("Timed out starting temporary uvicorn server")

    def __exit__(self, exc_type, exc, tb) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


NODE_CDP_RUNNER = textwrap.dedent(
    r"""
    const { spawn } = require("child_process");
    const fs = require("fs");
    const os = require("os");
    const path = require("path");

    const chromeBin = process.env.CHROME_BIN;
    const baseUrl = process.env.WORKBENCH_URL;
    const scenario = JSON.parse(process.env.SCENARIO_JSON);

    function assert(cond, msg) {
      if (!cond) {
        throw new Error("ASSERTION FAILED: " + msg);
      }
    }

    async function waitForDebuggerUrl(port, timeoutMs = 10000) {
      const start = Date.now();
      while (Date.now() - start < timeoutMs) {
        try {
          const res = await fetch(`http://127.0.0.1:${port}/json/list`);
          if (res.ok) {
            const pages = await res.json();
            const page = pages.find((p) => p.type === "page" && p.webSocketDebuggerUrl);
            if (page) return page.webSocketDebuggerUrl;
          }
        } catch (_) {}
        await new Promise((r) => setTimeout(r, 80));
      }
      throw new Error("Timed out waiting for Chrome CDP endpoint");
    }

    class CDPClient {
      constructor(wsUrl) {
        this.wsUrl = wsUrl;
        this.id = 0;
        this.pending = new Map();
      }
      async connect() {
        await new Promise((resolve, reject) => {
          this.ws = new WebSocket(this.wsUrl);
          this.ws.addEventListener("open", () => resolve());
          this.ws.addEventListener("error", (e) => reject(e));
          this.ws.addEventListener("message", (ev) => {
            const msg = JSON.parse(String(ev.data));
            if (msg.id && this.pending.has(msg.id)) {
              const { resolve: res, reject: rej } = this.pending.get(msg.id);
              this.pending.delete(msg.id);
              if (msg.error) rej(new Error(msg.error.message || JSON.stringify(msg.error)));
              else res(msg.result);
            }
          });
        });
      }
      send(method, params = {}) {
        const id = ++this.id;
        return new Promise((resolve, reject) => {
          this.pending.set(id, { resolve, reject });
          this.ws.send(JSON.stringify({ id, method, params }));
        });
      }
      async evalAsync(expression) {
        const res = await this.send("Runtime.evaluate", {
          expression,
          awaitPromise: true,
          returnByValue: true,
        });
        if (res.exceptionDetails) {
          const text =
            (res.exceptionDetails.exception && res.exceptionDetails.exception.description) ||
            res.exceptionDetails.text ||
            JSON.stringify(res.exceptionDetails);
          throw new Error("Page JS error: " + text);
        }
        return res.result ? res.result.value : undefined;
      }
      close() {
        try { this.ws.close(); } catch (_) {}
      }
    }

    async function main() {
      const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "sf-chrome-"));
      const debugPort = scenario.debug_port;
      const chrome = spawn(
        chromeBin,
        [
          "--headless=new",
          "--disable-gpu",
          "--no-sandbox",
          "--no-first-run",
          "--no-default-browser-check",
          `--remote-debugging-port=${debugPort}`,
          `--user-data-dir=${userDataDir}`,
          "about:blank",
        ],
        { stdio: "ignore" }
      );

      let cdp = null;
      try {
        const wsUrl = await waitForDebuggerUrl(debugPort);
        cdp = new CDPClient(wsUrl);
        await cdp.connect();
        await cdp.send("Page.enable");
        await cdp.send("Runtime.enable");
        await cdp.send("Page.navigate", { url: baseUrl });

        // Wait until app.js finishes initial refreshState() and populates builds
        await cdp.evalAsync(`(async () => {
          const deadline = Date.now() + 8000;
          while (Date.now() < deadline) {
            const sel = document.getElementById("trial-build-select");
            if (sel && sel.options.length >= 2 && document.querySelectorAll(".variant-tab").length >= 3) {
              return true;
            }
            await new Promise((r) => setTimeout(r, 50));
          }
          throw new Error("Workbench did not finish initial load");
        })()`);

        // ------------------------------------------------------------------
        // P1: Switching #trial-build-select syncs note, orientation & Promote
        // ------------------------------------------------------------------
        const p1 = await cdp.evalAsync(`(async () => {
          const buildA = ${JSON.stringify(scenario.build_a_id)};
          const buildB = ${JSON.stringify(scenario.build_b_id)};
          const trialA = ${JSON.stringify(scenario.trial_a_id)};

          const sel = document.getElementById("trial-build-select");
          const orient = document.getElementById("trial-orientation");
          const note = document.getElementById("trial-context-note");
          const promoteBox = document.getElementById("promote-callout");
          const varSel = document.getElementById("trial-variant-select");

          // Select Build A (has passing coupon trialA, flat_front)
          sel.value = buildA;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          const btnA = promoteBox.querySelector("button");
          const stateA = {
            orient: orient.placeholder,
            note: note.textContent,
            promoteHidden: promoteBox.classList.contains("hidden"),
            promoteTrialId: btnA ? btnA.getAttribute("data-trial-id") : null,
            promoteBuildId: btnA ? btnA.getAttribute("data-build-id") : null,
            variants: Array.from(varSel.options).map((o) => o.textContent),
          };

          // Switch to Build B (NO passing coupon yet, cap_down_bore_up)
          sel.value = buildB;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          const btnBNone = promoteBox.querySelector("button");
          const stateBNoTrial = {
            orient: orient.placeholder,
            note: note.textContent,
            promoteHidden: promoteBox.classList.contains("hidden"),
            promoteButtonCount: promoteBox.querySelectorAll("button").length,
            variants: Array.from(varSel.options).map((o) => o.textContent),
          };

          // Record a real passing coupon trial on Build B (looser_0p4mm)
          const respTrialB = await fetch("/api/trials", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              part_build_id: buildB,
              artifact_role: "coupon",
              variant_label: "looser_0p4mm",
              slicer_estimate_seconds: 240,
              seats_fully: true,
              play_removed: true,
              removable_by_hand: true,
            }),
          });
          const trialB = await respTrialB.json();
          await refreshState(buildA);

          // Intercept POST /api/promote to verify exact trial_id dispatched on click
          const promotedIds = [];
          const origFetch = window.fetch.bind(window);
          window.fetch = async (url, opts = {}) => {
            if (url === "/api/promote" && opts.method === "POST") {
              promotedIds.push(JSON.parse(opts.body).trial_id);
              return new Response(JSON.stringify({ detail: "intercepted" }), {
                status: 400,
                headers: { "Content-Type": "application/json" },
              });
            }
            return origFetch(url, opts);
          };

          // Switch from Build A -> Build B and click Promote: MUST send trialB.id
          sel.value = buildB;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          const btnB = promoteBox.querySelector("button");
          const trialBAttr = btnB ? btnB.getAttribute("data-trial-id") : null;
          if (btnB) btnB.click();
          await new Promise((r) => setTimeout(r, 40));

          // Switch back to Build A and click Promote: MUST send trialA
          sel.value = buildA;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
          const btnA2 = promoteBox.querySelector("button");
          if (btnA2) btnA2.click();
          await new Promise((r) => setTimeout(r, 40));

          window.fetch = origFetch;
          return {
            stateA,
            stateBNoTrial,
            trialBId: trialB.id,
            trialBAttr,
            promotedIds,
          };
        })()`);

        assert(p1.stateA.orient === "Auto (flat_front)", `Expected flat_front placeholder, got ${p1.stateA.orient}`);
        assert(p1.stateA.note.includes(scenario.build_a_id), "Build A context note missing build A id");
        assert(!p1.stateA.promoteHidden, "Build A should show promote button");
        assert(p1.stateA.promoteTrialId === scenario.trial_a_id, `Expected trialA id, got ${p1.stateA.promoteTrialId}`);

        assert(p1.stateBNoTrial.orient === "Auto (cap_down_bore_up)", `Expected cap_down_bore_up placeholder, got ${p1.stateBNoTrial.orient}`);
        assert(p1.stateBNoTrial.note.includes(scenario.build_b_id), "Build B context note missing build B id");
        assert(p1.stateBNoTrial.promoteHidden && p1.stateBNoTrial.promoteButtonCount === 0, "Build B without passing coupon must hide Promote button");
        assert(p1.trialBAttr === p1.trialBId, "Promote button after switching to Build B must bind Build B's trial ID");
        assert(
          p1.promotedIds.length === 2 &&
            p1.promotedIds[0] === p1.trialBId &&
            p1.promotedIds[1] === scenario.trial_a_id,
          `Promote clicks sent wrong trial IDs: ${JSON.stringify(p1.promotedIds)}`
        );

        // ------------------------------------------------------------------
        // P2: Async STL race discards stale response & failure clears mesh
        // ------------------------------------------------------------------
        const p2Race = await cdp.evalAsync(`(async () => {
          function makeBinaryStl(dx, dy, dz) {
            const buf = new ArrayBuffer(84 + 50);
            const view = new DataView(buf);
            view.setUint32(80, 1, true);
            const verts = [
              [0, 0, 0],
              [dx, 0, 0],
              [0, dy, dz],
            ];
            let off = 84 + 12;
            for (const v of verts) {
              view.setFloat32(off, v[0], true);
              view.setFloat32(off + 4, v[1], true);
              view.setFloat32(off + 8, v[2], true);
              off += 12;
            }
            return buf;
          }

          const stlSlow = makeBinaryStl(11, 22, 33);
          const stlFast = makeBinaryStl(44, 55, 66);
          let releaseSlow = null;

          const origFetch = window.fetch.bind(window);
          window.fetch = async (url, opts) => {
            if (typeof url === "string" && url.endsWith("coupon_nominal.stl")) {
              await new Promise((r) => { releaseSlow = r; });
              return new Response(stlSlow, { status: 200 });
            }
            if (typeof url === "string" && url.endsWith("coupon_looser_0p2mm.stl")) {
              return new Response(stlFast, { status: 200 });
            }
            if (typeof url === "string" && url.endsWith("coupon_looser_0p4mm.stl")) {
              return new Response("boom", { status: 500 });
            }
            return origFetch(url, opts);
          };

          const tabByLabel = (prefix) =>
            Array.from(document.querySelectorAll(".variant-tab")).find((b) =>
              b.textContent.includes(prefix)
            );

          // Click slow artifact A (coupon_nominal): mesh must clear immediately to loading state
          tabByLabel("coupon_nominal").click();
          await new Promise((r) => setTimeout(r, 20));
          const whileLoading = {
            meshIsNull: state.mesh === null,
            emptyHidden: document.getElementById("viewport-empty").classList.contains("hidden"),
            emptyTitle: document.querySelector("#viewport-empty .empty-title").textContent,
          };

          // Click fast artifact B (coupon_looser_0p2mm) before A resolves
          tabByLabel("coupon_looser_0p2mm").click();
          const waitFast = Date.now() + 3000;
          while (Date.now() < waitFast && (!state.mesh || state.mesh.bbox[0] !== 44)) {
            await new Promise((r) => setTimeout(r, 20));
          }
          const afterFast = {
            title: document.getElementById("viewer-title").textContent,
            bbox: state.mesh ? state.mesh.bbox : null,
            emptyHidden: document.getElementById("viewport-empty").classList.contains("hidden"),
          };

          // Now resolve slow artifact A late: mesh MUST stay B, NOT overwritten by A
          if (releaseSlow) releaseSlow();
          await new Promise((r) => setTimeout(r, 80));
          const afterSlowResolves = {
            title: document.getElementById("viewer-title").textContent,
            bbox: state.mesh ? state.mesh.bbox : null,
          };

          // Click failing artifact C (coupon_looser_0p4mm): stale mesh B must be cleared + failure shown
          tabByLabel("coupon_looser_0p4mm").click();
          const waitFail = Date.now() + 3000;
          while (Date.now() < waitFail && !document.querySelector("#viewport-empty .empty-title").textContent.includes("Failed to load")) {
            await new Promise((r) => setTimeout(r, 20));
          }
          const afterFailure = {
            title: document.getElementById("viewer-title").textContent,
            meshIsNull: state.mesh === null,
            emptyHidden: document.getElementById("viewport-empty").classList.contains("hidden"),
            emptyTitle: document.querySelector("#viewport-empty .empty-title").textContent,
            emptySub: document.querySelector("#viewport-empty .empty-sub").textContent,
          };

          window.fetch = origFetch;
          return { whileLoading, afterFast, afterSlowResolves, afterFailure };
        })()`);

        assert(p2Race.whileLoading.meshIsNull, "Selection change must clear previous mesh immediately");
        assert(!p2Race.whileLoading.emptyHidden && p2Race.whileLoading.emptyTitle.includes("Loading"), "Loading state must be visible while fetching STL");
        assert(
          p2Race.afterFast.title.includes("coupon_looser_0p2mm") &&
            JSON.stringify(p2Race.afterFast.bbox) === JSON.stringify([44, 55, 66]),
          `Expected fast STL [44,55,66], got ${JSON.stringify(p2Race.afterFast)}`
        );
        assert(
          p2Race.afterSlowResolves.title.includes("coupon_looser_0p2mm") &&
            JSON.stringify(p2Race.afterSlowResolves.bbox) === JSON.stringify([44, 55, 66]),
          `Stale slow STL overwrote selected artifact mesh: ${JSON.stringify(p2Race.afterSlowResolves)}`
        );
        assert(
          p2Race.afterFailure.meshIsNull &&
            !p2Race.afterFailure.emptyHidden &&
            p2Race.afterFailure.emptyTitle.includes("Failed to load") &&
            p2Race.afterFailure.emptySub.includes("HTTP 500"),
          `Failed STL fetch did not clear mesh or show error: ${JSON.stringify(p2Race.afterFailure)}`
        );

        // ------------------------------------------------------------------
        // P2: Workflow rail must not direct printing after a failed CAD gate
        // ------------------------------------------------------------------
        const p2Gate = await cdp.evalAsync(`(async () => {
          const templateBuild = JSON.parse(JSON.stringify(state.builds[0]));
          templateBuild.build_id = "bld_failedgate01";
          templateBuild.all_gates_passed = false;
          templateBuild.fit_readiness = "BLOCKED";
          templateBuild.next_step = "CAD/mesh gates failed; fix the failed certificate checks before printing.";
          for (const art of templateBuild.artifacts) {
            art.gate_report.passed = false;
            art.gate_report.feature_checks[0].name = "bore_insertion_path_clear";
            art.gate_report.feature_checks[0].passed = false;
          }

          state.activeBuild = templateBuild;
          renderReadinessFromBuild(templateBuild);
          updateWorkflowStepper();

          const allFailed = {
            gatePill: document.getElementById("pill-cad-gate").textContent,
            s2Classes: Array.from(document.getElementById("step-2").classList),
            s2Sub: document.getElementById("step-2-sub").textContent,
            s3Classes: Array.from(document.getElementById("step-3").classList),
            s3Sub: document.getElementById("step-3-sub").textContent,
          };

          // Also test partial gate failure (1 failed artifact, 1 passing artifact):
          // select the PASSING artifact first, then click Stage 2 and verify
          // the certificate switches to the failed artifact and shows its FAIL check.
          const partialBuild = JSON.parse(JSON.stringify(templateBuild));
          partialBuild.artifacts[1].gate_report.passed = true;
          partialBuild.artifacts[1].gate_report.feature_checks[0].passed = true;
          await loadArtifactPreview(partialBuild, partialBuild.artifacts[1]);

          const beforeStep2Click = {
            activeArtifact: state.activeArtifactLabel,
            gateTitle: document.getElementById("gate-title").textContent,
          };

          document.getElementById("step-2").click();
          const waitStep2 = Date.now() + 3000;
          while (Date.now() < waitStep2 && state.activeArtifactLabel !== "coupon_nominal") {
            await new Promise((r) => setTimeout(r, 20));
          }

          const partialFailed = {
            s2Classes: Array.from(document.getElementById("step-2").classList),
            s2Sub: document.getElementById("step-2-sub").textContent,
            s3Classes: Array.from(document.getElementById("step-3").classList),
            s3Sub: document.getElementById("step-3-sub").textContent,
            beforeStep2Click,
            afterStep2Click: {
              activeArtifact: state.activeArtifactLabel,
              gateTitle: document.getElementById("gate-title").textContent,
              gateTableText: document.getElementById("gate-table-wrap").textContent,
            },
          };

          // ------------------------------------------------------------------
          // P2: Multiple passing coupons on same build — Stage 3 & Promote agree
          // ------------------------------------------------------------------
          const buildA = ${JSON.stringify(scenario.build_a_id)};
          const respTrialA2 = await fetch("/api/trials", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              part_build_id: buildA,
              artifact_role: "coupon",
              variant_label: "looser_0p4mm",
              slicer_estimate_seconds: 280,
              seats_fully: true,
              play_removed: true,
              removable_by_hand: true,
            }),
          });
          const trialA2 = await respTrialA2.json();
          await refreshState(buildA);
          const promoteBtnA2 = document.querySelector("#promote-callout button");
          const multiPassAgreement = {
            latestTrialId: trialA2.id,
            step3Sub: document.getElementById("step-3-sub").textContent,
            promoteBtnText: promoteBtnA2 ? promoteBtnA2.textContent : null,
            promoteTrialId: promoteBtnA2 ? promoteBtnA2.getAttribute("data-trial-id") : null,
          };

          return { allFailed, partialFailed, multiPassAgreement };
        })()`);

        assert(p2Gate.allFailed.gatePill === "GATE FAILED", "Expected GATE FAILED pill");
        assert(!p2Gate.allFailed.s2Classes.includes("done"), "Failed gate must NOT mark step-2 done");
        assert(p2Gate.allFailed.s2Classes.includes("attention"), "Failed gate must mark step-2 attention");
        assert(p2Gate.allFailed.s2Sub.includes("bore_insertion_path_clear"), `Step-2 must name failed check, got: ${p2Gate.allFailed.s2Sub}`);
        assert(
          !p2Gate.allFailed.s3Classes.includes("active") &&
            !p2Gate.allFailed.s3Classes.includes("attention") &&
            !p2Gate.allFailed.s3Sub.toLowerCase().includes("print coupon"),
          `Step-3 must not direct printing on failed gate: ${JSON.stringify(p2Gate.allFailed)}`
        );

        assert(!p2Gate.partialFailed.s2Classes.includes("done") && p2Gate.partialFailed.s2Classes.includes("attention"), "Partial gate failure must keep step-2 in attention");
        assert(!p2Gate.partialFailed.s3Classes.includes("active") && !p2Gate.partialFailed.s3Classes.includes("attention"), "Partial gate failure must not advance rail to step-3");
        assert(p2Gate.partialFailed.s3Sub.includes("coupon_looser_0p2mm"), "Partial gate failure must identify only the passing artifact");
        assert(
          p2Gate.partialFailed.beforeStep2Click.activeArtifact === "coupon_looser_0p2mm" &&
            p2Gate.partialFailed.afterStep2Click.activeArtifact === "coupon_nominal" &&
            p2Gate.partialFailed.afterStep2Click.gateTitle.includes("coupon_nominal") &&
            p2Gate.partialFailed.afterStep2Click.gateTableText.includes("bore_insertion_path_clear") &&
            p2Gate.partialFailed.afterStep2Click.gateTableText.includes("FAIL"),
          `Clicking Stage 2 on partial failure must switch certificate to failed artifact: ${JSON.stringify(p2Gate.partialFailed)}`
        );

        assert(
          p2Gate.multiPassAgreement.step3Sub === "looser_0p4mm PASS" &&
            p2Gate.multiPassAgreement.promoteTrialId === p2Gate.multiPassAgreement.latestTrialId &&
            p2Gate.multiPassAgreement.promoteBtnText.includes("looser_0p4mm"),
          `Stage 3 and Promote disagreed when multiple coupons passed: ${JSON.stringify(p2Gate.multiPassAgreement)}`
        );

        // ------------------------------------------------------------------
        // Phase 3 + P1/P2 Hardening:
        //   - Incomplete photo clears missing fields & blocks build submission
        //   - Photo evidence bound to {template, field, acceptedValue}
        //   - Unsupported Geometry demand log & Printer Profile calibration
        //   - Trial material defaults to selected build's profile (PETG vs PLA)
        // ------------------------------------------------------------------
        const p3 = await cdp.evalAsync(`(async () => {
          // 1. Run Sample Photo Replay -> MISSING_EVIDENCE -> Apply to Caliper Inputs
          document.getElementById("mode-intake").click();
          document.getElementById("btn-intake-replay").click();
          const deadline1 = Date.now() + 5000;
          while (Date.now() < deadline1 && !document.getElementById("btn-apply-intake")) {
            await new Promise((r) => setTimeout(r, 30));
          }
          const intakeHtmlText = document.getElementById("intake-result").textContent;
          document.getElementById("btn-apply-intake").click();
          await new Promise((r) => setTimeout(r, 60));

          const afterApply = {
            intakeHidden: document.getElementById("panel-intake").classList.contains("hidden"),
            openingVal: document.getElementById("shim-opening").value,
            deviceVal: document.getElementById("shim-device").value,
            depthVal: document.getElementById("shim-depth").value,
            deviceMissing: document.getElementById("shim-device").classList.contains("input-missing"),
            depthMissing: document.getElementById("shim-depth").classList.contains("input-missing"),
            readinessPill: document.getElementById("pill-fit-readiness").textContent,
            evidenceBannerText: document.getElementById("evidence-banner").textContent,
            activeShimEvidenceCount: activeEvidenceIdsForTemplate("cradle_shim").length,
          };

          // Attempting to build with missing fields MUST be blocked (0 POST /api/build/shim calls)
          let blockedBuildCalls = 0;
          const origFetch = window.fetch.bind(window);
          window.fetch = async (url, opts = {}) => {
            if (url === "/api/build/shim") blockedBuildCalls += 1;
            return origFetch(url, opts);
          };
          document.getElementById("form-shim").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 40));
          const blockedBanner = document.getElementById("status-banner").textContent;

          // Charging-required cradle missing ONLY bottom_cable_cutout_width_mm must also block build
          applyIntakeToInputs({
            charging_required: true,
            accepted_from_photo: {
              usable_opening_mm: 17.0,
              device_thickness_mm: 11.4,
              slot_width_mm: 78.0,
              insertion_depth_mm: 28.0,
            },
            evidence_by_key: { usable_opening_mm: "e_open", slot_width_mm: "e_slot" },
            route_decision: {
              outcome: "MISSING_EVIDENCE",
              template_name: "cradle_shim",
              missing_keys: ["bottom_cable_cutout_width_mm"],
              questions: [{ key: "bottom_cable_cutout_width_mm", text: "Measure cable cutout width (mm)." }],
            },
          });
          let chargingBlockedCalls = 0;
          window.fetch = async (url, opts = {}) => {
            if (url === "/api/build/shim") chargingBlockedCalls += 1;
            return origFetch(url, opts);
          };
          const chargingPayloadBeforeFix = shimPayload(true);
          document.getElementById("form-shim").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 30));
          const chargingCheck = {
            cutoutVal: document.getElementById("shim-cutout").value,
            cutoutMissing: document.getElementById("shim-cutout").classList.contains("input-missing"),
            payloadChargingRequired: chargingPayloadBeforeFix.charging_required,
            chargingBlockedCalls,
            banner: document.getElementById("status-banner").textContent,
          };
          window.fetch = origFetch;

          // Re-apply sample replay to test editing an accepted field & template switch evidence scoping
          document.getElementById("btn-apply-intake").click();
          await new Promise((r) => setTimeout(r, 30));

          // Editing an accepted photo field invalidates ONLY that field's evidence ID
          const openingEl = document.getElementById("shim-opening");
          openingEl.value = "18.5";
          openingEl.dispatchEvent(new Event("input", { bubbles: true }));
          const evidenceAfterEdit = activeEvidenceIdsForTemplate("cradle_shim").length;

          // Switching to D-Shaft Knob MUST NOT carry over cradle photo evidence
          document.getElementById("tab-knob").click();
          await new Promise((r) => setTimeout(r, 40));
          const knobPayloadAfterSwitch = knobPayload(true);
          const evidenceBannerHiddenOnKnob = document.getElementById("evidence-banner").classList.contains("hidden");

          // Restore shim defaults for subsequent tests
          document.getElementById("tab-shim").click();
          await new Promise((r) => setTimeout(r, 40));
          document.getElementById("shim-opening").value = "17.0";
          document.getElementById("shim-device").value = "11.4";
          document.getElementById("shim-depth").value = "28.0";

          // 2. Route an UNSUPPORTED_GEOMETRY part -> verify it logs into Fit History view
          document.getElementById("mode-intake").click();
          document.getElementById("intake-description").value = "custom hexagonal router dust shoe";
          document.getElementById("btn-intake-run").click();
          const deadline2 = Date.now() + 5000;
          while (Date.now() < deadline2 && !document.getElementById("intake-result").textContent.includes("UNSUPPORTED GEOMETRY")) {
            await new Promise((r) => setTimeout(r, 30));
          }
          const unsupOutcomeText = document.getElementById("intake-result").textContent;
          document.getElementById("nav-history").click();
          await new Promise((r) => setTimeout(r, 40));
          const unsupHistoryText = document.getElementById("unsupported-list").textContent;
          document.getElementById("nav-workbench").click();
          document.getElementById("mode-manual").click();

          // 3. Create & activate a 0.6 mm PETG printer profile, build under it, and verify
          //    trial form defaults material to PETG (not hardcoded PLA) while preserving explicit override
          document.getElementById("printer-pill").click();
          const profForm = document.getElementById("form-profile");
          profForm.elements["id"].value = "fdm_06_petg";
          profForm.elements["name"].value = "0.6 mm PETG";
          profForm.elements["material"].value = "PETG";
          profForm.elements["nozzle_diameter_mm"].value = "0.6";
          profForm.elements["u_print_mm"].value = "0.35";
          profForm.elements["min_wall_mm"].value = "1.6";
          profForm.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          const deadline3 = Date.now() + 5000;
          while (Date.now() < deadline3 && !document.getElementById("printer-pill").textContent.includes("PETG")) {
            await new Promise((r) => setTimeout(r, 30));
          }
          const afterProfile = {
            pillText: document.getElementById("printer-pill").textContent,
            activeProfileId: state.activePrinterProfileId,
            effectiveNote: document.getElementById("profile-effective-note").textContent,
          };

          // Compile a real shim coupon build under fdm_06_petg (PETG)
          const petgBuild = await apiJson("/api/build/shim", {
            method: "POST",
            body: JSON.stringify(shimPayload(true)),
          });
          await refreshState(petgBuild.build_id);

          const matEl = document.getElementById("trial-material");
          const buildSel = document.getElementById("trial-build-select");
          const petgDefaultMat = matEl.value;
          const petgPlaceholder = matEl.placeholder;

          // Switch to Build A (PLA) -> material auto-updates to PLA
          buildSel.value = ${JSON.stringify(scenario.build_a_id)};
          buildSel.dispatchEvent(new Event("change", { bubbles: true }));
          const plaAutoMat = matEl.value;

          // Switch back to PETG build -> material auto-updates back to PETG and records PETG
          buildSel.value = petgBuild.build_id;
          buildSel.dispatchEvent(new Event("change", { bubbles: true }));
          const petgBackMat = matEl.value;

          document.getElementById("form-trial").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
          const deadline4 = Date.now() + 5000;
          while (Date.now() < deadline4 && !state.trials.some((t) => t.part_build_id === petgBuild.build_id)) {
            await new Promise((r) => setTimeout(r, 30));
          }
          const recordedPetgTrial = state.trials.find((t) => t.part_build_id === petgBuild.build_id);

          // Explicit user override ("ASA") must survive switching builds
          matEl.value = "ASA";
          matEl.dispatchEvent(new Event("input", { bubbles: true }));
          buildSel.value = ${JSON.stringify(scenario.build_a_id)};
          buildSel.dispatchEvent(new Event("change", { bubbles: true }));
          const overridePreservedMat = matEl.value;

          return {
            intakeHtmlText,
            afterApply,
            blockedBuildCalls,
            blockedBanner,
            chargingCheck,
            evidenceAfterEdit,
            knobEvidenceIds: knobPayloadAfterSwitch.evidence_ids || [],
            evidenceBannerHiddenOnKnob,
            unsupOutcomeText,
            unsupHistoryText,
            afterProfile,
            trialMaterialCheck: {
              petgDefaultMat,
              petgPlaceholder,
              plaAutoMat,
              petgBackMat,
              recordedMaterial: recordedPetgTrial ? recordedPetgTrial.material : null,
              overridePreservedMat,
            },
          };
        })()`);

        assert(p3.intakeHtmlText.includes("MISSING EVIDENCE"), `Expected MISSING EVIDENCE in intake result: ${p3.intakeHtmlText}`);
        assert(
          p3.afterApply.intakeHidden &&
            p3.afterApply.openingVal === "17" &&
            p3.afterApply.deviceVal === "" &&
            p3.afterApply.depthVal === "" &&
            p3.afterApply.deviceMissing &&
            p3.afterApply.depthMissing &&
            p3.afterApply.readinessPill === "MISSING EVIDENCE" &&
            p3.afterApply.activeShimEvidenceCount === 2 &&
            p3.afterApply.evidenceBannerText.includes("Photo evidence"),
          `Apply to Caliper Inputs must clear missing fields & bind photo evidence: ${JSON.stringify(p3.afterApply)}`
        );
        assert(
          p3.blockedBuildCalls === 0 && p3.blockedBanner.includes("device_thickness_mm"),
          `Build with missing fields was not blocked: calls=${p3.blockedBuildCalls}, banner=${p3.blockedBanner}`
        );
        assert(
          p3.chargingCheck.cutoutVal === "" &&
            p3.chargingCheck.cutoutMissing &&
            p3.chargingCheck.payloadChargingRequired === true &&
            p3.chargingCheck.chargingBlockedCalls === 0 &&
            p3.chargingCheck.banner.includes("bottom_cable_cutout_width_mm"),
          `Charging-required build without cable cutout was not blocked: ${JSON.stringify(p3.chargingCheck)}`
        );
        assert(p3.evidenceAfterEdit === 1, `Editing accepted photo value must drop its evidence ID, got ${p3.evidenceAfterEdit}`);
        assert(
          p3.knobEvidenceIds.length === 0 && p3.evidenceBannerHiddenOnKnob,
          `Cradle evidence leaked into knob template: ${JSON.stringify(p3.knobEvidenceIds)}`
        );
        assert(p3.unsupOutcomeText.includes("UNSUPPORTED GEOMETRY"), "Expected UNSUPPORTED GEOMETRY outcome");
        assert(p3.unsupHistoryText.includes("custom hexagonal router dust shoe"), `Expected logged unsupported request in history: ${p3.unsupHistoryText}`);
        assert(
          p3.afterProfile.activeProfileId === "fdm_06_petg" &&
            p3.afterProfile.pillText.includes("PETG") &&
            p3.afterProfile.pillText.includes("0.6 mm") &&
            p3.afterProfile.effectiveNote.includes("1.80 mm"),
          `Printer profile switch did not update topbar & effective min wall: ${JSON.stringify(p3.afterProfile)}`
        );
        assert(
          p3.trialMaterialCheck.petgDefaultMat === "PETG" &&
            p3.trialMaterialCheck.petgPlaceholder === "Auto (PETG)" &&
            p3.trialMaterialCheck.plaAutoMat === "PLA" &&
            p3.trialMaterialCheck.petgBackMat === "PETG" &&
            p3.trialMaterialCheck.recordedMaterial === "PETG" &&
            p3.trialMaterialCheck.overridePreservedMat === "ASA",
          `Trial material default/override failed: ${JSON.stringify(p3.trialMaterialCheck)}`
        );

        console.log(JSON.stringify({ ok: true }));
      } finally {
        if (cdp) cdp.close();
        const exited = new Promise((resolve) => {
          if (chrome.exitCode !== null || chrome.killed) return resolve();
          chrome.once("exit", resolve);
          setTimeout(resolve, 1500);
        });
        chrome.kill("SIGKILL");
        await exited;
        try {
          fs.rmSync(userDataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 50 });
        } catch (_) {}
      }
    }

    main().catch((err) => {
      console.error(err && err.stack ? err.stack : String(err));
      process.exit(1);
    });
    """
)


def test_workbench_browser_regressions_p1_and_p2(tmp_path: Path):
    chrome_bin = _find_chrome()
    node_bin = shutil.which("node")
    if not chrome_bin or not node_bin:
        pytest.skip("Headless Chrome and Node.js are required for browser regression tests")

    with _LiveWorkbenchServer(tmp_path / "wb") as srv:
        import urllib.request

        def post_json(endpoint: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"{srv.url}{endpoint}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))

        # Build A: cradle_shim (flat_front) with a recorded passing coupon trial
        build_a = post_json(
            "/api/build/shim",
            {
                "usable_opening_mm": 17.0,
                "opening_u_mm": 0.5,
                "device_thickness_mm": 11.4,
                "device_u_mm": 0.3,
                "slot_width_mm": 78.0,
                "slot_width_u_mm": 0.5,
                "insertion_depth_mm": 28.0,
                "insertion_depth_u_mm": 0.5,
                "coupons_only": True,
            },
        )
        trial_a = post_json(
            "/api/trials",
            {
                "part_build_id": build_a["build_id"],
                "artifact_role": "coupon",
                "variant_label": "looser_0p2mm",
                "slicer_estimate_seconds": 300,
                "seats_fully": True,
                "play_removed": True,
                "removable_by_hand": True,
            },
        )

        # Build B: d_shaft_knob (cap_down_bore_up) with NO trials initially
        build_b = post_json(
            "/api/build/knob",
            {
                "shaft_diameter_mm": 6.0,
                "shaft_flat_thickness_mm": 4.5,
                "shaft_length_mm": 12.0,
                "knob_outer_diameter_mm": 22.0,
                "knob_height_mm": 16.0,
                "coupons_only": True,
            },
        )

        scenario = {
            "debug_port": _find_free_port(),
            "build_a_id": build_a["build_id"],
            "trial_a_id": trial_a["id"],
            "build_b_id": build_b["build_id"],
        }

        runner_script = tmp_path / "cdp_runner.js"
        runner_script.write_text(NODE_CDP_RUNNER, encoding="utf-8")

        env = {
            **dict(os.environ),
            "CHROME_BIN": chrome_bin,
            "WORKBENCH_URL": srv.url,
            "SCENARIO_JSON": json.dumps(scenario),
        }
        proc = subprocess.run(
            [node_bin, str(runner_script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Browser regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        assert json.loads(proc.stdout.strip())["ok"] is True
