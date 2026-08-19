from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .run_store import RunStore, process_start_ticks, same_process
from .storage import case_paths, now_iso


def is_workflow_suspended(case_dir: Path) -> bool:
    return case_paths(case_dir.resolve())["shutdown"].is_file()


def shutdown_workflow(case_dir: Path, grace_seconds: int = 15) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    paths = case_paths(case_dir)
    paths["runtime"].mkdir(parents=True, exist_ok=True)
    timer = _recovery_timer(case_dir)
    timer_active = _timer_is_active(timer) if timer else False
    marker = {
        "schema": "openfoam-team-shutdown/v1",
        "case_dir": str(case_dir),
        "created_at": now_iso(),
        "recovery_timer": timer or "",
        "recovery_timer_was_active": timer_active,
    }
    _atomic_json(paths["shutdown"], marker)
    timer_result = _set_timer(timer, enable=False) if timer else "not_installed"

    submissions = _stop_submissions(case_dir, grace_seconds)
    verifiers = _stop_timestep_verifiers(case_dir, grace_seconds)
    runs = _stop_runs(case_dir, grace_seconds)
    watchers = _stop_watchers_and_handlers(case_dir, grace_seconds)
    orphan_workers = _stop_orphan_workers(case_dir, grace_seconds)
    return {
        "status": "suspended",
        "case_dir": str(case_dir),
        "recovery_timer": timer_result,
        "submissions_stopped": submissions,
        "timestep_verifiers_stopped": verifiers,
        "runs_stopped": runs,
        "watchers_or_handlers_stopped": watchers,
        "orphan_workers_stopped": orphan_workers,
        "resume_command": "openfoam-team resume --case " + str(case_dir),
    }


def resume_workflow(case_dir: Path) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    marker_path = case_paths(case_dir)["shutdown"]
    if not marker_path.is_file():
        return {"status": "already_active", "case_dir": str(case_dir)}
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        marker = {}
    marker_path.unlink(missing_ok=True)
    timer = marker.get("recovery_timer", "")
    timer_result = (
        _set_timer(timer, enable=True)
        if timer and marker.get("recovery_timer_was_active")
        else "left_disabled"
    )
    from .watcher import recover_active

    recovered = recover_active(case_dir)
    return {
        "status": "active",
        "case_dir": str(case_dir),
        "recovery_timer": timer_result,
        **recovered,
        "note": "已中止的 Agent 回合需要重新提交；保留的计算结果可由新任务续算。",
    }


def _stop_submissions(case_dir: Path, grace_seconds: int) -> list[str]:
    stopped: list[str] = []
    runtime = case_paths(case_dir)["runtime"]
    for path in runtime.glob("submission-*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("status") not in {"queued", "running"}:
            continue
        pid = job.get("worker_pid")
        if _matches_module_process(pid, case_dir, "openfoam_team.submission"):
            _terminate_session(int(pid), grace_seconds)
        job.update(
            status="cancelled",
            ended_at=now_iso(),
            error="人类执行 shutdown，后台 Agent 回合已停止；恢复后需重新提交。",
        )
        _atomic_json(path, job)
        stopped.append(str(job.get("task_id", path.stem)))
    return stopped


def _stop_timestep_verifiers(case_dir: Path, grace_seconds: int) -> list[int]:
    path = case_paths(case_dir)["task"] / "timestep-tuning.jsonl"
    stopped: list[int] = []
    if not path.is_file():
        return stopped
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            pid = json.loads(line).get("verifier_pid")
        except json.JSONDecodeError:
            continue
        if pid in stopped:
            continue
        if _matches_module_process(pid, case_dir, "openfoam_team.timestep_worker"):
            _terminate_session(int(pid), grace_seconds)
            stopped.append(int(pid))
    return stopped


def _stop_runs(case_dir: Path, grace_seconds: int) -> list[str]:
    store = RunStore(case_dir)
    stopped: list[str] = []
    for run in store.list(active_only=True):
        run_id = run["run_id"]
        if run["status"] == "running" and same_process(
            case_dir, run.get("pid"), run.get("process_start_ticks")
        ):
            _terminate_process_group(run, grace_seconds)
        store.update(
            run_id,
            status="stopped",
            ended_at=now_iso(),
            termination_reason="人类关闭了该算例的全部后台工作流进程。",
        )
        stopped.append(run_id)
    return stopped


def _stop_watchers_and_handlers(case_dir: Path, grace_seconds: int) -> list[int]:
    stopped: list[int] = []
    for run in RunStore(case_dir).list():
        for pid_key, ticks_key, module in (
            ("watcher_pid", "watcher_start_ticks", "openfoam_team.watch_worker"),
            ("handler_pid", "handler_start_ticks", "openfoam_team.watch_worker"),
        ):
            pid = run.get(pid_key)
            ticks = run.get(ticks_key)
            if not pid or int(pid) in stopped:
                continue
            if _matches_recorded_process(pid, ticks, case_dir, module):
                _terminate_session(int(pid), grace_seconds)
                stopped.append(int(pid))
    return stopped


def _terminate_process_group(run: dict[str, Any], grace_seconds: int) -> None:
    pgid = run.get("pgid")
    if not pgid:
        return
    try:
        os.killpg(int(pgid), signal.SIGTERM)
    except ProcessLookupError:
        return
    _wait_dead(run.get("pid"), grace_seconds)
    if same_process(
        Path(run["case_dir"]), run.get("pid"), run.get("process_start_ticks")
    ):
        try:
            os.killpg(int(pgid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def _terminate_session(pid: int, grace_seconds: int) -> None:
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    _wait_dead(pid, grace_seconds)
    if Path(f"/proc/{pid}").exists():
        try:
            if pgid == pid:
                os.killpg(pgid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _wait_dead(pid: Any, seconds: int) -> None:
    deadline = time.monotonic() + max(0, seconds)
    while pid and Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
        time.sleep(0.1)


def _matches_recorded_process(
    pid: Any, start_ticks: Any, case_dir: Path, module: str
) -> bool:
    if not same_process(case_dir, pid, start_ticks):
        return False
    return module in _process_command(int(pid))


def _matches_module_process(pid: Any, case_dir: Path, module: str) -> bool:
    if not pid:
        return False
    try:
        ticks = process_start_ticks(int(pid))
    except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError):
        return False
    return _matches_recorded_process(pid, ticks, case_dir, module)


def _process_command(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
            "utf-8", errors="replace"
        )
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return ""


def _stop_orphan_workers(case_dir: Path, grace_seconds: int) -> list[int]:
    stopped: list[int] = []
    modules = (
        "openfoam_team.submission",
        "openfoam_team.watch_worker",
        "openfoam_team.timestep_worker",
    )
    for process_dir in Path("/proc").iterdir():
        if not process_dir.name.isdigit():
            continue
        pid = int(process_dir.name)
        command = _process_command(pid)
        if not any(module in command for module in modules):
            continue
        if not _process_cwd_is_case(pid, case_dir):
            continue
        _terminate_session(pid, grace_seconds)
        stopped.append(pid)
    return stopped


def _process_cwd_is_case(pid: int, case_dir: Path) -> bool:
    try:
        cwd = Path(f"/proc/{pid}/cwd").resolve()
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
    root = case_dir.resolve()
    return cwd == root or root in cwd.parents


def _recovery_timer(case_dir: Path) -> str:
    timers = list(case_paths(case_dir)["task"].glob("openfoam-team-recover-*.timer"))
    return timers[0].name if len(timers) == 1 else ""


def _timer_is_active(timer: str) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", timer], check=False
        )
    except FileNotFoundError:
        return False
    return result.returncode == 0


def _set_timer(timer: str, *, enable: bool) -> str:
    action = ["enable", "--now"] if enable else ["disable", "--now"]
    try:
        result = subprocess.run(
            ["systemctl", "--user", *action, timer],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return "systemctl_unavailable"
    if not enable:
        service = timer.removesuffix(".timer") + ".service"
        subprocess.run(
            ["systemctl", "--user", "stop", service],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    return "enabled" if enable and result.returncode == 0 else (
        "disabled" if not enable and result.returncode == 0 else "command_failed"
    )


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
