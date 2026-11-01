from __future__ import annotations

import math
import os
import re
from pathlib import Path
from statistics import median
from typing import Any, Optional


SUPPORTED_SUFFIXES = {".dat", ".csv", ".xy"}
DEFAULT_MAX_FILES = 32
DEFAULT_MAX_BYTES_PER_FILE = 4 * 1024 * 1024
TOKEN_PATTERN = re.compile(r"\([^)]*\)|[^\s,]+")


def collect_postprocessing_evidence(
    case_dir: Path,
    *,
    target_rows: int = 200,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE,
    time_range: Optional[tuple[float, float]] = None,
    paths: Optional[list[Path]] = None,
) -> dict[str, Any]:
    """Summarize compact function-object tables without bulk-reading fields."""
    candidates = _latest_datasets(case_dir) if paths is None else paths
    selected = candidates[:max_files]
    datasets: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for path in selected:
        try:
            datasets.append(
                summarize_table(
                    case_dir,
                    path,
                    target_rows=target_rows,
                    max_bytes=max_bytes_per_file,
                    time_range=time_range,
                )
            )
        except (OSError, ValueError) as exc:
            failures.append(
                {"path": str(path.relative_to(case_dir)), "reason": str(exc)}
            )
    derived_metrics = _derived_metrics(datasets, target_rows)
    for dataset in datasets:
        dataset.pop("_scalar_series", None)
    return {
        "schema": "openfoam-postprocessing-evidence/v1",
        "target_rows_per_dataset": target_rows,
        "candidate_datasets": len(candidates),
        "selected_datasets": len(selected),
        "selection_limited": len(candidates) > len(selected),
        "max_files": max_files,
        "max_bytes_per_file": max_bytes_per_file,
        "datasets": datasets,
        "derived_metrics": derived_metrics,
        "failures": failures,
        "excluded": [
            "compressed files",
            "raw field files",
            "particle trajectory payloads",
            "non-tabular function-object output",
        ],
    }


def summarize_table(
    case_dir: Path,
    path: Path,
    *,
    target_rows: int,
    max_bytes: int,
    time_range: Optional[tuple[float, float]] = None,
) -> dict[str, Any]:
    size = path.stat().st_size
    header_text = _head_text(path, min(size, 256 * 1024))
    columns = _find_columns(header_text)
    tail_text, bytes_examined, truncated = _tail_text(path, max_bytes)
    rows = _parse_rows(tail_text, columns)
    if time_range is not None:
        rows = [row for row in rows if time_range[0] <= row['time'] <= time_range[1]]
    rows = rows[-target_rows:]
    if not rows:
        raise ValueError("未找到以数值时间开头的表格记录。")
    if not columns:
        width = max(len(row["values"]) for row in rows)
        columns = ["Time"] + [f"column_{index}" for index in range(1, width)]
    metrics = _column_metrics(rows, columns)
    result = {
        "path": str(path.relative_to(case_dir)),
        "function_object": _function_name(case_dir, path),
        "size_bytes": size,
        "bytes_examined": bytes_examined,
        "file_tail_truncated": truncated,
        "target_rows": target_rows,
        "rows_found": len(rows),
        "row_coverage_limited": len(rows) < target_rows and truncated,
        "time_first": rows[0]["time"],
        "time_last": rows[-1]["time"],
        "columns": columns,
        "column_metrics": metrics,
        "last_rows": [row["raw"] for row in rows[-5:]],
    }
    scalar_series = {
        row["time"]: row["values"][1]
        for row in rows
        if len(row["values"]) > 1 and isinstance(row["values"][1], float)
    }
    if scalar_series:
        result["_scalar_series"] = scalar_series
    return result


def _derived_metrics(
    datasets: list[dict[str, Any]], target_rows: int
) -> dict[str, Any]:
    mass_flows = [
        dataset
        for dataset in datasets
        if "massflow" in dataset["function_object"].lower()
        and dataset.get("_scalar_series")
    ]
    if len(mass_flows) < 2:
        return {"boundary_mass_flux": {"status": "unavailable"}}
    common_times = set(mass_flows[0]["_scalar_series"])
    for dataset in mass_flows[1:]:
        common_times &= set(dataset["_scalar_series"])
    times = sorted(common_times)[-target_rows:]
    if not times:
        return {"boundary_mass_flux": {"status": "no_common_times"}}
    net_values: list[float] = []
    relative_values: list[float] = []
    for simulation_time in times:
        values = [
            dataset["_scalar_series"][simulation_time] for dataset in mass_flows
        ]
        net = sum(values)
        scale = sum(abs(value) for value in values)
        net_values.append(net)
        relative_values.append(abs(net) / scale if scale else 0.0)
    return {
        "boundary_mass_flux": {
            "status": "available",
            "sign_convention": "OpenFOAM outward-positive signed patch flux; net is the sum of selected patch values",
            "conservation_note": "For a transient compressible domain, boundary net flux alone is not a conservation error; domain mass accumulation is also required.",
            "component_files": [dataset["path"] for dataset in mass_flows],
            "samples": len(times),
            "time_first": times[0],
            "time_last": times[-1],
            "net_signed_flux": _scalar_metrics(net_values),
            "relative_abs_net_to_boundary_throughput": _scalar_metrics(
                relative_values
            ),
        }
    }


def _latest_datasets(case_dir: Path) -> list[Path]:
    grouped: dict[tuple[str, str], Path] = {}
    roots = (case_dir / "postProcessing", case_dir / "processor0" / "postProcessing")
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for path in root.rglob("*"):
            if (
                not path.is_file()
                or path.is_symlink()
                or path.suffix.lower() not in SUPPORTED_SUFFIXES
            ):
                continue
            relative = path.relative_to(root)
            if len(relative.parts) < 2:
                continue
            key = (f"{root.relative_to(case_dir)}/{relative.parts[0]}", path.name)
            previous = grouped.get(key)
            if previous is None or _dataset_order(path) > _dataset_order(previous):
                grouped[key] = path
    return sorted(
        grouped.values(), key=lambda path: path.stat().st_mtime_ns, reverse=True
    )


def _dataset_order(path: Path) -> tuple[float, int]:
    numeric_parts = []
    for part in path.parts:
        try:
            numeric_parts.append(float(part))
        except ValueError:
            pass
    return (numeric_parts[-1] if numeric_parts else -math.inf, path.stat().st_mtime_ns)


def _function_name(case_dir: Path, path: Path) -> str:
    relative = path.relative_to(case_dir)
    parts = relative.parts
    try:
        index = parts.index("postProcessing")
    except ValueError:
        return ""
    return parts[index + 1] if len(parts) > index + 1 else ""


def _head_text(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        return stream.read(limit).decode("utf-8", errors="replace")


def _tail_text(path: Path, limit: int) -> tuple[str, int, bool]:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - limit)
        stream.seek(start)
        raw = stream.read()
    text = raw.decode("utf-8", errors="replace")
    if start:
        text = text.split("\n", 1)[-1]
    return text, len(raw), start > 0


def _find_columns(text: str) -> list[str]:
    candidates: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        value = stripped.lstrip("#").strip()
        if re.match(r"(?i)^time(?:\s|,)", value):
            candidates = TOKEN_PATTERN.findall(value)
    return candidates


def _parse_rows(text: str, columns: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        tokens = TOKEN_PATTERN.findall(stripped)
        if not tokens:
            continue
        try:
            simulation_time = float(tokens[0])
        except ValueError:
            continue
        values = [_parse_value(token) for token in tokens]
        rows.append({"time": simulation_time, "values": values, "raw": stripped})
    return rows


def _parse_value(token: str) -> Any:
    if token.startswith("(") and token.endswith(")"):
        try:
            return [float(item) for item in token[1:-1].split()]
        except ValueError:
            return None
    try:
        value = float(token)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _column_metrics(
    rows: list[dict[str, Any]], columns: list[str]
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    width = min(max(len(row["values"]) for row in rows), len(columns))
    for index in range(1, width):
        values = [row["values"][index] for row in rows if len(row["values"]) > index]
        scalar = [value for value in values if isinstance(value, float)]
        vectors = [value for value in values if isinstance(value, list) and value]
        if scalar:
            result[columns[index]] = _scalar_metrics(scalar)
        elif vectors:
            components = max(len(value) for value in vectors)
            result[columns[index]] = {
                "kind": "vector",
                "components": {
                    str(component): _scalar_metrics(
                        [value[component] for value in vectors if len(value) > component]
                    )
                    for component in range(components)
                },
                "magnitude": _scalar_metrics(
                    [math.sqrt(sum(item * item for item in value)) for value in vectors]
                ),
            }
    return result


def _scalar_metrics(values: list[float]) -> dict[str, Any]:
    width = max(1, len(values) // 4)
    first = median(values[:width])
    last = median(values[-width:])
    trend = None
    if first != 0:
        trend = last / first
    elif last == 0:
        trend = 1.0
    return {
        "kind": "scalar",
        "samples": len(values),
        "first": values[0],
        "last": values[-1],
        "min": min(values),
        "max": max(values),
        "median": median(values),
        "last_quarter_to_first_quarter_ratio": trend,
    }
