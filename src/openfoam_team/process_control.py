"""Shared, identity-checked process-group termination helpers."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from .run_store import same_process


def terminate_process_group(
    run: dict[str, Any],
    grace_seconds: int,
    child: Optional[subprocess.Popen[Any]] = None,
) -> None:
    """Terminate a recorded OpenFOAM process group without PID reuse risk."""
    pgid = run.get("pgid")
    if not pgid or not same_process(
        Path(run["case_dir"]), run.get("pid"), run.get("process_start_ticks")
    ):
        return
    try:
        os.killpg(int(pgid), signal.SIGTERM)
    except ProcessLookupError:
        return
    if child is not None:
        try:
            child.wait(timeout=max(0, grace_seconds))
            return
        except subprocess.TimeoutExpired:
            pass
    deadline = time.monotonic() + max(0, grace_seconds)
    while time.monotonic() < deadline:
        if not same_process(
            Path(run["case_dir"]), run.get("pid"), run.get("process_start_ticks")
        ):
            return
        time.sleep(0.2)
    try:
        os.killpg(int(pgid), signal.SIGKILL)
    except ProcessLookupError:
        pass
