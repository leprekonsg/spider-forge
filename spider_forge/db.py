"""Shared SQLite Passport for Spider Forge.

Reuses Compatibility Passport's (`spec-pass`) exact `objects`, `listings`,
`configurations`, `evidence`, `evaluations`, and `meta` tables so hardware
measured once can flow straight into CAD builds without schema drift.

Adds Spider Forge tables:
  - `printer_profiles`: calibrated printer + nozzle + slicer profiles
  - `part_builds`: template builds, manifests, clearance reports, gate verdicts
  - `print_trials`: separate records for `coupon` vs `full_part` physical trials
  - `unsupported_requests`: logged template misses to guide future templates
  - `intake_sessions`: stateful multi-turn photo intake sessions (`previous_interaction_id`)
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from spider_forge.schemas import (
    BuildManifest,
    PrinterProfile,
    PrintTrialRecord,
    check_trial_consistency,
    upgrade_manifest_dict,
)

CURRENT_DB_SCHEMA_VERSION = 3

PASSPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    object_type TEXT NOT NULL,
    variant TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS listings (
    id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    raw_text TEXT,
    raw_input_ref TEXT,
    extracted_json TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id, revision)
);
CREATE TABLE IF NOT EXISTS configurations (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    units INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    case_boot_id TEXT,
    cable_id TEXT,
    cradle_id TEXT,
    orientation TEXT NOT NULL DEFAULT 'portrait',
    charging_required INTEGER NOT NULL DEFAULT 0,
    connector_type TEXT NOT NULL DEFAULT 'straight_bottom',
    is_active_desk INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    predicate TEXT NOT NULL,
    dependencies_json TEXT NOT NULL,
    value_json TEXT NOT NULL,
    unit TEXT,
    stated_uncertainty_mm REAL,
    applied_source_bound_mm REAL,
    source TEXT NOT NULL,
    source_phrase TEXT,
    read_label TEXT,
    variant_id TEXT,
    status TEXT NOT NULL,
    observed_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    seq INTEGER
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    configuration_id TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    listing_revision INTEGER NOT NULL,
    internal_verdict TEXT NOT NULL,
    ui_badge TEXT NOT NULL,
    finding_text TEXT NOT NULL,
    lower_mm REAL,
    upper_mm REAL,
    inverse_spec_json TEXT,
    evidence_ids_json TEXT NOT NULL,
    next_action_keys_json TEXT NOT NULL,
    evaluated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""

FORGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS printer_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    nozzle_diameter_mm REAL NOT NULL,
    min_wall_perimeters INTEGER NOT NULL,
    min_wall_mm REAL NOT NULL,
    u_print_mm REAL NOT NULL,
    material TEXT NOT NULL,
    slicer_profile TEXT NOT NULL,
    layer_height_mm REAL NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS part_builds (
    id TEXT PRIMARY KEY,
    template_name TEXT NOT NULL,
    template_version TEXT NOT NULL,
    params_hash TEXT NOT NULL,
    printer_profile_id TEXT NOT NULL,
    source_coupon_trial_id TEXT,
    all_gates_passed INTEGER NOT NULL,
    manifest_json TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS print_trials (
    id TEXT PRIMARY KEY,
    part_build_id TEXT NOT NULL,
    artifact_role TEXT NOT NULL CHECK (artifact_role IN ('coupon', 'full_part')),
    variant_label TEXT NOT NULL,
    printer_profile_id TEXT NOT NULL,
    material TEXT NOT NULL,
    print_orientation TEXT NOT NULL,
    slicer_profile TEXT NOT NULL,
    slicer_estimate_seconds INTEGER,
    seats_fully INTEGER NOT NULL,
    play_removed INTEGER NOT NULL,
    removable_by_hand INTEGER NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'FAIL', 'NEEDS_ADJUSTMENT')),
    verdict_override_reason TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    recorded_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (part_build_id) REFERENCES part_builds(id)
);
CREATE TABLE IF NOT EXISTS unsupported_requests (
    id TEXT PRIMARY KEY,
    part_type TEXT,
    description TEXT NOT NULL,
    measurements_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    logged_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS intake_sessions (
    id TEXT PRIMARY KEY,
    last_interaction_id TEXT,
    model TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    part_type TEXT,
    description TEXT NOT NULL DEFAULT '',
    charging_required INTEGER NOT NULL DEFAULT 0,
    accepted_measurements_json TEXT NOT NULL DEFAULT '{}',
    accepted_uncertainties_json TEXT NOT NULL DEFAULT '{}',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_by_key_json TEXT NOT NULL DEFAULT '{}',
    last_route_json TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

INTAKE_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS intake_sessions (
    id TEXT PRIMARY KEY,
    last_interaction_id TEXT,
    model TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    part_type TEXT,
    description TEXT NOT NULL DEFAULT '',
    charging_required INTEGER NOT NULL DEFAULT 0,
    accepted_measurements_json TEXT NOT NULL DEFAULT '{}',
    accepted_uncertainties_json TEXT NOT NULL DEFAULT '{}',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_by_key_json TEXT NOT NULL DEFAULT '{}',
    last_route_json TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r["name"]) for r in rows}


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply idempotent versioned schema migrations for existing forge.db files."""
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])

    # Migration 1 -> 2 (also handles unversioned v0 databases from commit 3684f61)
    if version < 2:
        with conn:
            pb_cols = _table_columns(conn, "part_builds")
            if pb_cols and "source_coupon_trial_id" not in pb_cols:
                conn.execute("ALTER TABLE part_builds ADD COLUMN source_coupon_trial_id TEXT")

            pt_cols = _table_columns(conn, "print_trials")
            if pt_cols and "verdict_override_reason" not in pt_cols:
                conn.execute(
                    "ALTER TABLE print_trials ADD COLUMN verdict_override_reason TEXT NOT NULL DEFAULT ''"
                )

            conn.execute("PRAGMA user_version = 2")
            conn.execute(
                "INSERT INTO meta (k, v) VALUES ('forge_db_schema_version', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (json.dumps(2),),
            )
        version = 2

    # Migration 2 -> 3: stateful multi-turn photo intake sessions
    if version < 3:
        with conn:
            conn.execute(INTAKE_SESSIONS_DDL)
            conn.execute(f"PRAGMA user_version = {CURRENT_DB_SCHEMA_VERSION}")
            conn.execute(
                "INSERT INTO meta (k, v) VALUES ('forge_db_schema_version', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (json.dumps(CURRENT_DB_SCHEMA_VERSION),),
            )


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(PASSPORT_SCHEMA)
    conn.executescript(FORGE_SCHEMA)
    _migrate(conn)
    return conn


def _dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _next_evidence_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM evidence").fetchone()
    return int(row[0])


def upsert_object(
    conn: sqlite3.Connection,
    *,
    object_id: str,
    name: str,
    object_type: str,
    variant: str = "std",
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO objects (id, name, object_type, variant) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, object_type=excluded.object_type, "
            "variant=excluded.variant",
            (object_id, name, object_type, variant),
        )


def record_measurement_evidence(
    conn: sqlite3.Connection,
    *,
    predicate: str,
    dependencies: dict,
    value_mm: float,
    uncertainty_mm: float | None = None,
    source: str = "USER_MEASUREMENT",
    read_label: str = "user_entry",
) -> str:
    eid = uuid.uuid4().hex
    with conn:
        conn.execute(
            "INSERT INTO evidence (id, predicate, dependencies_json, value_json, unit, "
            "stated_uncertainty_mm, source, read_label, status, seq) "
            "VALUES (?, ?, ?, ?, 'mm', ?, ?, ?, 'VALID', ?)",
            (
                eid,
                predicate,
                _dumps(dependencies),
                json.dumps(value_mm),
                uncertainty_mm,
                source,
                read_label,
                _next_evidence_seq(conn),
            ),
        )
    return eid


def upsert_printer_profile(conn: sqlite3.Connection, profile: PrinterProfile) -> None:
    with conn:
        conn.execute(
            "INSERT INTO printer_profiles (id, name, nozzle_diameter_mm, min_wall_perimeters, "
            "min_wall_mm, u_print_mm, material, slicer_profile, layer_height_mm) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
            "nozzle_diameter_mm=excluded.nozzle_diameter_mm, "
            "min_wall_perimeters=excluded.min_wall_perimeters, "
            "min_wall_mm=excluded.min_wall_mm, u_print_mm=excluded.u_print_mm, "
            "material=excluded.material, slicer_profile=excluded.slicer_profile, "
            "layer_height_mm=excluded.layer_height_mm, updated_at=CURRENT_TIMESTAMP",
            (
                profile.id,
                profile.name,
                profile.nozzle_diameter_mm,
                profile.min_wall_perimeters,
                profile.min_wall_mm,
                profile.u_print_mm,
                profile.material,
                profile.slicer_profile,
                profile.layer_height_mm,
            ),
        )


def get_printer_profile(conn: sqlite3.Connection, profile_id: str) -> PrinterProfile | None:
    row = conn.execute(
        "SELECT id, name, nozzle_diameter_mm, min_wall_perimeters, min_wall_mm, "
        "u_print_mm, material, slicer_profile, layer_height_mm "
        "FROM printer_profiles WHERE id = ?",
        (profile_id,),
    ).fetchone()
    if row is None:
        return None
    return PrinterProfile(
        id=row["id"],
        name=row["name"],
        nozzle_diameter_mm=float(row["nozzle_diameter_mm"]),
        min_wall_perimeters=int(row["min_wall_perimeters"]),
        min_wall_mm=float(row["min_wall_mm"]),
        u_print_mm=float(row["u_print_mm"]),
        material=row["material"],
        slicer_profile=row["slicer_profile"],
        layer_height_mm=float(row["layer_height_mm"]),
    )


def list_printer_profiles(
    conn: sqlite3.Connection,
    default_profile: PrinterProfile | None = None,
) -> list[PrinterProfile]:
    if default_profile is not None and get_printer_profile(conn, default_profile.id) is None:
        upsert_printer_profile(conn, default_profile)
    rows = conn.execute(
        "SELECT id, name, nozzle_diameter_mm, min_wall_perimeters, min_wall_mm, "
        "u_print_mm, material, slicer_profile, layer_height_mm "
        "FROM printer_profiles ORDER BY id ASC"
    ).fetchall()
    profiles = [
        PrinterProfile(
            id=r["id"],
            name=r["name"],
            nozzle_diameter_mm=float(r["nozzle_diameter_mm"]),
            min_wall_perimeters=int(r["min_wall_perimeters"]),
            min_wall_mm=float(r["min_wall_mm"]),
            u_print_mm=float(r["u_print_mm"]),
            material=r["material"],
            slicer_profile=r["slicer_profile"],
            layer_height_mm=float(r["layer_height_mm"]),
        )
        for r in rows
    ]
    if default_profile is not None:
        profiles.sort(key=lambda p: (0 if p.id == default_profile.id else 1, p.id))
    return profiles


def ensure_printer_profile(conn: sqlite3.Connection, profile: PrinterProfile) -> None:
    """Insert a printer profile only when its ID does not yet exist in the registry.

    Prevents historical or promoted build snapshots from overwriting an active
    calibrated profile saved under the same ID.
    """
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO printer_profiles (id, name, nozzle_diameter_mm, "
            "min_wall_perimeters, min_wall_mm, u_print_mm, material, slicer_profile, "
            "layer_height_mm) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                profile.id,
                profile.name,
                profile.nozzle_diameter_mm,
                profile.min_wall_perimeters,
                profile.min_wall_mm,
                profile.u_print_mm,
                profile.material,
                profile.slicer_profile,
                profile.layer_height_mm,
            ),
        )


def save_part_build(conn: sqlite3.Connection, manifest: BuildManifest) -> str:
    ensure_printer_profile(conn, manifest.printer_profile)
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO part_builds (id, template_name, template_version, "
            "params_hash, printer_profile_id, source_coupon_trial_id, all_gates_passed, "
            "manifest_json, evidence_ids_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                manifest.build_id,
                manifest.template_name,
                manifest.template_version,
                manifest.params_hash,
                manifest.printer_profile.id,
                manifest.source_coupon_trial_id,
                1 if manifest.all_gates_passed else 0,
                manifest.model_dump_json(),
                _dumps(manifest.evidence_ids),
            ),
        )
    return manifest.build_id


def update_part_build_manifest(conn: sqlite3.Connection, manifest: BuildManifest) -> None:
    """Update stored manifest JSON in place (preserves created_at and foreign-key references)."""
    with conn:
        conn.execute(
            "UPDATE part_builds SET manifest_json = ? WHERE id = ?",
            (manifest.model_dump_json(), manifest.build_id),
        )


def get_part_build(conn: sqlite3.Connection, build_id: str) -> BuildManifest | None:
    row = conn.execute(
        "SELECT manifest_json FROM part_builds WHERE id = ?", (build_id,)
    ).fetchone()
    if row is None:
        return None
    raw = json.loads(row["manifest_json"])
    return BuildManifest.model_validate(upgrade_manifest_dict(raw))


def _validate_trial_against_manifest(
    manifest: BuildManifest,
    trial: PrintTrialRecord,
) -> str:
    """Verify trial role and variant exist in the build manifest; return canonical variant label."""
    valid_labels: list[str] = []
    for art in manifest.artifacts:
        if art.role != trial.artifact_role:
            continue
        valid_labels.append(art.label)
        short = art.label.removeprefix("coupon_") if art.role == "coupon" else art.label
        if trial.variant_label in (art.label, short):
            return short if art.role == "coupon" else art.label
    raise ValueError(
        f"Variant '{trial.variant_label}' with role '{trial.artifact_role}' does not exist in "
        f"build '{manifest.build_id}'. Valid {trial.artifact_role} artifacts: "
        f"{valid_labels or ['(none built)']}"
    )


def record_print_trial(conn: sqlite3.Connection, trial: PrintTrialRecord) -> str:
    if trial.legacy_unvalidated or trial.consistency_issues:
        raise ValueError(
            "Cannot record an unvalidated or inconsistent trial: "
            + "; ".join(trial.consistency_issues or ["legacy_unvalidated=True"])
        )
    manifest = get_part_build(conn, trial.part_build_id)
    if manifest is None:
        raise ValueError(f"Part build '{trial.part_build_id}' not found in database.")
    canonical_variant = _validate_trial_against_manifest(manifest, trial)

    with conn:
        conn.execute(
            "INSERT INTO print_trials (id, part_build_id, artifact_role, variant_label, "
            "printer_profile_id, material, print_orientation, slicer_profile, "
            "slicer_estimate_seconds, seats_fully, play_removed, removable_by_hand, "
            "verdict, verdict_override_reason, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                trial.id,
                trial.part_build_id,
                trial.artifact_role,
                canonical_variant,
                trial.printer_profile_id,
                trial.material,
                trial.print_orientation,
                trial.slicer_profile,
                trial.slicer_estimate_seconds,
                1 if trial.seats_fully else 0,
                1 if trial.play_removed else 0,
                1 if trial.removable_by_hand else 0,
                trial.verdict,
                trial.verdict_override_reason,
                trial.notes,
            ),
        )
    return trial.id


def _row_to_trial(r: sqlite3.Row) -> PrintTrialRecord:
    seats_fully = bool(r["seats_fully"])
    play_removed = bool(r["play_removed"])
    removable_by_hand = bool(r["removable_by_hand"])
    verdict = r["verdict"]
    override_reason = r["verdict_override_reason"]
    issues = check_trial_consistency(
        seats_fully=seats_fully,
        play_removed=play_removed,
        removable_by_hand=removable_by_hand,
        verdict=verdict,
        verdict_override_reason=override_reason,
    )
    return PrintTrialRecord(
        id=r["id"],
        part_build_id=r["part_build_id"],
        artifact_role=r["artifact_role"],
        variant_label=r["variant_label"],
        printer_profile_id=r["printer_profile_id"],
        material=r["material"],
        print_orientation=r["print_orientation"],
        slicer_profile=r["slicer_profile"],
        slicer_estimate_seconds=r["slicer_estimate_seconds"],
        seats_fully=seats_fully,
        play_removed=play_removed,
        removable_by_hand=removable_by_hand,
        verdict=verdict,
        verdict_override_reason=override_reason,
        notes=r["notes"],
        legacy_unvalidated=bool(issues),
        consistency_issues=issues,
    )


def get_print_trial(conn: sqlite3.Connection, trial_id: str) -> PrintTrialRecord | None:
    row = conn.execute("SELECT * FROM print_trials WHERE id = ?", (trial_id,)).fetchone()
    return _row_to_trial(row) if row is not None else None


def list_print_trials(
    conn: sqlite3.Connection,
    *,
    part_build_id: str | None = None,
    artifact_role: str | None = None,
) -> list[PrintTrialRecord]:
    clauses: list[str] = []
    params: list = []
    if part_build_id is not None:
        clauses.append("part_build_id = ?")
        params.append(part_build_id)
    if artifact_role is not None:
        clauses.append("artifact_role = ?")
        params.append(artifact_role)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM print_trials {where} ORDER BY recorded_at ASC, rowid ASC",
        params,
    ).fetchall()
    return [_row_to_trial(r) for r in rows]


def log_unsupported_request(
    conn: sqlite3.Connection,
    *,
    part_type: str | None,
    description: str,
    measurements: dict,
    reason: str,
) -> str:
    rid = uuid.uuid4().hex
    with conn:
        conn.execute(
            "INSERT INTO unsupported_requests (id, part_type, description, measurements_json, reason) "
            "VALUES (?, ?, ?, ?, ?)",
            (rid, part_type, description, _dumps(measurements), reason),
        )
    return rid


def list_unsupported_requests(conn: sqlite3.Connection, *, limit: int = 25) -> list[dict]:
    rows = conn.execute(
        "SELECT id, part_type, description, measurements_json, reason, logged_at "
        "FROM unsupported_requests ORDER BY logged_at DESC, rowid DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "part_type": r["part_type"],
            "description": r["description"],
            "measurements": json.loads(r["measurements_json"]),
            "reason": r["reason"],
            "logged_at": r["logged_at"],
        }
        for r in rows
    ]


def get_intake_session(conn: sqlite3.Connection, session_id: str) -> dict | None:
    """Load a persisted multi-turn photo intake session by ID, or None if missing."""
    row = conn.execute(
        "SELECT id, last_interaction_id, model, turn_count, part_type, description, "
        "charging_required, accepted_measurements_json, accepted_uncertainties_json, "
        "evidence_ids_json, evidence_by_key_json, last_route_json, created_at, updated_at "
        "FROM intake_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "last_interaction_id": row["last_interaction_id"],
        "model": row["model"],
        "turn_count": int(row["turn_count"]),
        "part_type": row["part_type"],
        "description": row["description"],
        "charging_required": bool(row["charging_required"]),
        "accepted_measurements": {
            str(k): float(v)
            for k, v in json.loads(row["accepted_measurements_json"]).items()
        },
        "accepted_uncertainties_mm": {
            str(k): float(v)
            for k, v in json.loads(row["accepted_uncertainties_json"]).items()
        },
        "evidence_ids": [str(x) for x in json.loads(row["evidence_ids_json"])],
        "evidence_by_key": {
            str(k): str(v) for k, v in json.loads(row["evidence_by_key_json"]).items()
        },
        "last_route": json.loads(row["last_route_json"]) if row["last_route_json"] else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def save_intake_session(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    last_interaction_id: str | None,
    model: str | None,
    turn_count: int,
    part_type: str | None,
    description: str,
    charging_required: bool,
    accepted_measurements: dict[str, float],
    accepted_uncertainties_mm: dict[str, float],
    evidence_ids: list[str],
    evidence_by_key: dict[str, str],
    last_route: dict | None,
) -> str:
    """Create or update a persisted multi-turn photo intake session."""
    with conn:
        conn.execute(
            "INSERT INTO intake_sessions ("
            "id, last_interaction_id, model, turn_count, part_type, description, "
            "charging_required, accepted_measurements_json, accepted_uncertainties_json, "
            "evidence_ids_json, evidence_by_key_json, last_route_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "last_interaction_id=excluded.last_interaction_id, "
            "model=excluded.model, "
            "turn_count=excluded.turn_count, "
            "part_type=excluded.part_type, "
            "description=excluded.description, "
            "charging_required=excluded.charging_required, "
            "accepted_measurements_json=excluded.accepted_measurements_json, "
            "accepted_uncertainties_json=excluded.accepted_uncertainties_json, "
            "evidence_ids_json=excluded.evidence_ids_json, "
            "evidence_by_key_json=excluded.evidence_by_key_json, "
            "last_route_json=excluded.last_route_json, "
            "updated_at=CURRENT_TIMESTAMP",
            (
                session_id,
                last_interaction_id,
                model,
                int(turn_count),
                part_type,
                description,
                1 if charging_required else 0,
                _dumps(accepted_measurements),
                _dumps(accepted_uncertainties_mm),
                _dumps(evidence_ids),
                _dumps(evidence_by_key),
                _dumps(last_route) if last_route is not None else None,
            ),
        )
    return session_id


def import_compatibility_passport(
    target_conn: sqlite3.Connection,
    source_db_path: str | Path,
) -> dict[str, int]:
    """Import objects, configurations, listings, and evidence from a Compatibility Passport DB."""
    src_path = Path(source_db_path)
    if not src_path.is_file():
        raise FileNotFoundError(f"Source Compatibility Passport DB not found: {src_path}")
    src = sqlite3.connect(f"file:{src_path.resolve()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    counts = {"objects": 0, "configurations": 0, "listings": 0, "evidence": 0}
    try:
        present = {
            str(r[0])
            for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        with target_conn:
            if "objects" in present:
                for row in src.execute(
                    "SELECT id, name, object_type, variant, revision FROM objects"
                ):
                    target_conn.execute(
                        "INSERT OR REPLACE INTO objects (id, name, object_type, variant, revision) "
                        "VALUES (?, ?, ?, ?, ?)",
                        tuple(row),
                    )
                    counts["objects"] += 1
            if "configurations" in present:
                for row in src.execute(
                    "SELECT id, label, units, device_id, case_boot_id, cable_id, cradle_id, "
                    "orientation, charging_required, connector_type, is_active_desk, revision "
                    "FROM configurations"
                ):
                    target_conn.execute(
                        "INSERT OR REPLACE INTO configurations (id, label, units, device_id, "
                        "case_boot_id, cable_id, cradle_id, orientation, charging_required, "
                        "connector_type, is_active_desk, revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple(row),
                    )
                    counts["configurations"] += 1
            if "listings" in present:
                for row in src.execute(
                    "SELECT id, revision, title, source_kind, raw_text, raw_input_ref, extracted_json, created_at "
                    "FROM listings"
                ):
                    target_conn.execute(
                        "INSERT OR REPLACE INTO listings (id, revision, title, source_kind, raw_text, "
                        "raw_input_ref, extracted_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        tuple(row),
                    )
                    counts["listings"] += 1
            if "evidence" in present:
                for row in src.execute(
                    "SELECT id, predicate, dependencies_json, value_json, unit, stated_uncertainty_mm, "
                    "applied_source_bound_mm, source, source_phrase, read_label, variant_id, status, "
                    "observed_at, seq FROM evidence"
                ):
                    target_conn.execute(
                        "INSERT OR REPLACE INTO evidence (id, predicate, dependencies_json, value_json, "
                        "unit, stated_uncertainty_mm, applied_source_bound_mm, source, source_phrase, "
                        "read_label, variant_id, status, observed_at, seq) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple(row),
                    )
                    counts["evidence"] += 1
    finally:
        src.close()
    return counts


def latest_valid_evidence_mm(
    conn: sqlite3.Connection,
    *,
    predicate: str,
) -> tuple[float | None, float | None, str | None]:
    """Return `(value_mm, stated_uncertainty_mm, evidence_id)` for the newest VALID row."""
    row = conn.execute(
        "SELECT id, value_json, stated_uncertainty_mm FROM evidence "
        "WHERE predicate = ? AND status = 'VALID' "
        "ORDER BY COALESCE(seq, 0) DESC, observed_at DESC LIMIT 1",
        (predicate,),
    ).fetchone()
    if row is None:
        return None, None, None
    val = json.loads(row["value_json"])
    return (float(val) if val is not None else None), row["stated_uncertainty_mm"], row["id"]


def _compare_recorded_trials(
    coupon_trial: PrintTrialRecord,
    full_trial: PrintTrialRecord,
) -> list[str]:
    """Compare actual recorded print conditions between a coupon trial and a full-part trial."""
    diffs: list[str] = []
    if coupon_trial.printer_profile_id.strip() != full_trial.printer_profile_id.strip():
        diffs.append(
            f"printer_profile_id: coupon='{coupon_trial.printer_profile_id}' "
            f"vs full_part='{full_trial.printer_profile_id}'"
        )
    if coupon_trial.material.strip().lower() != full_trial.material.strip().lower():
        diffs.append(
            f"material: coupon='{coupon_trial.material}' vs full_part='{full_trial.material}'"
        )
    if coupon_trial.print_orientation.strip().lower() != full_trial.print_orientation.strip().lower():
        diffs.append(
            f"print_orientation: coupon='{coupon_trial.print_orientation}' "
            f"vs full_part='{full_trial.print_orientation}'"
        )
    if coupon_trial.slicer_profile.strip().lower() != full_trial.slicer_profile.strip().lower():
        diffs.append(
            f"slicer_profile: coupon='{coupon_trial.slicer_profile}' "
            f"vs full_part='{full_trial.slicer_profile}'"
        )
    return diffs


def paired_trial_report(conn: sqlite3.Connection) -> dict:
    """Summarize coupon vs. promoted full-part fit outcomes and template demand.

    Compares actual recorded print conditions between the source coupon trial
    and the full-part trial, distinguishing matched-condition coupon-to-part
    discrepancies from failures where print conditions or geometry changed.
    """
    trials = list_print_trials(conn)
    trials_by_id = {t.id: t for t in trials}

    build_rows = conn.execute(
        "SELECT id, template_name, template_version, source_coupon_trial_id, manifest_json "
        "FROM part_builds ORDER BY created_at ASC, rowid ASC"
    ).fetchall()
    builds_by_id: dict[str, dict] = {}
    for r in build_rows:
        manifest = BuildManifest.model_validate(upgrade_manifest_dict(json.loads(r["manifest_json"])))
        builds_by_id[r["id"]] = {
            "build_id": r["id"],
            "template_name": r["template_name"],
            "template_version": r["template_version"],
            "source_coupon_trial_id": r["source_coupon_trial_id"],
            "fit_readiness": manifest.fit_readiness,
            "print_condition_mismatches": manifest.print_condition_mismatches,
            "geometry_mismatches": manifest.geometry_mismatches,
        }

    paired_outcomes: list[dict] = []
    matched_discrepancy_count = 0
    mismatched_failure_count = 0
    total_failed_after_coupon_pass = 0

    for trial in trials:
        if trial.artifact_role != "full_part":
            continue
        b_info = builds_by_id.get(trial.part_build_id, {})
        src_coupon_id = b_info.get("source_coupon_trial_id")
        src_coupon = trials_by_id.get(src_coupon_id) if src_coupon_id else None
        recorded_diffs = (
            _compare_recorded_trials(src_coupon, trial) if src_coupon is not None else []
        )
        promo_diffs = list(b_info.get("print_condition_mismatches", []))
        geom_diffs = list(b_info.get("geometry_mismatches", []))
        any_condition_or_geom_change = bool(recorded_diffs or promo_diffs or geom_diffs)

        failed_after_pass = bool(
            src_coupon is not None
            and src_coupon.verdict == "PASS"
            and trial.verdict != "PASS"
        )
        matched_discrepancy = failed_after_pass and (not any_condition_or_geom_change)
        mismatched_failure = failed_after_pass and any_condition_or_geom_change

        if failed_after_pass:
            total_failed_after_coupon_pass += 1
        if matched_discrepancy:
            matched_discrepancy_count += 1
        if mismatched_failure:
            mismatched_failure_count += 1

        paired_outcomes.append(
            {
                "full_part_trial_id": trial.id,
                "full_part_build_id": trial.part_build_id,
                "full_part_verdict": trial.verdict,
                "full_part_observations": {
                    "seats_fully": trial.seats_fully,
                    "play_removed": trial.play_removed,
                    "removable_by_hand": trial.removable_by_hand,
                },
                "source_coupon_trial_id": src_coupon_id,
                "source_coupon_variant": src_coupon.variant_label if src_coupon else None,
                "source_coupon_verdict": src_coupon.verdict if src_coupon else None,
                "coupon_passed_full_part_failed": failed_after_pass,
                "matched_condition_discrepancy": matched_discrepancy,
                "mismatched_condition_failure": mismatched_failure,
                "recorded_trial_condition_mismatches": recorded_diffs,
                "promotion_print_condition_mismatches": promo_diffs,
                "geometry_mismatches": geom_diffs,
            }
        )

    unsupported_rows = conn.execute(
        "SELECT COALESCE(part_type, 'unspecified') AS part_type, COUNT(*) AS cnt "
        "FROM unsupported_requests GROUP BY COALESCE(part_type, 'unspecified') ORDER BY cnt DESC"
    ).fetchall()

    return {
        "total_builds": len(builds_by_id),
        "total_coupon_trials": sum(1 for t in trials if t.artifact_role == "coupon"),
        "total_full_part_trials": sum(1 for t in trials if t.artifact_role == "full_part"),
        "legacy_inconsistent_trials": [t.id for t in trials if t.legacy_unvalidated],
        "coupon_to_full_part_discrepancies": matched_discrepancy_count,
        "mismatched_condition_failures": mismatched_failure_count,
        "total_failed_full_part_after_coupon_pass": total_failed_after_coupon_pass,
        "paired_outcomes": paired_outcomes,
        "unsupported_request_counts": {r["part_type"]: int(r["cnt"]) for r in unsupported_rows},
    }
