from __future__ import annotations

import json
import fcntl
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .storage import TZ, case_paths, now_iso, load_config, read_events


PHASE_LABELS = {
    "idle": "空闲",
    "queued": "任务已排队",
    "routing": "正在路由下一 Agent",
    "preparing_documents": "正在准备 reader 文档",
    "waking": "正在唤醒 Agent",
    "waiting_for_agent": "Agent 正在执行",
    "processing_result": "正在处理 Agent 返回结果",
    "waiting_for_run": "正在等待 OpenFOAM 计算",
    "waiting_for_human": "正在等待人类处理",
    "scheduling_paused": "调度已暂停（目标和证据已保存，非物理失败）",
    "waiting_for_maintenance": "工作流因项目内部维护问题停止",
    "completed": "本次提交已结束（不代表算例整体完成）",
    "failed": "工作流异常",
}


def write_agent_status(
    case_dir: Path,
    *,
    task_id: str,
    phase: str,
    current_agent: str = "",
    previous_agent: str = "",
    next_agent: str = "",
    waiting_for: str = "",
    summary: str = "",
    run_id: str = "",
    worker_pid: Optional[int] = None,
) -> dict[str, Any]:
    """Atomically publish orchestrator state without adding it to Agent context."""
    path = case_paths(case_dir)["runtime"] / "agent-status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = read_agent_status(case_dir)
    timestamp = now_iso()
    same_agent = (
        previous.get("task_id") == task_id
        and previous.get("current_agent") == current_agent
        and bool(current_agent)
    )
    value: dict[str, Any] = {
        "schema": "openfoam-team-agent-status/v1",
        "task_id": task_id,
        "run_id": run_id,
        "phase": phase,
        "current_agent": current_agent,
        "previous_agent": previous_agent,
        "next_agent": next_agent,
        "waiting_for": waiting_for,
        "summary": " ".join(summary.splitlines()).strip(),
        "worker_pid": worker_pid,
        "phase_started_at": timestamp,
        "agent_started_at": (
            previous.get("agent_started_at", timestamp) if same_agent else timestamp
        ),
        "updated_at": timestamp,
    }
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return value


def read_agent_status(case_dir: Path) -> dict[str, Any]:
    path = case_paths(case_dir)["runtime"] / "agent-status.json"
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if value.get("schema") != "openfoam-team-agent-status/v1":
        return {}
    return value


def human_status(case_dir: Path) -> str:
    # Queries stay read-only: recovery is explicit and may write history or wait
    # on database locks. Do not import the workflow/model stack here.
    suspended = case_paths(case_dir)["shutdown"].is_file()
    status = read_agent_status(case_dir)
    submissions = _submission_records(case_dir)
    run_error = ""
    try:
        runs = read_run_records(case_dir)
    except (OSError, sqlite3.Error) as exc:
        runs = []
        run_error = str(exc)
    if not status:
        status = _fallback_status(submissions, runs)

    phase = status.get("phase", "idle")
    worker_pid = status.get("worker_pid")
    worker_alive = _process_exists(worker_pid) if worker_pid else None
    live_worker_phase = phase in {
        "queued",
        "routing",
        "preparing_documents",
        "waking",
        "waiting_for_agent",
        "processing_result",
    }
    phase_label = PHASE_LABELS.get(phase, phase)
    submission_locked = _submission_lock_held(case_dir)
    conflicting_status = submission_locked and phase in {"failed", "completed", "idle"}
    if conflicting_status:
        phase_label = "提交锁仍被占用（状态记录不一致）"
    if submission_locked and live_worker_phase:
        worker_alive = True
    if live_worker_phase and worker_pid and not worker_alive:
        phase_label += "（状态可能已过期）"
    lines = [
        "=== OpenFOAM Agent 工作流状态 ===",
        f"算例：{case_dir.resolve()}",
        f"工作流：{'已暂停（后台进程关闭）' if suspended else phase_label}",
    ]
    if suspended:
        lines.append("恢复方式：执行 ./resume_workflow.sh；已中止的 Agent 回合需重新提交。")
    if case_paths(case_dir)["config"].is_file():
        config = load_config(case_dir)
        mode = config["reader_document_mode"]
        description = ("直接读取已解析目录；跳过 MinerU/回退解析" if mode == "preparsed"
                       else "MinerU 预处理" if config["mineru_enabled"] else "本地回退预处理（MinerU 关闭）")
        lines.append(f"文档模式：{mode}（{description}）")
    if conflicting_status:
        lines.append(
            "警告：状态记录不能证明后台任务已退出。请核对 worker 进程和 Agent 跟踪日志；"
            "不要删除锁文件或重复启动任务。"
        )
    task_id = status.get("task_id", "")
    if task_id:
        lines.append(f"任务 ID：{task_id}")
    current_agent = status.get("current_agent", "")
    lines.append(f"当前 Agent：{current_agent or '无'}")
    if status.get("previous_agent"):
        lines.append(f"上一 Agent：{status['previous_agent']}")
    if status.get("waiting_for"):
        waiting = str(status["waiting_for"]).splitlines()[0]
        lines.append(f"当前等待：{waiting}")
    if status.get("next_agent"):
        lines.append(f"下一目标：{status['next_agent']}")
    if current_agent and status.get("agent_started_at"):
        lines.append(
            "Agent 已运行："
            + _elapsed_text(status["agent_started_at"])
            + f"（自 {status['agent_started_at']}）"
        )
    if status.get("summary"):
        lines.append(f"说明：{status['summary']}")
    # Older status snapshots stored only a generic wait label. Show the actual
    # final handoff as well, scoped to this task, without rewriting old records.
    if phase in {"waiting_for_human", "waiting_for_maintenance", "completed", "routing", "scheduling_paused"} and task_id:
        try:
            events = read_events(case_dir, task_id)
        except (OSError, ValueError):
            events = []
        handoffs = [event for event in events
                    if event.get("kind") == "handoff"]
        if handoffs:
            latest = handoffs[-1]
            destination = latest.get("to", "")
            if destination == "maintenance":
                lines.append("人类待办：无；项目维护负责人将自动修复并继续原任务。" if phase == "routing" else "人类待办：无；此为旧版维护停止记录，需要恢复任务以启用自动维护。")
            elif destination and destination != "human":
                lines.append(f"人类待办：无；下一执行角色为 {destination}。")
            elif phase == "completed":
                lines.append("人类待办：无必需操作，结果供查阅。")
            elif phase == "scheduling_paused":
                lines.append("这是调度暂停，不是物理验收失败；stage-resume 可恢复既有目标、证据和授权边界。")
            if latest.get("next_request"):
                lines.append("具体后续要求：\n" + latest["next_request"])
            lines.append("当前简报：task/current_status.md；完整依据：task/history.md。")
    if status.get("updated_at"):
        lines.append(f"状态更新：{status['updated_at']}")
    if worker_pid:
        lines.append(
            f"后台 worker：PID {worker_pid}（"
            f"{'运行中' if worker_alive else '已退出'}）"
        )
        if live_worker_phase and not worker_alive:
            lines.append("警告：worker 已退出但状态未进入终态，请检查提交日志并执行 recover.sh。")

    active_runs = [
        run for run in runs if run.get("status") in {"queued", "running", "stop_requested"}
    ]
    lines.extend(["", "=== OpenFOAM 计算 ==="])
    if run_error:
        lines.append(f"无法读取计算状态数据库：{run_error}")
        lines.append("状态查询已跳过不可读或忙碌的数据库；可稍后重试。")
    elif active_runs:
        for run in active_runs:
            lines.extend(
                [
                    f"状态：{run.get('status', 'unknown')}",
                    f"Run ID：{run.get('run_id', '')}",
                    f"命令：{run.get('command', '')}",
                    f"日志：{run.get('log_path', '')}",
                    f"最近心跳：{run.get('heartbeat_at') or '尚无'}",
                ]
            )
    elif runs:
        latest = runs[0]
        lines.extend(
            [
                "当前无活动计算。",
                f"最近 Run：{latest.get('run_id', '')}",
                f"最近结果：{latest.get('status', 'unknown')}",
                f"结束原因：{latest.get('termination_reason') or '无'}",
            ]
        )
    else:
        lines.append("尚未登记计算。")

    lines.extend(["", "=== 最近 Agent 提交 ==="])
    if submissions:
        latest = submissions[0]
        lines.extend(
            [
                f"提交状态：{latest.get('status', 'unknown')}",
                f"任务 ID：{latest.get('task_id', '')}",
                f"提交时间：{latest.get('created_at') or '未知'}",
                f"提交日志：{latest.get('log_path') or '无'}",
            ]
        )
        if latest.get("error"):
            lines.append(f"错误：{latest['error']}")
    else:
        lines.append("尚无 Agent 提交记录。")
    return "\n".join(lines) + "\n"


def _submission_lock_held(case_dir: Path) -> bool:
    """Probe the existing lock without replacing it or changing job records."""
    path = case_paths(case_dir)["runtime"] / "submission.lock"
    try:
        stream = path.open("r")
    except FileNotFoundError:
        return False
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def read_run_records(case_dir: Path, run_id: str = "") -> list[dict[str, Any]]:
    """Read current runs without migrations, writes or 30-second busy waits."""
    database = case_paths(case_dir)['runs_database']
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as connection:
        connection.row_factory = sqlite3.Row
        columns = ('run_id, status, command, log_path, heartbeat_at, termination_reason, '
                   'created_at, started_at, ended_at, exit_code')
        if run_id:
            rows = connection.execute(f"SELECT {columns} FROM runs WHERE run_id = ?", (run_id,)).fetchall()
        else:
            rows = connection.execute(
                f"SELECT {columns} FROM runs WHERE status IN ('queued','running','stop_requested') "
                "OR run_id = (SELECT run_id FROM runs ORDER BY created_at DESC LIMIT 1) "
                "ORDER BY created_at DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def _submission_records(case_dir: Path) -> list[dict[str, Any]]:
    runtime = case_paths(case_dir)["runtime"]
    values: list[dict[str, Any]] = []
    for path in runtime.glob("submission-*.json") if runtime.is_dir() else []:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        values.append(value)
    return sorted(values, key=lambda item: item.get("created_at", ""), reverse=True)


def _fallback_status(
    submissions: list[dict[str, Any]], runs: list[dict[str, Any]]
) -> dict[str, Any]:
    active_runs = [
        run for run in runs if run.get("status") in {"queued", "running", "stop_requested"}
    ]
    if active_runs:
        run = active_runs[0]
        return {
            "phase": "waiting_for_run",
            "task_id": run.get("task_id", ""),
            "run_id": run.get("run_id", ""),
            "next_agent": "analyzer",
            "waiting_for": "OpenFOAM 计算结束或中断",
            "summary": "旧算例尚无实时 Agent 状态文件，已根据活动 run 推断。",
        }
    if submissions:
        item = submissions[0]
        if item.get("status") in {"queued", "running"}:
            return {
                "phase": item["status"],
                "task_id": item.get("task_id", ""),
                "worker_pid": item.get("worker_pid"),
                "waiting_for": "后台 Agent worker",
                "summary": "旧提交缺少节点级状态，只能确认 worker 生命周期。",
            }
    return {"phase": "idle", "summary": "当前没有活动的 Agent 工作流或计算。"}


def _elapsed_text(timestamp: str) -> str:
    try:
        started = datetime.fromisoformat(timestamp)
        seconds = max(0, int((datetime.now(TZ) - started).total_seconds()))
    except (TypeError, ValueError):
        return "未知"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}小时{minutes}分{seconds}秒"
    if minutes:
        return f"{minutes}分{seconds}秒"
    return f"{seconds}秒"


def _process_exists(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True
