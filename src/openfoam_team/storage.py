from __future__ import annotations

import fcntl
import hashlib
import html
import json
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List
from zoneinfo import ZoneInfo

from .case_conditions import ensure_case_conditions_document
from .resources import resource_path

TZ = ZoneInfo("Asia/Shanghai")
PROTECTED_CASE_DIRECTORIES = {
    "0",
    "0.orig",
    "constant",
    "system",
    "task",
    "log",
    "postProcessing",
    ".git",
}


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def case_paths(case_dir: Path) -> Dict[str, Path]:
    task_dir = case_dir / "task"
    return {
        "task": task_dir,
        "log": case_dir / "log",
        "workflow_log": case_dir / "log" / "workflow",
        "temp": case_dir / "temp",
        "events": task_dir / "events.jsonl",
        "history": task_dir / "history.md",
        "case_conditions": task_dir / "case_conditions.md",
        "reader_report": task_dir / "reader_report.md",
        "reader_materials": task_dir / "reader-materials.json",
        "evidence": task_dir / "evidence",
        "runs": task_dir / "runs.jsonl",
        "database": task_dir / "workflow.sqlite3",
        "runs_database": task_dir / "runs.sqlite3",
        "runtime": task_dir / ".runtime",
        "agent_status": task_dir / ".runtime" / "agent-status.json",
        "shutdown": task_dir / ".runtime" / "workflow-shutdown.json",
        "config": task_dir / "workflow.json",
        "submit_script": task_dir / "submit_task.sh",
        "mineru_manifest": task_dir / ".runtime" / "mineru-manifest.json",
    }


def initialize_case(
    case_dir: Path,
    runner_scripts: Iterable[str],
    openfoam_bashrc: str = "",
    case_collection_dir: str = "",
    primary_run_script: str = "run_case.sh",
    mesh_validation_script: str = "validate_mesh.sh",
    clean_script: str = "clean_case.sh",
    workflow_log_max_files: int = 120,
    workflow_log_max_bytes: int = 1073741824,
    solver_evidence_target_steps: int = 200,
    solver_evidence_batch_scan_bytes: int = 268435456,
    solver_evidence_total_scan_bytes: int = 17179869184,
    solver_evidence_max_seconds: int = 900,
    codex_retry_max_attempts: int = 3,
    codex_retry_initial_delay: int = 15,
    codex_retry_max_delay: int = 60,
    codex_retry_max_total_seconds: int = 180,
    mineru_enabled: bool = True,
    mineru_mcp_url: str = "http://127.0.0.1:8001/mcp",
    mineru_output_dir: str = "papers/mineru_output",
    mineru_retry_max_attempts: int = 3,
    mineru_retry_initial_delay: int = 5,
    mineru_retry_max_delay: int = 30,
    mineru_retry_max_total_seconds: int = 90,
    mineru_fallback_enabled: bool = True,
    mineru_allow_url: bool = False,
    mineru_max_file_mb: int = 512,
    mineru_max_batch_files: int = 20,
    reconstruct_policy: str = "latest",
    use_performance_report: bool = False,
    performance_report_dir: str = "",
    agent_timeout_seconds: int = 1800,
    solver_compile_allowed: bool = False,
    reader_document_mode: str = "preprocess",
) -> Dict[str, Path]:
    if reader_document_mode not in {"preprocess", "preparsed"}:
        raise ValueError("reader document mode must be preprocess or preparsed")
    if not case_dir.is_dir():
        raise ValueError(f"Case directory does not exist: {case_dir}")
    if (
        min(
            workflow_log_max_files,
            workflow_log_max_bytes,
            solver_evidence_target_steps,
            solver_evidence_batch_scan_bytes,
            solver_evidence_total_scan_bytes,
            solver_evidence_max_seconds,
        )
        <= 0
    ):
        raise ValueError("log retention and solver evidence limits must be positive")
    if solver_evidence_total_scan_bytes < solver_evidence_batch_scan_bytes:
        raise ValueError(
            "solver evidence total scan limit must cover at least one batch"
        )
    if codex_retry_max_attempts < 1:
        raise ValueError("Codex retry attempts must be at least one")
    if agent_timeout_seconds < 1:
        raise ValueError("Agent timeout must be positive")
    if min(
        codex_retry_initial_delay,
        codex_retry_max_delay,
        codex_retry_max_total_seconds,
    ) < 0:
        raise ValueError("Codex retry delays and total time must be non-negative")
    if codex_retry_max_delay < codex_retry_initial_delay:
        raise ValueError("Codex retry max delay must cover the initial delay")
    if min(
        mineru_retry_max_attempts,
        mineru_retry_initial_delay,
        mineru_retry_max_delay,
        mineru_retry_max_total_seconds,
        mineru_max_file_mb,
        mineru_max_batch_files,
    ) < 0 or mineru_retry_max_attempts < 1 or mineru_max_file_mb < 1 or mineru_max_batch_files < 1:
        raise ValueError("MinerU limits must be valid positive values")
    if mineru_retry_max_delay < mineru_retry_initial_delay:
        raise ValueError("MinerU retry max delay must cover the initial delay")
    if reconstruct_policy not in {"latest", "all", "none"}:
        raise ValueError("reconstruct policy must be one of: latest, all, none")
    if performance_report_dir and not Path(performance_report_dir).expanduser().is_absolute():
        raise ValueError("performance report directory must be an absolute path")
    output_relative = validate_case_relative(mineru_output_dir, "MinerU output directory")
    if output_relative.parts[0] in PROTECTED_CASE_DIRECTORIES:
        raise ValueError("MinerU output directory must not overlap protected directories")
    paths = case_paths(case_dir)
    paths["task"].mkdir(exist_ok=True)
    paths["log"].mkdir(exist_ok=True)
    paths["workflow_log"].mkdir(exist_ok=True)
    paths["temp"].mkdir(exist_ok=True)
    paths["runtime"].mkdir(exist_ok=True)
    paths["events"].touch(exist_ok=True)
    paths["history"].touch(exist_ok=True)
    ensure_case_conditions_document(case_dir)
    paths["reader_report"].touch(exist_ok=True)
    paths["evidence"].mkdir(exist_ok=True)
    (case_dir / output_relative).mkdir(parents=True, exist_ok=True)
    paths["runs"].touch(exist_ok=True)
    run_script_relative = validate_case_script(primary_run_script, "primary run script")
    mesh_script_relative = validate_case_script(
        mesh_validation_script, "mesh validation script"
    )
    clean_script_relative = validate_case_script(clean_script, "clean script")
    script_paths = {
        run_script_relative.as_posix(),
        mesh_script_relative.as_posix(),
        clean_script_relative.as_posix(),
    }
    if len(script_paths) != 3:
        raise ValueError("run, mesh validation, and clean scripts must be different")
    editable_scripts = {
        validate_case_relative(item, "runner editable script").as_posix()
        for item in runner_scripts
    }
    forbidden_runner_scripts = editable_scripts & {
        mesh_script_relative.as_posix(),
        clean_script_relative.as_posix(),
    }
    if forbidden_runner_scripts:
        raise ValueError(
            "mesh validation and clean scripts must remain read-only for runner: "
            + ", ".join(sorted(forbidden_runner_scripts))
        )
    editable_scripts.add(run_script_relative.as_posix())
    collection_root = (
        Path(case_collection_dir).expanduser().resolve()
        if case_collection_dir
        else case_dir.resolve().parent
    )
    if case_dir.resolve().parent != collection_root:
        raise ValueError(
            "case directory must be a direct child of the configured case collection"
        )
    solver_root = collection_root / "localSolver"
    if solver_root.is_symlink():
        raise ValueError("shared solver library must be a real directory, not a symlink")
    for relative in (
        "solvers",
        "src",
        "artifacts",
        "registry/solvers",
        "docs/solvers",
        "logs",
        "validation",
        ".locks",
    ):
        (solver_root / relative).mkdir(parents=True, exist_ok=True)
    template = resource_path("submit_task.sh")
    if not paths["submit_script"].exists() and template.is_file():
        shutil.copy2(template, paths["submit_script"])
        paths["submit_script"].chmod(0o755)
    if not openfoam_bashrc:
        project_dir = os.environ.get("WM_PROJECT_DIR", "")
        candidate = Path(project_dir) / "etc" / "bashrc" if project_dir else None
        if candidate and candidate.is_file():
            openfoam_bashrc = str(candidate)
    config = {
        "schema": "openfoam-codex-team/v11",
        "case_dir": str(case_dir.resolve()),
        "case_collection_dir": str(collection_root),
        "primary_run_script": run_script_relative.as_posix(),
        "mesh_validation_script": mesh_script_relative.as_posix(),
        "clean_script": clean_script_relative.as_posix(),
        "runner_editable_scripts": sorted(editable_scripts),
        "machine_communication": "task/events.jsonl",
        "human_history": "task/history.md",
        "human_case_conditions": "task/case_conditions.md",
        "reader_human_report": "task/reader_report.md",
        "reader_evidence": "task/evidence/",
        "simulation_logs": "log/",
        "workflow_logs": "log/workflow/",
        "temporary_files": "temp/",
        "workflow_log_max_files": workflow_log_max_files,
        "workflow_log_max_bytes": workflow_log_max_bytes,
        "solver_evidence_target_steps": solver_evidence_target_steps,
        "solver_evidence_batch_scan_bytes": solver_evidence_batch_scan_bytes,
        "solver_evidence_total_scan_bytes": solver_evidence_total_scan_bytes,
        "solver_evidence_max_seconds": solver_evidence_max_seconds,
        "codex_retry_max_attempts": codex_retry_max_attempts,
        "codex_retry_initial_delay": codex_retry_initial_delay,
        "codex_retry_max_delay": codex_retry_max_delay,
        "codex_retry_max_total_seconds": codex_retry_max_total_seconds,
        "agent_timeout_seconds": agent_timeout_seconds,
        "mineru_enabled": mineru_enabled,
        "reader_document_mode": reader_document_mode,
        "mineru_mcp_url": mineru_mcp_url,
        "mineru_output_dir": output_relative.as_posix(),
        "mineru_retry_max_attempts": mineru_retry_max_attempts,
        "mineru_retry_initial_delay": mineru_retry_initial_delay,
        "mineru_retry_max_delay": mineru_retry_max_delay,
        "mineru_retry_max_total_seconds": mineru_retry_max_total_seconds,
        "mineru_fallback_enabled": mineru_fallback_enabled,
        "mineru_allow_url": mineru_allow_url,
        "mineru_max_file_mb": mineru_max_file_mb,
        "mineru_max_batch_files": mineru_max_batch_files,
        "reconstruct_policy": reconstruct_policy,
        "use_performance_report": use_performance_report,
        "performance_report_dir": str(Path(performance_report_dir).expanduser()) if performance_report_dir else "",
        "run_events": "task/runs.jsonl",
        "state_database": "task/workflow.sqlite3",
        "runs_database": "task/runs.sqlite3",
        "openfoam_bashrc": openfoam_bashrc,
        "solver_library": str(solver_root.resolve()),
        "solver_source": str((solver_root / "src").resolve()),
        "solver_solvers": str((solver_root / "solvers").resolve()),
        "solver_artifacts": str((solver_root / "artifacts").resolve()),
        "solver_registry": str((solver_root / "registry").resolve()),
        "solver_docs": str((solver_root / "docs").resolve()),
        "solver_compile_logs": str((solver_root / "logs").resolve()),
        "solver_compile_allowed": bool(solver_compile_allowed),
        "solver_compile_root": str(solver_root.resolve()),
        "legacy_case_solver_detected": (case_dir / "localSolver").is_dir(),
        "git_remote_upload_allowed": False,
    }
    _atomic_json(paths["config"], config)
    return paths


def load_config(case_dir: Path) -> Dict[str, Any]:
    path = case_paths(case_dir)["config"]
    if not path.is_file():
        raise ValueError(f"Case is not initialized; missing {path}")
    config = json.loads(path.read_text(encoding="utf-8"))
    if config.get("schema") != "openfoam-codex-team/v11":
        raise ValueError(
            "workflow configuration uses an older case-local solver contract; "
            "run initialize again to adopt the shared parent localSolver library"
        )
    collection_root = Path(config.get("case_collection_dir", "")).resolve()
    if case_dir.resolve().parent != collection_root:
        raise ValueError("configured case collection is not the case parent directory")
    solver_library = Path(config.get("solver_library", "")).resolve()
    if solver_library != collection_root / "localSolver" or solver_library.is_symlink():
        raise ValueError("shared solver library must be CASE_COLLECTION_DIR/localSolver")
    config["solver_library"] = str(solver_library)
    config.setdefault("solver_compile_allowed", False)
    config["solver_compile_root"] = str(solver_library)
    editable = list(config.get("runner_editable_scripts", []))
    primary = config.get("primary_run_script")
    if not primary:
        primary = next(
            (item for item in ("run_case.sh", "run.sh", "Allrun") if item in editable),
            editable[0] if editable else "run_case.sh",
        )
    primary = validate_case_script(primary, "primary run script").as_posix()
    mesh_script = validate_case_script(
        config.get("mesh_validation_script", "validate_mesh.sh"),
        "mesh validation script",
    ).as_posix()
    clean_script = validate_case_script(
        config.get("clean_script", "clean_case.sh"), "clean script"
    ).as_posix()
    if len({primary, mesh_script, clean_script}) != 3:
        raise ValueError("run, mesh validation, and clean scripts must be different")
    config["primary_run_script"] = primary
    config["mesh_validation_script"] = mesh_script
    config["clean_script"] = clean_script
    config.setdefault("reader_human_report", "task/reader_report.md")
    config.setdefault("reader_evidence", "task/evidence/")
    config.setdefault("workflow_logs", "log/workflow/")
    config.setdefault("workflow_log_max_files", 120)
    config.setdefault("workflow_log_max_bytes", 1073741824)
    config.setdefault("solver_evidence_target_steps", 200)
    config.setdefault("solver_evidence_batch_scan_bytes", 268435456)
    config.setdefault("solver_evidence_total_scan_bytes", 17179869184)
    config.setdefault("solver_evidence_max_seconds", 900)
    config.setdefault("codex_retry_max_attempts", 3)
    config.setdefault("codex_retry_initial_delay", 15)
    config.setdefault("codex_retry_max_delay", 60)
    config.setdefault("codex_retry_max_total_seconds", 180)
    config.setdefault("agent_timeout_seconds", 1800)
    config.setdefault("mineru_enabled", True)
    config.setdefault("reader_document_mode", "preprocess")
    if config["reader_document_mode"] not in {"preprocess", "preparsed"}:
        raise ValueError("reader document mode must be preprocess or preparsed")
    config.setdefault("mineru_mcp_url", "http://127.0.0.1:8001/mcp")
    config.setdefault("mineru_output_dir", "papers/mineru_output")
    config.setdefault("mineru_retry_max_attempts", 3)
    config.setdefault("mineru_retry_initial_delay", 5)
    config.setdefault("mineru_retry_max_delay", 30)
    config.setdefault("mineru_retry_max_total_seconds", 90)
    config.setdefault("mineru_fallback_enabled", True)
    config.setdefault("mineru_allow_url", False)
    config.setdefault("mineru_max_file_mb", 512)
    config.setdefault("mineru_max_batch_files", 20)
    config.setdefault("reconstruct_policy", "latest")
    if config["reconstruct_policy"] not in {"latest", "all", "none"}:
        raise ValueError("reconstruct policy must be one of: latest, all, none")
    output_relative = validate_case_relative(config["mineru_output_dir"], "MinerU output directory")
    if output_relative.parts[0] in PROTECTED_CASE_DIRECTORIES:
        raise ValueError("MinerU output directory must not overlap protected directories")
    config["mineru_output_dir"] = output_relative.as_posix()
    config["runner_editable_scripts"] = sorted(
        set(editable + [primary]) - {mesh_script, clean_script}
    )
    return config


def reader_materials_manifest(
    case_dir: Path,
    reader_directories: Iterable[str],
    previous: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Build a content-addressed manifest for the authorized reader directories."""
    case_dir = case_dir.resolve()
    config = load_config(case_dir)
    generated_root = (case_dir / config["mineru_output_dir"]).resolve()
    directories = sorted(set(reader_directories))
    files: List[Dict[str, Any]] = []
    digest = hashlib.sha256()
    previous_files = {
        item.get("path"): item
        for item in (previous or {}).get("files", [])
        if isinstance(item, dict) and item.get("path")
    }
    for directory in directories:
        root = case_dir / directory
        for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
            if not path.is_file():
                continue
            if config["reader_document_mode"] != "preparsed" and (path == generated_root or generated_root in path.parents):
                continue
            relative = path.relative_to(case_dir).as_posix()
            stat = path.stat()
            size = stat.st_size
            mtime_ns = stat.st_mtime_ns
            old = previous_files.get(relative, {})
            if (
                old.get("size") == size
                and old.get("mtime_ns") == mtime_ns
                and isinstance(old.get("sha256"), str)
            ):
                checksum = old["sha256"]
            else:
                file_digest = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        file_digest.update(chunk)
                checksum = file_digest.hexdigest()
            files.append(
                {
                    "path": relative,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "sha256": checksum,
                }
            )
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(str(size).encode("ascii"))
            digest.update(b"\0")
            digest.update(checksum.encode("ascii"))
            digest.update(b"\n")
    return {
        "schema": "openfoam-reader-materials/v1",
        "directories": directories,
        "digest": digest.hexdigest(),
        "files": files,
    }


def load_reader_materials_manifest(case_dir: Path) -> Dict[str, Any] | None:
    path = case_paths(case_dir)["reader_materials"]
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if value.get("schema") == "openfoam-reader-materials/v1" else None


def save_reader_materials_manifest(case_dir: Path, value: Dict[str, Any]) -> None:
    _atomic_json(case_paths(case_dir)["reader_materials"], value)


def append_event(case_dir: Path, event: Dict[str, Any]) -> Dict[str, Any]:
    record = {
        "schema": "openfoam-agent-event/v1",
        "event_id": str(uuid.uuid4()),
        "timestamp": now_iso(),
        **event,
    }
    path = case_paths(case_dir)["events"]
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.write(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        stream.flush()
        os.fsync(stream.fileno())
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    return record


def _markdown_single_line(value: Any) -> str:
    return " ".join(str(value).splitlines()).strip()


def _markdown_text(value: Any) -> str:
    text = html.escape(_markdown_single_line(value), quote=False)
    return re.sub(r"([\\`*_\[\]~])", r"\\\1", text)


def _markdown_code(value: Any) -> str:
    text = _markdown_single_line(value)
    longest = max((len(item) for item in re.findall(r"`+", text)), default=0)
    fence = "`" * max(1, longest + 1)
    return f"{fence} {text} {fence}"


def _markdown_list_value(value: Any, technical: bool = False) -> str:
    raw = str(value)
    if technical or "\n" in raw or "\r" in raw:
        return _markdown_code(raw)
    return _markdown_text(raw)


def _markdown_prose(value: Any) -> str:
    # Preserve paragraphs and lists, but prevent narrative content creating headings.
    return "\n".join(
        re.sub(r"^(\s*)([#>])", r"\1\\\2", _markdown_text(line))
        for line in str(value).splitlines()
    )


def append_history(
    case_dir: Path, agent: str, result: Dict[str, Any], *, destination: str = ""
) -> None:
    summary = _markdown_text(result["summary"]) or "无摘要"
    roles = {
        "writer": "算例配置负责人（writer）", "coder": "求解器开发负责人（coder）",
        "runner": "计算执行负责人（runner）", "analyzer": "结果分析负责人（analyzer）",
        "reader": "资料核查负责人（reader）", "watcher": "运行监控程序（watcher）",
        "orchestrator": "工作流调度程序", "human": "人类", "maintenance": "项目维护负责人（maintenance）",
    }
    target = roles.get(destination, destination) if destination else "本条未指定交接对象"
    request = str(result.get("specific_request") or result.get("next_request") or "").strip()
    actions = result.get("pending_actions") or []
    legacy_request = str(result.get("next_request") or "").strip()
    needs_human = destination == "human" and result.get("status") in {
        "blocked", "issue", "compile_authorization_required", "insufficient"
    }
    body = ["", "**当前进度**", "", _markdown_prose(result["summary"]),
            "", "**具体需求**", "",
            _markdown_prose(request) if request else "本条未提出新增需求；本轮结果和依据见详情。",
            "", "**交接对象**", "", f"交接对象：{_markdown_text(target)}。",
            "", "**待办内容**", ""]
    if actions:
        body.extend(f"{i}. " + _markdown_prose(value).replace("\n", "\n   ")
                    for i, value in enumerate(actions, 1))
    elif legacy_request:
        body.append(_markdown_prose(legacy_request))
    elif needs_human:
        body.append("本条未给出可执行的人类操作要求；不能据此要求人类改参数、改记录或重复授权。具体故障见详情。")
    else:
        body.append("本轮没有新增待办，结果供查阅。")
    if destination == "maintenance":
        body += ["", "人类待办：无；项目维护负责人将执行修复及验证，随后继续保留的原任务。"]
    elif destination != "human" and destination:
        body += ["", f"人类待办：无；由 {_markdown_text(target)} 执行上述事项。"]
    elif destination == "human" and not needs_human:
        body += ["", "人类待办：无必需操作，结果供查阅。"]
    body += ["", "**详情**", ""]
    details = result.get("details") or []
    if details:
        body.append("说明：\n")
        body.extend("- " + _markdown_prose(value).replace("\n", "\n  ") for value in details)
    else:
        body.append("本条没有提供额外说明。")
    delivery = result.get("stage_delivery") or {}
    if delivery:
        body += ["", "**阶段交付**", ""]
        for key, label in (("question", "核查问题"), ("criterion", "判据"),
                           ("metric", "实测结果"), ("next_action", "下一步")):
            if delivery.get(key):
                value = _markdown_prose(delivery[key]).replace("\n", "\n  ")
                body.append(f"- **{label}**　{value}")
        decision = {"advance": "按阶段推进或交付", "repair": "修正后复核", "block": "暂缓"}.get(delivery.get("decision"))
        if decision:
            body.append(f"- **处理结论**　{decision}")
        if delivery.get("evidence"):
            body += ["", "**阶段证据**", ""]
            body.extend(f"- {_markdown_code(path)}" for path in delivery["evidence"])
    # Preserve the complete handoff, including older responses with no action list.
    if legacy_request and (actions or legacy_request != request):
        body += ["", "完整后续要求：", "", _markdown_prose(legacy_request)]

    def evidence_list(key: str, label: str) -> None:
        values = result.get(key) or []
        if not values:
            return
        body.extend(["", f"证据-{label}（{len(values)} 项）：", ""])
        body.extend(f"- {_markdown_list_value(value, technical=True)}" for value in values)

    evidence_list("files_changed", "文件")
    evidence_list("commands", "命令")
    evidence_list("log_files", "日志")
    for key, label in (("request_or_discovery", "本轮需求与发现"),
                       ("data_or_evidence", "数据与证据"), ("source_analysis", "来源核验")):
        if result.get(key):
            body += ["", label + "：", ""]
            body.extend("- " + _markdown_prose(value).replace("\n", "\n  ") for value in result[key])
    if result.get("solver_manifest"):
        body += ["", "构建产物清单（字段名保留原文，便于核对）：", ""]
        for key, value in result['solver_manifest'].items():
            body.append(f"- {_markdown_code(key)}：{_markdown_list_value(value, technical=True)}")
    if result.get("run_command"):
        body.extend(["", f"后台运行命令：{_markdown_code(result['run_command'])}"])
    if result.get("run_purpose") and (result.get("run_command") or result.get("status") in {"ready_for_run", "launch_requested"}):
        purpose = {"diagnostic": "有界诊断验证", "production": "生产计算"}.get(result['run_purpose'], result['run_purpose'])
        body.append(f"运行用途字段：{_markdown_text(purpose)}；该字段不代表生产验收通过。")
    if result.get("timeout_seconds"):
        body.append(f"运行超时：{result['timeout_seconds']} 秒")
    path = case_paths(case_dir)["history"]
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            f"## {stamp} {_markdown_single_line(agent)}",
            f"### {summary}",
            f"### 状态：({_markdown_single_line(result['status'])})",
            *body,
        ]
        stream.write("\n".join(lines) + "\n\n")
        stream.flush()
        os.fsync(stream.fileno())
        write_current_status(case_dir, agent, result, destination=destination)
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def write_current_status(case_dir: Path, agent: str, result: Dict[str, Any], *, destination: str) -> None:
    """Replace the small human view; history/events retain the complete record."""
    blocked_at_handoff = destination == "human" and result.get("status") in {
        "blocked", "issue", "compile_authorization_required", "insufficient"
    }
    request = str(result.get("next_request") or "").strip()
    if blocked_at_handoff:
        responsibility = "等待人类决定" if request else "工作流已暂停交接"
    else:
        responsibility = "项目维护负责人（自动执行）" if destination == "maintenance" else destination or agent
    lines = ["# 当前任务", "", f"更新时间：{now_iso()}",
             f"当前结论：{_markdown_prose(result.get('summary', '无摘要'))}",
             f"执行责任：{responsibility}", ""]
    if blocked_at_handoff:
        lines += ["## 人类待办", "", _markdown_prose(request) if request else "本条未提出需人类处理的事项。"]
        details = result.get("details") or []
        if details:
            lines += ["", "## 问题详情", ""]
            lines.extend(f"- {_markdown_prose(_markdown_single_line(item))}" for item in details[:3])
    else:
        lines += ["人类待办：无。", "", "## 下一步工作", "",
                  _markdown_prose(request)
                  if request else "本轮已结束，结果供查阅。"]
    if destination == "maintenance":
        lines += ["", "项目维护负责人将执行修复与验证，然后按原交接顺序继续未完成工作。"]
    lines += ["", "完整记录：[历史](history.md)；技术证据：[机器事件](events.jsonl)。", ""]
    path = case_paths(case_dir)["history"].with_name("current_status.md")
    temporary = path.with_suffix(".md.tmp")
    temporary.write_text("\n".join(lines), encoding="utf-8")
    temporary.replace(path)


def render_reader_report(result: Dict[str, Any], evidence_file: str) -> str:
    """Render a human handoff without changing the machine evidence or its meaning."""
    status = result["status"]
    label = {"acknowledged": "请求已确认", "evidence_ready": "资料核对通过", "insufficient": "资料不足", "blocked": "暂不能继续"}.get(status, status)
    if status == "acknowledged":
        return "\n".join([
            f"### {_markdown_text(result['summary']) or '请求已确认'}", "",
            "**处理结果：请求已确认（acknowledged）**", "",
            _markdown_prose(result.get("next_request") or "无需人类操作；本轮确认已完成。"), "",
            *("- " + _markdown_prose(item).replace("\n", "\n  ")
              for item in result.get("request_or_discovery", []) + result.get("details", [])),
            "", "本次未交付文献证据，不用于建模或参数验证。", "",
            f"机器记录：{_markdown_code(evidence_file)}", "",
        ])
    lines = [
        f"### {_markdown_text(result['summary']) or '无摘要'}",
        "", f"**处理结果：{label}（{status}）**", "",
        "#### 下一步要求", "",
        "\n\n".join(_markdown_text(line) for line in str(result.get("next_request", "")).splitlines() if line.strip())
        or "未提供下一步要求；请结合下列证据确认后续处理。",
        "", "#### 本次需求与发现", "", "需求/发现：", "",
        *(f"- {_markdown_list_value(item)}" for item in result["request_or_discovery"]),
        "", "#### 逐项证据与来源", "",
    ]
    data = result["data_or_evidence"]
    sources = result["source_analysis"]
    for index in range(max(len(data), len(sources))):
        lines.extend([
            f"##### {index + 1}. 数据/证据：", "",
            _markdown_text(data[index]) if index < len(data) else "此项未提供数据。",
            "", "文档位置/分析：", "",
            _markdown_text(sources[index]) if index < len(sources) else "此项未提供来源，不能作为已核实证据。",
            "",
        ])
    if result.get("details"):
        lines.extend(["#### 补充说明", "", *(f"- {_markdown_list_value(item)}" for item in result["details"]), ""])
    lines.extend([f"机器证据包：{_markdown_code(evidence_file)}", ""])
    return "\n".join(lines)


def append_reader_evidence(
    case_dir: Path,
    task_id: str,
    requester: str,
    result: Dict[str, Any],
) -> str:
    evidence_id = str(uuid.uuid4())
    timestamp = now_iso()
    relative = f"task/evidence/{evidence_id}.json"
    record = {
        "schema": "openfoam-reader-evidence/v1",
        "evidence_id": evidence_id,
        "timestamp": timestamp,
        "task_id": task_id,
        "requester": requester,
        "status": result["status"],
        "summary": result["summary"],
        "next_request": result.get("next_request", ""),
        "details": result.get("details", []),
        "request_or_discovery": result["request_or_discovery"],
        "data_or_evidence": result["data_or_evidence"],
        "source_analysis": result["source_analysis"],
    }
    case_paths(case_dir)["evidence"].mkdir(parents=True, exist_ok=True)
    _atomic_json(case_dir / relative, record)
    report = case_paths(case_dir)["reader_report"]
    with report.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stamp = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
        stream.write(f"## {stamp} reader\n" + render_reader_report(result, relative) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    return relative


def read_events(case_dir: Path, task_id: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for line in case_paths(case_dir)["events"].read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("task_id") == task_id:
            records.append(item)
    return records


def validate_case_relative(value: str, label: str) -> Path:
    candidate = Path(value)
    if not value or candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"{label} must be a non-empty case-relative path: {value}")
    return candidate


def validate_case_script(value: str, label: str) -> Path:
    candidate = validate_case_relative(value, label)
    if candidate.parts[0] in PROTECTED_CASE_DIRECTORIES:
        raise ValueError(f"{label} must be outside protected case directories")
    return candidate


def validate_reader_directories(case_dir: Path, values: Iterable[str]) -> List[str]:
    case_root = case_dir.resolve()
    config = load_config(case_dir)
    generated_root = (case_root / config["mineru_output_dir"]).resolve()
    forbidden = {"task", "log", ".git", "localSolver"}
    validated: List[str] = []
    for value in values:
        relative = validate_case_relative(value, "reader directory")
        if relative == Path(".") or not relative.parts:
            raise ValueError("reader directory must not be the case root")
        if relative.parts[0] in forbidden:
            raise ValueError(f"reader directory overlaps protected data: {value}")
        candidate = case_dir / relative
        if not candidate.is_dir() or candidate.is_symlink():
            raise ValueError(f"reader directory must be a real directory: {value}")
        resolved = candidate.resolve()
        if case_root not in resolved.parents:
            raise ValueError(f"reader directory resolves outside the case: {value}")
        if config["reader_document_mode"] != "preparsed" and (resolved == generated_root or generated_root in resolved.parents):
            raise ValueError(f"reader directory must not include MinerU generated output: {value}")
        for root, directories, files in os.walk(candidate, followlinks=False):
            for name in [*directories, *files]:
                if (Path(root) / name).is_symlink():
                    raise ValueError(
                        f"reader directory must not contain symlinks: {value}"
                    )
        validated.append(relative.as_posix())
    return sorted(set(validated))


def _atomic_json(path: Path, value: Dict[str, Any]) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temp.replace(path)
