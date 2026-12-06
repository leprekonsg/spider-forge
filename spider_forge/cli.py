"""Command-line interface for Spider Forge (cradle_shim, d_shaft_knob, intake, trials)."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from pydantic import ValidationError

from spider_forge.benchmark import (
    load_cases,
    load_predictions,
    run_batch_intake,
    save_predictions,
    score_benchmark_suite,
)
from spider_forge.config import (
    default_printer_profile,
    gemini_api_key,
    load_contract,
    maybe_load_local_env,
    offline_replay,
)
from spider_forge.db import (
    connect,
    get_part_build,
    get_print_trial,
    get_printer_profile,
    import_compatibility_passport,
    log_unsupported_request,
    paired_trial_report,
    record_measurement_evidence,
    record_print_trial,
    save_part_build,
    update_part_build_manifest,
)
from spider_forge.intake import (
    PhotoIntakeExtract,
    _mime_for_image,
    advance_intake_session,
    extract_from_photo,
    extract_intake_turn,
    gate_intake_extract,
)
from spider_forge.spec_lookup import (
    lookup_manufacturer_specs,
    record_manufacturer_specs,
)
from spider_forge.virtual_judge import judge_artifact
from spider_forge.passport_bridge import (
    cradle_shim_input_from_hydration,
    extract_cradle_request_from_passport,
)
from spider_forge.router import route_request
from spider_forge.schemas import (
    BuildManifest,
    CradleShimClearancePlan,
    CradleShimInput,
    DShaftKnobClearancePlan,
    DShaftKnobInput,
    PartRequest,
    PrintTrialRecord,
    derive_trial_verdict,
)
from spider_forge.templates.cradle_shim import (
    build_cradle_shim_bundle,
    build_full_shim_from_trial,
)
from spider_forge.templates.d_shaft_knob import (
    build_d_shaft_knob_bundle,
    build_full_knob_from_trial,
)
from spider_forge.tolerance import plan_cradle_shim, plan_d_shaft_knob


def _print_manifest_summary(manifest: BuildManifest) -> None:
    """Print concise status banner to stderr so stdout remains clean machine JSON."""
    p = manifest.clearance_plan
    if isinstance(p, CradleShimClearancePlan):
        detail = (
            f"depth_C_min={p.remaining_clearance_min_mm:.2f} mm "
            f"| lateral_L_min={p.lateral_clearance_min_mm:.2f} mm "
            f"| depth_margin_min={p.depth_margin_min_mm:.2f} mm"
        )
    elif isinstance(p, DShaftKnobClearancePlan):
        detail = (
            f"bore_C_min={p.bore_clearance_min_mm:.2f} mm "
            f"| flat_C_min={p.flat_clearance_min_mm:.2f} mm "
            f"| bore_depth={p.bore_depth_mm:.2f} mm"
        )
    else:
        detail = ""
    print(
        f"[spider-forge] build={manifest.build_id} | template={manifest.template_name} "
        f"| cad_gates_passed={manifest.all_gates_passed} | fit_readiness={manifest.fit_readiness} "
        f"| {detail}",
        file=sys.stderr,
    )
    if manifest.print_condition_mismatches:
        print(
            "[spider-forge] WARNING print_condition_mismatches: "
            + "; ".join(manifest.print_condition_mismatches),
            file=sys.stderr,
        )
    if manifest.geometry_mismatches:
        print(
            "[spider-forge] WARNING geometry_mismatches: "
            + "; ".join(manifest.geometry_mismatches),
            file=sys.stderr,
        )
    print(f"[spider-forge] next: {manifest.next_step}", file=sys.stderr)


def _cmd_route(args: argparse.Namespace) -> int:
    policy = load_contract()
    measurements: dict[str, float | None] = {}
    for flag_attr, key in (
        ("opening_mm", "usable_opening_mm"),
        ("device_thickness_mm", "device_thickness_mm"),
        ("slot_width_mm", "slot_width_mm"),
        ("insertion_depth_mm", "insertion_depth_mm"),
        ("cable_cutout_width_mm", "bottom_cable_cutout_width_mm"),
        ("shaft_diameter_mm", "shaft_diameter_mm"),
        ("shaft_flat_mm", "shaft_flat_thickness_mm"),
        ("shaft_length_mm", "shaft_length_mm"),
        ("knob_od_mm", "knob_outer_diameter_mm"),
        ("knob_height_mm", "knob_height_mm"),
    ):
        val = getattr(args, flag_attr, None)
        if val is not None:
            measurements[key] = val

    req = PartRequest(
        description=args.description,
        part_type=args.part_type,
        measurements=measurements,
        charging_required=args.charging_required,
    )
    decision = route_request(req, policy)
    if decision.should_log_unsupported and args.db:
        conn = connect(args.db)
        try:
            log_unsupported_request(
                conn,
                part_type=req.part_type,
                description=req.description,
                measurements=req.measurements,
                reason=decision.reason,
            )
        finally:
            conn.close()
    print(decision.model_dump_json(indent=2))
    return 0 if decision.outcome == "TEMPLATE_MATCH" else 2


def _shim_input_from_args(args: argparse.Namespace) -> CradleShimInput:
    return CradleShimInput(
        usable_opening_mm=args.opening_mm,
        opening_u_mm=args.opening_u_mm,
        device_thickness_mm=args.device_thickness_mm,
        device_u_mm=args.device_u_mm,
        slot_width_mm=args.slot_width_mm,
        slot_width_u_mm=args.slot_width_u_mm,
        insertion_depth_mm=args.insertion_depth_mm,
        insertion_depth_u_mm=args.insertion_depth_u_mm,
        charging_required=args.charging_required,
        bottom_cable_cutout_width_mm=args.cable_cutout_width_mm,
        retainer_lip=not args.no_retainer_lip,
        target_clearance_mm=args.target_clearance_mm,
    )


def _knob_input_from_args(args: argparse.Namespace) -> DShaftKnobInput:
    return DShaftKnobInput(
        shaft_diameter_mm=args.shaft_diameter_mm,
        shaft_diameter_u_mm=args.shaft_diameter_u_mm,
        shaft_flat_thickness_mm=args.shaft_flat_mm,
        shaft_flat_u_mm=args.shaft_flat_u_mm,
        shaft_length_mm=args.shaft_length_mm,
        shaft_length_u_mm=args.shaft_length_u_mm,
        knob_outer_diameter_mm=args.knob_od_mm,
        knob_height_mm=args.knob_height_mm,
        target_bore_clearance_mm=args.target_bore_clearance_mm,
    )


def _cmd_plan_shim(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    try:
        inputs = _shim_input_from_args(args)
    except (ValidationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    plan = plan_cradle_shim(inputs, profile, policy)
    print(plan.model_dump_json(indent=2))
    return 0 if plan.feasible else 1


def _cmd_build_shim(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    try:
        inputs = _shim_input_from_args(args)
        manifest = build_cradle_shim_bundle(
            inputs,
            profile,
            policy,
            args.out_dir,
            coupons_only=args.coupons_only,
        )
    except (ValidationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    db_path = Path(args.db) if args.db else (Path(args.out_dir) / "forge.db")
    conn = connect(db_path)
    try:
        save_part_build(conn, manifest)
    finally:
        conn.close()

    _print_manifest_summary(manifest)
    print(manifest.model_dump_json(indent=2))
    return 0 if manifest.all_gates_passed else 1


def _cmd_plan_knob(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    try:
        inputs = _knob_input_from_args(args)
    except (ValidationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    plan = plan_d_shaft_knob(inputs, profile, policy)
    print(plan.model_dump_json(indent=2))
    return 0 if plan.feasible else 1


def _cmd_build_knob(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    try:
        inputs = _knob_input_from_args(args)
        manifest = build_d_shaft_knob_bundle(
            inputs,
            profile,
            policy,
            args.out_dir,
            coupons_only=args.coupons_only,
        )
    except (ValidationError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    db_path = Path(args.db) if args.db else (Path(args.out_dir) / "forge.db")
    conn = connect(db_path)
    try:
        save_part_build(conn, manifest)
    finally:
        conn.close()

    _print_manifest_summary(manifest)
    print(manifest.model_dump_json(indent=2))
    return 0 if manifest.all_gates_passed else 1


def _cmd_promote_coupon(args: argparse.Namespace) -> int:
    policy = load_contract()
    conn = connect(args.db)
    try:
        trial = get_print_trial(conn, args.trial_id)
        if trial is None:
            raise ValueError(f"Print trial '{args.trial_id}' not found in database.")
        source_manifest = get_part_build(conn, trial.part_build_id)
        if source_manifest is None:
            raise ValueError(f"Source build '{trial.part_build_id}' not found in database.")

        intended_profile = None
        if any(
            x is not None
            for x in (args.printer_profile_id, args.material, args.slicer_profile)
        ):
            if args.printer_profile_id is not None:
                registered = get_printer_profile(conn, args.printer_profile_id)
                if registered is None:
                    raise ValueError(
                        f"Printer profile '{args.printer_profile_id}' not found in database."
                    )
                base = registered
            else:
                base = source_manifest.printer_profile
            updates = {}
            if args.material is not None:
                updates["material"] = args.material
            if args.slicer_profile is not None:
                updates["slicer_profile"] = args.slicer_profile
            intended_profile = base.model_copy(update=updates) if updates else base

        if source_manifest.template_name == "d_shaft_knob":
            manifest = build_full_knob_from_trial(
                conn,
                trial_id=args.trial_id,
                out_dir=args.out_dir,
                policy=policy,
                intended_profile=intended_profile,
                intended_orientation=args.orientation,
            )
        else:
            manifest = build_full_shim_from_trial(
                conn,
                trial_id=args.trial_id,
                out_dir=args.out_dir,
                policy=policy,
                intended_profile=intended_profile,
                intended_orientation=args.orientation,
            )
    except (ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    _print_manifest_summary(manifest)
    print(manifest.model_dump_json(indent=2))
    return 0 if manifest.all_gates_passed else 1


def _parse_answers(raw_answers: list[str]) -> dict[str, float]:
    parsed: dict[str, float] = {}
    for item in raw_answers:
        if "=" not in item:
            raise ValueError(f"Invalid --answer '{item}'; expected KEY=VALUE_MM.")
        k, v_str = item.split("=", 1)
        k = k.strip()
        if not k:
            raise ValueError(f"Empty key in --answer '{item}'.")
        parsed[k] = float(v_str.strip())
    return parsed


def _cmd_intake_photo(args: argparse.Namespace) -> int:
    """Photo intake -> abstention gate -> optional user answers -> SQLite evidence -> build."""
    policy = load_contract()
    profile = default_printer_profile(policy)
    db_path = (
        Path(args.db)
        if args.db
        else (Path(args.build_out_dir) / "forge.db" if args.build_out_dir else None)
    )

    session_id_out: str | None = None
    turn_count_out: int | None = None
    last_interaction_id_out: str | None = None
    evidence_by_key_out: dict[str, str] = {}

    if args.session_id:
        if db_path is None:
            print("ERROR: --session-id requires --db (or --build-out-dir).", file=sys.stderr)
            return 1
        try:
            answers = _parse_answers(args.answer)
            replay_extract = None
            img_bytes = None
            img_mime = None
            if args.replay and (offline_replay() or not gemini_api_key() or not args.image):
                raw = json.loads(Path(args.replay).read_text(encoding="utf-8"))
                replay_extract = PhotoIntakeExtract.model_validate(raw)
            elif args.image:
                img_path = Path(args.image)
                img_bytes = img_path.read_bytes()
                img_mime = _mime_for_image(img_path)

            conn = connect(db_path)
            try:
                turn = advance_intake_session(
                    conn,
                    policy,
                    session_id=None if args.session_id == "new" else args.session_id,
                    image_bytes=img_bytes,
                    image_mime=img_mime,
                    followup_answers=answers,
                    replay_extract=replay_extract,
                    enable_code_execution=bool(args.enable_code_execution),
                    model=args.model,
                    thinking_level=args.thinking_level,
                )
            finally:
                conn.close()
        except (ValidationError, ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        extract = turn.extract
        gated = turn.gated
        merged_measurements = dict(turn.merged_measurements)
        merged_uncertainties = dict(turn.merged_uncertainties_mm)
        evidence_ids = list(turn.evidence_ids)
        evidence_by_key_out = dict(turn.evidence_by_key)
        decision = turn.route_decision
        session_id_out = turn.session_id
        turn_count_out = turn.turn_count
        last_interaction_id_out = turn.last_interaction_id
    else:
        try:
            if args.enable_code_execution and args.image and not args.replay:
                img_path = Path(args.image)
                extract, last_interaction_id_out = extract_intake_turn(
                    image_bytes=img_path.read_bytes(),
                    mime_type=_mime_for_image(img_path),
                    enable_code_execution=True,
                    model=args.model,
                    thinking_level=args.thinking_level,
                )
            else:
                extract = extract_from_photo(
                    args.image or "replay_placeholder.jpg",
                    model=args.model,
                    thinking_level=args.thinking_level,
                    replay_path=args.replay,
                )
            gated = gate_intake_extract(extract, policy)
            answers = _parse_answers(args.answer)
        except (ValidationError, ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        merged_measurements = dict(gated.accepted_measurements)
        merged_uncertainties = dict(gated.accepted_uncertainties_mm)
        for k, val in answers.items():
            merged_measurements[k] = val
            merged_uncertainties[k] = args.answer_uncertainty_mm

        evidence_ids = []
        if db_path is not None:
            conn = connect(db_path)
            try:
                for k, val in gated.accepted_measurements.items():
                    eid = record_measurement_evidence(
                        conn,
                        predicate=k,
                        dependencies={"source_image": str(args.image or args.replay)},
                        value_mm=val,
                        uncertainty_mm=gated.accepted_uncertainties_mm.get(k),
                        source="MODEL_PHOTO_READ",
                        read_label="photo_intake",
                    )
                    evidence_ids.append(eid)
                    evidence_by_key_out[k] = eid
                for k, val in answers.items():
                    eid = record_measurement_evidence(
                        conn,
                        predicate=k,
                        dependencies={"origin": "followup_answer"},
                        value_mm=val,
                        uncertainty_mm=args.answer_uncertainty_mm,
                        source="USER_MEASUREMENT",
                        read_label="user_followup",
                    )
                    evidence_ids.append(eid)
                    evidence_by_key_out[k] = eid
            finally:
                conn.close()

        req = PartRequest(
            description=extract.description,
            part_type=extract.part_type,
            measurements=dict(merged_measurements),
            uncertainties_mm=dict(merged_uncertainties),
            charging_required=extract.charging_required,
            evidence_ids=evidence_ids,
        )
        decision = route_request(req, policy)

        if decision.should_log_unsupported and db_path is not None:
            conn = connect(db_path)
            try:
                log_unsupported_request(
                    conn,
                    part_type=req.part_type,
                    description=req.description,
                    measurements=req.measurements,
                    reason=decision.reason,
                )
            finally:
                conn.close()

    payload: dict = {
        "accepted_from_photo": gated.accepted_measurements,
        "rejected_from_photo": [r.model_dump() for r in gated.rejected_candidates],
        "user_followup_answers": answers,
        "merged_measurements": merged_measurements,
        "evidence_ids": evidence_ids,
        "route_decision": decision.model_dump(),
        "build_manifest": None,
    }
    if session_id_out is not None:
        payload["session_id"] = session_id_out
        payload["turn_count"] = turn_count_out
        payload["last_interaction_id"] = last_interaction_id_out
        payload["evidence_by_key"] = evidence_by_key_out

    if decision.outcome == "TEMPLATE_MATCH" and args.build_out_dir:
        try:
            if decision.template_name == "cradle_shim":
                shim_inp = CradleShimInput(
                    usable_opening_mm=merged_measurements["usable_opening_mm"],
                    opening_u_mm=merged_uncertainties.get("usable_opening_mm", 0.5),
                    device_thickness_mm=merged_measurements["device_thickness_mm"],
                    device_u_mm=merged_uncertainties.get("device_thickness_mm", 0.3),
                    slot_width_mm=merged_measurements["slot_width_mm"],
                    slot_width_u_mm=merged_uncertainties.get("slot_width_mm", 0.5),
                    insertion_depth_mm=merged_measurements["insertion_depth_mm"],
                    insertion_depth_u_mm=merged_uncertainties.get("insertion_depth_mm", 0.5),
                    charging_required=extract.charging_required,
                    bottom_cable_cutout_width_mm=merged_measurements.get(
                        "bottom_cable_cutout_width_mm"
                    ),
                    evidence_ids=evidence_ids,
                )
                manifest = build_cradle_shim_bundle(
                    shim_inp,
                    profile,
                    policy,
                    args.build_out_dir,
                    coupons_only=True,
                )
            elif decision.template_name == "d_shaft_knob":
                knob_inp = DShaftKnobInput(
                    shaft_diameter_mm=merged_measurements["shaft_diameter_mm"],
                    shaft_diameter_u_mm=merged_uncertainties.get("shaft_diameter_mm", 0.1),
                    shaft_flat_thickness_mm=merged_measurements["shaft_flat_thickness_mm"],
                    shaft_flat_u_mm=merged_uncertainties.get("shaft_flat_thickness_mm", 0.1),
                    shaft_length_mm=merged_measurements["shaft_length_mm"],
                    shaft_length_u_mm=merged_uncertainties.get("shaft_length_mm", 0.3),
                    knob_outer_diameter_mm=merged_measurements["knob_outer_diameter_mm"],
                    knob_height_mm=merged_measurements["knob_height_mm"],
                    evidence_ids=evidence_ids,
                )
                manifest = build_d_shaft_knob_bundle(
                    knob_inp,
                    profile,
                    policy,
                    args.build_out_dir,
                    coupons_only=True,
                )
            else:
                raise ValueError(f"Unsupported template for auto-build: {decision.template_name}")
        except (ValidationError, ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        save_db_path = db_path if db_path is not None else (Path(args.build_out_dir) / "forge.db")
        conn = connect(save_db_path)
        try:
            save_part_build(conn, manifest)
        finally:
            conn.close()
        _print_manifest_summary(manifest)
        payload["build_manifest"] = manifest.model_dump()

    print(json.dumps(payload, indent=2))
    if decision.outcome != "TEMPLATE_MATCH":
        return 2
    if payload["build_manifest"] is not None and not payload["build_manifest"]["all_gates_passed"]:
        return 1
    return 0


def _cmd_record_trial(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    verdict = args.verdict or derive_trial_verdict(
        seats_fully=args.seats_fully,
        play_removed=args.play_removed,
        removable_by_hand=args.removable_by_hand,
    )

    try:
        conn = connect(args.db)
        try:
            source_manifest = get_part_build(conn, args.build_id)
            orientation = args.orientation or (
                source_manifest.intended_print_orientation
                if source_manifest is not None
                else "flat_front"
            )
            trial = PrintTrialRecord(
                id=f"trl_{uuid.uuid4().hex[:12]}",
                part_build_id=args.build_id,
                artifact_role=args.role,
                variant_label=args.variant,
                printer_profile_id=args.printer_profile_id or profile.id,
                material=args.material or profile.material,
                print_orientation=orientation,
                slicer_profile=args.slicer_profile or profile.slicer_profile,
                slicer_estimate_seconds=args.slicer_seconds,
                seats_fully=args.seats_fully,
                play_removed=args.play_removed,
                removable_by_hand=args.removable_by_hand,
                verdict=verdict,
                verdict_override_reason=args.override_reason,
                notes=args.notes,
            )
            record_print_trial(conn, trial)
        finally:
            conn.close()
    except (ValidationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(trial.model_dump_json(indent=2))
    return 0


def _cmd_import_passport(args: argparse.Namespace) -> int:
    policy = load_contract()
    profile = default_printer_profile(policy)
    try:
        followup_answers = _parse_answers(getattr(args, "answer", None) or [])
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    conn = connect(args.db)
    build_manifest = None
    try:
        counts = import_compatibility_passport(conn, args.source_db)
        hydration = extract_cradle_request_from_passport(
            conn,
            policy,
            config_id=getattr(args, "config_id", None),
            listing_id=getattr(args, "listing_id", None),
            followup_answers=followup_answers,
            charging_required_override=True if getattr(args, "charging_required", False) else None,
        )
        if getattr(args, "build_out_dir", None) and hydration.route_decision.outcome == "TEMPLATE_MATCH":
            shim_inputs = cradle_shim_input_from_hydration(hydration)
            build_manifest = build_cradle_shim_bundle(
                shim_inputs,
                profile,
                policy,
                args.build_out_dir,
                coupons_only=bool(getattr(args, "coupons_only", False)),
            )
            save_part_build(conn, build_manifest)
    except (FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    payload = {
        "imported": counts,
        "hydration": hydration.model_dump(mode="json"),
        "build_manifest": build_manifest.model_dump(mode="json") if build_manifest else None,
    }
    print(json.dumps(payload, indent=2))
    if getattr(args, "build_out_dir", None):
        if hydration.route_decision.outcome != "TEMPLATE_MATCH":
            return 2
        if build_manifest is not None and not build_manifest.all_gates_passed:
            return 1
    return 0


def _cmd_trial_report(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    try:
        report = paired_trial_report(conn)
    finally:
        conn.close()
    print(json.dumps(report, indent=2))
    return 0


def _cmd_eval_intake(args: argparse.Namespace) -> int:
    policy = load_contract()
    try:
        cases = load_cases(args.cases)
        preds = load_predictions(args.predictions)
        summary = score_benchmark_suite(cases, preds, policy)
    except (KeyError, ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(summary.model_dump_json(indent=2))
    if args.fail_on_unsupported and summary.total_unsupported_accepted > 0:
        return 1
    return 0


def _cmd_batch_intake(args: argparse.Namespace) -> int:
    policy = load_contract()
    try:
        cases = load_cases(args.cases)
        replay_preds = load_predictions(args.replay) if args.replay else None
        preds = run_batch_intake(
            cases,
            photo_root=args.photo_root,
            model=args.model,
            thinking_level=args.thinking_level,
            replay_predictions=replay_preds,
        )
        save_predictions(preds, args.out)
        if args.score:
            summary = score_benchmark_suite(cases, preds, policy)
            print(summary.model_dump_json(indent=2))
            if args.fail_on_unsupported and summary.total_unsupported_accepted > 0:
                return 1
        else:
            print(
                json.dumps(
                    {"saved_predictions": str(args.out), "cases": len(preds)},
                    indent=2,
                )
            )
    except (KeyError, ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_judge_build(args: argparse.Namespace) -> int:
    """Run printer-free Virtual Judge (4-view STL plate + assembly check + advisory VLM rubric)."""
    conn = connect(args.db)
    try:
        manifest = get_part_build(conn, args.build_id)
        if manifest is None:
            print(f"ERROR: Build '{args.build_id}' not found in {args.db}.", file=sys.stderr)
            return 1
        if args.artifact:
            targets = [a for a in manifest.artifacts if a.label == args.artifact]
            if not targets:
                valid = [a.label for a in manifest.artifacts]
                print(
                    f"ERROR: Artifact '{args.artifact}' not found in build '{args.build_id}'. "
                    f"Valid: {valid}",
                    file=sys.stderr,
                )
                return 1
        else:
            targets = manifest.artifacts[:1]

        results = []
        updated_artifacts = list(manifest.artifacts)
        for target in targets:
            res = judge_artifact(
                manifest,
                target,
                source_photo_path=args.source_photo,
                offline=args.offline,
                model=args.model,
                thinking_level=args.thinking_level,
            )
            results.append(res.model_dump(mode="json"))
            for i, art in enumerate(updated_artifacts):
                if art.label == target.label:
                    updated_artifacts[i] = art.model_copy(
                        update={
                            "gate_report": art.gate_report.model_copy(
                                update={"visual_critique": res.critique}
                            )
                        }
                    )
        updated_manifest = manifest.model_copy(update={"artifacts": updated_artifacts})
        update_part_build_manifest(conn, updated_manifest)
        if updated_artifacts:
            manifest_disk = Path(updated_artifacts[0].stl_path).parent / "manifest.json"
            if manifest_disk.parent.is_dir():
                manifest_disk.write_text(updated_manifest.model_dump_json(indent=2), encoding="utf-8")
    except (ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(json.dumps(results[0] if len(results) == 1 else results, indent=2))
    return 0


def _cmd_lookup_spec(args: argparse.Namespace) -> int:
    """Look up grounded manufacturer dimensions with verbatim quote & URL verification."""
    try:
        result = lookup_manufacturer_specs(
            args.query,
            part_type=args.part_type,
            model=args.model,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    evidence_by_key: dict[str, str] = {}
    if args.db:
        conn = connect(args.db)
        try:
            evidence_by_key = record_manufacturer_specs(
                conn,
                result,
                template_hint=args.part_type or "unspecified",
            )
        finally:
            conn.close()

    payload = result.model_dump(mode="json")
    payload["evidence_by_key"] = evidence_by_key
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from spider_forge.web import create_app

    web_app = create_app(data_dir=args.data_dir)
    uvicorn.run(web_app, host=args.host, port=args.port)
    return 0


def _add_shim_measurement_flags(parser: argparse.ArgumentParser, required: bool) -> None:
    parser.add_argument("--opening-mm", type=float, required=required)
    parser.add_argument("--opening-u-mm", type=float, default=0.5)
    parser.add_argument("--device-thickness-mm", type=float, required=required)
    parser.add_argument("--device-u-mm", type=float, default=0.3)
    parser.add_argument("--slot-width-mm", type=float, required=required)
    parser.add_argument("--slot-width-u-mm", type=float, default=0.5)
    parser.add_argument("--insertion-depth-mm", type=float, required=required)
    parser.add_argument("--insertion-depth-u-mm", type=float, default=0.5)
    parser.add_argument("--charging-required", action="store_true")
    parser.add_argument("--cable-cutout-width-mm", type=float, default=None)
    parser.add_argument("--no-retainer-lip", action="store_true")
    parser.add_argument("--target-clearance-mm", type=float, default=None)


def _add_knob_measurement_flags(parser: argparse.ArgumentParser, required: bool) -> None:
    parser.add_argument("--shaft-diameter-mm", type=float, required=required)
    parser.add_argument("--shaft-diameter-u-mm", type=float, default=0.1)
    parser.add_argument("--shaft-flat-mm", type=float, required=required)
    parser.add_argument("--shaft-flat-u-mm", type=float, default=0.1)
    parser.add_argument("--shaft-length-mm", type=float, required=required)
    parser.add_argument("--shaft-length-u-mm", type=float, default=0.3)
    parser.add_argument("--knob-od-mm", type=float, required=required)
    parser.add_argument("--knob-height-mm", type=float, required=required)
    parser.add_argument("--target-bore-clearance-mm", type=float, default=None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="spider-forge",
        description="Spider Forge: verified, evidence-first parametric CAD.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_route = sub.add_parser("route", help="Route a part request (4-way deterministic gate)")
    p_route.add_argument("--part-type", default=None)
    p_route.add_argument("--description", default="")
    p_route.add_argument("--db", default=None, help="Optional SQLite DB to log unsupported requests")
    _add_shim_measurement_flags(p_route, required=False)
    _add_knob_measurement_flags(p_route, required=False)
    p_route.set_defaults(func=_cmd_route)

    p_intake = sub.add_parser(
        "intake-photo",
        help="Run photo/replay intake abstention gate, answer missing dims, and optionally build coupons",
    )
    p_intake.add_argument("--image", default=None, help="Path to part photo (live mode)")
    p_intake.add_argument("--replay", default=None, help="Path to recorded PhotoIntakeExtract JSON")
    p_intake.add_argument("--model", default=None, help="Gemini model override (default: MODEL_EXTRACT or gemini-4-hydrogen)")
    p_intake.add_argument("--thinking-level", default=None, help="Thinking level override (default: THINKING_EXTRACT or low)")
    p_intake.add_argument(
        "--answer",
        action="append",
        default=[],
        help="Answer a missing measurement as KEY=VALUE_MM (repeatable).",
    )
    p_intake.add_argument("--answer-uncertainty-mm", type=float, default=0.2)
    p_intake.add_argument("--db", default=None, help="Optional SQLite DB to record evidence & builds")
    p_intake.add_argument(
        "--session-id",
        default=None,
        help="Optional intake session ID to resume (or 'new' to start a persisted session; requires --db).",
    )
    p_intake.add_argument(
        "--enable-code-execution",
        action="store_true",
        help="Enable Gemini Python code_execution for analog ruler pixel-to-mm math.",
    )
    p_intake.add_argument(
        "--build-out-dir",
        default=None,
        help="If route resolves to TEMPLATE_MATCH, export coupons into this directory.",
    )
    p_intake.set_defaults(func=_cmd_intake_photo)

    p_spec = sub.add_parser(
        "lookup-spec",
        help="Look up grounded manufacturer dimensions with verbatim quote & URL verification",
    )
    p_spec.add_argument("--query", required=True, help="Hardware model or datasheet search query")
    p_spec.add_argument("--part-type", default=None, help="Optional template hint (cradle_shim or d_shaft_knob)")
    p_spec.add_argument("--db", default=None, help="Optional SQLite DB to record MANUFACTURER_SPEC evidence")
    p_spec.add_argument("--model", default=None, help="Gemini model override (default: MODEL_EXTRACT)")
    p_spec.set_defaults(func=_cmd_lookup_spec)

    p_plan = sub.add_parser("plan-shim", help="Compute signed clearance & coupon schedule for cradle_shim")
    _add_shim_measurement_flags(p_plan, required=True)
    p_plan.set_defaults(func=_cmd_plan_shim)

    p_build = sub.add_parser("build-shim", help="Build cradle_shim coupons (and optionally full shim) and gate")
    _add_shim_measurement_flags(p_build, required=True)
    p_build.add_argument("--out-dir", required=True)
    p_build.add_argument("--db", default=None, help="SQLite DB path (defaults to <out-dir>/forge.db)")
    p_build.add_argument(
        "--coupons-only",
        action="store_true",
        help="Export only the fit-check coupons first; promote the winner with `promote-coupon`.",
    )
    p_build.set_defaults(func=_cmd_build_shim)

    p_plan_k = sub.add_parser("plan-knob", help="Compute signed D-bore clearance & coupon schedule for d_shaft_knob")
    _add_knob_measurement_flags(p_plan_k, required=True)
    p_plan_k.set_defaults(func=_cmd_plan_knob)

    p_build_k = sub.add_parser("build-knob", help="Build d_shaft_knob coupons (and optionally full knob) and gate")
    _add_knob_measurement_flags(p_build_k, required=True)
    p_build_k.add_argument("--out-dir", required=True)
    p_build_k.add_argument("--db", default=None, help="SQLite DB path (defaults to <out-dir>/forge.db)")
    p_build_k.add_argument("--coupons-only", action="store_true")
    p_build_k.set_defaults(func=_cmd_build_knob)

    p_promote = sub.add_parser(
        "promote-coupon",
        help="Generate the final full part (shim or knob) directly from a recorded PASS coupon trial",
    )
    p_promote.add_argument("--db", required=True)
    p_promote.add_argument("--trial-id", required=True)
    p_promote.add_argument("--out-dir", required=True)
    p_promote.add_argument("--printer-profile-id", default=None)
    p_promote.add_argument("--material", default=None)
    p_promote.add_argument("--orientation", default=None)
    p_promote.add_argument("--slicer-profile", default=None)
    p_promote.set_defaults(func=_cmd_promote_coupon)

    p_trial = sub.add_parser("record-trial", help="Log a coupon or full-part physical print trial")
    p_trial.add_argument("--db", required=True)
    p_trial.add_argument("--build-id", required=True)
    p_trial.add_argument("--role", choices=("coupon", "full_part"), required=True)
    p_trial.add_argument("--variant", required=True)
    p_trial.add_argument(
        "--orientation",
        default=None,
        help="Defaults to the source build's intended print orientation when omitted.",
    )
    p_trial.add_argument("--printer-profile-id", default=None)
    p_trial.add_argument("--material", default=None)
    p_trial.add_argument("--slicer-profile", default=None)
    p_trial.add_argument("--slicer-seconds", type=int, default=None)
    p_trial.add_argument("--seats-fully", action="store_true")
    p_trial.add_argument("--play-removed", action="store_true")
    p_trial.add_argument("--removable-by-hand", action="store_true")
    p_trial.add_argument("--verdict", choices=("PASS", "FAIL", "NEEDS_ADJUSTMENT"), default=None)
    p_trial.add_argument(
        "--override-reason",
        default="",
        help="Required when --verdict overrides the observation-derived verdict.",
    )
    p_trial.add_argument("--notes", default="")
    p_trial.set_defaults(func=_cmd_record_trial)

    p_imp = sub.add_parser(
        "import-passport",
        help="Import Compatibility Passport SQLite evidence, hydrate cradle_shim, and optionally build",
    )
    p_imp.add_argument("--source-db", required=True)
    p_imp.add_argument("--db", required=True)
    p_imp.add_argument("--config-id", default=None, help="Specific Compatibility Passport configuration id")
    p_imp.add_argument("--listing-id", default=None, help="Specific Compatibility Passport listing id")
    p_imp.add_argument(
        "--answer",
        action="append",
        default=[],
        help="Follow-up measurement as key=value_mm (repeatable, e.g. --answer slot_width_mm=78.0)",
    )
    p_imp.add_argument("--charging-required", action="store_true")
    p_imp.add_argument("--build-out-dir", default=None)
    p_imp.add_argument("--coupons-only", action="store_true")
    p_imp.set_defaults(func=_cmd_import_passport)

    p_report = sub.add_parser(
        "trial-report",
        help="Summarize paired coupon vs. full-part outcomes, discrepancies, and unsupported requests",
    )
    p_report.add_argument("--db", required=True)
    p_report.set_defaults(func=_cmd_trial_report)

    p_eval = sub.add_parser(
        "eval-intake",
        help="Score Phase-0 paired-photo intake predictions against labeled benchmark cases",
    )
    p_eval.add_argument("--cases", required=True)
    p_eval.add_argument("--predictions", required=True)
    p_eval.add_argument(
        "--fail-on-unsupported",
        action="store_true",
        help="Exit non-zero if any hidden/obscured mating dimension was accepted.",
    )
    p_eval.set_defaults(func=_cmd_eval_intake)

    p_batch = sub.add_parser(
        "batch-intake",
        help="Capture Phase-0 paired-photo extracts (live Gemini or replay) to JSON and optionally score",
    )
    p_batch.add_argument("--cases", required=True)
    p_batch.add_argument("--photo-root", default="benchmarks")
    p_batch.add_argument("--out", required=True)
    p_batch.add_argument("--replay", default=None)
    p_batch.add_argument("--model", default=None, help="Gemini model override (default: MODEL_EXTRACT or gemini-4-hydrogen)")
    p_batch.add_argument("--thinking-level", default=None, help="Thinking level override (default: THINKING_EXTRACT or low)")
    p_batch.add_argument("--score", action="store_true")
    p_batch.add_argument("--fail-on-unsupported", action="store_true")
    p_batch.set_defaults(func=_cmd_batch_intake)

    p_judge = sub.add_parser(
        "judge-build",
        help="Run printer-free Virtual Judge (4-view STL plate + assembly check + advisory Gemini rubric)",
    )
    p_judge.add_argument("--db", required=True)
    p_judge.add_argument("--build-id", required=True)
    p_judge.add_argument("--artifact", default=None, help="Artifact label to judge (defaults to first artifact)")
    p_judge.add_argument("--source-photo", default=None, help="Optional reference photo of the real object")
    p_judge.add_argument("--offline", action="store_true", help="Run deterministic render + assembly check only")
    p_judge.add_argument("--model", default=None, help="Gemini model override (default: MODEL_JUDGE or gemini-4-neon)")
    p_judge.add_argument("--thinking-level", default=None, help="Thinking level override (default: THINKING_JUDGE or medium)")
    p_judge.set_defaults(func=_cmd_judge_build)

    p_serve = sub.add_parser("serve", help="Run the minimal local Spider Forge FastAPI workbench")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.add_argument("--data-dir", default="exports/workbench")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    maybe_load_local_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
