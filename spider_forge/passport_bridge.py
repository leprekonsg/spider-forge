"""Bridge from Compatibility Passport (`spec-pass`) SQLite records to Spider Forge requests.

Translates imported Compatibility Passport `configurations` and `VALID` `evidence`
rows (`total_thickness_mm`, `usable_opening_mm`, plus any Spider Forge predicates)
into a routed `PartRequest` with full `evidence_ids` provenance, preserving
`MISSING_EVIDENCE` abstention whenever slot width, insertion depth, or a required
charging cable cutout has not been measured yet.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pydantic import BaseModel, Field

from spider_forge.db import record_measurement_evidence
from spider_forge.router import route_request
from spider_forge.schemas import CradleShimInput, PartRequest, RouteDecision


class PassportHydrationResult(BaseModel):
    config_id: str | None = None
    config_label: str | None = None
    listing_id: str | None = None
    charging_required: bool = False
    measurements: dict[str, float] = Field(default_factory=dict)
    uncertainties_mm: dict[str, float] = Field(default_factory=dict)
    evidence_by_key: dict[str, str] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    route_decision: RouteDecision


def _parse_deps(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _extract_uncertainty_mm(row: sqlite3.Row, default_mm: float = 0.5) -> float:
    stated = row["stated_uncertainty_mm"]
    bound = row["applied_source_bound_mm"]
    candidates = [float(x) for x in (stated, bound) if x is not None and float(x) >= 0]
    return max(candidates) if candidates else default_mm


def _latest_valid_row(
    conn: sqlite3.Connection,
    predicates: tuple[str, ...],
    *,
    dep_filter: dict[str, Any] | None = None,
) -> sqlite3.Row | None:
    placeholders = ",".join("?" for _ in predicates)
    rows = conn.execute(
        f"SELECT id, predicate, dependencies_json, value_json, stated_uncertainty_mm, "
        f"applied_source_bound_mm, source, read_label, observed_at, seq "
        f"FROM evidence "
        f"WHERE predicate IN ({placeholders}) AND status = 'VALID' "
        f"ORDER BY COALESCE(seq, 0) DESC, observed_at DESC, rowid DESC",
        predicates,
    ).fetchall()
    for row in rows:
        try:
            val = json.loads(row["value_json"])
        except json.JSONDecodeError:
            continue
        if not isinstance(val, (int, float)) or isinstance(val, bool) or float(val) <= 0:
            continue
        if dep_filter:
            deps = _parse_deps(row["dependencies_json"])
            if not all(deps.get(k) == v for k, v in dep_filter.items()):
                continue
        return row
    return None


def _select_configuration(
    conn: sqlite3.Connection,
    config_id: str | None,
) -> sqlite3.Row | None:
    if config_id is not None:
        row = conn.execute(
            "SELECT * FROM configurations WHERE id = ? ORDER BY revision DESC LIMIT 1",
            (config_id,),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"Configuration '{config_id}' not found in imported Compatibility Passport."
            )
        return row
    return conn.execute(
        "SELECT * FROM configurations "
        "ORDER BY is_active_desk DESC, revision DESC, rowid DESC LIMIT 1"
    ).fetchone()


def extract_cradle_request_from_passport(
    conn: sqlite3.Connection,
    policy: dict,
    *,
    config_id: str | None = None,
    listing_id: str | None = None,
    followup_answers: dict[str, float] | None = None,
    charging_required_override: bool | None = None,
    record_followups: bool = True,
) -> PassportHydrationResult:
    """Hydrate a `cradle_shim` request directly from imported Compatibility Passport tables."""
    config = _select_configuration(conn, config_id)
    resolved_config_id = str(config["id"]) if config is not None else None
    resolved_config_label = str(config["label"]) if config is not None else None

    if listing_id is not None:
        listing_exists = conn.execute(
            "SELECT 1 FROM listings WHERE id = ? LIMIT 1",
            (listing_id,),
        ).fetchone()
        if listing_exists is None:
            raise ValueError(
                f"Listing '{listing_id}' not found in imported Compatibility Passport."
            )

    measurements: dict[str, float] = {}
    uncertainties: dict[str, float] = {}
    evidence_by_key: dict[str, str] = {}

    # 1. Device + case thickness: Compatibility Passport uses `total_thickness_mm`
    thick_row = None
    if config is not None and config["device_id"] and config["case_boot_id"]:
        thick_row = _latest_valid_row(
            conn,
            ("total_thickness_mm", "device_thickness_mm"),
            dep_filter={
                "device_id": config["device_id"],
                "case_boot_id": config["case_boot_id"],
            },
        )
    if thick_row is None:
        thick_row = _latest_valid_row(conn, ("device_thickness_mm", "total_thickness_mm"))
    if thick_row is not None:
        measurements["device_thickness_mm"] = float(json.loads(thick_row["value_json"]))
        uncertainties["device_thickness_mm"] = _extract_uncertainty_mm(thick_row, default_mm=0.3)
        evidence_by_key["device_thickness_mm"] = str(thick_row["id"])

    # 2. Cradle usable opening: optionally scoped to a specific Compatibility Passport listing_id
    opening_row = _latest_valid_row(
        conn,
        ("usable_opening_mm",),
        dep_filter={"listing_id": listing_id} if listing_id is not None else None,
    )
    resolved_listing_id = listing_id
    if opening_row is not None:
        measurements["usable_opening_mm"] = float(json.loads(opening_row["value_json"]))
        uncertainties["usable_opening_mm"] = _extract_uncertainty_mm(opening_row, default_mm=0.5)
        evidence_by_key["usable_opening_mm"] = str(opening_row["id"])
        if resolved_listing_id is None:
            deps = _parse_deps(opening_row["dependencies_json"])
            if deps.get("listing_id"):
                resolved_listing_id = str(deps["listing_id"])

    # 3. Remaining cradle_shim mating dimensions if already recorded in evidence
    for key in ("slot_width_mm", "insertion_depth_mm", "bottom_cable_cutout_width_mm"):
        row = _latest_valid_row(conn, (key,))
        if row is not None:
            measurements[key] = float(json.loads(row["value_json"]))
            uncertainties[key] = _extract_uncertainty_mm(row, default_mm=0.5)
            evidence_by_key[key] = str(row["id"])

    # 4. Merge explicit follow-up bench measurements (each recorded with provenance)
    for raw_key, raw_val in (followup_answers or {}).items():
        key = raw_key.strip()
        if not key or raw_val <= 0:
            raise ValueError(
                f"Follow-up measurement '{raw_key}' must be a positive number in mm."
            )
        val = float(raw_val)
        measurements[key] = val
        uncertainties.setdefault(key, 0.2)
        if record_followups:
            eid = record_measurement_evidence(
                conn,
                predicate=key,
                dependencies={
                    "config_id": resolved_config_id or "passport_import",
                    "listing_id": resolved_listing_id,
                },
                value_mm=val,
                uncertainty_mm=uncertainties[key],
                source="USER_MEASUREMENT",
                read_label="passport_followup",
            )
            evidence_by_key[key] = eid

    charging_required = (
        bool(charging_required_override)
        if charging_required_override is not None
        else (
            bool(config["charging_required"])
            if config is not None
            else ("bottom_cable_cutout_width_mm" in measurements)
        )
    )

    evidence_ids = list(evidence_by_key.values())
    part_req = PartRequest(
        description=(
            f"Compatibility Passport cradle shim ({resolved_config_label})"
            if resolved_config_label
            else "Compatibility Passport cradle shim"
        ),
        part_type="cradle_shim",
        measurements=measurements,
        uncertainties_mm=uncertainties,
        charging_required=charging_required,
        evidence_ids=evidence_ids,
    )
    decision = route_request(part_req, policy)

    return PassportHydrationResult(
        config_id=resolved_config_id,
        config_label=resolved_config_label,
        listing_id=resolved_listing_id,
        charging_required=charging_required,
        measurements=measurements,
        uncertainties_mm=uncertainties,
        evidence_by_key=evidence_by_key,
        evidence_ids=evidence_ids,
        route_decision=decision,
    )


def cradle_shim_input_from_hydration(hydration: PassportHydrationResult) -> CradleShimInput:
    """Construct a validated `CradleShimInput` once `hydration.route_decision.outcome == 'TEMPLATE_MATCH'`."""
    if hydration.route_decision.outcome != "TEMPLATE_MATCH":
        raise ValueError(
            f"Cannot build cradle_shim from incomplete passport hydration "
            f"(outcome={hydration.route_decision.outcome}, "
            f"missing={hydration.route_decision.missing_keys})."
        )
    m = hydration.measurements
    u = hydration.uncertainties_mm
    return CradleShimInput(
        usable_opening_mm=m["usable_opening_mm"],
        opening_u_mm=u.get("usable_opening_mm", 0.5),
        device_thickness_mm=m["device_thickness_mm"],
        device_u_mm=u.get("device_thickness_mm", 0.3),
        slot_width_mm=m["slot_width_mm"],
        slot_width_u_mm=u.get("slot_width_mm", 0.5),
        insertion_depth_mm=m["insertion_depth_mm"],
        insertion_depth_u_mm=u.get("insertion_depth_mm", 0.5),
        charging_required=hydration.charging_required,
        bottom_cable_cutout_width_mm=m.get("bottom_cable_cutout_width_mm"),
        evidence_ids=list(hydration.evidence_ids),
    )
