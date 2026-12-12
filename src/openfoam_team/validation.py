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
import time
import fcntl
import uuid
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


def solver_identity(application: str) -> dict:
    executable = shutil.which(application)
    if not executable:
        raise ValueError(f"求解器不可用：{application}")
    path = Path(executable).resolve()
    return {"application": application, "path": str(path), "sha256": _digest(path)}


def complete_steps(text: str) -> int:
    """Require ordered, finite step starts paired with solver timing records."""
    previous = -math.inf
    pending = False
    count = 0
    for line in text.splitlines():
        start = re.fullmatch(r"Time\s*=\s*(\S+)\s*", line)
        if start:
            value = float(start[1].removesuffix("s"))
            if pending or not math.isfinite(value) or value <= previous:
                raise ValueError("smoke 时间步未完成或时间未递增。")
            previous, pending = value, True
        elif pending and re.match(r"ExecutionTime\s*=\s*[\d.eE+-]+\s+s\s+ClockTime\s*=\s*[\d.eE+-]+\s+s", line):
            count += 1
            pending = False
        elif line.strip() == "End":
            if pending:
                raise ValueError("smoke 末步未完整结束。")
            return count
    raise ValueError("smoke 缺少正常 End。")


def check_preflight(case: Path, artifact_id: str = "", *, production: bool = False) -> list[str]:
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
        if report.get("artifact_id", "") != artifact_id:
            return ["smoke 验证未使用本任务选定的求解器产物。"]
        checks = report["checks"]
        if not all(
            checks.get(name, {}).get("passed") is True
            for name in ("dictionaries", "mesh", "smoke")
        ):
            return ["字典、网格和 smoke 验证必须全部通过。"]
        smoke = checks["smoke"]
        requested = smoke.get("steps_requested")
        if (type(requested) is not int or not 1 <= requested <= 100
                or type(smoke.get("steps_observed")) is not int
                or smoke["steps_observed"] < requested or not checks["dictionaries"].get("recursive")):
            return ["缺少完整步数或递归字典验证，请重新执行 preflight。"]
        if solver_identity(report["solver"]["application"]) != report["solver"]:
            return ["求解器路径或二进制内容已变化。"]
        if report.get("artifact_id"):
            config = load_config(case)
            verify_artifact(Path(config["solver_library"]), report["artifact_id"])
            if production:
                from .dossier import dossier_errors
                errors = dossier_errors(Path(config["solver_library"]), artifact_id)
                if errors:
                    return ["技术档案需由 coder 补齐：" + "；".join(errors)]
        for check in checks.values():
            log = case / check["log"]
            if (
                not log.resolve().is_relative_to(case.resolve())
                or _digest(log) != check["sha256"]
            ):
                return ["验证证据日志缺失、越界或发生变化。"]
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [
            "缺少有效的 task/validation/preflight.json；请执行 openfoam-team preflight。"
        ]


def preflight(
    case: Path, *, timeout: int = 120, steps: int = 10, artifact_id: str = "", force: bool = False,
    reason: str = "", total_timeout: int = 600
) -> dict:
    if not 1 <= steps <= 100 or not 1 <= timeout <= 3600:
        raise ValueError("preflight requires 1-100 smoke steps and a 1-3600 second timeout")
    if total_timeout < 1:
        raise ValueError("预检总时限必须为正数")
    if force and not reason.strip():
        raise ValueError("强制重验必须通过 --reason 记录新证据或新问题")
    lock_path = case.resolve() / "task" / ".runtime" / "preflight.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该算例已有 preflight 正在执行。") from exc
        if not force and not check_preflight(case, artifact_id):
            report = json.loads((case / REPORT).read_text())
            if (report.get("artifact_id", "") == artifact_id
                    and report["checks"]["smoke"].get("steps_observed", 0) >= steps):
                return {**report, "reused": True}
        return _preflight(case, timeout=timeout, steps=steps, artifact_id=artifact_id, force=force, reason=reason, total_timeout=total_timeout)


def _preflight(
    case: Path, *, timeout: int = 120, steps: int = 10, artifact_id: str = "", force: bool = False,
    reason: str = "", total_timeout: int = 600
) -> dict:
    """Run syntax/mesh checks and an isolated serial smoke run with hard limits."""
    started = time.monotonic()

    def remaining():
        budget = total_timeout - (time.monotonic() - started)
        if budget <= 0:
            raise ValueError("超过 preflight 总时限")
        return min(timeout, budget)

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
    # Keep old validation evidence immutable, even after a failed revalidation.
    log_root = case / "log" / "workflow" / ("preflight-" + uuid.uuid4().hex)
    log_root.mkdir(parents=True)
    try:
        previous = json.loads((case / REPORT).read_text()) if not force else {}
    except (OSError, ValueError):
        previous = {}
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
        "plan": {
            "question": "当前输入、网格和所选求解器能否读取并推进？",
            "metric": "字典解析、Mesh OK、完整时间步、正常结束及致命错误",
            "criterion": f"字典与网格通过，至少{steps}个完整时间步，正常End且无致命数值错误",
            "on_pass": "进入原请求已授权的基线或验证阶段；不代表科学验收通过",
            "on_fail": "依据失败的具体检查定位修复；输入改变后只重验受影响部分",
            "new_evidence_or_question": reason,
        },
    }
    (case / "temp").mkdir(exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix="preflight-", dir=case / "temp")
    )
    report["smoke_case"] = str(temporary.relative_to(case))

    def run(argv, log):
        remaining()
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
                    return child.wait(timeout=remaining())
                except BaseException:
                    import signal

                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    raise

    def dependencies(name):
        return {key: value for key, value in inputs.items()
                if (not key.startswith("constant/polyMesh/") if name == "dictionaries"
                    else key.startswith(("constant/", "system/")))}

    def reuse(name):
        if previous.get("artifact_id", "") != artifact_id:
            return False
        check = reusable_component(case, previous, name, dependencies(name), identity)
        if check and (name != "dictionaries" or check.get("recursive")):
            report["checks"][name] = {**check, "reused": True}
            return True
        return False

    def record(name, log, passed):
        report["checks"][name] = {
            "passed": bool(passed),
            "log": str(log.relative_to(case)),
            "sha256": _digest(log),
        }
        if name in {"dictionaries", "mesh"}:
            report["checks"][name]["dependencies"] = dependencies(name)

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
            remaining()
            shutil.copytree(source, temporary / name)
        if not reuse("dictionaries"):
            syntax_log = log_root / "preflight-dictionaries.log"
            syntax_log.write_text("")
            syntax_ok = True
            for directory in ("0", "system", "constant"):
                for path in sorted((temporary / directory).rglob("*")):
                    if set(path.relative_to(temporary).parts) & {"polyMesh", "triSurface", "geometry"}:
                        continue
                    if path.is_file() and path.suffix not in {".stl", ".obj", ".gz"}:
                        syntax_ok &= (
                            run(["foamDictionary", "-expand", str(path)], syntax_log) == 0
                        )
            record("dictionaries", syntax_log, syntax_ok)
            report["checks"]["dictionaries"]["recursive"] = True
            if not syntax_ok:
                raise ValueError("字典语法检查失败。")
        if not reuse("mesh"):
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
                timeout=remaining(),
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
        report["solver"] = solver_identity(app)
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
            [report["solver"]["path"], "-case", str(temporary), "-noFunctionObjects", *solver_options],
            smoke_log,
        )
        text = smoke_log.read_text(errors="replace")
        from .solver_evidence import collect_solver_evidence
        evidence = collect_solver_evidence(smoke_log, target_steps=steps,
                                           max_scan_seconds=max(1, int(remaining())))
        report["numerical_summary"] = evidence["summary"]
        report["numerical_warnings"] = evidence["warnings"]
        report["numerical_coverage"] = evidence["coverage"]
        record("smoke", smoke_log, False)
        report["checks"]["smoke"]["steps_requested"] = steps
        observed = complete_steps(text)
        numerical_lines = "\n".join(
            line
            for line in text.splitlines()
            if not line.startswith(("sigFpe", "FOAM_SIGFPE", "FOAM_SETNAN"))
        )
        fatal = re.search(
            r"FOAM FATAL|^Floating point exception|Segmentation fault|\b(?:nan|inf(?:inity)?)\b",
            numerical_lines,
            re.I | re.M,
        )
        passed = (
            code == 0
            and observed >= steps
            and not fatal and not evidence["fatal_markers"]
            and bool(re.search(r"^End\s*$", text, re.M))
        )
        report["checks"]["smoke"].update(passed=passed, steps_observed=observed)
        if not passed:
            raise ValueError("smoke 未完整结束、步数不足或存在致命数值错误。")
        if inputs != case_manifest(case):
            raise ValueError("验证期间输入发生变化，结果作废。")
        if solver_identity(app) != report["solver"]:
            raise ValueError("验证期间求解器变化。")
        remaining()
        report["status"] = "passed"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    finally:
        (case / REPORT).parent.mkdir(parents=True, exist_ok=True)
        report.update(total_timeout=total_timeout, elapsed_seconds=time.monotonic() - started)
        _atomic_json(case / REPORT, report)
        if report["status"] == "passed":
            shutil.rmtree(temporary)
    return report


def reusable_component(case: Path, previous: dict, name: str, dependencies: dict, identity: dict) -> dict:
    check = previous.get("checks", {}).get(name, {})
    if (previous.get("schema") != "openfoam-preflight/v1" or previous.get("environment") != identity
            or check.get("passed") is not True or check.get("dependencies") != dependencies):
        return {}
    try:
        path = case / check["log"]
        if not path.resolve().is_relative_to(case.resolve()) or _digest(path) != check["sha256"]:
            return {}
    except (OSError, KeyError):
        return {}
    return check
