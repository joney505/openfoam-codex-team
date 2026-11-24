from __future__ import annotations

import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from .agent_status import read_run_records
from .run_store import ACTIVE_STATES
from .stage_index import STAGE_MARKER
from .storage import TZ, now_iso


SCAN_BYTES = 256 * 1024
TIME_LINE = re.compile(rb"\s*Time\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?(?:\s*s)?)\s*")
TIMING_LINE = re.compile(
    rb"\s*ExecutionTime\s*=\s*(\S+)\s+s\s+ClockTime\s*=\s*(\S+)\s+s\s*"
)
RUN_LABELS = {
    "queued": "排队中", "running": "运行中", "stop_requested": "正在停止",
    "completed": "已完成", "failed": "失败", "timed_out": "超时",
    "stopped": "已停止", "interrupted": "已中断",
}
STAGE_LABELS = {b"mesh": "网格", b"decompose": "并行分解", b"solve": "求解", b"reconstruct": "并行重构"}
STAGE_STATUS = {b"start": "进行中", b"completed": "已完成", b"skipped": "已跳过", b"failed": "失败"}


def _log_summary(path: Path, tail_lines: int) -> list[str]:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - SCAN_BYTES)
        stream.seek(start)
        data = stream.read(size - start)
    records = data.split(b"\n")
    # The first record may be cut by the scan limit and the last by a concurrent write.
    first_complete = 1 if start else 0
    records = records[first_complete:-1]
    if not records:
        return ["日志尚无可显示的完整行。"]

    lines = []
    timing = None
    current_time = None
    timed_step = None
    solve_output = True  # Legacy logs can lack stage markers.
    latest_stage = None
    for record in records:
        marker = STAGE_MARKER.fullmatch(record.strip())
        if marker:
            latest_stage = marker
            stage, status = marker.group(1, 2)
            solve_output = stage == b"solve" and status == b"start"
            if solve_output:
                current_time = timed_step = timing = None
        elif solve_output:
            step = TIME_LINE.fullmatch(record)
            if step:
                current_time = step[1].decode("ascii")
            match = TIMING_LINE.fullmatch(record)
            if match:
                timing = match.groups()
                timed_step = current_time
    if latest_stage:
        stage, status = latest_stage.group(1, 2)
        lines.append(f"最近阶段：{STAGE_LABELS[stage]} · {STAGE_STATUS[status]}")
    if current_time:
        lines.append(f"最新求解步或迭代（Time）：{current_time}")
    if timing:
        cpu, wall = (value.decode("utf-8", errors="replace") for value in timing)
        suffix = f"（记录于 Time = {timed_step}）" if timed_step else ""
        lines.append(f"求解器累计耗时：墙钟 {wall} s，CPU {cpu} s{suffix}")
    if not current_time and not timing:
        lines.append("日志尾部暂无可识别的求解进度或计时。")
    if tail_lines:
        recent = records[-tail_lines:]
        lines.extend(["", f"最近 {len(recent)} 行原始日志"])
        lines.extend(record.decode("utf-8", errors="replace") for record in recent)
    return lines


def run_progress(case: Path, run_id: str = "", tail_lines: int = 20) -> str:
    runs = read_run_records(case, run_id)
    if not runs:
        return f"未找到 Run ID {run_id}。" if run_id else "该算例暂无已登记的计算。可用 ./agent_status.sh 查看任务准备状态。"
    active = [run for run in runs if run["status"] in ACTIVE_STATES]
    run = (active or runs)[0]
    status = run["status"]
    lines = [
        f"查看时间：{now_iso()}",
        f"算例：{case}",
        f"Run ID：{run['run_id']}",
        f"状态：{RUN_LABELS.get(status, status)}（{status}）",
    ]
    if run["started_at"] and (run["ended_at"] or status in ACTIVE_STATES):
        started = datetime.fromisoformat(run["started_at"])
        ended = datetime.fromisoformat(run["ended_at"]) if run["ended_at"] else datetime.now(started.tzinfo or TZ)
        if started.tzinfo is None:
            started = started.replace(tzinfo=TZ)
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=TZ)
        seconds = max(0, int((ended - started).total_seconds()))
        lines.append(f"工作流运行耗时：{seconds} s（自 {run['started_at']}）")
    if run["heartbeat_at"]:
        lines.append(f"最近心跳：{run['heartbeat_at']}")
    if run["termination_reason"]:
        lines.append(f"结束原因：{run['termination_reason']}")
    if run["exit_code"] is not None:
        lines.append(f"退出码：{run['exit_code']}")
    path = (case / run["log_path"]).resolve()
    if path.is_relative_to(case) and path != case:
        lines.append(f"日志：{path}")
        try:
            lines.extend(_log_summary(path, tail_lines) if path.is_file() else ["日志尚不可用。"])
        except OSError as exc:
            lines.append(f"读取日志失败：{exc}")
    else:
        lines.append("运行记录中的日志路径超出算例目录。")
    return "\n".join(lines)


def show_run_progress(case: Path, run_id: str, tail_lines: int, watch: bool) -> None:
    try:
        while True:
            try:
                display = run_progress(case, run_id, tail_lines)
            except sqlite3.Error as exc:
                if not watch:
                    raise SystemExit(f"无法读取计算状态数据库：{exc}") from exc
                display = f"无法读取计算状态数据库：{exc}"
            if watch and sys.stdout.isatty():
                print("\033[2J\033[H", end="")
            print(display, flush=True)
            if not watch:
                return
            time.sleep(2)
    except KeyboardInterrupt:
        return
