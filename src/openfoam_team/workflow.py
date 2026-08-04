from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from .codex_backend import CodexCliBackend, CodexInvocationError
from .compile_policy import SolverSourceGuard, enforce_coder_policy
from .guard import RunnerGuard
from .prompts import build_prompt
from .run_store import RunStore
from .storage import append_event, append_history, case_paths, load_config, read_events
from .watcher import queue_and_spawn


class WorkflowState(TypedDict):
    case_dir: str
    task_id: str
    request: str
    cycle: int
    max_cycles: int
    last_agent: str
    last_status: str
    finished: bool
    result_summary: str
    run_id: str
    model: Optional[str]
    run_timeout: int
    compile_allowed: bool
    solver_workspace: str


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


def _contains_command(script: str, commands: tuple[str, ...]) -> bool:
    wrappers = r"(?:(?:if|then|while|until|command|exec|time|runApplication|runParallel)\s+)*"
    for raw_line in script.splitlines():
        line = raw_line.split("#", 1)[0]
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
    solver_workspace: str,
    result: Dict[str, Any],
    role: str,
) -> Dict[str, Any]:
    expected_status = "ready_for_run" if role == "coder" else "launch_requested"
    if result.get("status") != expected_status:
        return result
    required = [(primary_run_script, "主运行脚本")]
    if role == "coder":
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
    if not failure and role == "coder":
        run_text = (case_dir / primary_run_script).read_text(
            encoding="utf-8", errors="replace"
        )
        mesh_text = (case_dir / mesh_validation_script).read_text(
            encoding="utf-8", errors="replace"
        )
        solver_bin_pattern = rf"{re.escape(solver_workspace)}/bin/[^\s;&|()]+"
        has_solver = _contains_command(run_text, ("foamRun",)) or bool(
            re.search(
                r"(?:^|[;&|()]\s*)"
                r"(?:(?:if|then|while|until|command|exec|time|runApplication|runParallel)\s+)*"
                r"(?:[^\s;&|()]+/)?[A-Za-z][A-Za-z0-9_]*Foam(?=$|[\s;&|()<>])",
                "\n".join(line.split("#", 1)[0] for line in run_text.splitlines()),
                re.MULTILINE,
            )
        ) or bool(
            re.search(
                r"(?:^|[;&|()]\s*)(?:(?:command|exec|time)\s+)*"
                rf"(?:[^\s;&|()]+/)?{solver_bin_pattern}",
                "\n".join(line.split("#", 1)[0] for line in run_text.splitlines()),
                re.MULTILINE,
            )
        )
        mpi_solver = re.search(
            r"(?:^|[;&|()]\s*)mpi(?:run|exec)\b[^\n;&|]*"
            rf"(?:[A-Za-z][A-Za-z0-9_]*Foam|{solver_bin_pattern})",
            "\n".join(line.split("#", 1)[0] for line in run_text.splitlines()),
            re.MULTILINE,
        )
        control_dict_solver = re.search(
            r"(?:^|[;&|()]\s*)run(?:Application|Parallel)\s+"
            r"(?:\$\(\s*getApplication\s*\)|`\s*getApplication\s*`)",
            "\n".join(line.split("#", 1)[0] for line in run_text.splitlines()),
            re.MULTILINE,
        )
        has_solver = has_solver or bool(mpi_solver) or bool(control_dict_solver)
        if not has_solver:
            failure = (
                f"主运行脚本未包含当前算例的实际求解命令：{primary_run_script}"
            )
        elif not _contains_command(mesh_text, ("checkMesh",)):
            failure = f"网格验证脚本未执行 checkMesh：{mesh_validation_script}"
        elif not _contains_command(mesh_text, MESH_COMMANDS):
            failure = (
                f"网格验证脚本未包含实际网格生成或导入命令：{mesh_validation_script}"
            )
    if failure:
        failure_status = "blocked" if role == "coder" else "issue"
        blocked = empty_result(failure_status, failure)
        blocked["next_request"] = (
            "coder 必须修复三个固定脚本契约后重新提交："
            f"{primary_run_script}、{mesh_validation_script}、{clean_script}。"
        )
        return blocked
    return result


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
        "timeout_seconds": 0,
    }


def build_workflow(
    backend: CodexCliBackend,
    entry_point: str = "coder",
    checkpointer: Optional[SqliteSaver] = None,
):
    def run_role(state: WorkflowState, role: str) -> Dict[str, Any]:
        case_dir = Path(state["case_dir"])
        config = load_config(case_dir)
        events = read_events(case_dir, state["task_id"])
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
            config["solver_workspace"],
            state["compile_allowed"],
        )
        guard: Optional[RunnerGuard] = None
        solver_guard: Optional[SolverSourceGuard] = None
        if role == "runnner":
            guard = RunnerGuard(
                case_dir,
                config["runner_editable_scripts"],
                [config["solver_workspace"]],
            )
            guard.capture()
        elif role == "coder":
            solver_guard = SolverSourceGuard(case_dir, config["solver_workspace"])
            solver_guard.capture()
        try:
            result = backend.invoke(role, case_dir, prompt)
        except (CodexInvocationError, OSError) as exc:
            result = empty_result("blocked", str(exc))
            result["next_request"] = "检查 Codex CLI 认证、权限和 trace 文件后重试。"
        if role == "coder":
            restored_sources = solver_guard.restore_violations() if solver_guard else []
            result = enforce_coder_policy(
                case_dir,
                result,
                config["solver_workspace"],
                state["compile_allowed"],
                restored_sources,
            )
            result = enforce_script_contracts(
                case_dir,
                config["primary_run_script"],
                config["mesh_validation_script"],
                config["clean_script"],
                config["solver_workspace"],
                result,
                role,
            )
        else:
            result.pop("_trace_commands", None)
        if guard is not None:
            violations = guard.restore_violations()
            if violations:
                result["status"] = "issue"
                result["summary"] = "runnner 发生越权文件修改，编排器已回滚。"
                result["details"].append("已回滚：" + ", ".join(violations))
                result["files_changed"] = [
                    item for item in result["files_changed"] if item not in violations
                ]
            result = enforce_script_contracts(
                case_dir,
                config["primary_run_script"],
                config["mesh_validation_script"],
                config["clean_script"],
                config["solver_workspace"],
                result,
                role,
            )

        run_id = state.get("run_id", "")
        if role == "runnner" and result["status"] == "launch_requested":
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
                    solver_workspace=state["solver_workspace"],
                    primary_run_script=config["primary_run_script"],
                )
                run_id = run["run_id"]
                result["summary"] += f" 后台 watcher 已接管，run_id={run_id}。"
                result["log_files"] = sorted(
                    set(result["log_files"] + [run["log_path"]])
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                result = empty_result("issue", f"后台运行启动失败：{exc}")

        cycle = state["cycle"] + (1 if role == "analyzer" else 0)
        destination = _destination(role, result["status"])
        if cycle >= state["max_cycles"] and destination not in {"watcher", "human"}:
            destination = "human"
            result["next_request"] = "已达到最大分析循环次数，需要人类检查后重新提交。"
        append_event(
            case_dir,
            {
                "task_id": state["task_id"],
                "run_id": run_id,
                "from": role,
                "to": destination,
                "kind": "handoff",
                **result,
            },
        )
        append_history(case_dir, role, result)
        finished = destination in {"human", "watcher"} or cycle >= state["max_cycles"]
        return {
            "cycle": cycle,
            "last_agent": role,
            "last_status": result["status"],
            "finished": finished,
            "result_summary": result["summary"],
            "run_id": run_id,
        }

    def coder(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "coder")

    def runnner(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "runnner")

    def analyzer(state: WorkflowState) -> Dict[str, Any]:
        return run_role(state, "analyzer")

    def after_coder(state: WorkflowState) -> str:
        if state["finished"] or state["last_status"] == "blocked":
            return END
        if state["last_status"] == "need_analysis":
            return "analyzer"
        if state["last_status"] == "ready_for_run":
            return "runnner"
        return END

    def after_runnner(state: WorkflowState) -> str:
        if state["finished"] or state["last_status"] in {
            "launch_requested",
            "completed",
            "blocked",
        }:
            return END
        return "analyzer" if state["last_status"] == "issue" else END

    def after_analyzer(state: WorkflowState) -> str:
        if state["finished"] or state["last_status"] in {"blocked", "validated"}:
            return END
        return "coder" if state["last_status"] == "proposal_ready" else END

    graph = StateGraph(WorkflowState)
    graph.add_node("coder", coder)
    graph.add_node("runnner", runnner)
    graph.add_node("analyzer", analyzer)
    graph.add_edge(START, entry_point)
    graph.add_conditional_edges("coder", after_coder, ["runnner", "analyzer", END])
    graph.add_conditional_edges("runnner", after_runnner, ["analyzer", END])
    graph.add_conditional_edges("analyzer", after_analyzer, ["coder", END])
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
) -> WorkflowState:
    task_id = task_id or str(uuid.uuid4())
    if record_request:
        append_request_event(case_dir, task_id, request)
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
    }
    backend = CodexCliBackend(schema_path=schema_path, model=model)
    solver_workspace = load_config(case_dir)["solver_workspace"]
    initial["compile_allowed"] = compile_allowed
    initial["solver_workspace"] = solver_workspace
    return _invoke_persistent(
        case_dir,
        task_id,
        initial,
        backend,
        entry_point="coder",
        recursion_limit=max_cycles * 4 + 4,
    )


def append_request_event(case_dir: Path, task_id: str, request: str) -> None:
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": "",
            "from": "human",
            "to": "coder",
            "kind": "request",
            **empty_result("submitted", request),
            "next_request": "coder 接收工况与需求。",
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
                "details": [
                    f"exit_code={run['exit_code']}",
                    f"heartbeat_at={run['heartbeat_at']}",
                ],
                "log_files": [run["log_path"]],
            },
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
            "solver_workspace": run["solver_workspace"],
        }
        schema = (
            Path(__file__).resolve().parents[2] / "schemas" / "agent_result.schema.json"
        )
        if backend is None:
            backend = CodexCliBackend(schema_path=schema, model=run["model"])
        result = _invoke_persistent(
            case_dir,
            f"{run['task_id']}:run:{run_id}",
            initial,
            backend,
            entry_point="analyzer",
            recursion_limit=run["max_cycles"] * 4 + 4,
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
) -> WorkflowState:
    # Initialize/migrate the independent run database before the checkpoint
    # connection is held for the duration of graph execution.
    RunStore(case_dir)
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
    routes = {
        ("coder", "ready_for_run"): "runnner",
        ("coder", "need_analysis"): "analyzer",
        ("runnner", "launch_requested"): "watcher",
        ("runnner", "completed"): "human",
        ("runnner", "issue"): "analyzer",
        ("analyzer", "proposal_ready"): "coder",
        ("analyzer", "validated"): "human",
    }
    return routes.get((role, status), "human")
