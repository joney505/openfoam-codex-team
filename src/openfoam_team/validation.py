"""Executable preflight evidence tied to the exact case inputs and environment.

This is numerical startup evidence, not mesh independence or physical validation.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import fcntl
from pathlib import Path

from .guard import input_files, _digest
from .solver_registry import environment_identity, verify_artifact
from .storage import load_config, now_iso, _atomic_json

REPORT = "task/validation/preflight.json"


def case_manifest(case: Path) -> dict[str, str]:
    paths = set(input_files(case))
    mesh = case / "constant" / "polyMesh"
    if mesh.is_dir():
        paths.update(path for path in mesh.rglob("*") if path.is_file())
    return {
        path.relative_to(case).as_posix(): _digest(path)
        for path in sorted(paths)
        if path.is_file()
    }


def check_preflight(case: Path, artifact_id: str = "") -> list[str]:
    try:
        report = json.loads((case / REPORT).read_text())
        if (
            report.get("schema") != "openfoam-preflight/v1"
            or report.get("status") != "passed"
        ):
            return ["缺少通过的数值启动验证。"]
        if report["inputs"] != case_manifest(case):
            return ["验证后的算例输入、网格或脚本发生变化，请重新执行 preflight。"]
        if report["environment"] != environment_identity():
            return ["验证环境与当前 OpenFOAM 环境不同。"]
        if artifact_id and report.get("artifact_id") != artifact_id:
            return ["smoke 验证未使用本任务选定的求解器产物。"]
        checks = report["checks"]
        if not all(
            checks.get(name, {}).get("passed") is True
            for name in ("dictionaries", "mesh", "smoke")
        ):
            return ["字典、网格和 smoke 验证必须全部通过。"]
        if report.get("artifact_id"):
            config = load_config(case)
            verify_artifact(Path(config["solver_library"]), report["artifact_id"])
        for check in checks.values():
            log = case / check["log"]
            if (
                not log.resolve().is_relative_to(case.resolve())
                or _digest(log) != check["sha256"]
            ):
                return ["验证证据日志缺失、越界或发生变化。"]
        return []
    except (OSError, ValueError, KeyError, TypeError):
        return [
            "缺少有效的 task/validation/preflight.json；请执行 openfoam-team preflight。"
        ]


def preflight(
    case: Path, *, timeout: int = 120, steps: int = 10, artifact_id: str = ""
) -> dict:
    lock_path = case.resolve() / "task" / ".runtime" / "preflight.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该算例已有 preflight 正在执行。") from exc
        return _preflight(case, timeout=timeout, steps=steps, artifact_id=artifact_id)


def _preflight(
    case: Path, *, timeout: int = 120, steps: int = 10, artifact_id: str = ""
) -> dict:
    """Run syntax/mesh checks and an isolated serial smoke run with hard limits."""
    case = case.resolve()
    if not 1 <= steps <= 100 or not 1 <= timeout <= 3600:
        raise ValueError(
            "preflight requires 1-100 smoke steps and a 1-3600 second timeout"
        )
    config = load_config(case)
    identity = environment_identity()
    if not all(identity.values()):
        raise ValueError("请先加载目标 OpenFOAM 环境。")
    inputs = case_manifest(case)
    log_root = case / "log" / "workflow"
    report = {
        "schema": "openfoam-preflight/v1",
        "status": "failed",
        "timestamp": now_iso(),
        "environment": identity,
        "inputs": inputs,
        "checks": {},
        "commands": [],
        "artifact_id": artifact_id,
        "validation_level": "numerical_startup_only",
    }
    (case / "temp").mkdir(exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix="preflight-", dir=case / "temp")
    )
    report["smoke_case"] = str(temporary.relative_to(case))

    def run(argv, log):
        report["commands"].append(argv)
        with log.open("a") as output:
            with subprocess.Popen(
                argv,
                cwd=temporary,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as child:
                try:
                    return child.wait(timeout=timeout)
                except BaseException:
                    import signal

                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    raise

    def record(name, log, passed):
        report["checks"][name] = {
            "passed": bool(passed),
            "log": str(log.relative_to(case)),
            "sha256": _digest(log),
        }

    try:
        # Copy only initial inputs; existing production results are never touched.
        for name in ("0", "constant", "system"):
            source = case / name
            if not source.is_dir():
                raise ValueError(f"缺少初始算例目录：{name}")
            if source.is_symlink() or any(
                path.is_symlink() for path in source.rglob("*")
            ):
                raise ValueError(f"preflight 不接受输入树中的符号链接：{name}")
            shutil.copytree(source, temporary / name)
        syntax_log = log_root / "preflight-dictionaries.log"
        syntax_log.write_text("")
        syntax_ok = True
        for directory in ("0", "system", "constant"):
            for path in sorted((temporary / directory).iterdir()):
                if path.is_file() and path.suffix not in {".stl", ".obj", ".gz"}:
                    syntax_ok &= (
                        run(["foamDictionary", "-expand", str(path)], syntax_log) == 0
                    )
        record("dictionaries", syntax_log, syntax_ok)
        if not syntax_ok:
            raise ValueError("字典语法检查失败。")
        mesh_log = log_root / "preflight-mesh.log"
        mesh_log.write_text("")
        mesh_ok = run(["checkMesh", "-case", str(temporary)], mesh_log) == 0
        mesh_text = mesh_log.read_text(errors="replace")
        mesh_ok &= "Mesh OK." in mesh_text and "Failed " not in mesh_text
        record("mesh", mesh_log, mesh_ok)
        if not mesh_ok:
            raise ValueError("网格检查未通过。")
        control = temporary / "system" / "controlDict"

        def value(key):
            return subprocess.check_output(
                ["foamDictionary", str(control), "-entry", key, "-value"],
                cwd=temporary,
                text=True,
                timeout=timeout,
            ).strip()

        app = value("application")
        solver_options = []
        if artifact_id:
            artifact = verify_artifact(Path(config["solver_library"]), artifact_id)
            if artifact["kind"] == "application":
                app = str(Path(config["solver_library"]) / artifact["artifact_path"])
            else:
                solver_options = [
                    "-libs",
                    f'("{Path(config["solver_library"]) / artifact["artifact_path"]}")',
                ]
        if not shutil.which(app):
            raise ValueError(f"求解器不可用：{app}")
        dt = float(value("deltaT"))
        if not math.isfinite(dt) or dt <= 0:
            raise ValueError("deltaT 必须是有限正数。")
        # Fixed small horizon, no runtime postprocessing, no production outputs.
        smoke_log = log_root / "preflight-smoke.log"
        smoke_log.write_text("")
        for key, val in (
            ("startFrom", "startTime"),
            ("startTime", "0"),
            ("stopAt", "endTime"),
            ("endTime", str(dt * steps)),
            ("adjustTimeStep", "no"),
            ("writeControl", "timeStep"),
            ("writeInterval", str(steps + 1)),
        ):
            if run(
                ["foamDictionary", str(control), "-entry", key, "-set", val], smoke_log
            ):
                raise ValueError(f"无法设置 smoke 参数 {key}")
        code = run(
            [app, "-case", str(temporary), "-noFunctionObjects", *solver_options],
            smoke_log,
        )
        text = smoke_log.read_text(errors="replace")
        observed = len(re.findall(r"^Time = ", text, re.M))
        numerical_lines = "\n".join(
            line
            for line in text.splitlines()
            if not line.startswith(("sigFpe", "FOAM_SIGFPE", "FOAM_SETNAN"))
        )
        fatal = re.search(
            r"FOAM FATAL|^Floating point exception|Segmentation fault|\bnan\b",
            numerical_lines,
            re.I | re.M,
        )
        passed = (
            code == 0
            and observed >= min(steps, 3)
            and not fatal
            and bool(re.search(r"^End\s*$", text, re.M))
        )
        record("smoke", smoke_log, passed)
        report["checks"]["smoke"]["steps_observed"] = observed
        if not passed:
            raise ValueError("smoke 未完整结束、步数不足或存在致命数值错误。")
        if inputs != case_manifest(case):
            raise ValueError("验证期间输入发生变化，结果作废。")
        report["status"] = "passed"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    finally:
        (case / REPORT).parent.mkdir(parents=True, exist_ok=True)
        _atomic_json(case / REPORT, report)
        if report["status"] == "passed":
            shutil.rmtree(temporary)
    return report
