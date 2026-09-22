from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import shutil
import statistics
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .parallel_profile import PROFILE_SCHEMA


TZ = ZoneInfo("Asia/Shanghai")


def rank_candidates(max_ranks: int, physical_cores: int) -> list[int]:
    values = {1}
    rank = 2
    while rank <= max_ranks:
        values.add(rank)
        rank *= 2
    if 1 < physical_cores <= max_ranks:
        values.add(physical_cores)
    values.add(max_ranks)
    return sorted(values)


def recommendations(results: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [item for item in results if item.get("status") == "completed"]
    if not valid:
        raise RuntimeError("没有成功完成的基准结果")
    fastest = min(valid, key=lambda item: item["median_seconds"])
    threshold = fastest["median_seconds"] * 1.10
    efficient = min(
        (item for item in valid if item["median_seconds"] <= threshold),
        key=lambda item: item["ranks"],
    )
    return {
        "fastest_ranks": fastest["ranks"],
        "fastest_median_seconds": fastest["median_seconds"],
        "resource_efficient_ranks": efficient["ranks"],
        "resource_efficient_median_seconds": efficient["median_seconds"],
        "selection_rule": "选择耗时不超过最快结果 10% 的最少 MPI ranks",
        "guidance": (
            f"同类约 {fastest['cells']} 单元 CPU 算例优先考虑 "
            f"{efficient['ranks']} ranks；追求最短墙钟时间可考虑 "
            f"{fastest['ranks']} ranks。不同物理模型和规模应做短程 scaling test。"
        ),
    }


def _run(command: list[str], cwd: Path, log: Path) -> float:
    started = time.monotonic()
    with log.open("w", encoding="utf-8") as stream:
        completed = subprocess.run(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=False,
        )
    elapsed = time.monotonic() - started
    if completed.returncode != 0:
        raise RuntimeError(
            f"命令失败（exit={completed.returncode}）：{' '.join(command)}；日志：{log}"
        )
    return elapsed


def _foam_header(object_name: str, class_name: str = "dictionary") -> str:
    return (
        "FoamFile\n{\n    format ascii;\n    class "
        f"{class_name};\n    object {object_name};\n}}\n"
    )


def _write_case(case: Path, target_cells: int, iterations: int) -> int:
    n = max(10, round(target_cells ** (1 / 3)))
    cells = n**3
    for relative in ("0", "constant", "system"):
        (case / relative).mkdir(parents=True, exist_ok=True)
    (case / "system/blockMeshDict").write_text(
        _foam_header("blockMeshDict")
        + f"""
convertToMeters 1;
vertices ((0 0 0) (1 0 0) (1 1 0) (0 1 0) (0 0 1) (1 0 1) (1 1 1) (0 1 1));
blocks (hex (0 1 2 3 4 5 6 7) ({n} {n} {n}) simpleGrading (1 1 1));
edges ();
boundary
(
    inlet {{ type patch; faces ((0 4 7 3)); }}
    outlet {{ type patch; faces ((1 2 6 5)); }}
    walls {{ type wall; faces ((0 1 5 4) (3 7 6 2) (0 3 2 1) (4 5 6 7)); }}
);
mergePatchPairs ();
""",
        encoding="utf-8",
    )
    (case / "0/U").write_text(
        _foam_header("U", "volVectorField")
        + """
dimensions [0 1 -1 0 0 0 0];
internalField uniform (1 0 0);
boundaryField
{
    inlet { type fixedValue; value uniform (1 0 0); }
    outlet { type zeroGradient; }
    walls { type slip; }
}
""",
        encoding="utf-8",
    )
    (case / "0/p").write_text(
        _foam_header("p", "volScalarField")
        + """
dimensions [0 2 -2 0 0 0 0];
internalField uniform 0;
boundaryField
{
    inlet { type zeroGradient; }
    outlet { type fixedValue; value uniform 0; }
    walls { type zeroGradient; }
}
""",
        encoding="utf-8",
    )
    (case / "constant/physicalProperties").write_text(
        _foam_header("physicalProperties")
        + "viscosityModel constant;\nnu [0 2 -1 0 0 0 0] 1e-05;\n",
        encoding="utf-8",
    )
    (case / "constant/transportProperties").write_text(
        _foam_header("transportProperties")
        + "transportModel Newtonian;\nnu [0 2 -1 0 0 0 0] 1e-05;\n",
        encoding="utf-8",
    )
    (case / "constant/momentumTransport").write_text(
        _foam_header("momentumTransport")
        + "simulationType laminar;\n",
        encoding="utf-8",
    )
    (case / "constant/turbulenceProperties").write_text(
        _foam_header("turbulenceProperties")
        + "simulationType laminar;\n",
        encoding="utf-8",
    )
    (case / "system/controlDict").write_text(
        _foam_header("controlDict")
        + f"""
application simpleFoam;
startFrom startTime;
startTime 0;
stopAt endTime;
endTime {iterations};
deltaT 1;
writeControl timeStep;
writeInterval {iterations + 1};
purgeWrite 1;
writeFormat binary;
runTimeModifiable false;
""",
        encoding="utf-8",
    )
    (case / "system/fvSchemes").write_text(
        _foam_header("fvSchemes")
        + """
ddtSchemes { default steadyState; }
gradSchemes { default Gauss linear; }
divSchemes { default none; div(phi,U) bounded Gauss linearUpwind grad(U); div((nuEff*dev2(T(grad(U))))) Gauss linear; }
laplacianSchemes { default Gauss linear corrected; }
interpolationSchemes { default linear; }
snGradSchemes { default corrected; }
wallDist { method meshWave; }
""",
        encoding="utf-8",
    )
    (case / "system/fvSolution").write_text(
        _foam_header("fvSolution")
        + """
solvers
{
    p { solver GAMG; tolerance 1e-7; relTol 0.05; smoother GaussSeidel; }
    U { solver smoothSolver; smoother symGaussSeidel; tolerance 1e-8; relTol 0.05; }
}
SIMPLE
{
    nNonOrthogonalCorrectors 0;
    consistent yes;
}
relaxationFactors
{
    fields { p 0.3; }
    equations { U 0.7; }
}
""",
        encoding="utf-8",
    )
    return cells


def _write_decompose(case: Path, ranks: int) -> None:
    (case / "system/decomposeParDict").write_text(
        _foam_header("decomposeParDict")
        + f"numberOfSubdomains {ranks};\nmethod scotch;\n",
        encoding="utf-8",
    )


def _clear_generated_times(case: Path) -> None:
    roots = [case, *sorted(case.glob("processor[0-9]*"))]
    for root in roots:
        for child in root.iterdir():
            if not child.is_dir() or child.name == "0":
                continue
            try:
                float(child.name)
            except ValueError:
                continue
            shutil.rmtree(child)


def _physical_cores() -> int:
    try:
        completed = subprocess.run(
            ["lscpu", "-p=CORE,SOCKET"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        pairs = {
            line.strip() for line in completed.stdout.splitlines()
            if line.strip() and not line.startswith("#")
        }
        return max(1, len(pairs))
    except (OSError, subprocess.SubprocessError):
        return max(1, os.cpu_count() or 1)


def _command_output(command: list[str]) -> str:
    try:
        return subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        ).stdout.strip()
    except OSError:
        return ""


def _cpu_model() -> str:
    output = _command_output(["lscpu"])
    for line in output.splitlines():
        if line.startswith("Model name:"):
            return line.split(":", 1)[1].strip()
    return platform.processor()


def run_benchmark(
    output_dir: Path,
    target_cells: int,
    iterations: int,
    repetitions: int,
    configured_max_ranks: int,
) -> dict[str, Any]:
    for command in ("blockMesh", "checkMesh", "simpleFoam", "decomposePar", "mpirun"):
        if shutil.which(command) is None:
            raise RuntimeError(f"缺少基准所需命令：{command}")
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    max_ranks = min(configured_max_ranks or available, available)
    if max_ranks < 1:
        raise ValueError("可测试 MPI ranks 必须至少为 1")
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".benchmark.lock"
    lock_stream = lock_path.open("w", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("已有多核性能基准正在运行") from exc
        for abandoned in output_dir.glob("parallel-benchmark-*"):
            if abandoned.is_dir() and not abandoned.is_symlink():
                shutil.rmtree(abandoned)
        staging = Path(tempfile.mkdtemp(prefix="parallel-benchmark-", dir=output_dir))
        case = staging / "case"
        logs = staging / "logs"
        logs.mkdir()
        cells = _write_case(case, target_cells, iterations)
        _run(["blockMesh", "-case", str(case)], case, logs / "blockMesh.log")
        _run(["checkMesh", "-case", str(case)], case, logs / "checkMesh.log")
        candidates = rank_candidates(max_ranks, _physical_cores())
        results: list[dict[str, Any]] = []
        baseline = None
        for ranks in candidates:
            print(f"正在测试 MPI ranks={ranks}（预热 1 次，正式重复 {repetitions} 次）", flush=True)
            if ranks > 1:
                shutil.rmtree(case / "processor0", ignore_errors=True)
                for processor in case.glob("processor[0-9]*"):
                    shutil.rmtree(processor)
                _write_decompose(case, ranks)
                _run(
                    ["decomposePar", "-case", str(case), "-force"],
                    case,
                    logs / f"decompose-{ranks}.log",
                )
                command = ["mpirun", "-np", str(ranks), "simpleFoam", "-case", str(case), "-parallel"]
            else:
                command = ["simpleFoam", "-case", str(case)]
            _clear_generated_times(case)
            _run(command, case, logs / f"rank-{ranks}-warmup.log")
            samples = []
            for index in range(repetitions):
                _clear_generated_times(case)
                samples.append(
                    _run(command, case, logs / f"rank-{ranks}-repeat-{index + 1}.log")
                )
            median = statistics.median(samples)
            if baseline is None:
                baseline = median
            speedup = baseline / median
            results.append(
                {
                    "status": "completed",
                    "ranks": ranks,
                    "cells": cells,
                    "cells_per_rank": round(cells / ranks),
                    "samples_seconds": [round(value, 6) for value in samples],
                    "median_seconds": round(median, 6),
                    "speedup": round(speedup, 4),
                    "parallel_efficiency": round(speedup / ranks, 4),
                }
            )
        profile = {
            "schema": PROFILE_SCHEMA,
            "status": "completed",
            "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
            "validity": "长期有效，直到人类重新执行完整基准并原子替换本报告",
            "scope": "单机 CPU、MPI、三维层流 steady simpleFoam 标准负载",
            "hardware": {
                "cpu_model": _cpu_model(),
                "physical_cores_detected": _physical_cores(),
                "logical_cpus_available": available,
                "kernel": platform.release(),
                "platform": platform.platform(),
            },
            "openfoam": {
                "WM_PROJECT": os.environ.get("WM_PROJECT", ""),
                "WM_PROJECT_VERSION": os.environ.get("WM_PROJECT_VERSION", ""),
                "WM_OPTIONS": os.environ.get("WM_OPTIONS", ""),
                "simpleFoam": shutil.which("simpleFoam") or "",
                "mpi_version": _command_output(["mpirun", "--version"]).splitlines()[:2],
            },
            "benchmark": {
                "solver": "simpleFoam",
                "cells": cells,
                "target_cells": target_cells,
                "iterations": iterations,
                "repetitions": repetitions,
                "warmup_runs_per_rank": 1,
                "tested_ranks": candidates,
                "results": results,
            },
            "recommendations": recommendations(results),
            "limitations": [
                "结果代表当前标准算例，不是所有 OpenFOAM 物理模型的全局最优核数。",
                "燃烧、多相、拉格朗日颗粒、动网格、自定义求解器及高频写盘应做实际算例短程扩展测试。",
                "报告不会按时间自动失效；硬件、WSL 资源、OpenFOAM 或 MPI 改变后由人类决定是否重测。",
            ],
        }
        report_json = staging / "parallel_profile.json"
        report_md = staging / "parallel_profile.md"
        report_json.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report_md.write_text(_markdown(profile), encoding="utf-8")
        final_logs = output_dir / "logs"
        if final_logs.exists():
            shutil.rmtree(final_logs)
        logs.replace(final_logs)
        report_md.replace(output_dir / "parallel_profile.md")
        # JSON is the workflow commit marker and is replaced last.
        report_json.replace(output_dir / "parallel_profile.json")
        return profile
    finally:
        if "staging" in locals():
            shutil.rmtree(staging, ignore_errors=True)
        lock_stream.close()


def _markdown(profile: dict[str, Any]) -> str:
    benchmark = profile["benchmark"]
    recommendation = profile["recommendations"]
    rows = "\n".join(
        f"| {item['ranks']} | {item['cells_per_rank']} | {item['median_seconds']:.3f} | "
        f"{item['speedup']:.3f} | {item['parallel_efficiency']:.1%} |"
        for item in benchmark["results"]
    )
    return f"""# OpenFOAM 单机 MPI 多核性能报告

## 测试状态

- 生成时间：{profile['generated_at']}
- 有效期：{profile['validity']}
- 测试范围：{profile['scope']}
- OpenFOAM：{profile['openfoam']['WM_PROJECT']} {profile['openfoam']['WM_PROJECT_VERSION']} `{profile['openfoam']['WM_OPTIONS']}`
- 标准负载：`simpleFoam`，{benchmark['cells']} 单元，{benchmark['iterations']} 次迭代，每个 ranks 正式重复 {benchmark['repetitions']} 次

## 测试结果

| MPI ranks | 单元/rank | 中位耗时（秒） | 加速比 | 并行效率 |
|---:|---:|---:|---:|---:|
{rows}

## 使用建议

- 资源效率配置：{recommendation['resource_efficient_ranks']} ranks。
- 最短墙钟时间配置：{recommendation['fastest_ranks']} ranks。
- 选择原则：{recommendation['selection_rule']}。
- 指导：{recommendation['guidance']}

## 适用边界

""" + "\n".join(f"- {item}" for item in profile["limitations"]) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m openfoam_team.parallel_benchmark")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--cells", required=True, type=int)
    parser.add_argument("--iterations", required=True, type=int)
    parser.add_argument("--repetitions", required=True, type=int)
    parser.add_argument("--max-ranks", required=True, type=int)
    args = parser.parse_args()
    if min(args.cells, args.iterations, args.repetitions) < 1 or args.max_ranks < 0:
        raise SystemExit("cells/iterations/repetitions 必须为正整数，max-ranks 必须为非负整数")
    try:
        profile = run_benchmark(
            args.output_dir.resolve(),
            args.cells,
            args.iterations,
            args.repetitions,
            args.max_ranks,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(profile["recommendations"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
