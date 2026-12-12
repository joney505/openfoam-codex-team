from __future__ import annotations

import os
import json
import re
import sqlite3
import subprocess
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, Optional

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from .agent_status import write_agent_status
from .case_conditions import enforce_case_conditions_contract
from .codex_backend import CodexCliBackend, CodexInvocationError
from .compile_policy import SolverSourceGuard, enforce_coder_policy
from .guard import RunnerGuard
from .prompts import build_prompt
from .run_store import RunStore
from .mineru import prepare_reader_materials
from .performance_report import load_performance_report
from .solver_evidence import write_run_evidence
from .solver_registry import ArtifactIdentityConflict, build_lock, catalog_summary, record_build_attempt, register_solver_result, verify_artifact
from .storage import (
    append_event,
    append_history,
    append_reader_evidence,
    case_paths,
    load_config,
    load_reader_materials_manifest,
    reader_materials_manifest,
    read_events,
    save_reader_materials_manifest,
    validate_reader_directories,
)
from .watcher import queue_and_spawn
from .resources import schema_path as packaged_schema_path
from .locking import serialized_case
from .validation import check_preflight, case_manifest
from .stages import StageBoundaryError, request_contract, validate_delivery, progress_route, save_stage


class WorkflowState(TypedDict):
    stage_contract: dict
    stage_progress: dict
    case_dir: str
    task_id: str
    request: str
    cycle: int
    max_cycles: int
    last_agent: str
    last_status: str
    next_agent: str
    finished: bool
    result_summary: str
    run_id: str
    model: Optional[str]
    run_timeout: int
    approved_run_purpose: str
    compile_allowed: bool
    solver_library: str
    coder_mode: str
    solver_artifact_id: str
    candidate_artifact_id: str
    requested_solver_artifact_id: str
    coder_calls: int
    reader_directories: list[str]
    reader_request: str
    reader_return_to: str
    reader_requester: str
    reader_calls: int
    reader_output_repairs: int
    handoff_repairs: int
    reader_parsed_files: list[str]
    suspended_tasks: list[dict[str, Any]]
    maintenance_calls: int
    refresh_runtime: bool
    completion_repairs: int
    inherited_events: list[dict[str, Any]]


MESH_COMMANDS = (
    "blockMesh",
    "snappyHexMesh",
    "surfaceFeatureExtract",
    "cartesianMesh",
    "cartesian2DMesh",
    "foamyHexMesh",
    "tetMesh",
    "pMesh",
    "gmsh",
    "mshToFoam",
    "plot3dToFoam",
    "ansysToFoam",
    "abaqusToFoam",
    "vtkUnstructuredToFoam",
    "fluentMeshToFoam",
    "ideasUnvToFoam",
    "ccmToFoam",
    "starToFoam",
    "renumberMesh",
    "extrudeMesh",
    "createPatch",
    "stitchMesh",
    "topoSet",
)

READER_REQUEST_DIRECTIVE = re.compile(
    r"(?im)^\s*READER_REQUEST\s*:\s*(?:true|yes|1)\s*(?:#.*)?$"
)
ADJUSTMENT_ENTRY_AGENTS = {"auto", "writer", "coder", "analyzer", "reader"}


def plan_reader_entry(
    case_dir: Path,
    request: str,
    reader_directories: list[str],
    is_adjustment: bool,
) -> tuple[bool, str]:
    explicit_request = bool(READER_REQUEST_DIRECTIVE.search(request))
    if not reader_directories:
        if is_adjustment and explicit_request:
            raise ValueError(
                "READER_REQUEST: true requires at least one authorized --reader-dir"
            )
        return False, "reader_disabled"

    if not is_adjustment:
        return True, "initial_submission"
    if explicit_request:
        return True, "human_requested"
    previous = load_reader_materials_manifest(case_dir)
    if previous is None:
        return True, "materials_baseline_missing"
    current = reader_materials_manifest(case_dir, reader_directories, previous)
    if (
        previous.get("directories") != current["directories"]
        or previous.get("digest") != current["digest"]
    ):
        return True, "materials_changed"
    return False, "materials_unchanged"


def resolve_entry_agent(
    case_dir: Path,
    request: str,
    reader_directories: list[str],
    is_adjustment: bool,
    requested_entry_agent: str = "auto",
) -> tuple[str, bool, str]:
    if requested_entry_agent not in ADJUSTMENT_ENTRY_AGENTS:
        raise ValueError(
            "entry agent must be one of: auto, writer, coder, analyzer, reader"
        )
    if requested_entry_agent != "auto" and not is_adjustment:
        raise ValueError("explicit entry agent is only allowed for adjustments")
    if is_adjustment:
        from .agent_status import read_agent_status
        previous = read_agent_status(case_dir)
        if previous.get("task_id"):
            handoffs = [e for e in read_events(case_dir, previous["task_id"]) if e.get("kind") == "handoff"]
            if handoffs:
                latest = handoffs[-1]
                target = latest.get("to", "")
                # Older versions sent a synthetic budget refusal through the
                # output validator. Resume the evidence request it never ran.
                if (target == "human" and reader_directories and latest.get("from") == "reader"
                        and any("reader 已达到本任务最大调用次数" in detail
                                for detail in [latest.get("summary", ""), *latest.get("details", [])])):
                    return "reader", True, "unfinished_workflow_handoff"
                if target == "human" and latest.get("from") in {"writer", "coder", "analyzer"} and unfinished_completion(latest):
                    return latest["from"], False, "unfinished_workflow_handoff"
                if target == "runner":
                    return "writer", False, "unfinished_workflow_handoff"
                if target == "reader" and reader_directories:
                    return "reader", True, "unfinished_workflow_handoff"
                if target in {"writer", "coder", "analyzer", "maintenance"}:
                    return target, False, "unfinished_workflow_handoff"
    if requested_entry_agent == "reader":
        if not reader_directories:
            raise ValueError(
                "entry agent reader requires at least one authorized --reader-dir"
            )
        return "reader", True, "explicit_entry_reader"
    if requested_entry_agent in {"writer", "coder", "analyzer"}:
        return requested_entry_agent, False, f"explicit_entry_{requested_entry_agent}"
    reader_initial_call, reader_trigger = plan_reader_entry(
        case_dir, request, reader_directories, is_adjustment
    )
    return (
        "reader" if reader_initial_call else "writer",
        reader_initial_call,
        reader_trigger,
    )


def _contains_command(script: str, commands: tuple[str, ...]) -> bool:
    wrappers = r"(?:(?:if|then|while|until|command|exec|time|runApplication|runParallel)\s+)*"
    for raw_line in script.splitlines():
        line = raw_line.split("#", 1)[0].lstrip()
        for command in commands:
            pattern = (
                rf"(?:^|[;&|()]\s*){wrappers}(?:[^\s;&|()]+/)?"
                rf"{re.escape(command)}(?=$|[\s;&|()<>])"
            )
            if re.search(pattern, line):
                return True
    return False


def _script_failure(case_dir: Path, relative: str, label: str) -> str:
    path = case_dir / relative
    if path.is_symlink() or not path.is_file():
        return f"{label}不存在或为符号链接：{relative}"
    if not os.access(path, os.X_OK):
        return f"{label}没有执行权限：{relative}"
    checked = subprocess.run(
        ["bash", "-n", str(path)],
        cwd=case_dir,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if checked.returncode != 0:
        return f"{label}语法检查失败：{checked.stdout.strip()}"
    return ""


def enforce_script_contracts(
    case_dir: Path,
    primary_run_script: str,
    mesh_validation_script: str,
    clean_script: str,
    solver_library: str,
    result: Dict[str, Any],
    role: str,
    reconstruct_policy: str = "latest",
) -> Dict[str, Any]:
    expected_status = "ready_for_run" if role == "writer" else "launch_requested"
    if result.get("status") != expected_status:
        return result
    required = [(primary_run_script, "主运行脚本")]
    if role in {"writer", "runner"}:
        required.extend(
            [
                (mesh_validation_script, "网格验证脚本"),
                (clean_script, "清理脚本"),
            ]
        )
    failure = next(
        (
            issue
            for relative, label in required
            if (issue := _script_failure(case_dir, relative, label))
        ),
        "",
    )
    if not failure:
        run_text = (case_dir / primary_run_script).read_text(
            encoding="utf-8", errors="replace"
        )
        mesh_text = (case_dir / mesh_validation_script).read_text(
            encoding="utf-8", errors="replace"
        )
        run_code = "\n".join(
            line.split("#", 1)[0] for line in run_text.splitlines()
        )
        solver_bin_pattern = (
            rf"(?:{re.escape(solver_library)}|\.\./localSolver)/artifacts/[^\s;&|()]+"
        )
        command_start = r"(?:^|[;&|()]\s*)\s*"
        solver_prefix = (
            r"(?:(?:if|then|while|until|command|exec|time|runApplication|runParallel)\s+"
            r"|stage_run\s+solve\s+)*"
        )
        has_solver = _contains_command(run_text, ("foamRun",)) or bool(
            re.search(
                command_start
                + solver_prefix
                + r"(?:[^\s;&|()]+/)?[A-Za-z][A-Za-z0-9_]*Foam(?=$|[\s;&|()<>])",
                run_code,
                re.MULTILINE,
            )
        ) or bool(
            re.search(
                command_start
                + solver_prefix
                + rf"(?:[^\s;&|()]+/)?{solver_bin_pattern}",
                run_code,
                re.MULTILINE,
            )
        )
        mpi_solver = re.search(
            command_start
            + r"(?:stage_run\s+solve\s+)?mpi(?:run|exec)\b[^\n;&|]*"
            rf"(?:[A-Za-z][A-Za-z0-9_]*Foam|{solver_bin_pattern})",
            run_code,
            re.MULTILINE,
        )
        control_dict_solver = re.search(
            command_start + r"run(?:Application|Parallel)\s+"
            r"(?:\$\(\s*getApplication\s*\)|`\s*getApplication\s*`)",
            run_code,
            re.MULTILINE,
        )
        has_solver = has_solver or bool(mpi_solver) or bool(control_dict_solver)
        direct_log_contract = (
            "OPENFOAM_TEAM_MANAGED" in run_code
            and "log/run-direct.log" in run_code
            and "log/run-direct.previous.log" in run_code
            and _contains_command(run_text, ("tee",))
        )
        restart_contract = (
            bool(
                re.search(
                    r"(?:startFrom[^\n]*latestTime|start_from[^\n]*latestTime)",
                    run_code,
                )
            )
            and "processor" in run_code
            and _contains_command(run_text, ("flock",))
            and _contains_command(run_text, ("foamDictionary",))
        )
        explicit_stage_contract = all(
            f"stage={stage}" in run_code
            for stage in ("mesh", "decompose", "solve", "reconstruct")
        )
        dynamic_stage_marker = bool(
            re.search(
                r"OPENFOAM_TEAM_STAGE\s+stage=\$(?:stage|\{stage\})\s+status=",
                run_code,
            )
        )
        wrapped_stage_contract = dynamic_stage_marker and all(
            re.search(rf"\bstage_(?:run|skip)\s+{stage}\b", run_code)
            for stage in ("mesh", "decompose", "solve", "reconstruct")
        )
        stage_contract = (
            explicit_stage_contract or wrapped_stage_contract
        ) and "OPENFOAM_TEAM_HANDOFF" in run_code
        reconstruction_contract = (
            "OPENFOAM_TEAM_RUN_PURPOSE" in run_code
            and "endTime" in run_code
            and "OPENFOAM_TEAM_RECONSTRUCT_POLICY" in run_code
        )
        if reconstruct_policy == "latest":
            reconstruction_contract = reconstruction_contract and bool(
                re.search(r"reconstructPar\b[^\n]*-latestTime\b[^\n]*-newTimes\b", run_code)
            )
        elif reconstruct_policy == "all":
            reconstruction_contract = reconstruction_contract and bool(
                re.search(r"reconstructPar\b[^\n]*-newTimes\b", run_code)
            )
        solver_redirected = False
        for raw_line in run_text.splitlines():
            if raw_line.lstrip().startswith("#"):
                continue
            line = raw_line.split("#", 1)[0]
            redirect = re.search(r"(?:^|\s)(?:[12]?>|&>)", line)
            if redirect is None:
                continue
            command_text = line[: redirect.start()]
            direct_solver = re.search(
                command_start
                + solver_prefix
                + r"(?:[^\s;&|()]+/)?[A-Za-z][A-Za-z0-9_]*Foam\b",
                command_text,
                re.MULTILINE,
            )
            mpi_solver_redirect = re.search(
                command_start
                + r"(?:stage_run\s+solve\s+)?mpi(?:run|exec)\b[^;&|]*"
                rf"(?:[A-Za-z][A-Za-z0-9_]*Foam|{solver_bin_pattern})",
                command_text,
                re.MULTILINE,
            )
            custom_solver = re.search(
                command_start
                + solver_prefix
                + rf"(?:[^\s;&|()]+/)?{solver_bin_pattern}",
                command_text,
                re.MULTILINE,
            )
            if direct_solver or mpi_solver_redirect or custom_solver:
                solver_redirected = True
                break
        contract_failures = []
        if not has_solver:
            contract_failures.append(
                f"主运行脚本未包含当前算例的实际求解命令：{primary_run_script}"
            )
        if not direct_log_contract:
            contract_failures.append(
                "主运行脚本缺少受控的人工日志模式；必须识别 "
                "OPENFOAM_TEAM_MANAGED，并将人工执行的完整输出写入 "
                "log/run-direct.log，固定轮换上一份日志。"
            )
        if not restart_contract:
            contract_failures.append(
                "主运行脚本缺少单实例锁或 latestTime 续算检查；必须核对根时间目录、"
                "processor 编号和各 rank 最新时间。"
            )
        if not stage_contract:
            contract_failures.append(
                "主运行脚本缺少固定阶段标记或最终 human handoff 标记；"
                "无法生成可靠的生产日志阶段索引。"
            )
        if not reconstruction_contract:
            contract_failures.append(
                f"主运行脚本不满足 {reconstruct_policy} 重构策略或缺少生产完成门控。"
            )
        if solver_redirected:
            contract_failures.append(
                "主运行脚本在内部重定向求解器输出；必须移除该重定向并交由 "
                "watcher 写入唯一的 log/run-<run_id>.log。"
            )
        if not _contains_command(mesh_text, ("checkMesh",)):
            contract_failures.append(
                f"网格验证脚本未执行 checkMesh：{mesh_validation_script}"
            )
        if not _contains_command(mesh_text, MESH_COMMANDS):
            contract_failures.append(
                f"网格验证脚本未包含实际网格生成或导入命令：{mesh_validation_script}"
            )
        if contract_failures:
            failure = "脚本契约检查失败：\n- " + "\n- ".join(contract_failures)
    if failure:
        failure_status = "blocked" if role == "writer" else "issue"
        blocked = empty_result(failure_status, failure)
        blocked["next_request"] = (
            "writer 必须修复三个固定脚本契约后重新提交："
            f"{primary_run_script}、{mesh_validation_script}、{clean_script}。"
        )
        return blocked
    return result


def check_case_script_contracts(case_dir: Path) -> Dict[str, Any]:
    config = load_config(case_dir)
    candidate = empty_result("ready_for_run", "三个固定脚本满足工作流契约。")
    return enforce_script_contracts(
        case_dir,
        config["primary_run_script"],
        config["mesh_validation_script"],
        config["clean_script"],
        config["solver_library"],
        candidate,
        "writer",
        config["reconstruct_policy"],
    )


def empty_result(status: str, summary: str) -> Dict[str, Any]:
    return {
        "status": status,
        "summary": summary,
        "details": [],
        "files_changed": [],
        "commands": [],
        "log_files": [],
        "next_request": "",
        "run_command": "",
        "run_purpose": "production",
        "task_outcome": "completed",
        "specific_request": "",
        "pending_actions": [],
        "stage_delivery": None,
        "timeout_seconds": 0,
        "request_or_discovery": [],
        "data_or_evidence": [],
        "source_analysis": [],
    }


# One source of truth for role/status routing; terminal statuses are explicit too.
ROLE_ROUTES = {
    "writer": {"ready_for_run": "runner", "need_analysis": "analyzer", "need_solver": "coder",
               "need_evidence": "reader", "completed": "human", "maintenance_required": "maintenance", "blocked": "human"},
    "coder": {"solver_ready": "writer", "solver_not_required": "writer", "need_writer": "writer", "need_analysis": "analyzer", "need_evidence": "reader",
              "maintenance_required": "maintenance", "blocked": "human", "compile_authorization_required": "human"},
    "runner": {"launch_requested": "watcher", "completed": "human", "issue": "analyzer",
               "need_writer": "writer", "blocked": "human"},
    "analyzer": {"proposal_ready": "writer", "need_evidence": "reader", "validated": "human",
                 "completed": "human", "maintenance_required": "maintenance", "blocked": "human"},
    "maintenance": {"completed": "return", "need_writer": "writer", "need_analysis": "analyzer",
                    "need_solver": "coder", "issue": "maintenance", "blocked": "human"},
    "reader": {"evidence_ready": "writer", "insufficient": "writer", "acknowledged": "human",
               "blocked": "human"},
}


def _explicit_handoff(request: str) -> str:
    """Recognize only a leading positive dispatch, never mentions later in prose."""
    match = re.match(
        r"^\s*(?:编排器\s*[：:]\s*)?(?:请\s*)?"
        r"(?:将(?:本请求|本任务|该请求|此请求)\s*)?"
        r"(?:转交|交给|转给|提交至|提交给|提交|交由|调用|返回|交)\s*"
        r"(?:(?:算例配置负责人|求解器开发负责人|计算执行负责人|结果分析负责人|资料核查负责人|项目维护负责人)\s*[（(]\s*)?"
        r"(reader|writer|coder|runner|analyzer|maintenance)\b", request, re.IGNORECASE,
    )
    return match.group(1).lower() if match else ""


def _reader_returns_to_human(request: str) -> bool:
    # Explicit completion scope only; a later mention of humans is not a route.
    request = re.sub(r"(?:本次)?(?:不要求|无需|不要|不得|不)(?:校验后|完成后)?(?:直接)?返回人类", "", request)
    return bool(re.search(
        r"(?:校验后|核验后|完成后)(?:请|将\s*reader\s*回复|将其回复|将回复|直接|再|并|\s)*返回人类"
        r"|(?:校验后|完成后)(?:请|直接|再|并|\s)*将\s*reader\s*回复返回人类",
        request, re.IGNORECASE,
    ))


def normalize_handoff(
    role: str, result: Dict[str, Any], reader_return_to: str = "writer"
) -> Dict[str, Any]:
    """Repair a narrow legacy dispatch mismatch; never infer execution authorization."""
    status = result.get("status", "")
    request = result.get("next_request", "")
    target = _explicit_handoff(request)
    routes = dict(ROLE_ROUTES[role])
    if role == "reader":
        routes.update(evidence_ready=reader_return_to, insufficient=reader_return_to)
    if status in {"acknowledged", "completed"} and role != "reader" and target:
        matching = [key for key, value in routes.items() if value == target]
        # Only requests to review/repair can be inferred. Never infer permission to run/build.
        safe = {"need_evidence", "need_analysis", "need_solver", "need_writer", "issue", "proposal_ready"}
        matching = [key for key in matching if key in safe]
        if len(matching) == 1:
            result = dict(result)
            result["status"] = matching[0]
            result["details"] = list(result.get("details") or []) + [
                f"编排器路由纠正：{role} 原返回 status={status}，但 next_request 明确转交 {target}；"
                f"按角色约定改为 {matching[0]}，执行交接。"
            ]
            return result
    no_human_action = bool(re.search(
        r"(?:^|\n)\s*(?:人类(?:待办|操作)?[：:]\s*(?:本轮)?(?:无需|无须|不需要)(?:回复|操作|处理)|人类待办[：:]\s*无[。；;\s])",
        request,
    ))
    invalid_terminal = status in {"completed", "maintenance_required"} and role in {"writer", "coder", "analyzer"} and bool(result.get("run_command"))
    if (status not in routes or (target and routes.get(status) != target and not (role == "maintenance" and status == "completed" and target in {"writer", "coder", "analyzer"}))
            or (status == "blocked" and no_human_action) or invalid_terminal):
        blocked = empty_result("blocked", f"{role} 返回的状态与交接对象不一致，不能静默结束任务。")
        blocked["details"] = list(result.get("details") or []) + [
                              f"原始工作结果：{result.get('summary', '')}",
                              *[f"原待办内容：{item}" for item in result.get("pending_actions", [])],
                              f"问题对象：{role}.status={status}；next_request={request}",
                              f"该角色允许的状态：{', '.join(routes)}。",
                              "修正责任：返回结果的 Agent 应使用与交接对象匹配的状态；编排器不根据正文推定生产运行授权。"]
        blocked["next_request"] = (
            f"交 {role}：修正本轮状态与交接对象，允许状态为{', '.join(routes)}。"
            "blocked仅用于确需人类补充信息、决策或授权，必须列出具体所需回复。"
            "本轮核对已完成且无新操作时writer/analyzer使用completed，写清范围和剩余限制，不能冒称整体验收。"
            "待办可保留后续建议；本轮实际要继续执行的工作用next_request明确交接，不根据待办列表是否为空推定状态错误。"
            "仅需项目接口或编排器维护时使用maintenance_required，明确故障对象、影响及通过标准，不要求人类提交重试。"
            "coder完成文档、来源或既有数据处理准备后使用need_writer交writer，"
            "由writer准备处理脚本或组织分析；不得直接交runner，也不得用ready_for_run代替。"
            "保留已完成工作，不重复编译或计算。原交接请求：" + request
        )
        for key in ("commands", "files_changed", "log_files", "_trace_commands"):
            if key in result:
                blocked[key] = result[key]
        blocked["_handoff_repair"] = True
        return blocked
    return result


def unfinished_completion(result: Dict[str, Any]) -> bool:
    """Reject explicit unfinished current work, not future suggestions or scientific limits."""
    if result.get("task_outcome") in {"pending", "waiting_external"}:
        return True
    text = str(result.get("summary", "")) + "\n" + str(result.get("next_request", ""))
    # Deliberately exclude generic scientific acceptance / production limitations.
    return bool(re.search(
        r"(?:原任务|原页任务|当前任务|本次任务|获取任务|补证任务)(?:仍|保持|尚|还|并|实际|明确|未能|没有|\s|，|：)*未完成"
        r"|(?:实际文件交付条件|文件交付条件|获取条件)(?:恢复|满足)后"
        r"|(?:实际可检查原页|实际可读原页|原页材料|原页)(?:仍|尚|还|\s)*(?:未取得|未获取|未交付)", text))


def clarify_reader_human_request(
    case_dir: Path, result: Dict[str, Any], config: Dict[str, Any], directories: list[str]
) -> Dict[str, Any]:
    """Explain a parsing-policy blocker as an actionable human choice."""
    request = result.get("next_request", "")
    if (config.get("reader_document_mode") != "preparsed"
            or result.get("status") not in {"blocked", "insufficient"}
            or not re.search(r"解析|逐页", request)
            or not re.search(r"补齐|补充|提供|缺少", request)):
        return result
    documents = sorted({
        path.relative_to(case_dir).as_posix()
        for directory in directories for path in (case_dir / directory).rglob("*.pptx")
        if path.is_file() and not path.is_symlink() and path.name in request
    })
    if not documents:
        return result
    value = dict(result)
    value["details"] = list(result.get("details") or []) + [
        "原 Agent 后续建议（未执行）：" + request,
        "问题类型：解析输入无法定位，尚未确认原始材料是否缺少物理参数。",
        "自动流程已停止；以下选项需要人类回复后才会继续，不会自动切换解析模式。",
    ]
    value["next_request"] = (
        "需要人类接手：请选择材料补齐方式。\n\n"
        "问题对象：" + "、".join(documents) + "。reader 报告尚未定位该材料对应的可读解析输入。\n"
        "阻塞原因：当前 reader_document_mode=preparsed，只读取已有解析结果，编排器不会自动补解析。"
        "这不是已确认的工况参数缺失。\n\n"
        "1. 若已有完整解析结果，请回复：已有解析目录=<算例内相对路径>；"
        "原文件与逐页文本/图片对应关系=<说明>。目录需要经后续任务明确授权给 reader。\n"
        "2. 若尚未解析，请回复：允许解析上述 PPTX，并核对逐页文字、表格与图中标注。"
        "后续任务再切换预处理方式，由编排器执行；当前不会自动解析。\n"
        "3. 若选择直接提供工况，请回复每项数值、单位和适用边界；未知项写“未知”，"
        "不要把论文条件默认当成用户方案。所需字段见下方清单。\n\n"
        "手工工况清单：\n"
        "- 几何：主通道、凹腔和喷孔尺寸（m 或 mm），各入口/出口位置与流向；"
        "标注哪些属于用户模型及对应幻灯片页码。\n"
        "- 主入口：温度（K，注明总温/静温）、压力（Pa，注明总压/静压）、气体组成及质量/摩尔分数定义；"
        "已由人类明确指定的数值无需重复决策。\n"
        "- 纯气喷孔：气体种类/组成、温度（K，总温/静温）、"
        "质量流量（kg/s）或压力驱动条件（Pa，总压/静压及 Mach 数）、喷射方向；"
        "涉及气固改纯气时不能以颗粒质量流量代替气体流量；已明确的入口保留及颗粒开关无需再确认。\n"
        "- 其他边界和模型：出口压力（Pa，注明绝压/表压）、壁面热条件、"
        "入口湍流参数（如强度 % 与长度尺度 m，或 k/ω）、用户指定的物性及湍流/反应模型。\n\n"
        "所需数据用于区分用户方案与论文对照工况，确定几何和边界条件；目前不能确认哪些字段已写在 PPTX 中。"
        "建议先选 1 或 2，完成材料核验后只询问实际缺项。\n"
        "完成标准：用户方案能够逐项追溯到幻灯片或人类给定值，剩余未知量单列；"
        "后续重提任务再调用 reader 核验，核验后按原任务要求交接。"
    )
    return value


def enforce_reader_result(
    case_dir: Path,
    result: Dict[str, Any],
    reader_request: str,
    reader_directories: list[str],
    reader_source_map: list[dict[str, str]] | None = None,
) -> Dict[str, Any]:
    allowed_statuses = {"evidence_ready", "insufficient", "blocked", "acknowledged"}
    failure = ""
    diagnostics: list[str] = []
    if result.get("status") not in allowed_statuses:
        failure = "reader 返回了不允许的状态。"
    elif result.get("files_changed") or result.get("log_files"):
        failure = "reader 声称修改或生成了文件，违反只读边界。"
    elif result.get("run_command") or result.get("timeout_seconds"):
        failure = "reader 返回了运行命令或运行超时，违反只读边界。"
    elif result.get("status") == "acknowledged":
        if not result.get("request_or_discovery"):
            failure = "reader 未说明已确认的请求内容。"
        elif result.get("data_or_evidence") or result.get("source_analysis"):
            failure = "acknowledged 只用于请求确认，不能附带可用于建模的数据或文献来源；提取文献证据应使用 evidence_ready 并完成来源核对。"
    elif any(
        not result.get(key)
        for key in ("request_or_discovery", "data_or_evidence", "source_analysis")
    ):
        failure = "reader 未完整提供需求/发现、数据/证据和文档位置/分析。"
    elif result.get("status") == "evidence_ready" and len(
        result["source_analysis"]
    ) < len(result["data_or_evidence"]):
        failure = "reader 没有为每项数据或证据提供对应的文档位置/分析。"
    elif result.get("status") == "evidence_ready":
        invalid_sources = []
        for index, source in enumerate(result["source_analysis"], 1):
            original_ok = _source_has_original_reference(
                case_dir, source, reader_directories, reader_source_map or []
            )
            location_ok = bool(re.search(
                r"(?:第\s*\d+|页|page|section|章节|第?\s*\d*\s*节|图|figure|表|table|"
                r"公式|equation|行|row|列|column|记录|record|键|key|sheet|单元格|cell)",
                source, re.IGNORECASE,
            ))
            if original_ok and location_ok:
                continue
            invalid_sources.append(index)
            data = result["data_or_evidence"]
            reasons = []
            if not original_ok:
                reasons.append("没有识别到获准目录内存在的原始材料文件或获准原始 URL")
            if not location_ok:
                reasons.append("缺少页码、章节、图表或行号等位置标记")
            diagnostics.append(
                f"问题对象：reader 返回字段 source_analysis[{index - 1}]（第 {index} 项）。\n"
                f"对应内容（未采信）：{data[index - 1] if index <= len(data) else '没有对应数据'}\n"
                f"来源原文（未采信）：{source}\n"
                f"失败原因：{'；'.join(reasons)}。\n"
                "修正责任：reader 修正结构化返回，编排器重新校验；人类无需手改 JSON 或论文。"
            )
        if invalid_sources:
            failure = (
                "第 " + "、".join(map(str, invalid_sources))
                + " 项证据的来源未通过核对：需要引用原始获准材料中确实存在的文件，并注明页码、章节、图表或行号。"
            )
    if not failure:
        return result
    blocked = empty_result("blocked", failure)
    blocked["request_or_discovery"] = [reader_request or "本轮 reader 证据请求未明确。"]
    blocked["data_or_evidence"] = ["未形成可交付的数据或证据。"]
    blocked["source_analysis"] = [
        "reader 输出未通过结构或权限审计，未采信任何材料位置。"
    ]
    blocked["details"] = [
        "故障位置：编排器 enforce_reader_result 对 reader 结构化返回的校验阶段；尚未进入建模或求解。",
        f"原始返回：status={result.get('status')}；summary={result.get('summary', '未提供')}。",
        *diagnostics,
        "这是 reader 输出核对失败，不能据此认定原始文献没有可用数据。",
    ]
    blocked["next_request"] = (
        "修正方式：由 reader 修正对应输出条目后重新校验。若确实提取文献数据，来源应写为"
        "“`获准目录内实际存在的原始文件相对路径`，具体页码/章节/图表/行号”，逐项对应；"
        "若只是确认收到请求，应返回 status=acknowledged，将确认内容写入 summary、"
        "request_or_discovery 和 details，data_or_evidence、source_analysis 留空。\n"
        "保留原证据需求及原交接对象；不得把文献补证任务降级为请求确认，也不得为绕过校验改为返回人类。\n"
        "通过标准：请求确认以 acknowledged 直接返回人类；文献证据以 evidence_ready 通过逐项来源核对。"
        if diagnostics else
        f"修正对象：reader 的结构化返回。失败原因：{failure}"
        "修正责任：reader 按只读边界和 Schema 重新输出，编排器校验；人类无需手改返回文件。"
    )
    blocked["_reader_output_repair"] = True
    return blocked


def _source_has_allowed_file(
    case_dir: Path,
    source: str,
    reader_directories: list[str],
    excluded_files: set[str] | None = None,
) -> bool:
    excluded_files = excluded_files or set()
    candidates = re.findall(r"`([^`]+)`", source)
    candidates.extend(re.findall(r"[^\s，,；;：:()（）\[\]]+/[^\s，,；;：:()（）\[\]]+", source))
    # Chinese labels and key=value prefixes need not be separated from paths by spaces.
    for directory in reader_directories:
        candidates.extend(re.findall(
            r"(?<![A-Za-z0-9_./-])" + re.escape(Path(directory).as_posix()) + r"/[^\s`\"'，,；;：:()（）\[\]。]+",
            source,
        ))
    for raw_path in candidates:
        relative = Path(raw_path.strip("`'\".。"))
        if relative.as_posix() in excluded_files:
            continue
        if relative.is_absolute() or ".." in relative.parts:
            continue
        if not any(
            relative == Path(directory) or Path(directory) in relative.parents
            for directory in reader_directories
        ):
            continue
        candidate = case_dir / relative
        if candidate.is_file() and not candidate.is_symlink():
            return True
    return False


def _source_has_original_reference(
    case_dir: Path,
    source_analysis: str,
    reader_directories: list[str],
    reader_source_map: list[dict[str, str]],
) -> bool:
    parsed_files = {
        item.get("parsed_file", "")
        for item in reader_source_map
        if item.get("parsed_file")
    }
    referenced_files = _referenced_relative_files(source_analysis)
    if referenced_files & parsed_files:
        # MinerU output is retrieval material, never the authoritative source.
        referenced_files -= parsed_files
    if referenced_files and _source_has_allowed_file(
        case_dir, source_analysis, reader_directories, parsed_files
    ):
        return True
    return any(
        re.match(r"https?://", item.get("source", ""), re.IGNORECASE)
        and item["source"] in source_analysis
        for item in reader_source_map
    )


def _referenced_relative_files(source_analysis: str) -> set[str]:
    candidates = re.findall(r"`([^`]+)`", source_analysis)
    candidates.extend(
        re.findall(r"[^\s，,；;：:()（）\[\]]+/[^\s，,；;：:()（）\[\]]+", source_analysis)
    )
    return {
        raw.strip("`'\".。")
        for raw in candidates
        if not raw.startswith(("http://", "https://"))
    }


def build_workflow(
    backend: CodexCliBackend,
    entry_point: str = "writer",
    checkpointer: Optional[SqliteSaver] = None,
):
    def run_role(state: WorkflowState, role: str) -> Dict[str, Any]:
        case_dir = Path(state["case_dir"])
        config = load_config(case_dir)
        active_artifact_id = state.get("solver_artifact_id", "")
        candidate_artifact_id = state.get("candidate_artifact_id", "")
        parsed_files: list[str] = list(state.get("reader_parsed_files", []))
        reader_source_map: list[dict[str, str]] = []
        mineru_details: list[str] = []
        if role == "reader":
            write_agent_status(
                case_dir,
                task_id=state["task_id"],
                run_id=state.get("run_id", ""),
                phase="preparing_documents",
                current_agent=role,
                previous_agent=state.get("last_agent", ""),
                waiting_for="文献预处理完成" if config["reader_document_mode"] == "preprocess" else "核对已解析文档目录",
                summary=f"文档模式：{config['reader_document_mode']}；MinerU：{'启用' if config['reader_document_mode'] == 'preprocess' and config['mineru_enabled'] else '跳过'}。",
                worker_pid=os.getpid(),
            )
            try:
                prepared = prepare_reader_materials(
                    case_dir,
                    state.get("reader_directories", []),
                    state.get("request", "") + "\n" + state.get("reader_request", ""),
                )
                parsed_files = prepared.get("parsed_files", [])
                reader_source_map = prepared.get("source_map", [])
                mineru_details = prepared.get("details", [])
            except (OSError, ValueError, RuntimeError) as exc:
                if config["reader_document_mode"] == "preparsed":
                    raise
                mineru_details = [f"MinerU 预处理未完成：{exc}。reader 将按原有权限继续分析。"]
        write_agent_status(
            case_dir,
            task_id=state["task_id"],
            run_id=state.get("run_id", ""),
            phase="waking",
            current_agent=role,
            previous_agent=state.get("last_agent", ""),
            waiting_for=f"{role} 启动",
            summary=f"编排器正在准备 {role} 的调用上下文。",
            worker_pid=os.getpid(),
        )
        events = list(state.get("inherited_events", [])) + read_events(case_dir, state["task_id"])
        prompt = build_prompt(
            role,
            case_dir,
            state["task_id"],
            state["request"],
            events,
            config["primary_run_script"],
            config["mesh_validation_script"],
            config["clean_script"],
            config["runner_editable_scripts"],
            config["solver_library"],
            state["compile_allowed"],
            state.get("reader_directories", []),
            state.get("reader_request", ""),
            parsed_files,
            reader_source_map,
            config["reconstruct_policy"],
            catalog_summary(
                Path(config["solver_library"]),
                state.get("requested_solver_artifact_id", state.get("solver_artifact_id", ""))
            ),
            state.get("requested_solver_artifact_id", state.get("solver_artifact_id", "")),
            load_performance_report(config),
        )
        prompt += f"\n当前工作流已接入的 artifact ID（不代表人类固定版本）：{state.get('solver_artifact_id', '')}。\n"
        contract = state.get("stage_contract", {})
        if contract:
            prompt += (
                "\n人类阶段契约（不可由角色回报扩大；既有禁止条件仍有效）：\n"
                + json.dumps(contract, ensure_ascii=False)
                + "\n阶段进度：" + json.dumps(state.get("stage_progress", {}), ensure_ascii=False)
                + "\n必须填写stage_delivery：question具体问题、metric指标、criterion判据及来源、"
                "evidence算例相对路径、decision(advance/repair/block)、next_action通过或失败后的具体动作。"
                "启动验证不等于科学验收；启动条件满足时推进已授权阶段，不能以尚未完成网格独立性为由反复短验证。"
                "诊断运行开始前写清上述出口；新增验证必须有新输入或新故障证据。\n"
            )
        if candidate_artifact_id:
            prompt += f"\n本轮待验证候选产物：{candidate_artifact_id}。writer须用该ID执行preflight；验证通过且ready_for_run后才接入运行。\n"
        suspended_tasks = list(state.get("suspended_tasks", []))
        if role == "maintenance" and not suspended_tasks:
            prior = next((e for e in reversed(events) if e.get("kind") == "handoff" and e.get("to") == "maintenance"), None)
            if prior:
                suspended_tasks.append({"agent": prior["from"], "request": prior.get("next_request", ""),
                                        "pending_actions": prior.get("pending_actions", []), "summary": prior.get("summary", "")})
        if suspended_tasks:
            prompt += "\n必须保留的未完成任务（按原交接顺序执行；配置首个角色不覆盖此顺序）：\n" + json.dumps(suspended_tasks, ensure_ascii=False)
        if state.get("handoff_repairs", 0):
            prompt += "\n上一轮交接校验失败：请根据最新机器事件中的允许状态及原交接请求修正输出，复用已完成工作，不重复编译或运行。\n"
        if role == "reader" and state.get("reader_output_repairs", 0):
            prompt += (
                "\n这是上一轮输出校验失败后的自动修正。请依据最新机器事件中的失败条目、原始输出和失败原因修正引用。"
                "保留原证据需求与交接对象；不得用acknowledged替代文献补证，不得要求人类仅为重试提交任务。"
                "未读取或没有证据的内容明确说明，不得编造原始文件路径或定位。\n"
            )
        if role == "runner":
            prompt += (
                f"\nwriter 已审核的本次运行用途：{state.get('approved_run_purpose', 'production')}。"
                "run_purpose 必须与此一致；用途不符时返回 need_writer，不启动。\n"
            )
        if role == "maintenance":
            from .maintenance import maintenance_prompt, project_workspace
            prompt = maintenance_prompt({**state, "suspended_tasks": suspended_tasks}, events, project_workspace())
        if role == "analyzer":
            prompt += (
                f"\n本阶段允许受限后处理：原算例 {case_dir.resolve()} 的输入与原始结果只读；"
                "仅可在本次analysis工作目录写分析脚本和派生数据，在指定log/postprocess目录保存执行日志。"
                "不得运行网格、求解器或生产入口；脚本只读原始数据，不能改变模型、授权和机器登记。\n"
            )
        guard: Optional[RunnerGuard] = None
        if role == "reader" and config["reader_document_mode"] == "preparsed":
            prompt += (
                "\n本轮文档模式：preparsed。用户确认获准目录已完整解析。"
                "以上列出的解析文本直接作为主输入，引用其相对路径和行号/章节；"
                "不要求另找原始 PDF，不执行 MinerU、本地全文提取、批量 OCR 或重复解析。"
                "可按需查看获准目录中对应的图表附件。若内容缺失，明确报告，不猜测补齐。"
            )
        solver_guard: Optional[SolverSourceGuard] = None
        inputs_before = case_manifest(case_dir) if role == "writer" else {}
        conditions_path = case_dir / "task" / "case_conditions.md"
        conditions_before = conditions_path.read_bytes() if role == "writer" and conditions_path.is_file() else b""
        if role == "runner":
            guard = RunnerGuard(
                case_dir,
                [],
                [],
            )
            guard.capture()
        elif role == "writer":
            solver_guard = SolverSourceGuard(case_dir)
            solver_guard.capture()
        reader_invoked = False
        reader_replied = False
        if role == "maintenance" and state.get("maintenance_calls", 0) >= state["max_cycles"]:
            result = empty_result("blocked", "项目维护调用预算已耗尽，原任务及未完成目标已保留。")
            result["next_request"] = "人类：请决定增加维护预算继续排查或暂停；无需重复提供算例参数。"
        elif role == "coder" and state.get("coder_calls", 0) >= state["max_cycles"]:
            result = empty_result("blocked", "coder 已达到本任务最大调用次数。")
            result["next_request"] = "需要人类检查求解器能力需求和产物选择后重新提交任务。"
        else:
            result = None
            if role == "reader":
                try:
                    previous = load_reader_materials_manifest(case_dir)
                    save_reader_materials_manifest(
                        case_dir,
                        reader_materials_manifest(
                            case_dir,
                            state.get("reader_directories", []),
                            previous,
                        ),
                    )
                except OSError as exc:
                    result = empty_result(
                        "blocked", f"reader 资料目录指纹更新失败：{exc}"
                    )
                    result["next_request"] = (
                        "检查获准资料和 task/reader-materials.json 的读取与写入权限。"
                    )
            try:
                if result is None:
                    write_agent_status(
                        case_dir,
                        task_id=state["task_id"],
                        run_id=state.get("run_id", ""),
                        phase="waiting_for_agent",
                        current_agent=role,
                        previous_agent=state.get("last_agent", ""),
                        waiting_for=f"{role} 返回结构化结果",
                        summary=f"{role} 已启动，编排器正在等待 Codex CLI 返回。",
                        worker_pid=os.getpid(),
                    )
                    coder_workspace = Path(config["solver_library"])
                    lock = (
                        build_lock(coder_workspace)
                        if role == "coder" and state["compile_allowed"]
                        else nullcontext()
                    )
                    with lock:
                        if role == "maintenance":
                            from .maintenance import project_workspace
                            result = backend.invoke(role, case_dir, prompt, workspace_dir=project_workspace())
                        elif (
                            role == "coder"
                            and not state["compile_allowed"]
                            and isinstance(backend, CodexCliBackend)
                        ):
                            result = backend.invoke_read_only(
                                role, case_dir, prompt, workspace_dir=coder_workspace
                            )
                        elif role == "coder" and isinstance(backend, CodexCliBackend):
                            result = backend.invoke(
                                role,
                                case_dir,
                                prompt,
                                workspace_dir=coder_workspace,
                            )
                        elif role == "analyzer" and isinstance(backend, CodexCliBackend):
                            analysis_dir = case_dir / "analysis" / state["task_id"]
                            if not analysis_dir.resolve().is_relative_to(case_dir.resolve()) or analysis_dir.is_symlink() or (case_dir / "analysis").is_symlink():
                                raise CodexInvocationError("分析目录越界或包含符号链接")
                            analysis_dir.mkdir(parents=True, exist_ok=True)
                            result = backend.invoke(role, case_dir, prompt, workspace_dir=analysis_dir)
                        else:
                            reader_invoked = role == "reader"
                            result = backend.invoke(role, case_dir, prompt)
                            reader_replied = reader_invoked
            except (CodexInvocationError, OSError) as exc:
                result = empty_result("blocked", str(exc))
                result["next_request"] = "检查 Codex CLI 认证、权限和 trace 文件后重试。"
        write_agent_status(
            case_dir,
            task_id=state["task_id"],
            run_id=state.get("run_id", ""),
            phase="processing_result",
            current_agent=role,
            previous_agent=state.get("last_agent", ""),
            waiting_for="编排器完成权限审计和路由",
            summary=("资料核查未返回结果，正在记录执行故障。"
                     if role == "reader" and not reader_replied
                     else f"已收到 {role} 返回结果，正在进行本地审计。"),
            worker_pid=os.getpid(),
        )
        for key in ("request_or_discovery", "data_or_evidence", "source_analysis"):
            result.setdefault(key, [])
        result = normalize_handoff(role, result, state.get("reader_return_to", "writer"))
        if role == "maintenance" and result["status"] not in {"blocked", "issue"}:
            from .maintenance import validate_maintenance
            result = validate_maintenance(result)
        if role == "writer":
            restored_sources = solver_guard.restore_violations() if solver_guard else []
            if restored_sources:
                result = empty_result(
                    "blocked",
                    "writer 越权修改了算例内的求解器源码或编译产物，编排器已回滚。",
                )
                result["details"] = [
                    f"已回滚 {path}。该路径被算例求解器源码及编译产物保护规则命中。"
                    for path in restored_sources
                ]
            result = enforce_script_contracts(
                case_dir,
                config["primary_run_script"],
                config["mesh_validation_script"],
                config["clean_script"],
                config["solver_library"],
                result,
                role,
                config["reconstruct_policy"],
            )
            result = enforce_case_conditions_contract(case_dir, result)
            if result.get("status") == "ready_for_run" and result.get("run_purpose", "production") not in {"production", "diagnostic"}:
                result = empty_result("blocked", "运行用途无效，writer 必须明确选择 diagnostic 或 production。")
                result["next_request"] = "writer 根据本次获准的运行范围修正 run_purpose，再提交审核。"
            if result.get("status") == "ready_for_run":
                after = case_manifest(case_dir)
                changed = {key for key in inputs_before.keys() | after.keys()
                           if inputs_before.get(key) != after.get(key)}
                condition_changes = [key for key in changed if key == "simulation_spec.json"
                                     or key.startswith(("0/", "0.orig/", "constant/", "system/"))]
                failures = check_preflight(
                    case_dir, candidate_artifact_id or state.get("solver_artifact_id", ""),
                    production=result.get("run_purpose", "production") == "production",
                )
                if condition_changes and conditions_path.read_bytes() == conditions_before:
                    failures.append("实际工况输入已变化，但工况文档内容未更新。")
                if failures:
                    result = empty_result("blocked", "生产准入失败：" + " ".join(failures))
                elif candidate_artifact_id:
                    active_artifact_id = candidate_artifact_id
                    candidate_artifact_id = ""
        elif role == "coder":
            build_commands = list(result.get("commands") or []) + list(result.get("_trace_commands") or [])
            result = enforce_coder_policy(
                case_dir,
                result,
                config["solver_library"],
                state["compile_allowed"],
            )
            manifest = result.get("solver_manifest") or {}
            selected_id = state.get("requested_solver_artifact_id", state.get("solver_artifact_id", ""))
            try:
                # Libraries remain selectable for native solvers. Once an
                # application is selected, registering a library only adds a
                # dependency; it must not replace the executable selection.
                primary_id = active_artifact_id or selected_id
                supporting_library = (
                    manifest.get("kind") == "library"
                    and bool(primary_id)
                    and manifest.get("artifact_id") != primary_id
                    and any(record.get("kind") == "application" for record in
                            catalog_summary(Path(config["solver_library"]), primary_id))
                    and verify_artifact(Path(config["solver_library"]), primary_id)["kind"] == "application"
                )
                if (
                    result.get("status") in {"solver_ready", "need_analysis", "need_writer"}
                    and manifest and selected_id
                    and manifest.get("artifact_id") != selected_id
                    and not supporting_library
                ):
                    result = empty_result("blocked", "coder 返回的 artifact 与人类显式指定值不一致。")
                    result["next_request"] = (
                        f"必须核对并使用 SOLVER_ARTIFACT_ID={selected_id}，不能静默替换。"
                    )
                manifest_path = register_solver_result(
                    Path(config["solver_library"]), result
                )
                if manifest_path:
                    result.setdefault("details", []).insert(0, f"共享求解器 manifest：{manifest_path}")
                    if result.get("status") == "need_writer" and not supporting_library:
                        candidate_artifact_id = manifest["artifact_id"]
                        result.setdefault("details", []).append(
                            "候选身份已登记，交writer验证；尚未接入运行，也未提升验收状态。"
                        )
                    if result.get("status") == "solver_ready":
                        if supporting_library:
                            result.setdefault("details", []).append(
                                f"配套库 {manifest['artifact_id']} 已登记；当前求解器仍为 {active_artifact_id or selected_id}，未替换为配套库。"
                            )
                            active_artifact_id = active_artifact_id or selected_id
                        else:
                            active_artifact_id = manifest["artifact_id"]
            except ArtifactIdentityConflict as exc:
                result["status"] = "blocked"
                result["summary"] = "产物版本登记冲突：同一 artifact ID 不能代表不同二进制或环境。"
                result.setdefault("details", []).append(f"登记失败：{exc}")
                artifact_id = manifest.get("artifact_id", "")
                if selected_id:
                    result["next_request"] = (
                        f"人类待办：决定是否解除 SOLVER_ARTIFACT_ID={selected_id} 的固定版本限制。\n"
                        "原因：该 ID 已登记为不可变产物，更新构建必须使用新 ID，coder 不能静默替换固定版本。\n"
                        "允许升级时清空 SOLVER_ARTIFACT_ID 后重新提交 coder；否则要求 coder 查找与原登记哈希一致的旧产物。"
                        "不要手工修改登记哈希或覆盖旧登记。"
                    )
                elif state["compile_allowed"]:
                    result["_coder_registry_repair"] = True
                    result["next_request"] = (
                        f"执行责任：coder。artifact_id={artifact_id} 已发生不可变版本冲突。\n"
                        "1. 记录旧登记和当前文件的哈希差异；不得修改或删除旧登记、伪造哈希或继续覆盖旧目标。\n"
                        "2. 为更新构建选择未使用的新版本 ID，将 Make/files 的唯一绝对目标改到 artifacts/<新ID>/，"
                        "重新构建、验证并返回新 manifest；不得仅修改 manifest 的 ID 而复用旧目标路径。\n"
                        "3. 检查旧二进制备份；仅哈希与原登记完全一致时才可恢复。找不到时明确报告旧版本损坏，"
                        "不要把包含较新修改的快照冒充原版本。保留新旧来源和回退边界。\n"
                        "4. 新版本登记成功后交 writer 更新引用，验证功能开启、关闭和回退路径；禁止直接生产运行。"
                    )
                else:
                    result["next_request"] = (
                        "人类待办：决定是否授权 coder 将更新构建编译为新版本。当前编译未授权。\n"
                        "允许时设置 ALLOW_SOLVER_COMPILE=true 后重新提交；否则仅查找与原登记一致的旧产物。"
                        "不得修改登记哈希绕过版本冲突。"
                    )
            except (OSError, ValueError) as exc:
                result["status"] = "blocked"
                result["summary"] = f"共享求解器登记失败：{exc}"
                result.setdefault("details", []).append(f"登记失败：{exc}")
                result["next_request"] = "修正 artifact 或 manifest 后重新提交 coder。"
            try:
                record_build_attempt(
                    Path(config["solver_library"]), case_dir, state["task_id"],
                    result, build_commands,
                )
            except OSError as exc:
                result["status"] = "blocked"
                result["summary"] = f"共享编译记录写入失败：{exc}"
                result["next_request"] = "检查 localSolver/registry 写权限后重新提交。"
        else:
            result.pop("_trace_commands", None)
        if role == "reader":
            if mineru_details:
                result.setdefault("details", []).extend(mineru_details)
        if role == "reader" and reader_replied and not result.get("_handoff_repair"):
            result = enforce_reader_result(
                case_dir,
                result,
                state.get("reader_request", ""),
                state.get("reader_directories", []),
                reader_source_map,
            )
        elif result.get("status") == "need_evidence" and not state.get(
            "reader_directories", []
        ):
            result = empty_result(
                "blocked", "当前任务未由人类显式启用 reader，不能自动读取辅助材料。"
            )
            result["next_request"] = (
                "人类需在 READER_DIRECTORIES 中明确授权算例内目录后重新提交。"
            )
        elif role != "reader":
            result["request_or_discovery"] = []
            result["data_or_evidence"] = []
            result["source_analysis"] = []
        if guard is not None:
            violations = guard.restore_violations()
            if violations:
                result["status"] = "issue"
                result["summary"] = "runner 发生越权文件修改，编排器已回滚。"
                result["details"].append("已回滚：" + ", ".join(violations))
                result["files_changed"] = [
                    item for item in result["files_changed"] if item not in violations
                ]
            result = enforce_script_contracts(
                case_dir,
                config["primary_run_script"],
                config["mesh_validation_script"],
                config["clean_script"],
                config["solver_library"],
                result,
                role,
                config["reconstruct_policy"],
            )

        run_id = state.get("run_id", "")
        if contract and role == "writer" and result["status"] == "ready_for_run":
            try:
                validate_delivery(result.get("stage_delivery"))
            except ValueError as exc:
                result["status"] = "blocked"
                result["summary"] = str(exc)
                result["next_request"] = "交 writer：补齐本次验证的问题、指标、判据、证据与后续出口，不重复运行。"
                result["_handoff_repair"] = True
        if role == "runner" and result["status"] == "launch_requested":
            purpose = result.get("run_purpose", "production")
            if purpose not in {"production", "diagnostic"} or purpose != state.get("approved_run_purpose", "production"):
                result = empty_result("need_writer", "执行方填写的运行用途与配置审核结果不一致，尚未启动计算。")
                result["next_request"] = (
                    f"writer 复核运行范围：已审核用途为 {state.get('approved_run_purpose', 'production')}，"
                    f"runner 返回 {purpose}；明确 run_purpose 后重新交接，不允许通过命令或环境变量绕过。"
                )
        if role == "runner" and result["status"] == "launch_requested":
            try:
                run = queue_and_spawn(
                    case_dir=case_dir,
                    task_id=state["task_id"],
                    request=state["request"],
                    command=result["run_command"],
                    timeout_seconds=(
                        state["run_timeout"]
                        if state["run_timeout"] >= 0
                        else result["timeout_seconds"]
                    ),
                    max_cycles=state["max_cycles"],
                    cycle=state["cycle"],
                    model=state.get("model"),
                    compile_allowed=state["compile_allowed"],
                    solver_library=config["solver_library"],
                    primary_run_script=config["primary_run_script"],
                    task_policy={"run_purpose": state.get("approved_run_purpose", "production"),
                                 "stage_contract": contract, "stage_progress": state.get("stage_progress", {}), **{
                        key: state.get(key, default)
                        for key, default in (
                            ("coder_mode", "auto"), ("solver_artifact_id", ""),
                            ("requested_solver_artifact_id", state.get("solver_artifact_id", "")),
                            ("coder_calls", 0), ("reader_calls", 0),
                            ("reader_directories", []), ("suspended_tasks", []), ("maintenance_calls", 0),
                        )
                    }},
                )
                run_id = run["run_id"]
                result["summary"] += f" 后台 watcher 已接管，run_id={run_id}。"
                result["log_files"] = sorted(
                    set(result["log_files"] + [run["log_path"]])
                )
            except StageBoundaryError as exc:
                result = empty_result("need_writer", f"阶段边界检查未通过，尚未启动计算：{exc}")
                result["next_request"] = (
                    "交 writer：将用途、参数和预算收敛至原授权范围，复用仍有效的启动证据。"
                    "不得自动扩大范围或将生产改标为诊断；确需超出范围时说明具体需要的人类决定。"
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                result = empty_result("issue", f"后台运行启动失败：{exc}")

        cycle = state["cycle"] + (
            1 if role == "analyzer" or (role == "runner" and result["status"] == "need_writer") else 0
        )
        coder_calls = state.get("coder_calls", 0) + (1 if role == "coder" else 0)
        reader_calls = state.get("reader_calls", 0) + int(reader_invoked)
        if role == "reader":
            destination = (
                state.get("reader_return_to", "writer")
                if result["status"] in {"evidence_ready", "insufficient"}
                else "human"
            )
        else:
            destination = _destination(role, result["status"])
        maintenance_calls = state.get("maintenance_calls", 0) + (role == "maintenance")
        refresh_runtime = False
        if destination == "maintenance" and role != "maintenance":
            suspended_tasks.append({
                "agent": role, "request": result.get("next_request", ""),
                "summary": result.get("summary", ""),
                "pending_actions": list(result.get("pending_actions") or []),
                "specific_request": result.get("specific_request", ""),
            })
            result["details"].append(f"人类待办：无。交项目维护负责人修复；保留{role}原目标，维护后继续原交接。")
        elif role == "maintenance" and result["status"] not in {"blocked", "issue"}:
            origin = suspended_tasks[-1]["agent"] if suspended_tasks else "writer"
            destination = (_explicit_handoff(result.get("next_request", "")) or origin
                           if result["status"] == "completed" else destination)
            refresh_runtime = True
            result["details"].append(f"维护验证通过，交{destination}继续；原任务、候选身份及未完成目标均保留。")
        elif role != "maintenance" and suspended_tasks:
            if suspended_tasks[-1]["agent"] == role and result["status"] not in {"blocked", "maintenance_required"} and not unfinished_completion(result):
                suspended_tasks.pop()
            elif destination == "human" and result["status"] in {"completed", "validated"}:
                destination = suspended_tasks[-1]["agent"]
                result["details"].append(f"专项工作完成，返回{destination}继续保留的原任务。")
        if role == "analyzer" and result["status"] == "validated" and active_artifact_id:
            from .dossier import dossier_errors
            errors = dossier_errors(Path(config["solver_library"]), active_artifact_id, final=True)
            if errors:
                destination = "human"
                result["status"] = "blocked"
                result["summary"] = "技术档案待验，暂不能确认最终验收。"
                result["details"].extend(errors)
                result["next_request"] = "人类：请安排 coder 补齐档案，随后由 analyzer 复核。"
        completion_repairs = state.get("completion_repairs", 0)
        if role in {"writer", "coder", "analyzer"} and result["status"] in {"completed", "validated"} and unfinished_completion(result):
            if not suspended_tasks or suspended_tasks[-1]["agent"] != role:
                suspended_tasks.append(dict(agent=role, request=result.get("next_request", ""),
                                            pending_actions=list(result.get("pending_actions") or []),
                                            summary=result.get("summary", "")))
            result["details"].append("原回报的局部完成不满足原任务完成条件，未完成目标已保留。")
            original_request = result.get("next_request", "")
            if completion_repairs < 2 and cycle < state["max_cycles"]:
                completion_repairs += 1
                destination = role
                result["status"] = "in_progress"
                result["next_request"] = (
                    f"交 {role}：原目标尚未完成，请推进尚未执行的可行路径并明确下一执行角色。"
                    "writer可在现有沙箱内下载公开资料；下载失败须区分执行环境网络限制与来源缺失。"
                    "不得把一次获取尝试结束视为原任务完成；不要重复同一失败请求或重新编译。"
                    "确实用尽可行获取路径时使用blocked，写清缺少的实际材料、来源、已尝试路径和需人类提供的具体文件；"
                    "不能声称自动等待不存在的条件恢复。原后续要求：" + original_request)
            else:
                destination = "human"
                result["status"] = "blocked"
                result["next_request"] = (
                    "人类：当前资料获取或原目标在两次自动续接后仍未完成，请提供下述实际缺失材料，"
                    "或决定暂停此目标。原目标与候选身份仍保留，不能作为完成结案。具体对象与已知限制：\n" + original_request)
        elif role != "maintenance" and result["status"] not in {"blocked", "maintenance_required"}:
            completion_repairs = 0
        handoff_repair = result.pop("_handoff_repair", False)
        handoff_repairs = state.get("handoff_repairs", 0) if state.get("last_agent") == role else 0
        if handoff_repair:
            role_calls = coder_calls if role == "coder" else 0
            if handoff_repairs < 2 and role_calls < state["max_cycles"] and cycle < state["max_cycles"]:
                destination = role
                handoff_repairs += 1
                result["details"].append(f"人类待办：无。自动返回{role}修正交接，第{handoff_repairs}/2次。")
            else:
                result["next_request"] = (
                    "自动交接修正次数或任务预算已达到上限，请人类决定继续排查或暂停；无需编辑机器JSON。\n"
                    + result["next_request"]
                )
        else:
            handoff_repairs = 0
        reader_repair = result.pop("_reader_output_repair", False)
        reader_output_repairs = state.get("reader_output_repairs", 0)
        if role == "reader":
            if reader_repair and reader_output_repairs < 2 and cycle < state["max_cycles"]:
                destination = "reader"
                reader_output_repairs += 1
                result["details"].append(
                    f"人类待办：无。此次为输出校验失败，自动交回资料核查负责人修正（第{reader_output_repairs}/2次），保留原请求和交接对象。"
                )
            elif reader_repair:
                result["next_request"] = (
                    "人类待办：请选择继续排查来源校验问题或暂停本任务。"
                    f"自动修正次数或接力循环已达到上限（已自动修正{reader_output_repairs}次，reader调用{reader_calls}次）。"
                    "无需编辑JSON、论文或重复授权；失败条目及原交接请求见详情。\n"
                    + result["next_request"]
                )
            else:
                reader_output_repairs = 0
        policy_repair = result.pop("_coder_policy_repair", False)
        registry_repair = result.pop("_coder_registry_repair", False)
        if role == "coder" and (policy_repair or registry_repair) and result.get("status") == "blocked":
            if coder_calls < state["max_cycles"]:
                destination = "coder"
                result["details"].append(
                    "人类待办：无。编译已授权，本次为 coder 可修复的构建或版本登记问题，自动退回 coder。"
                )
            else:
                result["next_request"] = (
                    f"人类待办：决定是否继续，coder 已用完 {state['max_cycles']} 次调用预算。\n"
                    "无需手工修改源码或重复授权。若继续，将下列修复要求复制到 adjustment.md，"
                    "设置 ADJUSTMENT_TARGET_AGENT=coder 后执行 ./submit_adjustment.sh；"
                    "若暂停则无需操作。\n\n" + result["next_request"]
                )
        if (
            role == "coder"
            and result.get("status") == "compile_authorization_required"
            and state.get("compile_allowed")
            and state.get("coder_calls", 0) < state["max_cycles"]
        ):
            result["details"] = list(result.get("details") or []) + [
                "编译授权已由本任务配置提供；coder 将自动重试，不需要再次请求人类授权。"
            ]
            result["next_request"] = "请 coder 继续使用本轮已有授权完成构建或返回可验证的 solver_not_required。"
            destination = "coder"
        if (
            role == "writer"
            and result["status"] == "need_solver"
            and state.get("coder_mode", "auto") == "disabled"
        ):
            destination = "human"
            result["status"] = "blocked"
            result["summary"] = "当前任务需要本地求解器，但 CODER_MODE=disabled。"
            result["next_request"] = "启用 coder 后重新提交，或选择满足能力的原生求解器。"
        if role == "analyzer" and state.get("last_status") == "compute_stopped":
            destination = "human"
            result["next_request"] = "计算由人类停止；分析后等待新任务，不自动修改或重启。"
        # Admission is complete here. Scheduling may replace ready_for_run with
        # scheduling_paused below; that must not discard the reviewed purpose.
        approved_run_purpose = state.get("approved_run_purpose", "production")
        if role == "writer" and result.get("status") == "ready_for_run":
            approved_run_purpose = result.get("run_purpose", "production")
        stage_enabled = bool(contract or result.get("stage_delivery") or state.get("stage_progress"))
        destination, stage_progress = progress_route(
            case_dir, (contract or {"owner": "writer", "phase": "startup", "goal": state["request"]}) if stage_enabled else {},
            state.get("stage_progress", {}), role, destination, result, run_id
        )
        if stage_progress.get("paused"):
            result["status"] = "scheduling_paused"
            result["summary"] = "无信息增量的重复交接导致调度暂停，阶段目标和证据已保存。"
            result["next_request"] = "调度恢复入口：openfoam-team stage-resume --case " + str(case_dir.resolve()) + "；不需要重复编译授权，不改变运行限制。"
        if cycle >= state["max_cycles"] and destination not in {"watcher", "human", "maintenance"}:
            resume_agent = destination
            destination = "human"
            if result["status"] == "need_writer":
                result["details"] = list(result["details"]) + [
                    f"原接力请求：{result['next_request']}"
                ]
                result["status"] = "blocked"
                result["summary"] = f"{role} 请求 writer 继续处理，但已达到最大接力循环次数。"
                result["next_request"] = "检查重复出现的配置问题后重新提交任务。"
            else:
                original_status = result["status"]
                intended = _destination(role, original_status) if role != "reader" else state.get("reader_return_to", "writer")
                result["details"] = list(result["details"]) + [
                    f"原接力对象：{intended}；原状态：{original_status}。",
                    f"原接力请求：{result.get('next_request', '')}",
                ]
                result["status"] = "blocked"
                result["summary"] = f"{role} 请求转交 {intended}，但已达到最大接力循环次数。"
                result["next_request"] = (
                    f"本任务已用完 {state['max_cycles']} 次接力循环预算，尚未调用 {intended}。"
                    "请查看下方原接力请求；需要继续时，以该请求提交新任务并明确循环预算。"
                )
            if stage_enabled:
                stage_progress.update(paused=True, resume_agent=resume_agent, pause_reason="scheduling_budget")
                result["status"] = "scheduling_paused"
                result["summary"] = "阶段调度预算耗尽；不是物理或数值失败，已保存可恢复状态。"
                result["next_request"] = "使用 openfoam-team stage-resume --case " + str(case_dir.resolve()) + " 继续原交接；运行授权边界不变。\n" + result["next_request"]
        if role == "reader" and destination == "human":
            result = clarify_reader_human_request(
                case_dir, result, config, state.get("reader_directories", [])
            )
        evidence_file = ""
        if role == "reader" and reader_replied:
            try:
                evidence_file = append_reader_evidence(
                    case_dir,
                    state["task_id"],
                    state.get("reader_requester", "human"),
                    result,
                )
                result["details"] = list(result["details"]) + [
                    f"机器证据包：{evidence_file}"
                ]
            except OSError as exc:
                result = empty_result("blocked", f"reader 证据持久化失败：{exc}")
                result["next_request"] = "检查 task/evidence 和 reader_report.md 写权限。"
                destination = "human"
        append_event(
            case_dir,
            {
                "task_id": state["task_id"],
                "run_id": run_id,
                "from": role,
                "to": destination,
                "kind": "handoff",
                "evidence_file": evidence_file,
                **result,
            },
        )
        append_history(case_dir, role, result, destination=destination)
        finished = destination in {"human", "watcher"} or (cycle >= state["max_cycles"] and destination != "maintenance")
        if destination == "watcher":
            write_agent_status(
                case_dir,
                task_id=state["task_id"],
                run_id=run_id,
                phase="waiting_for_run",
                previous_agent=role,
                next_agent="analyzer",
                waiting_for="OpenFOAM 计算结束、中断或超时",
                summary=result["summary"],
            )
        elif destination == "human":
            needs_human = result["status"] in {"blocked", "issue", "compile_authorization_required", "insufficient"}
            write_agent_status(
                case_dir,
                task_id=state["task_id"],
                run_id=run_id,
                phase="scheduling_paused" if result["status"] == "scheduling_paused" else "waiting_for_human" if needs_human else "completed",
                previous_agent=role,
                next_agent="human" if needs_human else "",
                waiting_for="人类提供缺失信息或作出具体决定（见后续要求）" if needs_human else "",
                summary=result["summary"],
            )
        else:
            write_agent_status(
                case_dir,
                task_id=state["task_id"],
                run_id=run_id,
                phase="routing",
                previous_agent=role,
                next_agent=destination,
                waiting_for=f"唤醒 {destination}",
                summary=result["summary"],
                worker_pid=os.getpid(),
            )
        update = {
            "stage_contract": contract,
            "stage_progress": stage_progress,
            "cycle": cycle,
            "last_agent": role,
            "last_status": result["status"],
            "next_agent": destination,
            "finished": finished,
            "result_summary": result["summary"],
            "run_id": run_id,
            "coder_calls": coder_calls,
            "approved_run_purpose": approved_run_purpose,
            "solver_artifact_id": (
                active_artifact_id if (role == "coder" and result.get("status") == "solver_ready")
                or (role == "writer" and result.get("status") == "ready_for_run")
                else state.get("solver_artifact_id", "")
            ),
            "candidate_artifact_id": candidate_artifact_id,
            "suspended_tasks": suspended_tasks,
            "maintenance_calls": maintenance_calls,
            "completion_repairs": completion_repairs,
            "refresh_runtime": refresh_runtime,
            "reader_calls": reader_calls,
            "reader_output_repairs": reader_output_repairs,
            "handoff_repairs": handoff_repairs,
            "reader_parsed_files": parsed_files,
            "reader_request": (
                result.get("next_request", "")
                if role in {"writer", "coder", "analyzer"}
                and result.get("status") == "need_evidence"
                else state.get("reader_request", "")
            ),
            "reader_return_to": (
                ("human" if _reader_returns_to_human(result.get("next_request", "")) else role)
                if role in {"writer", "coder", "analyzer"}
                and result.get("status") == "need_evidence"
                else state.get("reader_return_to", "writer")
            ),
            "reader_requester": (
                role
                if role in {"writer", "coder", "analyzer"}
                and result.get("status") == "need_evidence"
                else state.get("reader_requester", "human")
            ),
        }
        save_stage(case_dir, {**state, **update})
        return update

    def writer(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "writer")

    def coder(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "coder")

    def runner(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "runner")

    def analyzer(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "analyzer")

    def reader(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "reader")

    def after_role(state: WorkflowState) -> str:
        # Follow the final audited route used for events/history, including policy overrides.
        destination = state["next_agent"]
        return END if state["finished"] or (state.get("refresh_runtime") and isinstance(backend, CodexCliBackend)) or destination in {"human", "watcher"} else destination

    graph = StateGraph(WorkflowState)
    graph.add_node("maintenance", lambda state: run_role(state, "maintenance"))
    graph.add_node("writer", writer)
    graph.add_node("coder", coder)
    graph.add_node("runner", runner)
    graph.add_node("analyzer", analyzer)
    graph.add_node("reader", reader)
    graph.add_edge(START, entry_point)
    graph.add_conditional_edges(
        "writer", after_role, ["writer", "coder", "runner", "analyzer", "reader", "maintenance", END]
    )
    graph.add_conditional_edges("coder", after_role, ["coder", "writer", "analyzer", "reader", "maintenance", END])
    graph.add_conditional_edges("runner", after_role, ["runner", "writer", "analyzer", END])
    graph.add_conditional_edges("analyzer", after_role, ["analyzer", "writer", "coder", "reader", "maintenance", END])
    graph.add_conditional_edges(
        "reader", after_role, ["reader", "writer", "coder", "analyzer", END]
    )
    graph.add_conditional_edges("maintenance", after_role, ["maintenance", "writer", "coder", "analyzer", END])
    return graph.compile(checkpointer=checkpointer)


def submit(
    case_dir: Path,
    request: str,
    schema_path: Path,
    max_cycles: int = 3,
    model: Optional[str] = None,
    run_timeout: Optional[int] = None,
    compile_allowed: bool = False,
    task_id: Optional[str] = None,
    record_request: bool = True,
    reader_directories: Optional[list[str]] = None,
    is_adjustment: bool = False,
    reader_initial_call: Optional[bool] = None,
    reader_trigger: str = "",
    entry_agent: str = "auto",
    coder_mode: str = "auto",
    solver_artifact_id: str = "",
    allow_active_run: bool = False,
    continuation_context: Optional[dict[str, Any]] = None,
) -> WorkflowState:
    task_id = task_id or str(uuid.uuid4())
    config = load_config(case_dir)
    reader_directories = validate_reader_directories(case_dir, reader_directories or [])
    if coder_mode not in {"auto", "always", "disabled"}:
        raise ValueError("coder mode must be auto, always, or disabled")
    if entry_agent == "coder" and coder_mode == "disabled":
        raise ValueError("entry agent coder conflicts with coder mode disabled")
    if reader_initial_call is None:
        entry_agent, reader_initial_call, reader_trigger = resolve_entry_agent(
            case_dir,
            request,
            reader_directories,
            is_adjustment,
            entry_agent,
        )
    elif entry_agent == "auto":
        entry_agent = "reader" if reader_initial_call else "writer"
    elif entry_agent not in (ADJUSTMENT_ENTRY_AGENTS - {"auto"}) | {"maintenance"}:
        raise ValueError("persisted entry agent must be writer, coder, analyzer, or reader")
    if reader_trigger != "unfinished_workflow_handoff" and not reader_initial_call and entry_agent == "writer" and (
        coder_mode == "always" or solver_artifact_id
    ):
        entry_agent = "coder"
    if reader_trigger == "unfinished_workflow_handoff" and continuation_context is None:
        from .maintenance import load_continuation_context
        continuation_context = load_continuation_context(case_dir)
    if record_request:
        append_request_event(
            case_dir,
            task_id,
            request,
            reader_directories,
            reader_initial_call,
            reader_trigger,
            entry_agent,
        )
    initial: WorkflowState = {
        "case_dir": str(case_dir.resolve()),
        "task_id": task_id,
        "request": request,
        "cycle": 0,
        "max_cycles": max_cycles,
        "last_agent": "human",
        "last_status": "submitted",
        "finished": False,
        "result_summary": "",
        "run_id": "",
        "model": model,
        "run_timeout": run_timeout if run_timeout is not None else -1,
        "approved_run_purpose": "production",
        "reader_directories": reader_directories,
        "reader_request": (
            "根据人类任务要求主动检查获准辅助材料，提取与算例设置和验证有关的数据或证据。"
            if reader_initial_call
            else ""
        ),
        "reader_return_to": (
            "coder" if coder_mode == "always" or solver_artifact_id else "writer"
        ),
        "reader_requester": "human",
        "coder_calls": 0,
        "reader_calls": 0,
        "reader_parsed_files": [],
    }
    if continuation_context:
        initial.update(continuation_context)
        initial["request"] = continuation_context.get("request", "") + "\n\n本次调整要求：\n" + request
    new_contract = request_contract(case_dir, request)
    if new_contract:
        initial["stage_contract"] = new_contract
        initial["stage_progress"] = {}
    elif initial.get("stage_contract"):
        from .stages import production_forbidden
        if production_forbidden(request):
            initial["stage_contract"] = {**initial["stage_contract"], "allowed_purposes": [
                purpose for purpose in initial["stage_contract"]["allowed_purposes"] if purpose != "production"
            ]}
    backend = CodexCliBackend(schema_path=schema_path, model=model)
    initial["compile_allowed"] = compile_allowed
    initial["solver_library"] = config["solver_library"]
    initial["coder_mode"] = coder_mode
    initial["solver_artifact_id"] = solver_artifact_id or initial.get("solver_artifact_id", "")
    initial["requested_solver_artifact_id"] = solver_artifact_id
    write_agent_status(
        case_dir,
        task_id=task_id,
        phase="routing",
        previous_agent="human",
        next_agent=entry_agent,
        waiting_for="工作流进入首个 Agent 节点",
        summary="请求已持久化，正在启动 Agent 工作流。",
        worker_pid=os.getpid(),
    )
    return _invoke_persistent(
        case_dir,
        task_id,
        initial,
        backend,
        entry_point=entry_agent,
        recursion_limit=max_cycles * 6 + 6,
        allow_active_run=allow_active_run,
    )


def append_request_event(
    case_dir: Path,
    task_id: str,
    request: str,
    reader_directories: Optional[list[str]] = None,
    reader_initial_call: Optional[bool] = None,
    reader_trigger: str = "",
    entry_agent: str = "",
) -> None:
    if reader_initial_call is None:
        reader_initial_call = bool(reader_directories)
    if not entry_agent:
        entry_agent = "reader" if reader_initial_call else "writer"
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": "",
            "from": "human",
            "to": entry_agent,
            "kind": "request",
            "reader_directories": reader_directories or [],
            "reader_initial_call": reader_initial_call,
            "reader_trigger": reader_trigger,
            "entry_agent": entry_agent,
            **empty_result("submitted", request),
            "next_request": (
                "reader 先检查人类明确授权的辅助材料。"
                if entry_agent == "reader"
                else f"{entry_agent} 接收任务需求。"
            ),
        },
    )


def continue_after_run(
    case_dir: Path,
    run_id: str,
    backend: Optional[CodexCliBackend] = None,
) -> Optional[WorkflowState]:
    store = RunStore(case_dir)
    if not store.claim_handler(run_id):
        return None
    run = store.get(run_id)
    try:
        config = load_config(case_dir)
        evidence_details = [
            f"exit_code={run['exit_code']}",
            f"heartbeat_at={run['heartbeat_at']}",
        ]
        evidence_file = ""
        try:
            evidence_path, evidence = write_run_evidence(
                case_dir,
                run,
                target_steps=int(config.get("solver_evidence_target_steps", 200)),
                batch_scan_bytes=int(
                    config.get("solver_evidence_batch_scan_bytes", 268435456)
                ),
                total_scan_bytes=int(
                    config.get("solver_evidence_total_scan_bytes", 17179869184)
                ),
                max_scan_seconds=int(config.get("solver_evidence_max_seconds", 900)),
            )
            evidence_file = str(evidence_path.relative_to(case_dir))
            coverage = evidence["coverage"]
            evidence_details.extend(
                [
                    f"analyzer_evidence={evidence_file}",
                    "solver_steps="
                    f"{coverage['steps_found']}/{coverage['target_steps']}",
                    f"bytes_examined={coverage['bytes_examined']}",
                    f"coverage_limited={coverage['coverage_limited']}",
                ]
            )
        except (OSError, ValueError) as exc:
            evidence_details.append(f"analyzer_evidence_unavailable={exc}")
        write_agent_status(
            case_dir,
            task_id=run["task_id"],
            run_id=run_id,
            phase="routing",
            previous_agent="watcher",
            next_agent="analyzer",
            waiting_for="唤醒 analyzer",
            summary=run["termination_reason"] or f"计算状态：{run['status']}",
            worker_pid=os.getpid(),
        )
        append_event(
            case_dir,
            {
                "task_id": run["task_id"],
                "run_id": run_id,
                "from": "watcher",
                "to": "analyzer",
                "kind": "run_terminal",
                **empty_result(
                    f"compute_{run['status']}",
                    run["termination_reason"] or f"运行状态：{run['status']}",
                ),
                "details": evidence_details,
                "log_files": [run["log_path"]],
                "evidence_file": evidence_file,
            },
        )
        task_events = read_events(case_dir, run["task_id"])
        reader_directories = next(
            (
                event.get("reader_directories", [])
                for event in task_events
                if event.get("kind") == "request"
            ),
            [],
        )
        initial: WorkflowState = {
            "case_dir": str(case_dir.resolve()),
            "task_id": run["task_id"],
            "request": run["request"],
            "cycle": run["cycle"],
            "max_cycles": run["max_cycles"],
            "last_agent": "watcher",
            "last_status": f"compute_{run['status']}",
            "finished": False,
            "result_summary": run["termination_reason"] or "",
            "run_id": run_id,
            "model": run["model"],
            "run_timeout": run["timeout_seconds"],
            "compile_allowed": bool(run["compile_allowed"]),
            "solver_library": load_config(case_dir)["solver_library"],
            "approved_run_purpose": run["task_policy"].get("run_purpose", "production"),
            "coder_mode": run["task_policy"].get("coder_mode", "disabled"),
            "solver_artifact_id": run["task_policy"].get("solver_artifact_id", ""),
            "requested_solver_artifact_id": run["task_policy"].get(
                "requested_solver_artifact_id", run["task_policy"].get("solver_artifact_id", "")
            ),
            "coder_calls": run["task_policy"].get("coder_calls", run["max_cycles"]),
            "reader_directories": run["task_policy"].get("reader_directories", reader_directories),
            "reader_request": "",
            "reader_return_to": "analyzer",
            "reader_requester": "analyzer",
            "reader_calls": run["task_policy"].get("reader_calls", 0),
            "reader_parsed_files": [],
            "suspended_tasks": run["task_policy"].get("suspended_tasks", []),
            "maintenance_calls": run["task_policy"].get("maintenance_calls", 0),
            "stage_contract": run["task_policy"].get("stage_contract", {}),
            "stage_progress": run["task_policy"].get("stage_progress", {}),
        }
        schema = packaged_schema_path("agent_result")
        if backend is None:
            backend = CodexCliBackend(schema_path=schema, model=run["model"])
        result = _invoke_persistent(
            case_dir,
            f"{run['task_id']}:run:{run_id}",
            initial,
            backend,
            entry_point="analyzer",
            recursion_limit=run["max_cycles"] * 6 + 6,
        )
        store.mark_handled(run_id)
        return result
    except Exception as exc:
        store.release_handler(run_id, str(exc))
        raise


def _invoke_persistent(
    case_dir: Path,
    thread_id: str,
    initial: WorkflowState,
    backend: CodexCliBackend,
    entry_point: str,
    recursion_limit: int,
    allow_active_run: bool = False,
) -> WorkflowState:
    result = _invoke_segment(case_dir, thread_id, initial, backend, entry_point,
                             recursion_limit, allow_active_run)
    if result.get("refresh_runtime") and not result["finished"] and isinstance(backend, CodexCliBackend):
        from .maintenance import continue_in_fresh_process
        return continue_in_fresh_process(case_dir, thread_id, result, backend,
                                         recursion_limit, allow_active_run)
    return result


@serialized_case
def _invoke_segment(case_dir, thread_id, initial, backend, entry_point,
                    recursion_limit, allow_active_run=False):
    # Initialize/migrate the independent run database before the checkpoint
    # connection is held for the duration of graph execution.
    if RunStore(case_dir).list(active_only=True) and not allow_active_run:
        raise RuntimeError("存在活动计算，拒绝启动可能修改算例的工作流。")
    connection = sqlite3.connect(
        case_paths(case_dir)["database"], timeout=30, check_same_thread=False
    )
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        saver = SqliteSaver(connection)
        graph = build_workflow(backend, entry_point=entry_point, checkpointer=saver)
        return graph.invoke(
            initial,
            config={
                "configurable": {"thread_id": thread_id},
                "recursion_limit": recursion_limit,
            },
        )
    finally:
        connection.close()


def _destination(role: str, status: str) -> str:
    return ROLE_ROUTES.get(role, {}).get(status, "human")
