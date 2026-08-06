from __future__ import annotations

import math
import os
import re
import stat
import subprocess
import uuid
from pathlib import Path
from statistics import fmean
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .log_policy import workflow_log_dir


OBJECT_NAME = "forceCoeffsReview"
COEFFICIENT_FILES = ("coefficient.dat", "forceCoeffs.dat")


def detect_force_coeffs_capability(
    environment: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    env = os.environ if environment is None else environment
    version = env.get("WM_PROJECT_VERSION", "").strip()
    project_dir = env.get("WM_PROJECT_DIR", "").strip()
    library_dir = env.get("FOAM_LIBBIN", "").strip()
    family = _distribution_family(version, project_dir)
    result: Dict[str, Any] = {
        "supported": False,
        "family": family,
        "version": version,
        "library": "",
        "reason": "",
    }
    if family not in {"foundation", "openfoam-com"}:
        result["reason"] = "无法可靠识别 OpenFOAM Foundation 或 ESI/OpenCFD 发行版。"
        return result
    if family == "foundation" and not _foundation_version_supported(version):
        result["reason"] = "当前仅对 OpenFOAM Foundation 10 及更高主版本启用审查。"
        return result
    if not library_dir:
        result["reason"] = "环境中未设置 FOAM_LIBBIN。"
        return result
    library = Path(library_dir) / "libforces.so"
    result["library"] = str(library)
    if not library.is_file() or library.is_symlink():
        result["reason"] = "安装中缺少安全的 libforces.so。"
        return result
    if not _binary_contains(library, b"forceCoeffs"):
        result["reason"] = "libforces.so 中未检测到 forceCoeffs 注册符号。"
        return result
    result["supported"] = True
    result["reason"] = "发行版已识别，且 libforces.so 包含 forceCoeffs。"
    return result


def ensure_force_coeffs(
    case_dir: Path,
    capability: Dict[str, Any],
    *,
    patches: Sequence[str],
    rho_inf: float,
    u_inf: float,
    area_ref: float,
    length_ref: float,
    center_of_rotation: Sequence[float],
    lift_direction: Sequence[float],
    drag_direction: Sequence[float],
    pitch_axis: Sequence[float],
    write_interval: int = 1,
) -> Dict[str, Any]:
    if not capability.get("supported"):
        return {"status": "unsupported", "changed": False, **capability}
    _validate_configuration(
        patches,
        rho_inf,
        u_inf,
        area_ref,
        length_ref,
        center_of_rotation,
        lift_direction,
        drag_direction,
        pitch_axis,
        write_interval,
    )
    control = case_dir / "system" / "controlDict"
    if not control.is_file() or control.is_symlink():
        raise ValueError("system/controlDict 不存在或不是安全的普通文件。")
    text = control.read_text(encoding="utf-8")
    runtime = _top_level_value(text, "runTimeModifiable")
    if runtime is None or runtime.lower() not in {"yes", "true"}:
        return {
            "status": "restart_required",
            "changed": False,
            **capability,
            "reason": "runTimeModifiable 未启用，拒绝向活动计算热加入 forceCoeffs。",
        }
    validator = _foam_dictionary_path()
    existing = subprocess.run(
        [validator, "-entry", f"functions/{OBJECT_NAME}", "-value", str(control)],
        cwd=case_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if existing.returncode == 0:
        return {
            "status": "already_configured",
            "changed": False,
            **capability,
        }

    review_id = uuid.uuid4().hex
    temp = control.with_name(f".controlDict.forceCoeffs-{review_id}.tmp")
    temp.write_text(text, encoding="utf-8")
    log = workflow_log_dir(case_dir) / f"forceCoeffs-config-{review_id}.log"
    value = _configuration_dictionary(
        patches,
        rho_inf,
        u_inf,
        area_ref,
        length_ref,
        center_of_rotation,
        lift_direction,
        drag_direction,
        pitch_axis,
        write_interval,
    )
    try:
        with log.open("w", encoding="utf-8") as stream:
            edit = subprocess.run(
                [
                    validator,
                    "-entry",
                    f"functions/{OBJECT_NAME}",
                    "-set",
                    value,
                    str(temp),
                ],
                cwd=case_dir,
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=False,
            )
            if edit.returncode == 0:
                checked = subprocess.run(
                    [validator, "-expand", str(temp)],
                    cwd=case_dir,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            else:
                checked = edit
        if edit.returncode != 0 or checked.returncode != 0:
            raise ValueError(f"forceCoeffs 配置检查失败，详见 {log.relative_to(case_dir)}。")
        os.chmod(temp, stat.S_IMODE(control.stat().st_mode))
        temp.replace(control)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    return {
        "status": "configured_live",
        "changed": True,
        **capability,
        "object_name": OBJECT_NAME,
        "log_file": str(log.relative_to(case_dir)),
    }


def validate_force_coeffs_configuration(
    *,
    patches: Sequence[str],
    rho_inf: float,
    u_inf: float,
    area_ref: float,
    length_ref: float,
    center_of_rotation: Sequence[float],
    lift_direction: Sequence[float],
    drag_direction: Sequence[float],
    pitch_axis: Sequence[float],
    write_interval: int = 1,
) -> None:
    _validate_configuration(
        patches,
        rho_inf,
        u_inf,
        area_ref,
        length_ref,
        center_of_rotation,
        lift_direction,
        drag_direction,
        pitch_axis,
        write_interval,
    )


def collect_force_coeff_metrics(
    case_dir: Path,
    window_samples: int,
    *,
    preferred_file: Optional[str] = None,
    start_offset: Optional[int] = None,
    u_inf: Optional[float] = None,
    length_ref: Optional[float] = None,
) -> Dict[str, Any]:
    path = _find_coefficient_file(case_dir, preferred_file)
    if path is None:
        return {"status": "waiting_for_output", "samples": 0}
    metrics = parse_force_coefficients(
        path,
        window_samples,
        start_offset=start_offset,
        u_inf=u_inf,
        length_ref=length_ref,
    )
    metrics.update(
        {
            "status": "available",
            "file": str(path.relative_to(case_dir)),
            "file_size": path.stat().st_size,
        }
    )
    return metrics


def parse_force_coefficients(
    path: Path,
    window_samples: int = 200,
    *,
    start_offset: Optional[int] = None,
    u_inf: Optional[float] = None,
    length_ref: Optional[float] = None,
) -> Dict[str, Any]:
    size = path.stat().st_size
    with path.open("rb") as stream:
        header_text = stream.read(min(size, 256 * 1024)).decode(
            "utf-8", errors="replace"
        )
    header = _coefficient_header(header_text)
    if not header:
        raise ValueError(f"{path} 中未找到包含 Time、Cd 和 Cl 的表头。")
    names = [_normalise_column(item) for item in header]
    index = {name: position for position, name in enumerate(names)}
    floor = 0 if start_offset is None or size < start_offset else start_offset
    read_floor = max(floor, size - 16 * 1024 * 1024)
    with path.open("rb") as stream:
        stream.seek(read_floor)
        data_text = stream.read().decode("utf-8", errors="replace")
    if read_floor:
        data_text = data_text.split("\n", 1)[-1]
    rows: List[Dict[str, float]] = []
    non_finite = False
    for line in data_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        values = stripped.split()
        if len(values) < len(names):
            continue
        try:
            row = {
                key: float(values[position])
                for key, position in index.items()
                if position < len(values)
            }
        except ValueError:
            continue
        if not all(math.isfinite(value) for value in row.values()):
            non_finite = True
            continue
        rows.append(row)
    rows = rows[-window_samples:]
    if len(rows) < 3:
        return {
            "status": "insufficient_samples",
            "samples": len(rows),
            "non_finite": non_finite,
        }
    times = [row["time"] for row in rows]
    cd = [row["cd"] for row in rows]
    cl = [row["cl"] for row in rows]
    cm = [row["cm"] for row in rows if "cm" in row]
    cl_mean = fmean(cl)
    duration = times[-1] - times[0]
    convective_times = None
    frequency_status = "reference_scales_unavailable"
    if u_inf and length_ref and u_inf > 0 and length_ref > 0:
        convective_times = duration * u_inf / length_ref
        if convective_times >= 5:
            frequency = _crossing_frequency(times, cl, cl_mean)
            frequency_status = "available" if frequency is not None else "no_full_cycles"
        else:
            frequency = None
            frequency_status = "insufficient_duration"
    else:
        frequency = None
    strouhal = None
    if frequency is not None and u_inf and length_ref and u_inf > 0 and length_ref > 0:
        strouhal = frequency * length_ref / u_inf
    return {
        "samples": len(rows),
        "time_first": times[0],
        "time_last": times[-1],
        "cd_mean": fmean(cd),
        "cd_peak_abs": max(map(abs, cd)),
        "cl_mean": cl_mean,
        "cl_rms": math.sqrt(fmean((value - cl_mean) ** 2 for value in cl)),
        "cl_peak_abs": max(map(abs, cl)),
        "cm_mean": fmean(cm) if cm else None,
        "dominant_frequency_estimate": frequency,
        "strouhal_estimate": strouhal,
        "observation_convective_times": convective_times,
        "frequency_status": frequency_status,
        "non_finite": non_finite,
        "bytes_examined": size - read_floor,
        "coverage_limited": read_floor > floor and len(rows) < window_samples,
    }


def _find_coefficient_file(case_dir: Path, preferred: Optional[str]) -> Optional[Path]:
    if preferred:
        candidate = case_dir / preferred
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    candidates: List[Path] = []
    for root in (case_dir / "postProcessing", case_dir / "processor0" / "postProcessing"):
        if not root.is_dir():
            continue
        for name in COEFFICIENT_FILES:
            candidates.extend(
                path
                for path in root.glob(f"{OBJECT_NAME}/**/{name}")
                if path.is_file() and not path.is_symlink()
            )
    return max(candidates, key=lambda item: item.stat().st_mtime_ns) if candidates else None


def _coefficient_header(text: str) -> List[str]:
    for line in reversed(text.splitlines()):
        if not line.lstrip().startswith("#"):
            continue
        values = line.lstrip("# ").split()
        normalised = {_normalise_column(value) for value in values}
        if {"time", "cd", "cl"}.issubset(normalised):
            return values
    return []


def _normalise_column(value: str) -> str:
    cleaned = value.strip().lower()
    aliases = {
        "time": "time",
        "cd": "cd",
        "cl": "cl",
        "cm": "cm",
        "cmpitch": "cm",
    }
    return aliases.get(cleaned, cleaned)


def _crossing_frequency(
    times: Sequence[float], values: Sequence[float], center: float
) -> Optional[float]:
    crossings: List[float] = []
    for i in range(1, len(values)):
        left = values[i - 1] - center
        right = values[i] - center
        if left <= 0 < right and right != left:
            fraction = -left / (right - left)
            crossings.append(times[i - 1] + fraction * (times[i] - times[i - 1]))
    periods = [right - left for left, right in zip(crossings, crossings[1:]) if right > left]
    return 1.0 / fmean(periods) if periods else None


def _distribution_family(version: str, project_dir: str) -> str:
    lowered = project_dir.lower()
    if re.fullmatch(r"v\d{4}", version.lower()) or "openfoam-v" in lowered:
        return "openfoam-com"
    if version.isdigit() and int(version) >= 1000:
        return "openfoam-com"
    if re.fullmatch(r"\d+(?:\.\d+)?", version) and "openfoam" in lowered:
        return "foundation"
    return "unknown"


def _foundation_version_supported(version: str) -> bool:
    try:
        return int(version.split(".", 1)[0]) >= 10
    except ValueError:
        return False


def _binary_contains(path: Path, needle: bytes) -> bool:
    overlap = max(0, len(needle) - 1)
    previous = b""
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            combined = previous + chunk
            if needle in combined:
                return True
            previous = combined[-overlap:] if overlap else b""
    return False


def _foam_dictionary_path() -> str:
    value = os.environ.get("FOAM_APPBIN", "")
    candidate = Path(value) / "foamDictionary" if value else None
    if candidate and candidate.is_file():
        return str(candidate)
    from shutil import which

    executable = which("foamDictionary")
    if not executable:
        raise RuntimeError("环境中找不到 foamDictionary。")
    return executable


def _top_level_value(text: str, key: str) -> Optional[str]:
    depth = 0
    pattern = re.compile(rf"^\s*{re.escape(key)}\s+([^;]+);")
    for line in text.splitlines():
        code = line.split("//", 1)[0]
        if depth == 0:
            match = pattern.match(code)
            if match:
                return match.group(1).strip()
        depth += code.count("{") - code.count("}")
    return None


def _validate_configuration(
    patches: Sequence[str],
    rho_inf: float,
    u_inf: float,
    area_ref: float,
    length_ref: float,
    center: Sequence[float],
    lift: Sequence[float],
    drag: Sequence[float],
    pitch: Sequence[float],
    write_interval: int,
) -> None:
    if not patches or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", item) for item in patches):
        raise ValueError("forceCoeffs patches 必须是非空安全 patch 名称列表。")
    if any(not math.isfinite(value) or value <= 0 for value in (rho_inf, u_inf, area_ref, length_ref)):
        raise ValueError("forceCoeffs 的 rhoInf、UInf、Aref 和 lRef 必须为有限正数。")
    for label, vector in (("CofR", center), ("liftDir", lift), ("dragDir", drag), ("pitchAxis", pitch)):
        if len(vector) != 3 or any(not math.isfinite(float(value)) for value in vector):
            raise ValueError(f"{label} 必须包含 3 个有限数值。")
    for label, vector in (("liftDir", lift), ("dragDir", drag), ("pitchAxis", pitch)):
        if math.sqrt(sum(float(value) ** 2 for value in vector)) == 0:
            raise ValueError(f"{label} 不能是零向量。")
    dot = sum(float(a) * float(b) for a, b in zip(lift, drag))
    lift_mag = math.sqrt(sum(float(value) ** 2 for value in lift))
    drag_mag = math.sqrt(sum(float(value) ** 2 for value in drag))
    if abs(dot / (lift_mag * drag_mag)) > 1e-6:
        raise ValueError("liftDir 与 dragDir 必须正交。")
    if write_interval < 1:
        raise ValueError("forceCoeffs writeInterval 必须是正整数。")


def _configuration_dictionary(
    patches: Sequence[str],
    rho_inf: float,
    u_inf: float,
    area_ref: float,
    length_ref: float,
    center: Sequence[float],
    lift: Sequence[float],
    drag: Sequence[float],
    pitch: Sequence[float],
    write_interval: int,
) -> str:
    return "{ " + " ".join(
        (
            "type forceCoeffs;",
            'libs ("libforces.so");',
            f"patches ({' '.join(patches)});",
            "rho rhoInf;",
            f"rhoInf {_number(rho_inf)};",
            "log false;",
            f"CofR {_vector(center)};",
            f"liftDir {_vector(lift)};",
            f"dragDir {_vector(drag)};",
            f"pitchAxis {_vector(pitch)};",
            f"magUInf {_number(u_inf)};",
            f"lRef {_number(length_ref)};",
            f"Aref {_number(area_ref)};",
            "writeControl timeStep;",
            f"writeInterval {write_interval};",
        )
    ) + " }"


def _vector(values: Iterable[float]) -> str:
    return "(" + " ".join(_number(value) for value in values) + ")"


def _number(value: float) -> str:
    return f"{float(value):.12g}"
