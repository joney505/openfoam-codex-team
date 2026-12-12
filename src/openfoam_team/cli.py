from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence

from .agent_status import human_status
from .run_store import RunStore
from .storage import initialize_case, load_config, validate_case_relative
from .resources import schema_path


def queue_submission(**options):
    from .submission import queue_submission as execute
    return execute(**options)


MB_BYTES = 1024 * 1024


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="openfoam-team")
    commands = result.add_subparsers(dest="command", required=True)
    audit = commands.add_parser("solver-dossier-check", help="audit registered solver documentation")
    audit.add_argument("--case", required=True, type=Path)
    audit.add_argument("--artifact-id", required=True)
    audit.add_argument("--final", action="store_true")
    references = commands.add_parser("solver-add-references", help="append existing local docs without changing artifact identity")
    references.add_argument("--case", required=True, type=Path)
    references.add_argument("--artifact-id", required=True)
    references.add_argument("--expected-sha256", required=True)
    references.add_argument("--reference", action="append", required=True)
    init = commands.add_parser("init", help="initialize task/ and log/ in a case")
    init.add_argument("--case", required=True, type=Path)
    init.add_argument(
        "--run-script",
        default="run_case.sh",
        help="case-relative primary run script writer must create and runner must launch",
    )
    init.add_argument(
        "--mesh-script",
        default="validate_mesh.sh",
        help="case-relative mesh generation and check script writer must create",
    )
    init.add_argument(
        "--clean-script",
        default="clean_case.sh",
        help="case-relative runtime-result cleanup script writer must create",
    )
    init.add_argument(
        "--runner-script",
        action="append",
        default=[],
        help="case-relative script runner may edit; repeat as needed",
    )
    init.add_argument(
        "--case-collection-dir",
        default="",
        help="absolute parent containing cases and the fixed shared localSolver directory",
    )
    init.add_argument(
        "--openfoam-bashrc",
        default="",
        help="absolute OpenFOAM bashrc path used by the recovery service",
    )
    init.add_argument("--workflow-log-max-files", type=int, default=120)
    init.add_argument("--workflow-log-max-mb", type=int, default=1024)
    init.add_argument("--solver-evidence-target-steps", type=int, default=200)
    init.add_argument("--solver-evidence-batch-scan-mb", type=int, default=256)
    init.add_argument("--solver-evidence-total-scan-mb", type=int, default=16384)
    init.add_argument("--solver-evidence-max-seconds", type=int, default=900)
    init.add_argument("--codex-retry-max-attempts", type=int, default=3)
    init.add_argument("--codex-retry-initial-delay", type=int, default=15)
    init.add_argument("--codex-retry-max-delay", type=int, default=60)
    init.add_argument("--codex-retry-max-total-seconds", type=int, default=180)
    init.add_argument("--agent-timeout-seconds", type=int, default=1800)
    init.add_argument("--mineru-enabled", choices=("true", "false"), default="true")
    init.add_argument("--reader-document-mode", choices=("preprocess", "preparsed"), default="preprocess",
                      help="preprocess documents or directly read an already parsed directory")
    init.add_argument("--mineru-mcp-url", default="http://127.0.0.1:8001/mcp")
    init.add_argument("--mineru-output-dir", default="papers/mineru_output")
    init.add_argument("--mineru-retry-max-attempts", type=int, default=3)
    init.add_argument("--mineru-retry-initial-delay", type=int, default=5)
    init.add_argument("--mineru-retry-max-delay", type=int, default=30)
    init.add_argument("--mineru-retry-max-total-seconds", type=int, default=90)
    init.add_argument("--mineru-fallback-enabled", choices=("true", "false"), default="true")
    init.add_argument("--mineru-allow-url", choices=("true", "false"), default="false")
    init.add_argument("--mineru-max-file-mb", type=int, default=512)
    init.add_argument("--mineru-max-batch-files", type=int, default=20)
    init.add_argument(
        "--reconstruct-policy",
        choices=("latest", "all", "none"),
        default="latest",
    )
    init.add_argument(
        "--use-performance-report", choices=("true", "false"), default="false"
    )
    init.add_argument("--performance-report-dir", default="")
    init.add_argument("--allow-solver-compile", action="store_true")
    run = commands.add_parser("submit", help="submit a condition and requirement")
    run.add_argument("--case", required=True, type=Path)
    request_group = run.add_mutually_exclusive_group(required=True)
    request_group.add_argument("--request")
    request_group.add_argument("--request-file", type=Path)
    run.add_argument("--max-cycles", type=int, default=3)
    run.add_argument("--model", default=None)
    run.add_argument("--allow-active-run", action="store_true")
    run.add_argument(
        "--reader-dir",
        action="append",
        default=[],
        help="explicitly enable reader for this case-relative directory; repeatable",
    )
    run.add_argument(
        "--detach",
        action="store_true",
        help="persist the request, start a detached workflow worker, and return",
    )
    run.add_argument(
        "--adjustment",
        action="store_true",
        help=(
            "treat this as an adjustment: proactively invoke reader only when "
            "materials changed or READER_REQUEST: true is present"
        ),
    )
    run.add_argument(
        "--entry-agent",
        choices=("auto", "writer", "coder", "analyzer", "reader"),
        default="auto",
        help=(
            "first Agent for an adjustment; auto preserves reader change detection "
            "and the existing route"
        ),
    )
    run.add_argument(
        "--allow-solver-compile",
        action="store_true",
        help="explicitly authorize coder to compile only inside the shared localSolver",
    )
    run.add_argument(
        "--coder-mode",
        choices=("auto", "always", "disabled"),
        default="auto",
        help="automatically route capability gaps, always review, or disable coder",
    )
    run.add_argument(
        "--solver-artifact-id",
        default="",
        help="require coder to inspect and use this exact registered artifact",
    )
    run.add_argument(
        "--run-timeout",
        type=int,
        default=None,
        help="enforce a watcher timeout in seconds for runs created by this task",
    )
    show = commands.add_parser("status", help="show workflow configuration")
    show.add_argument("--case", required=True, type=Path)
    stage_status = commands.add_parser("stage-status", help="show persisted stage progress and scheduling pauses")
    stage_status.add_argument("--case", required=True, type=Path)
    stage_resume = commands.add_parser("stage-resume", help="resume a stage scheduling pause without widening run permissions")
    stage_resume.add_argument("--case", required=True, type=Path)
    stage_resume.add_argument("--max-cycles", type=int, default=3)
    script_check = commands.add_parser(
        "script-check", help="validate the three fixed case scripts"
    )
    script_check.add_argument("--case", required=True, type=Path)
    validation = commands.add_parser("preflight", help="run dictionary/mesh checks and isolated serial smoke")
    validation.add_argument("--case", required=True, type=Path)
    validation.add_argument("--total-timeout", type=int, default=600)
    validation.add_argument("--timeout", type=int, default=120)
    validation.add_argument("--steps", type=int, default=10)
    validation.add_argument("--solver-artifact-id", default="")
    validation.add_argument("--force", action="store_true", help="rerun even when matching startup evidence is valid; record the new question in the stage plan")
    validation.add_argument("--reason", default="", help="new evidence or question requiring a forced revalidation")
    runs = commands.add_parser("runs", help="list persistent calculation runs")
    runs.add_argument("--case", required=True, type=Path)
    runs.add_argument("--run-id")
    progress = commands.add_parser("run-progress", help="show recent solver log and elapsed time")
    progress.add_argument("--case", required=True, type=Path)
    progress.add_argument("--run-id", default="")
    progress.add_argument("--lines", type=int, default=20, help="raw log lines to show (0 disables the tail)")
    progress.add_argument("--watch", action="store_true", help="refresh every two seconds")
    submissions = commands.add_parser(
        "submissions", help="list detached agent workflow submissions"
    )
    submissions.add_argument("--case", required=True, type=Path)
    agent_status = commands.add_parser(
        "agent-status", help="show a human-readable live Agent and calculation status"
    )
    agent_status.add_argument("--case", required=True, type=Path)
    documents = commands.add_parser("document-status", help="inspect document mode and reader inputs without modifying workflow state")
    documents.add_argument("--case", required=True, type=Path)
    documents.add_argument("--reader-dir", action="append", default=[],
                           help="case-relative input directory; defaults to latest submission")
    stop = commands.add_parser("stop", help="request a monitored run to stop")
    stop.add_argument("--case", required=True, type=Path)
    stop.add_argument("--run-id", required=True)
    recover = commands.add_parser("recover", help="recover watchers and handlers")
    recover.add_argument("--case", required=True, type=Path)
    shutdown = commands.add_parser(
        "shutdown", help="suspend this case and stop all workflow background processes"
    )
    shutdown.add_argument("--case", required=True, type=Path)
    shutdown.add_argument("--grace-seconds", type=int, default=15)
    resume = commands.add_parser(
        "resume", help="remove the case suspension and recover terminal handlers"
    )
    resume.add_argument("--case", required=True, type=Path)
    service = commands.add_parser(
        "make-service", help="write systemd user service/timer into task/"
    )
    service.add_argument("--case", required=True, type=Path)
    timestep = commands.add_parser(
        "timestep-review", help="analyze and optionally tune a running case"
    )
    timestep.add_argument("--case", required=True, type=Path)
    timestep.add_argument("--run-id")
    timestep.add_argument("--apply", action="store_true")
    fixed = timestep.add_mutually_exclusive_group()
    fixed.add_argument("--fixed-max-co", type=float)
    fixed.add_argument("--fixed-delta-t", type=float)
    timestep.add_argument("--window-steps", type=int, default=200)
    timestep.add_argument("--min-max-co", type=float, default=0.05)
    timestep.add_argument("--max-max-co", type=float, default=0.8)
    timestep.add_argument("--max-increase-factor", type=float, default=1.2)
    timestep.add_argument("--verify-steps", type=int, default=50)
    timestep.add_argument("--verify-timeout", type=int, default=600)
    timestep.add_argument("--no-auto-verify", action="store_true")
    timestep.add_argument("--no-auto-rollback", action="store_true")
    timestep.add_argument("--force-reference-override", action="store_true")
    timestep.add_argument("--model")
    timestep.add_argument("--review-force-coeffs", action="store_true")
    timestep.add_argument("--configure-force-coeffs", action="store_true")
    timestep.add_argument("--force-patch", action="append", default=[])
    timestep.add_argument("--force-rho-inf", type=float)
    timestep.add_argument("--force-u-inf", type=float)
    timestep.add_argument("--force-area-ref", type=float)
    timestep.add_argument("--force-length-ref", type=float)
    timestep.add_argument("--force-center", nargs=3, type=float)
    timestep.add_argument("--force-lift-dir", nargs=3, type=float)
    timestep.add_argument("--force-drag-dir", nargs=3, type=float)
    timestep.add_argument("--force-pitch-axis", nargs=3, type=float)
    timestep.add_argument("--force-write-interval", type=int, default=1)
    timestep.add_argument("--force-window-samples", type=int, default=200)
    log_analysis = commands.add_parser(
        "analyze-log",
        help="preprocess an existing solver log and invoke read-only analyzer",
    )
    log_analysis.add_argument("--case", required=True, type=Path)
    log_analysis.add_argument(
        "--log-file",
        default="",
        help="case-relative or absolute file inside CASE/log; empty auto-detects",
    )
    log_analysis.add_argument("--request", default="")
    log_analysis.add_argument("--target-steps", type=int)
    log_analysis.add_argument(
        "--batch-scan-mb",
        type=int,
        help="maximum raw-log read per resumable batch in MB",
    )
    log_analysis.add_argument(
        "--total-scan-mb",
        type=int,
        help="maximum cumulative raw-log read in MB",
    )
    log_analysis.add_argument(
        "--max-seconds",
        type=int,
        help="maximum preprocessing wall time in seconds",
    )
    log_analysis.add_argument("--model")
    force_discovery = commands.add_parser(
        "force-coeffs-discover",
        help="have analyzer derive and writer review case-specific forceCoeffs inputs",
    )
    force_discovery.add_argument("--case", required=True, type=Path)
    force_discovery.add_argument("--configure", action="store_true")
    force_discovery.add_argument("--model")
    force_discovery.add_argument("--force-patch", action="append", default=[])
    force_discovery.add_argument("--force-rho-inf", type=float)
    force_discovery.add_argument("--force-u-inf", type=float)
    force_discovery.add_argument("--force-area-ref", type=float)
    force_discovery.add_argument("--force-length-ref", type=float)
    force_discovery.add_argument("--force-center", nargs=3, type=float)
    force_discovery.add_argument("--force-lift-dir", nargs=3, type=float)
    force_discovery.add_argument("--force-drag-dir", nargs=3, type=float)
    force_discovery.add_argument("--force-pitch-axis", nargs=3, type=float)
    force_discovery.add_argument("--force-write-interval", type=int, default=1)
    return result


def main(argv: Optional[Sequence[str]] = None) -> None:
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    case_dir = args.case.expanduser().resolve()
    if args.command == "run-progress":
        from .run_progress import show_run_progress
        if args.lines < 0:
            argument_parser.error("--lines 必须为非负整数")
        if not (case_dir / "task/workflow.json").is_file():
            argument_parser.error(f"算例未初始化：{case_dir}")
        show_run_progress(case_dir, args.run_id, args.lines, args.watch)
        return
    if args.command == "agent-status":
        print(human_status(case_dir), end="")
        return
    if args.command == "status":
        print(json.dumps(load_config(case_dir), ensure_ascii=False, indent=2))
        return

    # Status commands do not need the solver, model backend or document stack.
    from .mineru import document_status
    from .force_discovery import discover_force_coeffs
    from .log_analysis import analyze_existing_log
    from .lifecycle import resume_workflow, shutdown_workflow
    from .service import make_service_files
    from .submission import list_submissions
    from .timestep import review_timestep
    from .watcher import recover_active, request_stop
    from .workflow import check_case_script_contracts, submit
    from .validation import preflight
    if args.command in {"stage-status", "stage-resume"}:
        from .stages import resume_stage
        value = (resume_stage(args.case.resolve(), args.max_cycles) if args.command == "stage-resume"
                 else json.loads((args.case / "task/.runtime/stage.json").read_text()))
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if args.command == "solver-dossier-check":
        from .dossier import dossier_errors
        errors = dossier_errors(Path(load_config(args.case)["solver_library"]),
                                args.artifact_id, final=args.final)
        print(json.dumps({"artifact_id": args.artifact_id, "final": args.final,
                          "passed": not errors, "errors": errors}, ensure_ascii=False, indent=2))
        if errors:
            raise SystemExit(1)
        return
    if args.command == "solver-add-references":
        from .solver_registry import add_artifact_references
        record = add_artifact_references(
            Path(load_config(args.case)["solver_library"]), args.artifact_id,
            args.expected_sha256, args.reference,
        )
        print(json.dumps({"artifact_id": record["artifact_id"], "references": record["references"]}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "init":
        for item in [
            args.run_script,
            args.mesh_script,
            args.clean_script,
            *args.runner_script,
        ]:
            candidate = Path(item)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise SystemExit(f"runner script must be case-relative: {item}")
        bashrc = args.openfoam_bashrc
        if bashrc:
            bashrc_path = Path(bashrc).expanduser().resolve()
            if not bashrc_path.is_file():
                raise SystemExit(f"OpenFOAM bashrc does not exist: {bashrc_path}")
            bashrc = str(bashrc_path)
        try:
            paths = initialize_case(
                case_dir=case_dir,
                runner_scripts=args.runner_script,
                openfoam_bashrc=bashrc,
                case_collection_dir=args.case_collection_dir,
                primary_run_script=args.run_script,
                mesh_validation_script=args.mesh_script,
                clean_script=args.clean_script,
                workflow_log_max_files=args.workflow_log_max_files,
                workflow_log_max_bytes=args.workflow_log_max_mb * MB_BYTES,
                solver_evidence_target_steps=args.solver_evidence_target_steps,
                solver_evidence_batch_scan_bytes=args.solver_evidence_batch_scan_mb * MB_BYTES,
                solver_evidence_total_scan_bytes=args.solver_evidence_total_scan_mb * MB_BYTES,
                solver_evidence_max_seconds=args.solver_evidence_max_seconds,
                codex_retry_max_attempts=args.codex_retry_max_attempts,
                codex_retry_initial_delay=args.codex_retry_initial_delay,
                codex_retry_max_delay=args.codex_retry_max_delay,
                codex_retry_max_total_seconds=args.codex_retry_max_total_seconds,
                agent_timeout_seconds=args.agent_timeout_seconds,
                mineru_enabled=args.mineru_enabled == "true",
                reader_document_mode=args.reader_document_mode,
                mineru_mcp_url=args.mineru_mcp_url,
                mineru_output_dir=args.mineru_output_dir,
                mineru_retry_max_attempts=args.mineru_retry_max_attempts,
                mineru_retry_initial_delay=args.mineru_retry_initial_delay,
                mineru_retry_max_delay=args.mineru_retry_max_delay,
                mineru_retry_max_total_seconds=args.mineru_retry_max_total_seconds,
                mineru_fallback_enabled=args.mineru_fallback_enabled == "true",
                mineru_allow_url=args.mineru_allow_url == "true",
                mineru_max_file_mb=args.mineru_max_file_mb,
                mineru_max_batch_files=args.mineru_max_batch_files,
                reconstruct_policy=args.reconstruct_policy,
                use_performance_report=args.use_performance_report == "true",
                performance_report_dir=args.performance_report_dir,
                solver_compile_allowed=args.allow_solver_compile,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        RunStore(case_dir)
        print(json.dumps({key: str(value) for key, value in paths.items()}, indent=2))
        return
    if args.command == "document-status":
        try:
            value = document_status(case_dir, args.reader_dir or None)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if args.command == "script-check":
        try:
            value = check_case_script_contracts(case_dir)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        if value["status"] != "ready_for_run":
            raise SystemExit(1)
        return
    if args.command == "preflight":
        try:
            value = preflight(case_dir, timeout=args.timeout, steps=args.steps, total_timeout=args.total_timeout,
                              artifact_id=args.solver_artifact_id, force=args.force, reason=args.reason)
        except (OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        if value["status"] != "passed":
            raise SystemExit(1)
        return
    if args.command == "runs":
        store = RunStore(case_dir)
        value = store.get(args.run_id) if args.run_id else store.list()
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if args.command == "submissions":
        print(
            json.dumps(list_submissions(case_dir), ensure_ascii=False, indent=2)
        )
        return
    if args.command == "stop":
        print(
            json.dumps(
                request_stop(case_dir, args.run_id), ensure_ascii=False, indent=2
            )
        )
        return
    if args.command == "recover":
        print(json.dumps(recover_active(case_dir), ensure_ascii=False, indent=2))
        return
    if args.command == "shutdown":
        if args.grace_seconds < 0:
            raise SystemExit("--grace-seconds must be >= 0")
        print(
            json.dumps(
                shutdown_workflow(case_dir, args.grace_seconds),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.command == "resume":
        print(json.dumps(resume_workflow(case_dir), ensure_ascii=False, indent=2))
        return
    if args.command == "make-service":
        try:
            files = make_service_files(case_dir)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(
            json.dumps(
                {key: str(value) for key, value in files.items()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.command == "force-coeffs-discover":
        overrides = {
            "patches": args.force_patch,
            "rho_inf": args.force_rho_inf,
            "u_inf": args.force_u_inf,
            "area_ref": args.force_area_ref,
            "length_ref": args.force_length_ref,
            "center": args.force_center,
            "lift_direction": args.force_lift_dir,
            "drag_direction": args.force_drag_dir,
            "pitch_axis": args.force_pitch_axis,
        }
        try:
            value = discover_force_coeffs(
                case_dir,
                configure=args.configure,
                overrides=overrides,
                write_interval=args.force_write_interval,
                model=args.model,
            )
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if args.command == "analyze-log":
        try:
            value = analyze_existing_log(
                case_dir,
                log_file=args.log_file,
                request=args.request or "",
                target_steps=args.target_steps,
                batch_scan_bytes=(
                    args.batch_scan_mb * MB_BYTES
                    if args.batch_scan_mb is not None
                    else None
                ),
                total_scan_bytes=(
                    args.total_scan_mb * MB_BYTES
                    if args.total_scan_mb is not None
                    else None
                ),
                max_scan_seconds=args.max_seconds,
                model=args.model,
            )
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    if args.command == "timestep-review":
        try:
            force_coeffs_options = None
            if args.review_force_coeffs or args.configure_force_coeffs:
                force_coeffs_options = {
                    "review": True,
                    "configure": args.configure_force_coeffs,
                    "patches": args.force_patch,
                    "rho_inf": args.force_rho_inf,
                    "u_inf": args.force_u_inf,
                    "area_ref": args.force_area_ref,
                    "length_ref": args.force_length_ref,
                    "center_of_rotation": args.force_center,
                    "lift_direction": args.force_lift_dir,
                    "drag_direction": args.force_drag_dir,
                    "pitch_axis": args.force_pitch_axis,
                    "write_interval": args.force_write_interval,
                    "window_samples": args.force_window_samples,
                }
            value = review_timestep(
                case_dir,
                args.run_id,
                apply=args.apply,
                fixed_max_co=args.fixed_max_co,
                fixed_delta_t=args.fixed_delta_t,
                window_steps=args.window_steps,
                min_max_co=args.min_max_co,
                max_max_co=args.max_max_co,
                max_increase_factor=args.max_increase_factor,
                verify_steps=args.verify_steps,
                verify_timeout=args.verify_timeout,
                auto_verify=not args.no_auto_verify,
                auto_rollback=not args.no_auto_rollback,
                force_reference_override=args.force_reference_override,
                model=args.model,
                force_coeffs_options=force_coeffs_options,
            )
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    request = args.request
    if args.request_file:
        request = args.request_file.read_text(encoding="utf-8")
    if args.max_cycles < 1:
        raise SystemExit("--max-cycles must be >= 1")
    if args.run_timeout is not None:
        if args.run_timeout < 0:
            raise SystemExit("--run-timeout must be >= 0")
        request += (
            f"\n\n编排器附加运行约束：watcher 超时设置为 {args.run_timeout} 秒；"
            "runner 必须在 timeout_seconds 中使用该数值。"
        )
    submit_options = {
        "case_dir": case_dir,
        "request": request.strip(),
        "schema_path": schema_path("agent_result"),
        "max_cycles": args.max_cycles,
        "model": args.model,
        "run_timeout": args.run_timeout,
        "compile_allowed": bool(
            args.allow_solver_compile
            or load_config(case_dir).get("solver_compile_allowed", False)
        ),
        "allow_active_run": args.allow_active_run,
        "reader_directories": args.reader_dir,
        "is_adjustment": args.adjustment,
        "entry_agent": args.entry_agent,
        "coder_mode": args.coder_mode,
        "solver_artifact_id": args.solver_artifact_id,
    }
    try:
        result = (
            queue_submission(**submit_options)
            if args.detach
            else submit(**submit_options)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(dict(result), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
