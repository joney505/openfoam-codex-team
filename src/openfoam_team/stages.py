"""Stage delivery and explicit, bounded run permissions.

Contracts come only from the original human request, never Agent output. Existing
tasks without a contract keep their launch policy. A stage is not scientific
acceptance and cannot grant compilation, cleanup or an otherwise forbidden run.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from pathlib import Path

from .storage import _atomic_json
from .validation import case_manifest

class StageBoundaryError(ValueError):
    """A stage limit needs a scoped configuration fix, not a numerical diagnosis."""


PHASES = ("startup", "baseline", "numerical_validation", "acceptance")


def production_forbidden(request: str) -> bool:
    return bool(re.search(r"(?:禁止|不得|不自动|不能自动|不要自动)[^\n。]{0,45}(?:生产|production)", request, re.I))


def check_request_restrictions(case: Path, request: str, purpose: str) -> None:
    if production_forbidden(request):
        if purpose == "production":
            raise StageBoundaryError("原请求明确禁止自动生产，阶段策略和用途标签不能覆盖此限制")
        durations = re.findall(r"(?:禁止|不得|不自动|不能自动|不要自动)[^\n。]{0,30}?(\d+(?:\.\d+)?)\s*(?:s|秒)[^\n。]{0,15}生产", request, re.I)
        if durations and dictionary_number(case, "system/controlDict:endTime") >= min(map(float, durations)):
            raise StageBoundaryError("不能将被禁止的完整时间跨度改标为 diagnostic 来启动")


def request_contract(case: Path, request: str) -> dict:
    lines = re.findall(r"^STAGE_CONTRACT:\s*(\{[^\n]+\})\s*$", request, re.M)
    if not lines:
        if re.search(r"^STAGE_CONTRACT:", request, re.M):
            raise StageBoundaryError("STAGE_CONTRACT 必须在同一行提供完整 JSON 对象，不能静默退回旧启动策略")
        return {}
    if len(lines) != 1:
        raise StageBoundaryError("每次请求只能包含一个 STAGE_CONTRACT")
    contract = json.loads(lines[0])
    required = {"id", "phase", "owner", "goal", "case_dir", "allowed_purposes",
                "max_end_time", "max_ranks", "max_wall_seconds", "max_runs",
                "parameter_bounds", "stop_patterns"}
    if set(contract) != required:
        raise StageBoundaryError("STAGE_CONTRACT 字段必须为：" + ", ".join(sorted(required)))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", contract["id"]):
        raise StageBoundaryError("阶段 ID 必须为 1-80 位字母、数字、下划线或短横线")
    if contract["phase"] not in PHASES or contract["owner"] != "writer" or not contract["goal"].strip():
        raise StageBoundaryError("阶段必须明确目标，owner 当前仅支持 writer")
    if contract["case_dir"] != str(case.resolve()):
        raise StageBoundaryError("阶段授权只适用于指定算例绝对路径")
    if not isinstance(contract["allowed_purposes"], list) or not set(contract["allowed_purposes"]) <= {"diagnostic", "production"}:
        raise StageBoundaryError("阶段运行用途只能为 diagnostic、production 或空列表")
    for key in ("max_end_time", "max_ranks", "max_wall_seconds", "max_runs"):
        value = contract[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise StageBoundaryError(f"{key} 必须是有限正数")
        if key != "max_end_time" and type(value) is not int:
            raise StageBoundaryError(f"{key} 必须是正整数")
    if not isinstance(contract["parameter_bounds"], dict):
        raise StageBoundaryError("parameter_bounds 必须为字典")
    for selector, limits in contract["parameter_bounds"].items():
        _selector(case, selector)
        if (not isinstance(limits, list) or len(limits) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in limits)
                or limits[0] > limits[1]):
            raise StageBoundaryError("参数范围必须是有限的 [最小值, 最大值]")
    if not isinstance(contract["stop_patterns"], list):
        raise StageBoundaryError("stop_patterns 必须为非空文本组成的列表")
    # Literal patterns: avoid arbitrary or catastrophically expensive regexes.
    if any(not isinstance(p, str) or not p or len(p) > 200 for p in contract["stop_patterns"]):
        raise StageBoundaryError("每个停止标记必须是 1-200 字符的字面文本")
    if "production" in contract["allowed_purposes"] and production_forbidden(request):
        raise StageBoundaryError("请求中的生产禁止条件与阶段授权冲突，不能自动扩大权限")
    return contract


def _selector(case: Path, selector: str) -> tuple[Path, str]:
    name, separator, entry = selector.partition(":")
    path = case / name
    if (not separator or not entry or entry.startswith("-") or Path(name).is_absolute()
            or ".." in Path(name).parts or not Path(name).parts
            or Path(name).parts[0] not in {"0", "constant", "system"}
            or not path.resolve().is_relative_to(case.resolve())):
        raise StageBoundaryError("参数必须为算例内 0/、constant/ 或 system/ 的 文件:条目")
    return path, entry


def dictionary_number(case: Path, selector: str) -> float:
    path, entry = _selector(case, selector)
    try:
        result = subprocess.run(["foamDictionary", str(path), "-entry", entry, "-value"],
                                text=True, capture_output=True, timeout=20, check=True)
        value = float(re.sub(r"^uniform\s+", "", result.stdout.strip().rstrip(";")))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise StageBoundaryError("阶段数值参数读取失败：" + selector) from exc
    if not math.isfinite(value):
        raise StageBoundaryError("阶段参数不是有限数值：" + selector)
    return value


def stage_scope(case: Path, contract: dict) -> dict:
    """Freeze physical inputs after the first run; mask only declared scalars.

    Reject ambiguous entries rather than permitting arbitrary edits to a whole
    parameter file. Mesh/physics changes need a new human stage contract.
    """
    inputs = {name: digest for name, digest in case_manifest(case).items()
              if name.startswith(("0/", "constant/", "system/"))}
    bounds = {"system/controlDict:endTime": [0, contract["max_end_time"]],
              "system/decomposeParDict:numberOfSubdomains": [1, contract["max_ranks"]],
              **contract.get("parameter_bounds", {})}
    for name in {key.partition(":")[0] for key in bounds}:
        if name not in inputs:
            continue  # dictionary_number will reject missing parameter inputs.
        text = (case / name).read_text()
        for selector in bounds:
            filename, _, entry = selector.partition(":")
            if filename != name:
                continue
            if not re.fullmatch(r"[A-Za-z_]\w*", entry):
                raise StageBoundaryError("阶段数值范围目前只支持文件内唯一的简单标量条目：" + selector)
            pattern = re.compile(r"(?m)((?:^|(?<=[;{}]))\s*" + re.escape(entry) + r"\s+)(?:uniform\s+)?[-+0-9.eE]+\s*;")
            text, count = pattern.subn(lambda match: match[1] + "<stage-scalar>;", text)
            if count != 1:
                raise StageBoundaryError("无法唯一绑定阶段标量条目：" + selector)
        inputs[name] = hashlib.sha256(text.encode()).hexdigest()
    return inputs


def check_stage_run(case: Path, contract: dict, purpose: str, timeout: int,
                    runs: list[dict], current_run_id: str = "") -> None:
    if not contract:
        return
    # Validate again at the execution boundary, including recovered watcher runs.
    request_contract(case, "STAGE_CONTRACT: " + json.dumps(contract))
    if purpose not in contract["allowed_purposes"]:
        raise StageBoundaryError("运行用途超出人类阶段授权")
    if timeout <= 0 or timeout > contract["max_wall_seconds"]:
        raise StageBoundaryError("运行必须受阶段墙钟预算限制，不允许无期限计算")
    prior = [r for r in runs if r.get("task_policy", {}).get("stage_contract", {}).get("id") == contract["id"]
             and r["run_id"] != current_run_id]
    if len(prior) >= contract["max_runs"]:
        raise StageBoundaryError("阶段运行预算已耗尽；已保存证据，不代表物理或数值失败")
    scope = stage_scope(case, contract)
    for previous in prior:
        bound = previous.get("task_policy", {}).get("stage_scope")
        if bound is not None and bound != scope:
            raise StageBoundaryError("物理输入或网格变化超出阶段声明的标量范围，需要新的明确阶段范围")
    selectors = {"system/controlDict:endTime": [0, contract["max_end_time"]],
                 **contract["parameter_bounds"]}
    # A user parameter bound cannot widen the built-in physical-time cap.
    end = dictionary_number(case, "system/controlDict:endTime")
    if end > contract["max_end_time"]:
        raise StageBoundaryError("endTime 超出阶段授权")
    for selector, (lower, upper) in selectors.items():
        value = dictionary_number(case, selector)
        if not lower <= value <= upper:
            raise StageBoundaryError(f"{selector}={value} 超出阶段授权 [{lower}, {upper}]")
    ranks = dictionary_number(case, "system/decomposeParDict:numberOfSubdomains") if (case / "system/decomposeParDict").exists() else 1
    if ranks < 1 or ranks != int(ranks) or ranks > contract["max_ranks"]:
        raise StageBoundaryError("并行配置超出阶段核数上限")


def validate_delivery(delivery: dict | None) -> None:
    if not delivery:
        raise StageBoundaryError("阶段任务必须返回 stage_delivery，明确问题、指标和出口")
    required = {"question", "metric", "criterion", "evidence", "decision", "next_action"}
    if set(delivery) != required or delivery["decision"] not in {"advance", "repair", "block"}:
        raise StageBoundaryError("stage_delivery 字段或 decision 无效")
    for key in required - {"decision", "evidence"}:
        if not isinstance(delivery[key], str) or not delivery[key].strip():
            raise StageBoundaryError("阶段交付缺少 " + key)
    if not isinstance(delivery["evidence"], list) or any(not isinstance(p, str) for p in delivery["evidence"]):
        raise StageBoundaryError("阶段 evidence 必须是算例内证据文件路径列表")


def evidence_identity(path: Path) -> str:
    if path.stat().st_size > 8 * 1024 * 1024:
        # Large solver/field files are inputs to a compact metric report, not a
        # reason to rescan gigabytes on every handoff or claim new information.
        return "large-evidence-requires-compact-metrics:" + path.suffix
    if path.suffix == ".json":
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and data.get("schema") == "openfoam-preflight/v1":
                # Temp names, timestamps and raw log hashes are not new startup information.
                checks = {key: {k: v for k, v in item.items() if k in {"passed", "steps_observed", "dependencies"}}
                          for key, item in data.get("checks", {}).items()}
                data = {key: data.get(key) for key in ("schema", "status", "inputs", "environment", "artifact_id")}
                data["checks"] = checks
                return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        except (OSError, ValueError):
            pass
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if path.suffix == ".log":
            for line in stream:
                if re.match(rb"^(?:Build\s*:|Exec\s*:|Date\s*:|Time\s*:|Case\s*:|ExecutionTime\s*=)", line):
                    continue
                line = re.sub(rb"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?", b"<timestamp>", line)
                line = re.sub(rb"preflight-[A-Za-z0-9_.-]+", b"preflight-<run>", line)
                digest.update(line)
        else:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def progress_route(case: Path, contract: dict, progress: dict, role: str,
                   destination: str, result: dict, run_id: str) -> tuple[str, dict]:
    """Detect unchanged decisions using content identities, not log filenames.

    One recovery goes to the stage owner. Recurrence after that pauses scheduling
    with recoverable state; it never grants a run or fabricates scientific failure.
    """
    if not contract:
        return destination, progress
    delivery = result.get("stage_delivery")
    # A terminal block can originate in the orchestrator before a delivery is accepted.
    if not delivery and result["status"] == "blocked" and destination == "human":
        return destination, progress
    try:
        validate_delivery(delivery)
    except ValueError as exc:
        delivery = {"question": "交付契约缺失", "evidence": [], "decision": "repair"}
        result["details"].append(str(exc))
    evidence = []
    for name in delivery["evidence"]:
        path = case / name
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(case.resolve()):
            evidence.append(evidence_identity(path))
    payload = [role, destination, result["status"], case_manifest(case), sorted(set(evidence)),
               run_id, delivery["decision"]]
    signature = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    signatures = list(progress.get("signatures", []))
    repeated = signature in signatures
    progress = {**progress, "signatures": (signatures + [signature])[-24:],
                "phase": contract["phase"], "goal": contract["goal"],
                "scientific_acceptance": "pending", "last_delivery": delivery}
    if role == "writer" and result["status"] == "ready_for_run":
        progress["startup_check"] = "passed"
    if role == "analyzer" and result["status"] == "validated" and evidence:
        progress["scientific_acceptance"] = "reported_passed"
    if destination in {"human", "watcher", "maintenance"}:
        return destination, progress
    if repeated:
        if signature in progress.get("recoveries", []):
            progress["paused"] = True
            progress["resume_agent"] = contract["owner"]
            result["details"].append("无信息增量的交接再次出现；调度暂停，检查点保留，不是物理失败或缺少授权。")
            return "human", progress
        progress["recoveries"] = (list(progress.get("recoveries", [])) + [signature])[-24:]
        result["details"].append("检测到相同输入与证据下的重复交接，交阶段负责人合并任务并推进；不得重复相同验证或扩大授权。")
        result["next_request"] = "交 writer：复用已通过检查，合并未完成事项，执行现有授权内的下一步；新增验证须明确新证据。\n" + result.get("next_request", "")
        return contract["owner"], progress
    return destination, progress


def save_stage(case: Path, state: dict) -> None:
    if state.get("stage_contract") or state.get("stage_progress"):
        _atomic_json(case / "task" / ".runtime" / "stage.json", state)


def stage_stop_reason(case: Path, run: dict, *, final: bool = False) -> str:
    patterns = run.get("task_policy", {}).get("stage_contract", {}).get("stop_patterns", [])
    limit = run.get("task_policy", {}).get("stage_contract", {}).get("max_ranks")
    if not patterns and not limit:
        return ""
    path = case / run["log_path"]
    if not path.is_file():
        return ""
    key = hashlib.sha256(run["log_path"].encode()).hexdigest()
    cursor_path = case / "task" / ".runtime" / ("stage-monitor-" + key + ".json")
    try:
        cursor = json.loads(cursor_path.read_text())
    except (OSError, ValueError):
        cursor = {}
    offset = cursor.get("offset", 0)
    if offset > path.stat().st_size:
        offset = 0
    overlap = max([128] + [len(p.encode()) - 1 for p in patterns])
    tail = bytes.fromhex(cursor.get("tail", "")) if offset else b""
    with path.open("rb") as stream:
        stream.seek(offset)
        # Bounded work per poll; preserve the cursor so no middle interval is skipped.
        peak = cursor.get("peak_ranks", 0) if offset else 0
        for _ in range(1 + path.stat().st_size // (1024 * 1024) if final else 4):
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            text = tail + chunk
            if limit:
                for match in re.finditer(rb"(?m)^[ \t]*nProcs[ \t]*:[ \t]*(\d{1,12})\b", text):
                    peak = max(peak, int(match[1]))
                    if peak > limit:
                        return f"运行日志 nProcs={peak} 超出阶段并行上限 {limit}"
            for pattern in patterns:
                if pattern.encode() in text:
                    return "触发人类阶段停止条件：" + pattern
            tail = text[-overlap:] if overlap else b""
        _atomic_json(cursor_path, {"offset": stream.tell(), "tail": tail.hex(), "peak_ranks": peak})
    return ""


def resume_stage(case: Path, max_cycles: int = 3):
    import fcntl
    path = case / "task" / ".runtime" / "stage-resume.lock"
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("已有阶段恢复正在执行") from exc
        return _resume_stage(case, max_cycles)


def _resume_stage(case: Path, max_cycles: int):
    from .codex_backend import CodexCliBackend
    from .resources import schema_path
    from .workflow import _invoke_persistent
    import uuid
    if max_cycles < 1:
        raise StageBoundaryError("调度预算必须为正整数")
    state = json.loads((case / "task" / ".runtime" / "stage.json").read_text())
    progress = state.get("stage_progress", {})
    if not progress.get("paused"):
        raise StageBoundaryError("没有可恢复的阶段调度暂停")
    if Path(state["case_dir"]).resolve() != case.resolve():
        raise StageBoundaryError("阶段检查点不属于当前算例")
    progress = {**progress, "paused": False}
    # New scheduling budget only. The contract, run count and evidence stay intact.
    state.update(stage_progress=progress, cycle=0, max_cycles=max_cycles,
                 coder_calls=0, reader_calls=0, maintenance_calls=0,
                 finished=False, refresh_runtime=False)
    return _invoke_persistent(case, state["task_id"] + ":stage-resume:" + str(uuid.uuid4()), state,
                              CodexCliBackend(schema_path("agent_result"), state.get("model")),
                              progress["resume_agent"], max_cycles * 6 + 6)
