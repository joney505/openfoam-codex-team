from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Optional

from .storage import case_paths, now_iso

STAGE_MARKER = re.compile(
    rb"OPENFOAM_TEAM_STAGE\s+stage=(mesh|decompose|solve|reconstruct)\s+"
    rb"status=(start|completed|skipped|failed)(?:\s+reason=([^\r\n]+))?"
)
HUMAN_HANDOFF = re.compile(
    rb"OPENFOAM_TEAM_HANDOFF\s+target=human\s+status=ready"
)


def write_stage_index(
    case_dir: Path,
    log_path: Path,
    *,
    run_id: str = "",
    output_path: Optional[Path] = None,
) -> Path:
    """Index fixed stage markers without copying command output from the main log."""
    case_dir = case_dir.resolve()
    log_path = log_path.resolve()
    if case_dir not in log_path.parents or log_path.is_symlink() or not log_path.is_file():
        raise ValueError("stage index source must be a regular file inside the case")
    if output_path is None:
        name = f"run-{run_id}-stages.json" if run_id else "run-direct-stages.json"
        output_path = case_paths(case_dir)["workflow_log"] / name
    entries: list[dict[str, Any]] = []
    handoff_to_human = False
    with log_path.open("rb") as stream:
        offset = 0
        for line_number, line in enumerate(stream, 1):
            match = STAGE_MARKER.search(line)
            if match:
                entries.append(
                    {
                        "stage": match.group(1).decode("ascii"),
                        "status": match.group(2).decode("ascii"),
                        "line": line_number,
                        "byte_offset": offset + match.start(),
                        "reason": (
                            match.group(3).decode("utf-8", errors="replace").strip()
                            if match.group(3)
                            else None
                        ),
                    }
                )
            if HUMAN_HANDOFF.search(line):
                handoff_to_human = True
            offset += len(line)
    latest: dict[str, dict[str, Any]] = {}
    for entry in entries:
        latest[entry["stage"]] = entry
    payload = {
        "schema": "openfoam-run-stage-index/v1",
        "generated_at": now_iso(),
        "run_id": run_id or None,
        "log_file": str(log_path.relative_to(case_dir)),
        "log_size_bytes": log_path.stat().st_size,
        "stages": entries,
        "latest_status": {key: value["status"] for key, value in sorted(latest.items())},
        "handoff_to_human": handoff_to_human,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=output_path.parent, delete=False
    ) as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temporary = Path(stream.name)
    os.chmod(temporary, 0o644)
    temporary.replace(output_path)
    return output_path
