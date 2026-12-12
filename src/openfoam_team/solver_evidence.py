from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from statistics import median
from typing import Any, Iterator, Optional

from .log_policy import log_usage
from .postprocessing_evidence import collect_postprocessing_evidence

DEFAULT_BATCH_SCAN_BYTES = 256 * 1024 * 1024
DEFAULT_TOTAL_SCAN_BYTES = 16 * 1024 * 1024 * 1024
DEFAULT_MAX_SCAN_SECONDS = 900
READ_CHUNK_BYTES = 4 * 1024 * 1024
MAX_PARSE_LINE_BYTES = 64 * 1024
FAILURE_HEAD_BYTES = 8 * 1024
FAILURE_TAIL_BYTES = 64 * 1024
FATAL_PATTERNS = {
    "foam_fatal": re.compile(rb"FOAM FATAL", re.I),
    "floating_point_exception": re.compile(rb"Floating point exception(?![ \t]+trapping\b)", re.I),
    "segmentation_fault": re.compile(rb"Segmentation fault", re.I),
    "mpi_abort": re.compile(rb"MPI_ABORT", re.I),
    "infinity": re.compile(rb"\bInf(?:inity)?\b", re.I),
    "nan": re.compile(rb"(?:^|[^A-Za-z])nan(?:[^A-Za-z]|$)", re.I),
}

CONFIGURATION_FILES = (
    "system/controlDict",
    "system/fvSolution",
    "system/fvSchemes",
    "constant/momentumTransport",
    "constant/turbulenceProperties",
    "constant/thermophysicalProperties",
    "constant/physicalProperties",
    "constant/cloudProperties",
)
CONFIGURATION_KEYS = re.compile(
    r"\b(application|solver|startFrom|startTime|endTime|deltaT|adjustTimeStep|maxCo|"
    r"maxDeltaT|writeControl|writeInterval|purgeWrite|simulationType|RASModel|LESModel|"
    r"tolerance|relTol|maxIter|thermoType|equationOfState|parcelsPerSecond|massTotal|"
    r"duration|cellValueSourceCorrection|maxTrackTime|coupled|active)\b",
    re.I,
)


def collect_solver_evidence(
    path: Path,
    target_steps: int = 200,
    *,
    batch_scan_bytes: int = DEFAULT_BATCH_SCAN_BYTES,
    total_scan_bytes: int = DEFAULT_TOTAL_SCAN_BYTES,
    max_scan_seconds: int = DEFAULT_MAX_SCAN_SECONDS,
    start_offset: Optional[int] = None,
    cursor_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Extract recent complete steps in resumable, bounded reverse-scan batches."""
    if (
        target_steps < 1
        or batch_scan_bytes < READ_CHUNK_BYTES
        or total_scan_bytes < batch_scan_bytes
        or max_scan_seconds < 1
    ):
        raise ValueError("solver evidence scan limits are invalid")
    stat = path.stat()
    floor = 0 if start_offset is None or stat.st_size < start_offset else start_offset
    identity = _cursor_identity(path, stat, floor, target_steps)
    state = _load_cursor(cursor_path, identity) or _new_scan_state(stat.st_size)
    started = time.monotonic()
    stop_reason = ""

    while state["next_end_offset"] > floor:
        if len(state["records"]) >= target_steps and state["target_reached"]:
            stop_reason = "target_steps_reached"
            break
        if state["bytes_examined"] >= total_scan_bytes:
            stop_reason = "total_scan_limit"
            break
        if time.monotonic() - started >= max_scan_seconds:
            stop_reason = "time_limit"
            break

        batch_end = state["next_end_offset"]
        remaining = total_scan_bytes - state["bytes_examined"]
        if remaining < READ_CHUNK_BYTES and batch_end - floor > remaining:
            stop_reason = "total_scan_limit"
            break
        batch_budget = min(batch_scan_bytes, remaining, batch_end - floor)
        batch_floor = _aligned_batch_floor(
            path, max(floor, batch_end - batch_budget), batch_end
        )
        state_before_batch = copy.deepcopy(state)
        batch_examined = 0
        parser_done = False
        timed_out = False
        lines_examined = 0
        for raw, batch_examined in _reverse_lines(path, batch_floor, batch_end):
            lines_examined += 1
            if (
                lines_examined % 4096 == 0
                and time.monotonic() - started >= max_scan_seconds
            ):
                state = state_before_batch
                _save_cursor(cursor_path, identity, state)
                stop_reason = "time_limit"
                timed_out = True
                break
            if _consume_reverse_line(state, raw, target_steps):
                parser_done = True
                break

        if timed_out:
            break

        state["bytes_examined"] += batch_examined
        state["next_end_offset"] = batch_floor
        state["batches"].append(
            {
                "index": len(state["batches"]) + 1,
                "start_offset": batch_end - batch_examined,
                "end_offset": batch_end,
                "bytes_examined": batch_examined,
                "steps_found": len(state["records"]),
            }
        )
        _save_cursor(cursor_path, identity, state)
        if parser_done:
            stop_reason = "target_steps_reached"
            break

    if not stop_reason:
        stop_reason = (
            "source_start_reached"
            if state["next_end_offset"] <= floor
            else "target_steps_reached"
        )
    elapsed_seconds = time.monotonic() - started
    records = list(reversed(state["records"][:target_steps]))
    complete = stop_reason in {"target_steps_reached", "source_start_reached"}
    if complete and cursor_path is not None:
        cursor_path.unlink(missing_ok=True)
    summary = _summarize(records)
    return {
        "schema": "openfoam-solver-evidence/v1",
        "log": {
            "path": str(path),
            "size_bytes": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "inode": stat.st_ino,
        },
        "coverage": {
            "target_steps": target_steps,
            "steps_found": len(records),
            "bytes_examined": state["bytes_examined"],
            "batch_scan_bytes": batch_scan_bytes,
            "total_scan_bytes": total_scan_bytes,
            "max_scan_seconds": max_scan_seconds,
            "scan_elapsed_seconds": round(elapsed_seconds, 6),
            "scan_start_offset": state["next_end_offset"],
            "source_start_offset": floor,
            "coverage_limited": len(records) < target_steps,
            "stop_reason": stop_reason,
            "cursor_saved": not complete and cursor_path is not None,
            "newest_partial_step_skipped": state["skipped_newest"],
            "batches": state["batches"],
            "oversized_lines_skipped": state["oversized_lines_skipped"],
        },
        "terminal_marker": state["terminal_marker"],
        "fatal_markers": sorted(state["fatal_markers"]),
        "warnings": _finish_warning_metrics(state["warning_metrics"], len(records)),
        "summary": summary,
        "records": records,
    }


def evidence_cursor_path(case_dir: Path, log_path: Path) -> Path:
    # Parser revisions must not reuse cached fatal markers from older rules.
    digest = hashlib.sha256(('v2:' + str(log_path.resolve())).encode("utf-8")).hexdigest()[:20]
    return case_dir / "task" / ".runtime" / "evidence-cursors" / f"{digest}.json"


def _new_scan_state(end_offset: int) -> dict[str, Any]:
    return {
        "next_end_offset": end_offset,
        "bytes_examined": 0,
        "records": [],
        "block": _new_block(),
        "newest_block": True,
        "skipped_newest": False,
        "terminal_marker": False,
        "fatal_markers": [],
        "controls_target_index": None,
        "warning_metrics": _new_warning_metrics(),
        "target_reached": False,
        "batches": [],
        "oversized_lines_skipped": 0,
    }


def _consume_reverse_line(state: dict[str, Any], raw: bytes, target_steps: int) -> bool:
    if len(raw) > MAX_PARSE_LINE_BYTES:
        state["oversized_lines_skipped"] += 1
        raw = raw[: MAX_PARSE_LINE_BYTES // 2] + raw[-MAX_PARSE_LINE_BYTES // 2 :]
    stripped = raw.strip()
    lower = stripped.lower()
    if b"=" not in stripped and not any(
        marker in lower
        for marker in (
            b"end",
            b"warning",
            b"fatal",
            b"courant number",
            b"floating point",
            b"segmentation fault",
            b"mpi_abort",
            b"nan",
            b"inf",
            b"solving for",
            b"pimple:",
            b"piso:",
            b"bounding",
            b"particle courant",
            b"number of parcels",
            b"mass in system",
            b"lost particle",
            b"tracking fail",
            b"cannot find",
            b"continuity errors",
        )
    ):
        return False
    _consume_warning(state["warning_metrics"], stripped)
    if stripped == b"End" or stripped.startswith(b"Finalising parallel run"):
        state["terminal_marker"] = True
    if any(
        marker in lower
        for marker in (b"fatal", b"floating", b"segmentation", b"mpi_abort", b"nan", b"inf")
    ):
        fatal_markers = set(state["fatal_markers"])
        for name, pattern in FATAL_PATTERNS.items():
            if pattern.search(raw):
                fatal_markers.add(name)
        state["fatal_markers"] = sorted(fatal_markers)

    time_match = re.match(rb"Time =\s*([^\s]+)", stripped)
    if time_match:
        if state["target_reached"]:
            return True
        record = _finish_block(state["block"], time_match.group(1))
        newest_complete = state["terminal_marker"] or (
            record is not None and record.get("execution_time") is not None
        )
        if record is not None and (not state["newest_block"] or newest_complete):
            state["records"].append(record)
            state["controls_target_index"] = len(state["records"]) - 1
            if len(state["records"]) >= target_steps:
                state["target_reached"] = True
        elif state["newest_block"]:
            state["skipped_newest"] = True
        state["newest_block"] = False
        state["block"] = _new_block()
        return False

    index = state["controls_target_index"]
    controls_target = state["records"][index] if index is not None else None
    co_match = re.match(
        rb"Courant Number mean:\s*([0-9.eE+\-]+)\s+max:\s*([0-9.eE+\-]+)",
        stripped,
    )
    if co_match and controls_target is not None and controls_target["max_co"] is None:
        controls_target["mean_co"] = _float(co_match.group(1))
        controls_target["max_co"] = _float(co_match.group(2))
        return bool(state["target_reached"] and controls_target["delta_t"] is not None)
    dt_match = re.match(rb"deltaT\s*=\s*([0-9.eE+\-]+)", stripped)
    if dt_match and controls_target is not None and controls_target["delta_t"] is None:
        controls_target["delta_t"] = _float(dt_match.group(1))
        return bool(state["target_reached"] and controls_target["max_co"] is not None)
    _consume_line(state["block"], stripped)
    return False


def _cursor_identity(
    path: Path, stat: os.stat_result, floor: int, target_steps: int
) -> dict[str, Any]:
    return {
        "path": str(path.resolve()),
        "inode": stat.st_ino,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "source_start_offset": floor,
        "target_steps": target_steps,
    }


def _load_cursor(
    path: Optional[Path], identity: dict[str, Any]
) -> Optional[dict[str, Any]]:
    if path is None or not path.is_file() or path.is_symlink():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload.get("state") if payload.get("identity") == identity else None


def _save_cursor(
    path: Optional[Path], identity: dict[str, Any], state: dict[str, Any]
) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        json.dump(
            {
                "schema": "openfoam-evidence-cursor/v1",
                "identity": identity,
                "state": state,
            },
            stream,
        )
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.replace(path)


def _aligned_batch_floor(path: Path, candidate: int, end: int) -> int:
    if candidate <= 0 or candidate >= end:
        return candidate
    with path.open("rb", buffering=0) as stream:
        stream.seek(candidate)
        sample = stream.read(min(MAX_PARSE_LINE_BYTES, end - candidate))
    newline = sample.find(b"\n")
    aligned = candidate if newline < 0 else candidate + newline + 1
    return candidate if aligned >= end else aligned


def find_solver_log(case_dir: Path, preferred: Optional[Path] = None) -> Path:
    candidates: list[Path] = []
    if preferred is not None:
        candidates.append(preferred)
    root = case_dir.resolve() / "log"
    candidates.extend(
        sorted(
            (
                path
                for path in [*root.glob("*.log"), *(root / "solver").glob("*")]
                if path.is_file() and not path.is_symlink()
            ),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )[:50]
    )
    seen: set[Path] = set()
    for path in candidates:
        if path in seen or not path.is_file() or path.is_symlink():
            continue
        seen.add(path)
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 512 * 1024))
            sample = stream.read()
        if b"Time =" in sample and (
            b"Courant Number" in sample or b"ExecutionTime" in sample
        ):
            return path
    raise ValueError("log/ 中未找到可解析的 OpenFOAM 求解日志。")


def write_run_evidence(
    case_dir: Path,
    run: dict[str, Any],
    *,
    target_steps: int = 200,
    batch_scan_bytes: int = DEFAULT_BATCH_SCAN_BYTES,
    total_scan_bytes: int = DEFAULT_TOTAL_SCAN_BYTES,
    max_scan_seconds: int = DEFAULT_MAX_SCAN_SECONDS,
    execution_receipt: Optional[Path] = None,
) -> tuple[Path, dict[str, Any]]:
    preferred = case_dir / run["log_path"]
    if (
        preferred.is_symlink()
        or not preferred.is_file()
        or case_dir.resolve() not in preferred.resolve().parents
    ):
        raise ValueError("run log must be a regular file inside the case")
    from .grouped_evidence import find_receipt, collect_groups
    receipt = execution_receipt or find_receipt(case_dir, run['log_path'])
    if receipt is not None:
        evidence = collect_groups(case_dir, receipt, target_steps=target_steps,
            batch_scan_bytes=batch_scan_bytes, total_scan_bytes=total_scan_bytes,
            max_scan_seconds=max_scan_seconds)
        evidence['log'] = {'path': run['log_path']}
    elif not _has_solver_steps(preferred):
        evidence = _pre_solver_failure_evidence(case_dir, run, preferred, target_steps)
    else:
        evidence = collect_solver_evidence(
            preferred,
            target_steps=target_steps,
            batch_scan_bytes=batch_scan_bytes,
            total_scan_bytes=total_scan_bytes,
            max_scan_seconds=max_scan_seconds,
            cursor_path=evidence_cursor_path(case_dir, preferred),
        )
    evidence["log"]["path"] = str(preferred.relative_to(case_dir))
    evidence["run"] = {
        key: run.get(key)
        for key in (
            "run_id",
            "task_id",
            "status",
            "exit_code",
            "termination_reason",
            "started_at",
            "ended_at",
            "timeout_seconds",
        )
    }
    if receipt is None:
        evidence["configuration"] = configuration_evidence(case_dir)
        evidence["postprocessing"] = collect_postprocessing_evidence(case_dir)
    evidence["log_usage"] = log_usage(case_dir)
    if evidence["schema"] == "openfoam-solver-evidence/v1":
        evidence["analysis_limits"] = [
            "The raw log was reverse-scanned in bounded resumable batches.",
            "coverage_limited=true means the target was not reached before a total, time, or source limit.",
            "Result field files were not bulk-read; use explicit post-processing evidence when needed.",
        ]
    output = case_dir / "task" / "evidence" / f"run-{run['run_id']}-analysis.json"
    if output.exists():
        import uuid
        output = output.with_name(output.stem + '-derived-' + uuid.uuid4().hex[:12] + '.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=output.parent, delete=False
    ) as stream:
        json.dump(evidence, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.replace(output)
    return output, evidence


def _has_solver_steps(path: Path) -> bool:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 512 * 1024))
        sample = stream.read()
    return b"Time =" in sample and (
        b"Courant Number" in sample or b"ExecutionTime" in sample
    )


def _pre_solver_failure_evidence(
    case_dir: Path, run: dict[str, Any], path: Path, target_steps: int,
) -> dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as stream:
        head = stream.read(FAILURE_HEAD_BYTES)
        stream.seek(max(0, size - FAILURE_TAIL_BYTES))
        tail = stream.read(FAILURE_TAIL_BYTES)
    tail_text = tail.decode("utf-8", errors="replace")
    error = re.search(
        r"FOAM FATAL|MPI_ABORT|(?:^|\n).*?(?:error:|failed|not found)",
        tail_text, re.IGNORECASE,
    )
    context = tail_text[max(0, error.start() - 160):error.start() + 1600] if error else ""
    stage_path = case_dir / "log" / "workflow" / f"run-{run['run_id']}-stages.json"
    stages: dict[str, Any] = {}
    if (
        stage_path.is_file()
        and not stage_path.is_symlink()
        and stage_path.stat().st_size <= 1024 * 1024
    ):
        try:
            candidate = json.loads(stage_path.read_text(encoding="utf-8"))
            if (
                isinstance(candidate, dict)
                and candidate.get("run_id") == run["run_id"]
                and candidate.get("log_file") == str(path.relative_to(case_dir))
            ):
                stages = candidate
        except (OSError, ValueError):
            pass
    return {
        "schema": "openfoam-run-failure-evidence/v1",
        "log": {"path": str(path), "size_bytes": size},
        "coverage": {
            "target_steps": target_steps,
            "steps_found": 0,
            "bytes_examined": min(size, FAILURE_HEAD_BYTES + FAILURE_TAIL_BYTES),
            "coverage_limited": True,
            "stop_reason": "solver_steps_not_detected_in_recent_log",
        },
        "failure_context": {
            "head": head.decode("utf-8", errors="replace"),
            "tail": tail_text,
            "first_error_in_tail": context,
            "truncated": size > FAILURE_HEAD_BYTES + FAILURE_TAIL_BYTES,
        },
        "stage_index": {
            "path": str(stage_path.relative_to(case_dir)) if stages else "",
            "latest_status": stages.get("latest_status", {}),
        },
        "analysis_limits": [
            "No solver time steps were detected in the recent log window; inspect the stage and fatal error before requesting more evidence.",
            "Only bounded head and tail excerpts of the current run log are included.",
        ],
    }


def configuration_evidence(case_dir: Path) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for relative in CONFIGURATION_FILES:
        path = case_dir / relative
        if not path.is_file() or path.is_symlink():
            continue
        size = path.stat().st_size
        if size > 1024 * 1024:
            result[relative] = {"size_bytes": size, "status": "too_large"}
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        excerpts = [line.strip() for line in lines if CONFIGURATION_KEYS.search(line)]
        result[relative] = {
            "size_bytes": size,
            "matching_lines": excerpts[:120],
            "truncated": len(excerpts) > 120,
        }
    return result


def _reverse_lines(path: Path, floor: int, end: int) -> Iterator[tuple[bytes, int]]:
    remainder = b""
    with path.open("rb", buffering=0) as stream:
        position = end
        while position > floor:
            amount = min(READ_CHUNK_BYTES, position - floor)
            position -= amount
            stream.seek(position)
            data = stream.read(amount) + remainder
            examined = end - position
            lines = data.split(b"\n")
            remainder = lines[0]
            if len(remainder) > MAX_PARSE_LINE_BYTES:
                remainder = (
                    remainder[: MAX_PARSE_LINE_BYTES // 2]
                    + remainder[-MAX_PARSE_LINE_BYTES // 2 :]
                )
            for line in reversed(lines[1:]):
                yield line, examined
        if remainder:
            yield remainder, end - floor


def _new_block() -> dict[str, Any]:
    return {
        "residuals": {},
        "initial_residuals": {},
        "iterations": {},
        "continuity": [],
        "pimple_iterations": 0,
        "execution_time": None,
        "clock_time": None,
        "bounding": 0,
        "lagrangian": {
            "detected": False,
            "particle_courant_peak": None,
            "parcel_count": None,
            "mass_in_system": None,
            "tracking_failure_markers": 0,
        },
        "function_metrics": {},
    }


def _new_warning_metrics() -> dict[str, Any]:
    return {
        "foam_warning_frames": 0,
        "janaf_out_of_range": 0,
        "janaf_below_range": 0,
        "janaf_above_range": 0,
        "janaf_temperature_min": None,
        "janaf_temperature_max": None,
        "janaf_valid_min": None,
        "janaf_valid_max": None,
        "temperature_limit_messages": 0,
    }


def _consume_warning(metrics: dict[str, Any], line: bytes) -> None:
    lower = line.lower()
    if b"foam warning" in lower:
        metrics["foam_warning_frames"] += 1
    if b"limiting" in lower and b"temperature" in lower:
        metrics["temperature_limit_messages"] += 1
    if b"janaf" not in lower:
        return
    match = re.search(
        rb"attempt to use janafthermo.*?range\s+([0-9.eE+\-]+)\s*->\s*"
        rb"([0-9.eE+\-]+).*?T\s*=\s*([0-9.eE+\-]+)",
        line,
        re.I,
    )
    if not match:
        return
    valid_min = _float(match.group(1))
    valid_max = _float(match.group(2))
    observed = _float(match.group(3))
    metrics["janaf_out_of_range"] += 1
    if valid_min is None or valid_max is None or observed is None:
        return
    metrics["janaf_valid_min"] = valid_min
    metrics["janaf_valid_max"] = valid_max
    if observed < valid_min:
        metrics["janaf_below_range"] += 1
    if observed > valid_max:
        metrics["janaf_above_range"] += 1
    current_min = metrics["janaf_temperature_min"]
    current_max = metrics["janaf_temperature_max"]
    metrics["janaf_temperature_min"] = (
        observed if current_min is None else min(current_min, observed)
    )
    metrics["janaf_temperature_max"] = (
        observed if current_max is None else max(current_max, observed)
    )


def _finish_warning_metrics(metrics: dict[str, Any], steps: int) -> dict[str, Any]:
    result = dict(metrics)
    result["other_warning_frames_estimate"] = max(
        0, metrics["foam_warning_frames"] - metrics["janaf_out_of_range"]
    )
    result["janaf_warnings_per_time_marker"] = (
        metrics["janaf_out_of_range"] / steps if steps else None
    )
    result["warning_rate_basis"] = (
        "bounded_window_time_markers; first and last byte-window blocks may be partial"
    )
    result["dominant_warning"] = (
        "janaf_temperature_out_of_range"
        if metrics["janaf_out_of_range"]
        and metrics["janaf_out_of_range"] >= metrics["foam_warning_frames"] * 0.9
        else None
    )
    return result


def _consume_line(block: dict[str, Any], line: bytes) -> None:
    lower = line.lower()
    if b"=" not in line and not any(
        marker in lower
        for marker in (
            b"solving for",
            b"pimple:",
            b"piso:",
            b"bounding",
            b"particle courant number",
            b"number of parcels",
            b"mass in system",
            b"lost particle",
            b"tracking fail",
            b"cannot find",
        )
    ):
        return
    text = line.decode("utf-8", errors="replace")
    residual = re.search(
        r"Solving for\s+([^,]+),\s*Initial residual\s*=\s*([0-9.eE+\-]+),.*?Final residual\s*=\s*([0-9.eE+\-]+),\s*No Iterations\s+([0-9]+)",
        text,
    )
    if residual:
        field = residual.group(1).strip()
        block["initial_residuals"].setdefault(field, float(residual.group(2)))
        block["residuals"].setdefault(field, float(residual.group(3)))
        block["iterations"].setdefault(field, int(residual.group(4)))
    continuity = re.search(
        r"time step continuity errors.*?local\s*=\s*([0-9.eE+\-]+).*?global\s*=\s*([0-9.eE+\-]+).*?cumulative\s*=\s*([0-9.eE+\-]+)",
        text,
        re.I,
    )
    if continuity:
        block["continuity"].append([float(continuity.group(i)) for i in range(1, 4)])
    if re.search(r"(?:PIMPLE|PISO):\s*iteration", text, re.I):
        block["pimple_iterations"] += 1
    timing = re.search(
        r"ExecutionTime\s*=\s*([0-9.eE+\-]+)\s+s\s+ClockTime\s*=\s*([0-9.eE+\-]+)", text
    )
    if timing:
        if block["execution_time"] is None:
            block["execution_time"] = float(timing.group(1))
            block["clock_time"] = float(timing.group(2))
    if re.search(r"\bbounding\s+(?:k|omega|epsilon|nut|T|Yi?)\b", text, re.I):
        block["bounding"] += 1
    lagrangian = block["lagrangian"]
    particle_co = re.search(
        r"Particle Courant Number.*?max:\s*([0-9.eE+\-]+)", text, re.I
    )
    if particle_co:
        lagrangian["detected"] = True
        value = float(particle_co.group(1))
        lagrangian["particle_courant_peak"] = max(
            value, lagrangian["particle_courant_peak"] or value
        )
    parcels = re.search(r"number of parcels\s*=\s*([0-9.eE+\-]+)", text, re.I)
    if parcels:
        lagrangian["detected"] = True
        if lagrangian["parcel_count"] is None:
            lagrangian["parcel_count"] = float(parcels.group(1))
    mass = re.search(r"mass in system\s*=\s*([0-9.eE+\-]+)", text, re.I)
    if mass:
        lagrangian["detected"] = True
        if lagrangian["mass_in_system"] is None:
            lagrangian["mass_in_system"] = float(mass.group(1))
    if re.search(r"lost particle|tracking fail|cannot find.*cell", text, re.I):
        lagrangian["detected"] = True
        lagrangian["tracking_failure_markers"] += 1
    metric = re.match(
        r"\s*([A-Za-z][A-Za-z0-9_:./ -]{1,60})\s*=\s*([0-9.eE+\-]+)\s*$", text
    )
    if metric and len(block["function_metrics"]) < 64:
        block["function_metrics"].setdefault(
            metric.group(1).strip(), float(metric.group(2))
        )


def _finish_block(block: dict[str, Any], raw_time: bytes) -> Optional[dict[str, Any]]:
    try:
        simulation_time = float(raw_time.rstrip(b"s"))
    except ValueError:
        return None
    continuity = block.pop("continuity")
    block.update(
        {
            "time": simulation_time,
            "delta_t": None,
            "mean_co": None,
            "max_co": None,
            "max_abs_global_continuity": max(
                (abs(item[1]) for item in continuity), default=None
            ),
            "continuity_last": continuity[0] if continuity else None,
        }
    )
    return block


def _summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    values = lambda key: [r[key] for r in records if r.get(key) is not None]
    residuals = [max(r["residuals"].values()) for r in records if r["residuals"]]
    continuity = values("max_abs_global_continuity")
    max_co = values("max_co")
    delta_t = values("delta_t")
    if not delta_t and len(records) > 1:
        delta_t = [
            records[index]["time"] - records[index - 1]["time"]
            for index in range(1, len(records))
            if records[index]["time"] > records[index - 1]["time"]
        ]
    fields: dict[str, list[float]] = {}
    for record in records:
        for field, value in record["residuals"].items():
            fields.setdefault(field, []).append(value)
    lagrangian = [r["lagrangian"] for r in records if r["lagrangian"]["detected"]]
    return {
        "steps": len(records),
        "time_first": records[0]["time"] if records else None,
        "time_last": records[-1]["time"] if records else None,
        "delta_t_min": min(delta_t) if delta_t else None,
        "delta_t_median": median(delta_t) if delta_t else None,
        "delta_t_max": max(delta_t) if delta_t else None,
        "max_co_median": median(max_co) if max_co else None,
        "max_co_peak": max(max_co) if max_co else None,
        "residual_median": median(residuals) if residuals else None,
        "residual_trend_ratio": _trend_ratio(residuals),
        "field_residual_medians": {k: median(v) for k, v in sorted(fields.items())},
        "continuity_peak": max(continuity) if continuity else None,
        "pimple_iterations_peak": max(values("pimple_iterations"), default=0),
        "turbulence_bounding_warnings": sum(r["bounding"] for r in records),
        "execution_time_last": (
            values("execution_time")[-1] if values("execution_time") else None
        ),
        "clock_time_last": values("clock_time")[-1] if values("clock_time") else None,
        "lagrangian": {
            "detected": bool(lagrangian),
            "particle_courant_peak": max(
                (
                    r["particle_courant_peak"]
                    for r in lagrangian
                    if r["particle_courant_peak"] is not None
                ),
                default=None,
            ),
            "parcel_count_last": lagrangian[-1]["parcel_count"] if lagrangian else None,
            "mass_in_system_last": (
                lagrangian[-1]["mass_in_system"] if lagrangian else None
            ),
            "tracking_failure_markers": sum(
                r["tracking_failure_markers"] for r in lagrangian
            ),
        },
    }


def _trend_ratio(values: list[float]) -> Optional[float]:
    if len(values) < 6:
        return None
    width = max(3, len(values) // 3)
    before = median(values[:width])
    after = median(values[-width:])
    if before == 0:
        return math.inf if after else 1.0
    return after / before


def _float(value: bytes) -> Optional[float]:
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None
