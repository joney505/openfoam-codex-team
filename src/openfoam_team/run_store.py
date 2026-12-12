from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .storage import case_paths, now_iso

ACTIVE_STATES = {"queued", "running", "stop_requested"}
TERMINAL_STATES = {"completed", "failed", "timed_out", "stopped", "interrupted"}


class RunStore:
    def __init__(self, case_dir: Path) -> None:
        self.case_dir = case_dir.resolve()
        paths = case_paths(self.case_dir)
        self.database = paths["runs_database"]
        self.legacy_database = paths["database"]
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def _initialize(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    case_dir TEXT NOT NULL,
                    request TEXT NOT NULL,
                    command TEXT NOT NULL,
                    timeout_seconds INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    pgid INTEGER,
                    process_start_ticks TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    heartbeat_at TEXT,
                    ended_at TEXT,
                    exit_code INTEGER,
                    termination_reason TEXT,
                    log_path TEXT NOT NULL,
                    max_cycles INTEGER NOT NULL,
                    cycle INTEGER NOT NULL,
                    model TEXT,
                    compile_allowed INTEGER NOT NULL DEFAULT 0,
                    solver_library TEXT NOT NULL DEFAULT '',
                    watcher_pid INTEGER,
                    watcher_start_ticks TEXT,
                    handler_claimed INTEGER NOT NULL DEFAULT 0,
                    handler_pid INTEGER,
                    handler_start_ticks TEXT,
                    handler_claimed_at TEXT,
                    handled_at TEXT
                )
                """)
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(runs)").fetchall()
            }
            for name, sql_type in (
                ("stop_requested_at", "TEXT"),
                ("worker_exit", "INTEGER"),
                ("worker_end", "TEXT"),
                ("watcher_pid", "INTEGER"),
                ("watcher_start_ticks", "TEXT"),
                ("handler_pid", "INTEGER"),
                ("handler_start_ticks", "TEXT"),
                ("handler_claimed_at", "TEXT"),
                ("compile_allowed", "INTEGER NOT NULL DEFAULT 0"),
                ("solver_library", "TEXT NOT NULL DEFAULT ''"),
                ("task_policy", "TEXT NOT NULL DEFAULT '{}'"),
                ("input_manifest", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE runs ADD COLUMN {name} {sql_type}")
            if "solver_workspace" in columns:
                connection.execute(
                    """
                    UPDATE runs
                    SET solver_library = solver_workspace
                    WHERE solver_library = '' AND solver_workspace != ''
                    """
                )
            self._migrate_legacy_runs(connection)

    def _migrate_legacy_runs(self, connection: sqlite3.Connection) -> None:
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        if not self.legacy_database.is_file():
            connection.execute("PRAGMA user_version=1")
            return
        with sqlite3.connect(self.legacy_database, timeout=30) as legacy:
            legacy.row_factory = sqlite3.Row
            legacy.execute("PRAGMA busy_timeout=30000")
            table = legacy.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
            ).fetchone()
            if table is None:
                connection.execute("PRAGMA user_version=1")
                return
            source_columns = {
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            }
            target_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(runs)").fetchall()
            }
            columns = sorted(source_columns & target_columns)
            if not columns:
                connection.execute("PRAGMA user_version=1")
                return
            column_sql = ", ".join(columns)
            placeholders = ", ".join("?" for _ in columns)
            rows = legacy.execute(f"SELECT {column_sql} FROM runs").fetchall()
            connection.executemany(
                f"INSERT OR IGNORE INTO runs ({column_sql}) VALUES ({placeholders})",
                ([row[column] for column in columns] for row in rows),
            )
        connection.execute("PRAGMA user_version=1")

    def create(
        self,
        task_id: str,
        request: str,
        command: str,
        timeout_seconds: int,
        max_cycles: int,
        cycle: int,
        model: Optional[str],
        compile_allowed: bool = False,
        solver_library: str = "",
        task_policy: Optional[Dict[str, Any]] = None,
        input_manifest: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        run_id = str(uuid.uuid4())
        log_path = f"log/run-{run_id}.log"
        created = now_iso()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM runs WHERE status IN ('queued', 'running', 'stop_requested') LIMIT 1"
            ).fetchone():
                raise ValueError("该算例已有活动计算，不能重复排队。")
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, task_id, case_dir, request, command, timeout_seconds,
                    status, created_at, log_path, max_cycles, cycle, model,
                    compile_allowed, solver_library, task_policy, input_manifest
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    str(self.case_dir),
                    request,
                    command,
                    timeout_seconds,
                    created,
                    log_path,
                    max_cycles,
                    cycle,
                    model,
                    int(compile_allowed),
                    solver_library,
                    json.dumps(task_policy or {}),
                    json.dumps(input_manifest or {}),
                ),
            )
        self.append_event(run_id, "queued", {"command": command})
        return self.get(run_id)

    def get(self, run_id: str) -> Dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown run_id: {run_id}")
        return self._public_row(row)

    def list(self, active_only: bool = False) -> List[Dict[str, Any]]:
        query = "SELECT * FROM runs"
        values: tuple[Any, ...] = ()
        if active_only:
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            query += f" WHERE status IN ({placeholders})"
            values = tuple(sorted(ACTIVE_STATES))
        query += " ORDER BY created_at DESC"
        with self._connect() as connection:
            return [
                self._public_row(row)
                for row in connection.execute(query, values).fetchall()
            ]

    @staticmethod
    def _public_row(row: sqlite3.Row) -> Dict[str, Any]:
        value = dict(row)
        value.pop("solver_workspace", None)
        value["task_policy"] = json.loads(value.get("task_policy") or "{}")
        value["input_manifest"] = json.loads(value.get("input_manifest") or "{}")
        return value

    def update(self, run_id: str, status: Optional[str] = None,
               expected_status: Optional[str] = None, **fields: Any) -> bool:
        allowed = {
            "pid",
            "pgid",
            "process_start_ticks",
            "started_at",
            "heartbeat_at",
            "ended_at",
            "exit_code",
            "termination_reason",
            "handled_at",
            "watcher_pid",
            "watcher_start_ticks",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown run fields: {sorted(unknown)}")
        updates: Dict[str, Any] = dict(fields)
        if status is not None:
            if status not in (ACTIVE_STATES | TERMINAL_STATES) - {"queued"}:
                raise ValueError("invalid next run state")
            if status == "stop_requested":
                updates["stop_requested_at"] = now_iso()
            updates["status"] = status
        if not updates:
            return False
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as connection:
            if status is not None:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if not row or row[0] not in ACTIVE_STATES:
                    return False
                if status == "running" and row[0] != "queued":
                    return False
                if row[0] == "stop_requested":
                    if status not in TERMINAL_STATES:
                        return False
                    # An accepted stop wins a race with a late completion.
                    if status != "stopped":
                        status = updates["status"] = "stopped"
                        fields["termination_reason"] = updates["termination_reason"] = "用户已请求停止。"
                        assignments = ", ".join(f"{key} = ?" for key in updates)
            cursor = connection.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = ?"
                + (" AND status = ?" if expected_status else ""),
                (*updates.values(), run_id, *((expected_status,) if expected_status else ())),
            )
            if cursor.rowcount != 1:
                return False
        if status is not None:
            self.append_event(run_id, status, fields)
        return True

    def record_exit(self, run_id: str, code: int) -> None:
        """Only the recorded launcher may publish the shell result, once."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE runs SET worker_exit=?, worker_end=? WHERE run_id=? "
                "AND pid=? AND process_start_ticks=? AND worker_end IS NULL",
                (code, now_iso(), run_id, os.getpid(), process_start_ticks(os.getpid())),
            )

    def claim_handler(self, run_id: str) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, handler_claimed, handler_pid, handler_start_ticks,
                       case_dir, handled_at
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown run_id: {run_id}")
            owner_alive = row["handler_claimed"] and same_pid(
                row["handler_pid"], row["handler_start_ticks"]
            )
            if row["status"] not in TERMINAL_STATES or row["handled_at"] or owner_alive:
                connection.rollback()
                return False
            connection.execute(
                """
                UPDATE runs
                SET handler_claimed = 1, handler_pid = ?,
                    handler_start_ticks = ?, handler_claimed_at = ?
                WHERE run_id = ?
                """,
                (os.getpid(), process_start_ticks(os.getpid()), now_iso(), run_id),
            )
            connection.commit()
        self.append_event(run_id, "handler_claimed", {})
        return True

    def mark_handled(self, run_id: str) -> None:
        self.update(run_id, handled_at=now_iso())
        self.append_event(run_id, "handled", {})

    def release_handler(self, run_id: str, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE runs
                SET handler_claimed = 0, handler_pid = NULL,
                    handler_start_ticks = NULL, handler_claimed_at = NULL
                WHERE run_id = ?
                """,
                (run_id,),
            )
        self.append_event(run_id, "handler_error", {"error": error})

    def append_event(self, run_id: str, status: str, details: Dict[str, Any]) -> None:
        record = {
            "schema": "openfoam-run-event/v1",
            "timestamp": now_iso(),
            "run_id": run_id,
            "status": status,
            "details": details,
        }
        path = case_paths(self.case_dir)["runs"]
        with path.open("a", encoding="utf-8") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def process_start_ticks(pid: int) -> str:
    # comm is parenthesized and may itself contain spaces or parentheses.
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    return fields[19]


def same_pid(pid: Optional[int], start_ticks: Optional[str]) -> bool:
    if not pid or not start_ticks:
        return False
    try:
        return process_start_ticks(pid) == str(start_ticks)
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False


def same_process(
    case_dir: Path, pid: Optional[int], start_ticks: Optional[str]
) -> bool:
    if not same_pid(pid, start_ticks):
        return False
    try:
        cwd = Path(f"/proc/{pid}/cwd").resolve()
        root = case_dir.resolve()
        return cwd == root or root in cwd.parents
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
