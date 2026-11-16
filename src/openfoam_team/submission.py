from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from .agent_status import read_agent_status, write_agent_status
from .lifecycle import is_workflow_suspended
from .log_policy import prune_workflow_logs, workflow_log_dir
from .storage import (
    append_event,
    append_history,
    case_paths,
    load_config,
    now_iso,
    validate_reader_directories,
)
from .workflow import append_request_event, empty_result, resolve_entry_agent, submit


def queue_submission(
    case_dir: Path,
    request: str,
    schema_path: Path,
    max_cycles: int,
    model: Optional[str],
    run_timeout: Optional[int],
    compile_allowed: bool,
    reader_directories: Optional[list[str]] = None,
    is_adjustment: bool = False,
    entry_agent: str = "auto",
    coder_mode: str = "auto",
    solver_artifact_id: str = "",
    allow_active_run: bool = False,
) -> Dict[str, Any]:
    case_dir = case_dir.resolve()
    if not case_dir.is_dir():
        raise ValueError(f"Case directory does not exist: {case_dir}")
    config = load_config(case_dir)
    if is_workflow_suspended(case_dir):
        raise RuntimeError(
            "该算例工作流已暂停；先执行 ./resume_workflow.sh，再重新提交任务。"
        )
    if not schema_path.is_file():
        raise ValueError(f"Agent output schema does not exist: {schema_path}")
    if not request.strip():
        raise ValueError("Submission request must not be empty")
    reader_directories = validate_reader_directories(case_dir, reader_directories or [])
    requested_entry_agent = entry_agent
    entry_agent, reader_initial_call, reader_trigger = resolve_entry_agent(
        case_dir,
        request,
        reader_directories,
        is_adjustment,
        requested_entry_agent,
    )
    continuation_context = {}
    if reader_trigger == "unfinished_workflow_handoff":
        from .maintenance import load_continuation_context
        continuation_context = load_continuation_context(case_dir)
    if coder_mode not in {"auto", "always", "disabled"}:
        raise ValueError("coder mode must be auto, always, or disabled")
    if entry_agent == "coder" and coder_mode == "disabled":
        raise ValueError("entry agent coder conflicts with coder mode disabled")
    if reader_trigger != "unfinished_workflow_handoff" and not reader_initial_call and entry_agent == "writer" and (
        coder_mode == "always" or solver_artifact_id
    ):
        entry_agent = "coder"
    paths = case_paths(case_dir)
    paths["runtime"].mkdir(parents=True, exist_ok=True)
    paths["log"].mkdir(parents=True, exist_ok=True)
    auxiliary_logs = workflow_log_dir(case_dir)
    prune_workflow_logs(
        case_dir,
        max_files=int(config.get("workflow_log_max_files", 120)),
        max_bytes=int(config.get("workflow_log_max_bytes", 1073741824)),
    )
    lock_path = paths["runtime"] / "submission.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "该算例已有 agent 提交工作流正在运行；请用 openfoam-team submissions "
                "或 ./agent_status.sh 查看进度。"
            ) from exc

        task_id = str(uuid.uuid4())
        job_path = paths["runtime"] / f"submission-{task_id}.json"
        log_path = auxiliary_logs / f"submission-{task_id}.log"
        job = {
            "schema": "openfoam-team-submission/v1",
            "task_id": task_id,
            "case_dir": str(case_dir.resolve()),
            "request": request,
            "schema_path": str(schema_path.resolve()),
            "max_cycles": max_cycles,
            "model": model,
            "run_timeout": run_timeout,
            "compile_allowed": compile_allowed,
            "reader_directories": reader_directories,
            "is_adjustment": is_adjustment,
            "reader_initial_call": reader_initial_call,
            "reader_trigger": reader_trigger,
            "continuation_context": continuation_context,
            "requested_entry_agent": requested_entry_agent,
            "entry_agent": entry_agent,
            "coder_mode": coder_mode,
            "solver_artifact_id": solver_artifact_id,
            "allow_active_run": allow_active_run,
            "status": "queued",
            "worker_pid": None,
            "created_at": now_iso(),
            "started_at": None,
            "ended_at": None,
            "error": "",
            "log_path": str(log_path.relative_to(case_dir)),
        }
        _write_job(job_path, job)
        append_request_event(
            case_dir,
            task_id,
            request,
            reader_directories,
            reader_initial_call,
            reader_trigger,
            entry_agent,
        )
        write_agent_status(
            case_dir,
            task_id=task_id,
            phase="queued",
            previous_agent="human",
            next_agent=entry_agent,
            waiting_for="后台 submission worker 启动",
            summary="任务已持久化，当前终端可以继续使用。",
        )
        try:
            with log_path.open("a", encoding="utf-8") as stream:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "openfoam_team.submission",
                        "--job",
                        str(job_path),
                        "--lock-fd",
                        str(lock_fd),
                    ],
                    cwd=case_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                    pass_fds=(lock_fd,),
                )
        except OSError as exc:
            _record_failure(case_dir, job_path, job, f"无法启动提交 worker：{exc}")
            raise
        return {
            "task_id": task_id,
            "status": "queued",
            "worker_pid": process.pid,
            "log_path": job["log_path"],
            "message": "任务已持久化并交给后台 worker，当前终端可以继续使用。",
        }
    finally:
        os.close(lock_fd)


def list_submissions(case_dir: Path) -> list[Dict[str, Any]]:
    runtime = case_paths(case_dir)["runtime"]
    values = []
    for path in runtime.glob("submission-*.json") if runtime.is_dir() else []:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        value.pop("request", None)
        value.pop("schema_path", None)
        values.append(value)
    return sorted(values, key=lambda item: item.get("created_at", ""), reverse=True)


def recover_stale_submissions(case_dir: Path) -> list[str]:
    """Finalize queued/running submissions whose worker process has exited."""
    case_dir = case_dir.resolve()
    runtime = case_paths(case_dir)["runtime"]
    if not runtime.is_dir():
        return []
    lock_fd = os.open(runtime / "submission.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        return _recover_stale_submissions_locked(case_dir)
    finally:
        os.close(lock_fd)


def _recover_stale_submissions_locked(case_dir: Path) -> list[str]:
    recovered: list[str] = []
    for path in case_paths(case_dir)["runtime"].glob("submission-*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("status") not in {"queued", "running"}:
            continue
        pid = job.get("worker_pid")
        if pid and _process_exists(pid):
            continue
        reason = "后台 submission worker 已退出，未返回结构化结果。"
        job.update(status="failed", ended_at=now_iso(), error=reason)
        _write_job(path, job)
        recovered.append(str(job.get("task_id", path.stem)))
        append_event(
            case_dir,
            {
                "task_id": job.get("task_id", ""),
                "run_id": "",
                "from": "orchestrator",
                "to": "human",
                "kind": "submission_stale_worker",
                "status": "failed",
                "summary": reason,
                "details": [],
                "files_changed": [],
                "commands": [],
                "log_files": [job.get("log_path", "")],
                "next_request": "检查提交日志后重新提交任务。",
                "run_command": "",
                "timeout_seconds": 0,
                "request_or_discovery": [],
                "source_analysis": [],
            },
        )
        append_history(
            case_dir,
            "orchestrator",
            {
                "status": "failed",
                "summary": reason,
                "next_request": "检查提交日志后重新提交任务。",
            },
            destination="human",
        )
        current = read_agent_status(case_dir)
        if current.get("task_id") == job.get("task_id"):
            write_agent_status(
                case_dir,
                task_id=job.get("task_id", ""),
                phase="failed",
                current_agent="",
                previous_agent=current.get("current_agent", "orchestrator"),
                next_agent="human",
                waiting_for="人类检查提交日志",
                summary=reason,
            )
    return recovered


def _process_exists(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def run_job(job_path: Path, lock_fd: int) -> int:
    os.fstat(lock_fd)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    case_dir = Path(job["case_dir"]).resolve()
    job.update(status="running", worker_pid=os.getpid(), started_at=now_iso())
    _write_job(job_path, job)
    write_agent_status(
        case_dir,
        task_id=job["task_id"],
        phase="routing",
        previous_agent="human",
        next_agent=job.get("entry_agent", "writer"),
        waiting_for="进入首个 Agent 节点",
        summary="后台 submission worker 已启动。",
        worker_pid=os.getpid(),
    )
    try:
        result = submit(
            case_dir,
            job["request"],
            Path(job["schema_path"]),
            max_cycles=job["max_cycles"],
            model=job["model"],
            run_timeout=job["run_timeout"],
            compile_allowed=job["compile_allowed"],
            task_id=job["task_id"],
            record_request=False,
            reader_directories=job.get("reader_directories", []),
            is_adjustment=job.get("is_adjustment", False),
            reader_initial_call=job.get("reader_initial_call"),
            reader_trigger=job.get("reader_trigger", ""),
            entry_agent=job.get("entry_agent", "writer"),
            continuation_context=job.get("continuation_context"),
            coder_mode=job.get("coder_mode", "auto"),
            solver_artifact_id=job.get("solver_artifact_id", ""),
            allow_active_run=job.get("allow_active_run", False),
        )
        job.update(
            status="scheduling_paused" if result.get("last_status") == "scheduling_paused" else "completed",
            ended_at=now_iso(),
            last_agent=result.get("last_agent", ""),
            last_status=result.get("last_status", ""),
            result_summary=result.get("result_summary", ""),
        )
        _write_job(job_path, job)
        return 0
    except Exception as exc:
        traceback.print_exc()
        _record_failure(case_dir, job_path, job, str(exc))
        return 1


def _record_failure(
    case_dir: Path, job_path: Path, job: Dict[str, Any], error: str
) -> None:
    job.update(status="failed", ended_at=now_iso(), error=error)
    _write_job(job_path, job)
    write_agent_status(
        case_dir,
        task_id=job["task_id"],
        phase="failed",
        previous_agent="orchestrator",
        next_agent="human",
        waiting_for="人类检查提交日志",
        summary=f"后台 submission worker 失败：{error}",
    )
    result = empty_result("blocked", f"后台提交 worker 失败：{error}")
    result["log_files"] = [job["log_path"]]
    result["next_request"] = "检查提交日志、Codex CLI 认证和本机环境后重新提交。"
    append_event(
        case_dir,
        {
            "task_id": job["task_id"],
            "run_id": "",
            "from": "orchestrator",
            "to": "human",
            "kind": "submission_error",
            **result,
        },
    )
    append_history(case_dir, "orchestrator", result, destination="human")


def _write_job(path: Path, value: Dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True, type=Path)
    parser.add_argument("--lock-fd", required=True, type=int)
    args = parser.parse_args(argv)
    return run_job(args.job.resolve(), args.lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
