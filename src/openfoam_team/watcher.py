from __future__ import annotations

import json
import fcntl
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .run_store import (
    ACTIVE_STATES,
    RunStore,
    process_start_ticks,
    same_pid,
    same_process,
)
from .stage_index import write_stage_index
from .process_control import terminate_process_group
from .validation import case_manifest, check_preflight
from .storage import case_paths, load_config, now_iso


def validate_run_command(command: str, required_script: str = "") -> str:
    value = command.strip()
    if not value:
        raise ValueError("runner returned an empty run_command")
    if any(character in value for character in ("\x00", "\n", "\r")):
        raise ValueError("run_command must be a single shell line")
    if required_script:
        try:
            tokens = shlex.split(value)
        except ValueError as exc:
            raise ValueError(f"run_command has invalid shell quoting: {exc}") from exc
        script = required_script.removeprefix("./")
        direct = len(tokens) == 1 and tokens[0].startswith("./") and (
            tokens[0].removeprefix("./") == script
        )
        via_bash = (
            len(tokens) == 2
            and tokens[0] in {"bash", "/bin/bash"}
            and tokens[1].removeprefix("./") == script
        )
        if not (direct or via_bash):
            raise ValueError(
                "run_command must launch only the configured primary script: "
                f"bash {required_script}"
            )
        return shlex.join(["/bin/bash", "./" + script])
    return value


def input_manifest(case_dir: Path) -> Dict[str, str]:
    return case_manifest(case_dir)


def queue_and_spawn(
    case_dir: Path,
    task_id: str,
    request: str,
    command: str,
    timeout_seconds: int,
    max_cycles: int,
    cycle: int,
    model: Optional[str],
    compile_allowed: bool,
    solver_library: str,
    primary_run_script: str = "",
    task_policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if (task_policy or {}).get("run_purpose", "production") not in {"production", "diagnostic"}:
        raise ValueError("invalid reviewed run purpose")
    command = validate_run_command(command, primary_run_script or load_config(case_dir)["primary_run_script"])
    failures = check_preflight(case_dir, (task_policy or {}).get("solver_artifact_id", ""))
    if failures:
        raise ValueError(" ".join(failures))
    store = RunStore(case_dir)
    from .stages import check_stage_run, check_request_restrictions, stage_scope
    check_request_restrictions(case_dir, request, (task_policy or {}).get("run_purpose", "production"))
    check_stage_run(case_dir, (task_policy or {}).get("stage_contract", {}),
                    (task_policy or {}).get("run_purpose", "production"), timeout_seconds, store.list())
    if (task_policy or {}).get("stage_contract"):
        task_policy = {**task_policy, "stage_scope": stage_scope(case_dir, task_policy["stage_contract"])}
    run = store.create(
        task_id,
        request,
        command,
        timeout_seconds,
        max_cycles,
        cycle,
        model,
        compile_allowed,
        solver_library,
        task_policy=task_policy,
        input_manifest=input_manifest(case_dir),
    )
    try:
        spawn_watcher(case_dir, run["run_id"])
    except OSError as exc:
        store.update(
            run["run_id"],
            status="interrupted",
            ended_at=now_iso(),
            termination_reason=f"无法启动 watcher：{exc}",
        )
        raise
    return run


def spawn_watcher(case_dir: Path, run_id: str) -> int:
    from .lifecycle import is_workflow_suspended

    if is_workflow_suspended(case_dir):
        raise RuntimeError("Workflow is suspended; watcher was not started")
    runtime = case_paths(case_dir)["runtime"]
    runtime.mkdir(parents=True, exist_ok=True)
    watcher_dir = case_paths(case_dir)["workflow_log"]
    watcher_dir.mkdir(parents=True, exist_ok=True)
    watcher_log = watcher_dir / f"watcher-{run_id}.log"
    with watcher_log.open("a", encoding="utf-8") as stream:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "openfoam_team.watch_worker",
                "--case",
                str(case_dir.resolve()),
                "--run-id",
                run_id,
            ],
            cwd=case_dir,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return process.pid


def monitor_run(
    case_dir: Path,
    run_id: str,
    poll_seconds: float = 5.0,
    invoke_handler: bool = True,
) -> Dict[str, Any]:
    # Held across start, monitoring and terminal handling. Duplicate recovery
    # workers leave without touching the owner's PID or run status.
    store = RunStore(case_dir)
    store.get(run_id)  # Validate ID before constructing a lock filename.
    lock_path = case_paths(case_dir)["runtime"] / f"watch-{uuid_safe(run_id)}.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return store.get(run_id)
        return _monitor_owned(case_dir, run_id, poll_seconds, invoke_handler)


def uuid_safe(run_id: str) -> str:
    import uuid
    return str(uuid.UUID(run_id))


def _monitor_owned(
    case_dir: Path, run_id: str, poll_seconds: float, invoke_handler: bool,
) -> Dict[str, Any]:
    store = RunStore(case_dir)
    run = store.get(run_id)
    store.update(
        run_id,
        watcher_pid=os.getpid(),
        watcher_start_ticks=process_start_ticks(os.getpid()),
    )
    child: Optional[subprocess.Popen[Any]] = None
    if run["status"] == "stop_requested" and not run.get("pid"):
        store.update(run_id, status="stopped", ended_at=now_iso(), termination_reason="用户在启动前停止。")
        return _handle(case_dir, run_id, invoke_handler)
    if run["status"] == "queued":
        try:
            child = _start_child(case_dir, store, run)
        except (OSError, ValueError, RuntimeError) as exc:
            status = "stopped" if store.get(run_id)["status"] == "stop_requested" else "failed"
            store.update(run_id, status=status, ended_at=now_iso(),
                         termination_reason=f"启动前检查或启动失败：{exc}")
            return _handle(case_dir, run_id, invoke_handler)
        run = store.get(run_id)
    elif run["status"] not in ACTIVE_STATES:
        return _handle(case_dir, run_id, invoke_handler)

    if child is None and not same_process(
        case_dir, run.get("pid"), run.get("process_start_ticks")
    ):
        store.update(
            run_id,
            status="interrupted",
            ended_at=now_iso(),
            termination_reason="监控恢复时未找到匹配的计算进程。",
        )
        return _handle(case_dir, run_id, invoke_handler)

    while True:
        run = store.get(run_id)
        if run["status"] == "stop_requested":
            terminate_process_group(run, grace_seconds=10, child=child)
            exit_code = child.wait() if child is not None else None
            store.update(
                run_id,
                status="stopped",
                ended_at=now_iso(),
                exit_code=exit_code,
                termination_reason="用户请求停止。",
            )
            break
        from .stages import stage_stop_reason
        reason = stage_stop_reason(case_dir, run)
        if reason:
            terminate_process_group(run, grace_seconds=10, child=child)
            exit_code = child.wait() if child is not None else None
            store.update(run_id, status="failed", ended_at=now_iso(), exit_code=exit_code,
                         termination_reason=reason)
            break
        if (
            run["timeout_seconds"] > 0
            and _elapsed_seconds(run) >= run["timeout_seconds"]
        ):
            terminate_process_group(run, grace_seconds=10, child=child)
            exit_code = child.wait() if child is not None else None
            store.update(
                run_id,
                status="timed_out",
                ended_at=now_iso(),
                exit_code=exit_code,
                termination_reason=f"超过 {run['timeout_seconds']} 秒运行时限。",
            )
            break
        if child is not None:
            exit_code = child.poll()
            if exit_code is not None:
                status = "completed" if exit_code == 0 else "failed"
                store.update(
                    run_id,
                    status=status,
                    ended_at=now_iso(),
                    exit_code=exit_code,
                    termination_reason=(
                        "计算命令正常退出。"
                        if exit_code == 0
                        else f"计算命令以非零退出码 {exit_code} 结束。"
                    ),
                )
                break
        elif not same_process(case_dir, run.get("pid"), run.get("process_start_ticks")):
            store.update(
                run_id,
                status="interrupted",
                ended_at=now_iso(),
                termination_reason="恢复监控的进程已结束，无法取得可靠退出码。",
            )
            break
        store.update(run_id, heartbeat_at=now_iso())
        time.sleep(poll_seconds)
    _write_managed_stage_index(case_dir, run_id)
    return _handle(case_dir, run_id, invoke_handler)


def request_stop(case_dir: Path, run_id: str) -> Dict[str, Any]:
    store = RunStore(case_dir)
    run = store.get(run_id)
    if run["status"] not in ACTIVE_STATES:
        return run
    store.update(run_id, status="stop_requested")
    if run["status"] == "running" and not same_process(
        case_dir, run.get("pid"), run.get("process_start_ticks")
    ):
        store.update(
            run_id,
            status="interrupted",
            ended_at=now_iso(),
            termination_reason="停止时未找到匹配的计算进程。",
        )
    return store.get(run_id)


def recover_active(case_dir: Path) -> Dict[str, int]:
    from .lifecycle import is_workflow_suspended
    from .submission import recover_stale_submissions

    if is_workflow_suspended(case_dir):
        return {"recovered": 0, "interrupted": 0, "suspended": 1}
    recover_stale_submissions(case_dir)
    store = RunStore(case_dir)
    recovered = 0
    interrupted = 0
    runs = store.list()
    for run in runs:
        watcher_alive = same_process(
            case_dir, run.get("watcher_pid"), run.get("watcher_start_ticks")
        )
        watcher_fresh = (
            _timestamp_age(run.get("heartbeat_at") or run["created_at"]) < 120
        )
        if run["status"] in ACTIVE_STATES and watcher_alive and watcher_fresh:
            continue
        if run["status"] in ACTIVE_STATES and watcher_alive and not watcher_fresh:
            try:
                os.kill(run["watcher_pid"], signal.SIGTERM)
                store.append_event(
                    run["run_id"],
                    "stale_watcher_replaced",
                    {"watcher_pid": run["watcher_pid"]},
                )
            except ProcessLookupError:
                pass
        if run["status"] == "queued" or (
            run["status"] in ACTIVE_STATES
            and same_process(case_dir, run.get("pid"), run.get("process_start_ticks"))
        ):
            spawn_watcher(case_dir, run["run_id"])
            recovered += 1
        elif run["status"] in ACTIVE_STATES:
            store.update(
                run["run_id"],
                status="interrupted",
                ended_at=now_iso(),
                termination_reason="恢复扫描未找到匹配的计算进程。",
            )
            spawn_watcher(case_dir, run["run_id"])
            interrupted += 1
        elif (
            run["status"]
            in {
                "completed",
                "failed",
                "timed_out",
                "stopped",
                "interrupted",
            }
            and not run["handled_at"]
            and (
                not run["handler_claimed"]
                or not same_pid(run.get("handler_pid"), run.get("handler_start_ticks"))
            )
        ):
            spawn_watcher(case_dir, run["run_id"])
            recovered += 1
    return {"recovered": recovered, "interrupted": interrupted}


def _start_child(
    case_dir: Path, store: RunStore, run: Dict[str, Any]
) -> subprocess.Popen[Any]:
    config = load_config(case_dir)
    purpose = run["task_policy"].get("run_purpose", "production")
    from .stages import check_stage_run, check_request_restrictions
    check_request_restrictions(case_dir, run["request"], purpose)
    check_stage_run(case_dir, run["task_policy"].get("stage_contract", {}), purpose,
                    run["timeout_seconds"], store.list(), run["run_id"])
    if purpose not in {"production", "diagnostic"}:
        raise ValueError("invalid persisted run purpose")
    command = validate_run_command(run["command"], config["primary_run_script"])
    if run["input_manifest"] and input_manifest(case_dir) != run["input_manifest"]:
        raise ValueError("算例输入或脚本在批准后发生变化，必须重新审核。")
    artifact_id = run["task_policy"].get("solver_artifact_id", "")
    failures = check_preflight(case_dir, artifact_id)
    if failures:
        raise ValueError(" ".join(failures))
    if artifact_id:
        from .solver_registry import verify_artifact
        verify_artifact(Path(config["solver_library"]), artifact_id)
    log_path = case_dir / run["log_path"]
    log_path.parent.mkdir(exist_ok=True)
    stream = log_path.open("a", encoding="utf-8")
    stream.write(f"\n[{now_iso()}] run_id={run['run_id']}\n")
    stream.write(f"command={run['command']}\n")
    stream.flush()
    environment = os.environ.copy()
    environment.update(
        {
            "OPENFOAM_TEAM_MANAGED": "1",
            "OPENFOAM_TEAM_RUN_ID": run["run_id"],
            "OPENFOAM_TEAM_LOG_PATH": str(log_path.resolve()),
            "OPENFOAM_TEAM_RUN_PURPOSE": purpose,
            "OPENFOAM_TEAM_RECONSTRUCT_POLICY": (
                config["reconstruct_policy"] if purpose == "production" else "none"
            ),
        }
    )
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "openfoam_team.launch_worker", *shlex.split(command)],
            cwd=case_dir,
            stdin=subprocess.PIPE,
            stdout=stream,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        stream.close()
    try:
        claimed = store.update(
            run["run_id"],
            status="running",
            expected_status="queued",
            pid=child.pid,
            pgid=os.getpgid(child.pid),
            process_start_ticks=process_start_ticks(child.pid),
            started_at=now_iso(),
            heartbeat_at=now_iso(),
        )
        if not claimed:
            raise RuntimeError("计算启动前状态已变化，取消启动。")
        # The child cannot execute the script before its identity is durable.
        child.stdin.write(b"START\n")
        child.stdin.flush()
    except BaseException:
        child.terminate()
        child.wait()
        raise
    finally:
        child.stdin.close()
    return child


def _write_managed_stage_index(case_dir: Path, run_id: str) -> None:
    run = RunStore(case_dir).get(run_id)
    log_path = case_dir / run["log_path"]
    try:
        index = write_stage_index(case_dir, log_path, run_id=run_id)
        payload = json.loads(index.read_text(encoding="utf-8"))
        if payload.get("latest_status", {}).get("reconstruct") == "failed":
            RunStore(case_dir).update(
                run_id,
                termination_reason="求解阶段已结束，但 reconstructPar 重构失败。",
            )
    except (OSError, ValueError) as exc:
        RunStore(case_dir).append_event(
            run_id, "stage_index_failed", {"error": str(exc)}
        )


def _handle(case_dir: Path, run_id: str, invoke_handler: bool) -> Dict[str, Any]:
    from .lifecycle import is_workflow_suspended

    if invoke_handler and not is_workflow_suspended(case_dir):
        from .workflow import continue_after_run

        continue_after_run(case_dir, run_id)
    return RunStore(case_dir).get(run_id)


def _elapsed_seconds(run: Dict[str, Any]) -> float:
    if not run.get("started_at"):
        return 0.0
    started = datetime.fromisoformat(run["started_at"])
    return max(0.0, datetime.now(started.tzinfo).timestamp() - started.timestamp())


def _timestamp_age(value: Optional[str]) -> float:
    if not value:
        return float("inf")
    timestamp = datetime.fromisoformat(value)
    return max(0.0, datetime.now(timestamp.tzinfo).timestamp() - timestamp.timestamp())
