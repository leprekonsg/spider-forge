"""Bridge from Compatibility Passport (`spec-pass`) SQLite records to Spider Forge requests.

Translates imported Compatibility Passport `configurations` and `VALID` `evidence`
rows (`total_thickness_mm`, `usable_opening_mm`, plus any Spider Forge predicates)
into a routed `PartRequest` with full `evidence_ids` provenance, preserving:
  - strict device/case scoping for thickness (never falling back to another device/case),
  - strict hardware scoping for cradle dimensions (never leaking across cradles/listings),
  - Compatibility Passport's current-revision filtering and multi-claim interval
    combination/conflict detection for `usable_opening_mm`, and
  - `MISSING_EVIDENCE` abstention whenever any critical mating dimension is missing
    or has an unresolved seller-claim conflict.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pydantic import BaseModel, Field

from spider_forge.db import record_measurement_evidence
from spider_forge.router import route_request
from spider_forge.schemas import CradleShimInput, PartRequest, RouteDecision

UNSTATED_SELLER_BOUND_MM = 1.0


class PassportHydrationResult(BaseModel):
    config_id: str | None = None
    config_label: str | None = None
    listing_id: str | None = None
    listing_revision: int | None = None
    charging_required: bool = False
    measurements: dict[str, float] = Field(default_factory=dict)
    uncertainties_mm: dict[str, float] = Field(default_factory=dict)
    evidence_by_key: dict[str, str] = Field(default_factory=dict)
    opening_evidence_ids: list[str] = Field(default_factory=list)
    opening_conflict: str | None = None
    conflicting_evidence_ids: list[str] = Field(default_factory=list)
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


def _valid_numeric_rows(
    conn: sqlite3.Connection,
    predicates: tuple[str, ...],
) -> list[tuple[sqlite3.Row, float, dict[str, Any]]]:
    placeholders = ",".join("?" for _ in predicates)
    rows = conn.execute(
        f"SELECT id, predicate, dependencies_json, value_json, stated_uncertainty_mm, "
        f"applied_source_bound_mm, source, read_label, observed_at, seq "
        f"FROM evidence "
        f"WHERE predicate IN ({placeholders}) AND status = 'VALID' "
        f"ORDER BY COALESCE(seq, 0) DESC, observed_at DESC, rowid DESC",
        predicates,
    ).fetchall()
    out: list[tuple[sqlite3.Row, float, dict[str, Any]]] = []
    for row in rows:
        try:
            val = json.loads(row["value_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(val, (int, float)) or isinstance(val, bool) or float(val) <= 0:
            continue
        out.append((row, float(val), _parse_deps(row["dependencies_json"])))
    return out


def _latest_valid_row(
    conn: sqlite3.Connection,
    predicates: tuple[str, ...],
    *,
    dep_filter: dict[str, Any] | None = None,
) -> sqlite3.Row | None:
    for row, _val, deps in _valid_numeric_rows(conn, predicates):
        if dep_filter and not all(deps.get(k) == v for k, v in dep_filter.items()):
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


def _resolve_listing_and_revision(
    conn: sqlite3.Connection,
    listing_id: str | None,
) -> tuple[str | None, int | None]:
    """Resolve target listing_id and its current (MAX) revision from `listings`."""
    if listing_id is not None:
        row = conn.execute(
            "SELECT MAX(revision) AS rev FROM listings WHERE id = ?",
            (listing_id,),
        ).fetchone()
        if row is None or row["rev"] is None:
            raise ValueError(
                f"Listing '{listing_id}' not found in imported Compatibility Passport."
            )
        return listing_id, int(row["rev"])

    latest_listings = conn.execute(
        "SELECT id, MAX(revision) AS rev FROM listings GROUP BY id ORDER BY MAX(rowid) DESC"
    ).fetchall()
    if not latest_listings:
        return None, None
    rev_by_listing = {str(r["id"]): int(r["rev"]) for r in latest_listings}
    for _row, _val, deps in _valid_numeric_rows(conn, ("usable_opening_mm",)):
        lid = deps.get("listing_id")
        if lid and str(lid) in rev_by_listing:
            cur_rev = rev_by_listing[str(lid)]
            if _matches_listing_revision(deps, cur_rev):
                return str(lid), cur_rev
    first = latest_listings[0]
    return str(first["id"]), int(first["rev"])


def _matches_listing_revision(deps: dict[str, Any], current_rev: int | None) -> bool:
    if current_rev is None:
        return True
    if "revision" in deps and deps["revision"] is not None:
        return deps["revision"] == current_rev
    # Legacy untagged fixtures only apply to revision 1; newer revisions must match explicitly.
    return current_rev == 1


def _resolve_opening_from_passport(
    conn: sqlite3.Connection,
    *,
    resolved_listing_id: str | None,
    resolved_revision: int | None,
    resolved_config_id: str | None,
    unstated_bound_mm: float = UNSTATED_SELLER_BOUND_MM,
) -> tuple[float | None, float | None, list[str], str | None, list[str]]:
    """Resolve `usable_opening_mm` honoring revision filter and Passport claim-interval math.

    Returns `(value_mm, uncertainty_mm, contributing_evidence_ids, conflict_msg, conflicting_ids)`.
    """
    all_rows = _valid_numeric_rows(conn, ("usable_opening_mm",))
    matched_user: list[tuple[sqlite3.Row, float]] = []
    matched_claims: list[tuple[sqlite3.Row, float]] = []

    for row, val, deps in all_rows:
        if resolved_listing_id is not None:
            if deps.get("listing_id") != resolved_listing_id:
                continue
            if not _matches_listing_revision(deps, resolved_revision):
                continue
        else:
            if deps.get("listing_id") is not None:
                continue
        if row["source"] == "USER_MEASUREMENT":
            if deps.get("config_id") in (None, resolved_config_id):
                matched_user.append((row, val))
        else:
            matched_claims.append((row, val))

    # A direct bench measurement for this target listing/revision resolves seller ambiguity.
    if matched_user:
        user_row, user_val = matched_user[0]
        return (
            user_val,
            _extract_uncertainty_mm(user_row, default_mm=0.2),
            [str(user_row["id"])],
            None,
            [],
        )

    if not matched_claims:
        return None, None, [], None, []

    # Preserve chronological order (oldest -> newest) for deterministic provenance.
    ordered_claims = list(reversed(matched_claims))
    claim_ids = [str(r["id"]) for r, _ in ordered_claims]
    intervals: list[tuple[float, float]] = []
    for row, val in ordered_claims:
        default_u = unstated_bound_mm if row["source"] == "SELLER_CLAIM" else 0.5
        u = _extract_uncertainty_mm(row, default_mm=default_u)
        intervals.append((val, u))

    unique_intervals: list[tuple[float, float]] = []
    for pair in intervals:
        if pair not in unique_intervals:
            unique_intervals.append(pair)

    if len(unique_intervals) == 1:
        d, u = unique_intervals[0]
        return d, u, claim_ids, None, []

    lows = [d - u for d, u in unique_intervals]
    highs = [d + u for d, u in unique_intervals]
    lo = round(min(lows), 6)
    hi = round(max(highs), 6)
    disjoint = round(max(lows), 6) > round(min(highs), 6)
    if disjoint:
        rev_label = f" rev {resolved_revision}" if resolved_revision is not None else ""
        conflict_msg = (
            f"Conflicting usable_opening_mm claims on listing '{resolved_listing_id}'{rev_label} "
            f"(disjoint intervals across {len(claim_ids)} claims); measure usable_opening_mm directly."
        )
        return None, None, [], conflict_msg, claim_ids

    mid = round((lo + hi) / 2.0, 6)
    half_width = round((hi - lo) / 2.0, 6)
    return mid, half_width, claim_ids, None, []


def _scoped_cradle_dimension_row(
    conn: sqlite3.Connection,
    key: str,
    *,
    resolved_config_id: str | None,
    resolved_listing_id: str | None,
    resolved_listing_revision: int | None,
) -> sqlite3.Row | None:
    """Read a previously recorded cradle mating dimension scoped strictly to target hardware & revision."""
    for row, _val, deps in _valid_numeric_rows(conn, (key,)):
        row_lid = deps.get("listing_id")
        row_cid = deps.get("config_id")
        if resolved_listing_id is not None:
            if row_lid != resolved_listing_id:
                continue
            if not _matches_listing_revision(deps, resolved_listing_revision):
                continue
            if row_cid is not None and row_cid != resolved_config_id:
                continue
            return row
        if resolved_config_id is not None:
            if row_cid != resolved_config_id or row_lid is not None:
                continue
            return row
        if row_lid is None and row_cid is None:
            return row
    return None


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
    resolved_listing_id, resolved_listing_revision = _resolve_listing_and_revision(conn, listing_id)

    measurements: dict[str, float] = {}
    uncertainties: dict[str, float] = {}
    evidence_by_key: dict[str, str] = {}
    evidence_ids_by_key: dict[str, list[str]] = {}

    # 1. Device + case thickness: strictly scoped to the selected configuration's hardware
    #    (including bare devices where case_boot_id is None). Never fall back to another case.
    thick_row = None
    if config is not None:
        if config["device_id"]:
            thick_row = _latest_valid_row(
                conn,
                ("total_thickness_mm", "device_thickness_mm"),
                dep_filter={
                    "device_id": config["device_id"],
                    "case_boot_id": config["case_boot_id"],
                },
            )
        elif resolved_config_id is not None:
            thick_row = _latest_valid_row(
                conn,
                ("device_thickness_mm", "total_thickness_mm"),
                dep_filter={
                    "config_id": resolved_config_id,
                    "device_id": None,
                    "case_boot_id": config["case_boot_id"],
                },
            )
    else:
        thick_row = _latest_valid_row(conn, ("device_thickness_mm", "total_thickness_mm"))

    if thick_row is not None:
        measurements["device_thickness_mm"] = float(json.loads(thick_row["value_json"]))
        uncertainties["device_thickness_mm"] = _extract_uncertainty_mm(thick_row, default_mm=0.3)
        eid = str(thick_row["id"])
        evidence_by_key["device_thickness_mm"] = eid
        evidence_ids_by_key["device_thickness_mm"] = [eid]

    # 2. Cradle usable opening: current listing revision + Passport claim hull / conflict check.
    (
        opening_val,
        opening_u,
        opening_eids,
        opening_conflict,
        conflicting_eids,
    ) = _resolve_opening_from_passport(
        conn,
        resolved_listing_id=resolved_listing_id,
        resolved_revision=resolved_listing_revision,
        resolved_config_id=resolved_config_id,
    )
    if opening_val is not None and opening_u is not None:
        measurements["usable_opening_mm"] = opening_val
        uncertainties["usable_opening_mm"] = opening_u
        if opening_eids:
            evidence_by_key["usable_opening_mm"] = opening_eids[0]
            evidence_ids_by_key["usable_opening_mm"] = list(opening_eids)

    # 3. Remaining cradle_shim mating dimensions, scoped strictly to target hardware & listing revision.
    for key in ("slot_width_mm", "insertion_depth_mm", "bottom_cable_cutout_width_mm"):
        row = _scoped_cradle_dimension_row(
            conn,
            key,
            resolved_config_id=resolved_config_id,
            resolved_listing_id=resolved_listing_id,
            resolved_listing_revision=resolved_listing_revision,
        )
        if row is not None:
            measurements[key] = float(json.loads(row["value_json"]))
            uncertainties[key] = _extract_uncertainty_mm(row, default_mm=0.5)
            eid = str(row["id"])
            evidence_by_key[key] = eid
            evidence_ids_by_key[key] = [eid]

    # 4. Merge explicit follow-up bench measurements (each recorded with scoped provenance).
    for raw_key, raw_val in (followup_answers or {}).items():
        key = raw_key.strip()
        if not key or raw_val <= 0:
            raise ValueError(
                f"Follow-up measurement '{raw_key}' must be a positive number in mm."
            )
        val = float(raw_val)
        measurements[key] = val
        uncertainties[key] = 0.2
        if key == "usable_opening_mm":
            # Explicit direct bench measurement supersedes any seller-claim conflict.
            opening_conflict = None
            conflicting_eids = []
            opening_eids = []
        if record_followups:
            deps: dict[str, Any] = {
                "config_id": resolved_config_id or "passport_import",
                "listing_id": resolved_listing_id,
            }
            if (
                key in (
                    "usable_opening_mm",
                    "slot_width_mm",
                    "insertion_depth_mm",
                    "bottom_cable_cutout_width_mm",
                )
                and resolved_listing_revision is not None
            ):
                deps["revision"] = resolved_listing_revision
            if key in ("device_thickness_mm", "total_thickness_mm") and config is not None:
                deps["device_id"] = config["device_id"]
                deps["case_boot_id"] = config["case_boot_id"]
            eid = record_measurement_evidence(
                conn,
                predicate=key,
                dependencies=deps,
                value_mm=val,
                uncertainty_mm=uncertainties[key],
                source="USER_MEASUREMENT",
                read_label="passport_followup",
            )
            evidence_by_key[key] = eid
            evidence_ids_by_key[key] = [eid]
            if key == "usable_opening_mm":
                opening_eids = [eid]
        else:
            evidence_by_key.pop(key, None)
            evidence_ids_by_key.pop(key, None)

    evidence_ids: list[str] = []
    for eids in evidence_ids_by_key.values():
        for eid in eids:
            if eid not in evidence_ids:
                evidence_ids.append(eid)

    charging_required = (
        bool(charging_required_override)
        if charging_required_override is not None
        else (
            bool(config["charging_required"])
            if config is not None
            else ("bottom_cable_cutout_width_mm" in measurements)
        )
    )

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
    if opening_conflict and decision.outcome == "MISSING_EVIDENCE":
        decision = decision.model_copy(
            update={"reason": f"{decision.reason} {opening_conflict}"}
        )

    return PassportHydrationResult(
        config_id=resolved_config_id,
        config_label=resolved_config_label,
        listing_id=resolved_listing_id,
        listing_revision=resolved_listing_revision,
        charging_required=charging_required,
        measurements=measurements,
        uncertainties_mm=uncertainties,
        evidence_by_key=evidence_by_key,
        opening_evidence_ids=opening_eids,
        opening_conflict=opening_conflict,
        conflicting_evidence_ids=conflicting_eids,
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
