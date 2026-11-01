from __future__ import annotations

from .resources import schema_path

import json
import os
import uuid
import fcntl
from pathlib import Path
from typing import Any, Optional

from .agent_status import write_agent_status
from .codex_backend import CodexCliBackend, CodexInvocationError
from .solver_evidence import (
    DEFAULT_BATCH_SCAN_BYTES,
    DEFAULT_MAX_SCAN_SECONDS,
    DEFAULT_TOTAL_SCAN_BYTES,
    collect_solver_evidence,
    configuration_evidence,
    evidence_cursor_path,
    find_solver_log,
)
from .log_policy import log_usage
from .postprocessing_evidence import collect_postprocessing_evidence
from .prompts import CHINESE_OUTPUT_REQUIREMENT
from .storage import append_event, append_history, case_paths, load_config
from .stage_index import write_stage_index


DEFAULT_REQUEST = (
    "分析该求解日志最近完整时间步的数值稳定性、收敛、连续性与守恒、计算成本、"
    "终止状态，以及日志中可用的湍流和拉格朗日颗粒指标。"
)


def analyze_existing_log(
    case_dir: Path,
    *,
    log_file: str = "",
    request: str = DEFAULT_REQUEST,
    target_steps: Optional[int] = None,
    batch_scan_bytes: Optional[int] = None,
    total_scan_bytes: Optional[int] = None,
    max_scan_seconds: Optional[int] = None,
    model: Optional[str] = None,
    backend: Optional[CodexCliBackend] = None,
) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    lock_path = case_paths(case_dir)["runtime"] / "log-analysis.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该算例已有历史日志分析正在执行。") from exc
        try:
            return _analyze_existing_log(
                case_dir,
                log_file=log_file,
                request=request,
                target_steps=target_steps,
                batch_scan_bytes=batch_scan_bytes,
                total_scan_bytes=total_scan_bytes,
                max_scan_seconds=max_scan_seconds,
                model=model,
                backend=backend,
            )
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _analyze_existing_log(
    case_dir: Path,
    *,
    log_file: str,
    request: str,
    target_steps: Optional[int],
    batch_scan_bytes: Optional[int],
    total_scan_bytes: Optional[int],
    max_scan_seconds: Optional[int],
    model: Optional[str],
    backend: Optional[CodexCliBackend],
) -> dict[str, Any]:
    config = load_config(case_dir)
    target_steps = int(
        target_steps or config.get("solver_evidence_target_steps", 200)
    )
    batch_scan_bytes = int(
        batch_scan_bytes
        or config.get("solver_evidence_batch_scan_bytes", DEFAULT_BATCH_SCAN_BYTES)
    )
    total_scan_bytes = int(
        total_scan_bytes
        or config.get("solver_evidence_total_scan_bytes", DEFAULT_TOTAL_SCAN_BYTES)
    )
    max_scan_seconds = int(
        max_scan_seconds
        or config.get("solver_evidence_max_seconds", DEFAULT_MAX_SCAN_SECONDS)
    )
    if (
        target_steps < 1
        or batch_scan_bytes < 4 * 1024 * 1024
        or total_scan_bytes < batch_scan_bytes
        or max_scan_seconds < 1
    ):
        raise ValueError(
            "日志目标步数和时间必须为正，单批至少 4 MB，累计容量不得小于单批容量。"
        )
    log_path = resolve_log_file(case_dir, log_file)
    if log_path.name == "run-direct.log":
        write_stage_index(case_dir, log_path)
    analysis_id = str(uuid.uuid4())
    evidence_path = _write_evidence(
        case_dir,
        log_path,
        analysis_id,
        target_steps=target_steps,
        batch_scan_bytes=batch_scan_bytes,
        total_scan_bytes=total_scan_bytes,
        max_scan_seconds=max_scan_seconds,
    )
    evidence_relative = str(evidence_path.relative_to(case_dir))
    log_relative = str(log_path.relative_to(case_dir))
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    coverage = evidence["coverage"]

    append_event(
        case_dir,
        {
            "task_id": analysis_id,
            "run_id": "",
            "from": "human",
            "to": "analyzer",
            "kind": "existing_log_analysis_requested",
            "status": "submitted",
            "summary": request.strip() or DEFAULT_REQUEST,
            "details": [
                f"log_file={log_relative}",
                f"evidence_file={evidence_relative}",
                f"solver_steps={coverage['steps_found']}/{coverage['target_steps']}",
                f"coverage_limited={coverage['coverage_limited']}",
            ],
            "files_changed": [],
            "commands": [],
            "log_files": [log_relative],
            "next_request": "analyzer 读取有界证据包并返回分析结论。",
            "run_command": "",
            "timeout_seconds": 0,
            "evidence_file": evidence_relative,
        },
    )
    write_agent_status(
        case_dir,
        task_id=analysis_id,
        phase="waiting_for_agent",
        current_agent="analyzer",
        previous_agent="human",
        waiting_for="analyzer 分析已有求解日志证据",
        summary=f"已预处理 {log_relative}，正在等待 analyzer。",
        worker_pid=os.getpid(),
    )
    schema = schema_path("agent_result")
    if backend is None:
        backend = CodexCliBackend(schema_path=schema, model=model)
    prompt = _analysis_prompt(
        request.strip() or DEFAULT_REQUEST,
        evidence_relative,
        log_relative,
        coverage,
    )
    try:
        result = backend.invoke_read_only("analyzer", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        result = _blocked_result(str(exc), log_relative)
    result.pop("_trace_commands", None)
    result = _sanitize_result(result, log_relative, evidence_relative, coverage)
    append_event(
        case_dir,
        {
            "task_id": analysis_id,
            "run_id": "",
            "from": "analyzer",
            "to": "human",
            "kind": "existing_log_analysis",
            **result,
            "evidence_file": evidence_relative,
        },
    )
    append_history(case_dir, "analyzer", result, destination="human")
    write_agent_status(
        case_dir,
        task_id=analysis_id,
        phase="completed" if result["status"] != "blocked" else "blocked",
        current_agent="analyzer",
        previous_agent="human",
        next_agent="human",
        waiting_for="人类查看历史日志分析结论",
        summary=result["summary"],
        worker_pid=os.getpid(),
    )
    return {
        "analysis_id": analysis_id,
        "status": result["status"],
        "log_file": log_relative,
        "evidence_file": evidence_relative,
        "coverage": coverage,
        "analysis": result,
    }


def resolve_log_file(case_dir: Path, value: str = "") -> Path:
    case_dir = case_dir.resolve()
    log_root = (case_dir / "log").resolve()
    if not value.strip():
        return find_solver_log(case_dir)
    raw = Path(value).expanduser()
    candidate = raw if raw.is_absolute() else case_dir / raw
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError(f"指定日志不存在或为符号链接：{value}")
    resolved = candidate.resolve()
    if log_root != resolved.parent and log_root not in resolved.parents:
        raise ValueError("指定日志必须位于当前算例的 log/ 目录内。")
    return resolved


def _write_evidence(
    case_dir: Path,
    log_path: Path,
    analysis_id: str,
    *,
    target_steps: int,
    batch_scan_bytes: int,
    total_scan_bytes: int,
    max_scan_seconds: int,
) -> Path:
    from .grouped_evidence import find_receipt, collect_groups
    receipt = find_receipt(case_dir, str(log_path.relative_to(case_dir)))
    if receipt is not None:
        evidence = collect_groups(case_dir, receipt, target_steps=target_steps,
            batch_scan_bytes=batch_scan_bytes, total_scan_bytes=total_scan_bytes,
            max_scan_seconds=max_scan_seconds)
        evidence['log'] = {}
    else:
        evidence = collect_solver_evidence(
            log_path,
            target_steps=target_steps,
            batch_scan_bytes=batch_scan_bytes,
            total_scan_bytes=total_scan_bytes,
            max_scan_seconds=max_scan_seconds,
            cursor_path=evidence_cursor_path(case_dir, log_path),
        )
    evidence["log"]["path"] = str(log_path.relative_to(case_dir))
    evidence["analysis"] = {
        "analysis_id": analysis_id,
        "kind": "existing_log",
    }
    if receipt is None:
        evidence["configuration"] = configuration_evidence(case_dir)
        evidence["postprocessing"] = collect_postprocessing_evidence(case_dir)
        evidence["log_usage"] = log_usage(case_dir)
        evidence["analysis_limits"] = [
            "The raw log was reverse-scanned in bounded resumable batches.",
            "coverage_limited=true means the target was not reached before a total, time, or source limit.",
            "The analyzer must not scan the complete raw log or claim unobserved convergence.",
        ]
    evidence["log_usage"] = log_usage(case_dir)
    path = case_paths(case_dir)["evidence"] / f"existing-log-{analysis_id}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def _analysis_prompt(
    request: str,
    evidence_file: str,
    log_file: str,
    coverage: dict[str, Any],
) -> str:
    return f"""
{CHINESE_OUTPUT_REQUIREMENT}

你是 OpenFOAM 工作流中的 analyzer。本轮仅分析已有日志的确定性 Python 证据包，绝对不得修改、
创建或删除文件，不得运行 OpenFOAM、后处理、编译或算例脚本。

分析要求：{request}
原始日志：{log_file}
唯一首选证据：{evidence_file}
覆盖信息：{json.dumps(coverage, ensure_ascii=False)}

必须读取证据 JSON，并依据其中 records、summary、warnings、postprocessing、configuration、
fatal_markers、terminal_marker 和 coverage 给出证据、异常、可能原因、风险、建议修改位置及验证步骤。
postprocessing 是每个 function object 最新紧凑数据段最近最多 200 行的确定性统计，可用于补足大日志
覆盖不足，但不得把 function object 的写出间隔误称为逐时间步数据。laminar、RAS、LES 均检查载流
相 Courant 数、残差趋势、连续性和迭代成本；存在拉格朗日指标时还检查颗粒 Courant、parcel/质量、
tracking 错误及耦合风险。物理出口、捕集和注入不能仅凭 parcel 数变化判错。
derived_metrics.boundary_mass_flux 只表示边界有符号通量；瞬态可压缩算例缺少域内质量累积率时，
禁止将边界净通量直接称为质量守恒误差。

coverage_limited=true 或 steps_found<target_steps 时，必须明确只覆盖实际步数，不得声称分析了完整
最近 200 步。证据包缺失的量必须写“证据不足”。禁止读取 task/history.md、task/reader_report.md；
禁止对原始日志执行 cat、完整 rg/grep/awk/sed/wc 或从头扫描。files_changed、commands、run_command
必须为空，timeout_seconds=0。证据充分且计算及物理标准通过可返回 validated；存在可修复问题返回
proposal_ready；证据不足以形成可靠结论返回 blocked。输出严格匹配 schema。
""".strip()


def _sanitize_result(
    result: dict[str, Any],
    log_file: str,
    evidence_file: str,
    coverage: dict[str, Any],
) -> dict[str, Any]:
    if result.get("status") not in {"validated", "proposal_ready", "blocked"}:
        result["status"] = "blocked"
        result["summary"] = "analyzer 返回了历史日志分析不允许的状态。"
    result["files_changed"] = []
    result["commands"] = []
    result["run_command"] = ""
    result["timeout_seconds"] = 0
    result["request_or_discovery"] = []
    result["data_or_evidence"] = []
    result["source_analysis"] = []
    result["log_files"] = [log_file]
    details = list(result.get("details") or [])
    details.extend(
        [
            f"机器证据包：{evidence_file}",
            "完整时间步覆盖："
            f"{coverage['steps_found']}/{coverage['target_steps']}",
            f"读取字节数：{coverage['bytes_examined']}",
            f"覆盖受限：{coverage['coverage_limited']}",
        ]
    )
    result["details"] = details
    result.setdefault("next_request", "")
    result.setdefault("summary", "历史求解日志分析未返回摘要。")
    return result


def _blocked_result(message: str, log_file: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "summary": message,
        "details": [],
        "files_changed": [],
        "commands": [],
        "log_files": [log_file],
        "next_request": "检查 Codex CLI 认证、证据包和日志路径后重试。",
        "run_command": "",
        "timeout_seconds": 0,
        "request_or_discovery": [],
        "data_or_evidence": [],
        "source_analysis": [],
    }
