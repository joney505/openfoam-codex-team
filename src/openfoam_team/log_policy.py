from __future__ import annotations

from pathlib import Path
from typing import Any


WORKFLOW_LOG_DIRECTORY = "workflow"
DEFAULT_WORKFLOW_MAX_FILES = 120
DEFAULT_WORKFLOW_MAX_BYTES = 1024 * 1024 * 1024
DEFAULT_NATIVE_WARN_BYTES = 8 * 1024 * 1024 * 1024


def workflow_log_dir(case_dir: Path) -> Path:
    path = case_dir.resolve() / "log" / WORKFLOW_LOG_DIRECTORY
    path.mkdir(parents=True, exist_ok=True)
    return path


def prune_workflow_logs(
    case_dir: Path,
    *,
    max_files: int = DEFAULT_WORKFLOW_MAX_FILES,
    max_bytes: int = DEFAULT_WORKFLOW_MAX_BYTES,
) -> dict[str, Any]:
    """Bound auxiliary logs only; native OpenFOAM logs are never deleted here."""
    root = workflow_log_dir(case_dir)
    files = sorted(
        (path for path in root.iterdir() if path.is_file() and not path.is_symlink()
         and not path.name.startswith("preflight-")),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    kept_bytes = 0
    removed: list[str] = []
    for index, path in enumerate(files):
        size = path.stat().st_size
        keep = index < max_files and kept_bytes + size <= max_bytes
        if keep:
            kept_bytes += size
            continue
        path.unlink()
        removed.append(path.name)
    return {
        "directory": str(root.relative_to(case_dir)),
        "kept_files": len(files) - len(removed),
        "kept_bytes": kept_bytes,
        "removed": removed,
    }


def log_usage(case_dir: Path) -> dict[str, Any]:
    root = case_dir.resolve() / "log"
    native_files = []
    workflow_files = []
    if root.is_dir():
        for path in root.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            item = {"path": str(path.relative_to(case_dir)), "bytes": path.stat().st_size}
            if WORKFLOW_LOG_DIRECTORY in path.relative_to(root).parts:
                workflow_files.append(item)
            else:
                native_files.append(item)
    native_bytes = sum(item["bytes"] for item in native_files)
    return {
        "native_files": len(native_files),
        "native_bytes": native_bytes,
        "native_size_warning": native_bytes >= DEFAULT_NATIVE_WARN_BYTES,
        "workflow_files": len(workflow_files),
        "workflow_bytes": sum(item["bytes"] for item in workflow_files),
    }
