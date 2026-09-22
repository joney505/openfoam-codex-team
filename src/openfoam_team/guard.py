from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Set

RUNTIME_DIR_NAMES = {"task", "log", "postProcessing"}
GENERATED_CONSTANT_DIRS = {"polyMesh", "extendedFeatureEdgeMesh"}


def _is_time_dir(name: str) -> bool:
    try:
        float(name)
        return True
    except ValueError:
        return False


def is_runner_protected(
    case_dir: Path,
    path: Path,
    editable: Set[str],
    extra_protected: Set[str],
) -> bool:
    relative = path.relative_to(case_dir)
    if not relative.parts:
        return False
    first = relative.parts[0]
    if first in {"0", "0.orig"}:
        return True
    if any(
        relative.as_posix() == root or relative.as_posix().startswith(root + "/")
        for root in extra_protected
    ):
        return True
    if (
        first in RUNTIME_DIR_NAMES
        or first.startswith("processor")
        or _is_time_dir(first)
    ):
        return False
    if relative.as_posix() in editable:
        return False
    if first == "constant" and len(relative.parts) > 1:
        if relative.parts[1] in GENERATED_CONSTANT_DIRS:
            return False
    return first in {"0", "0.orig", "constant", "system"} or len(relative.parts) == 1


def input_files(case_dir: Path, extra_roots: Iterable[str] = ()):
    """Visit input trees only; never descend into processor/time/output trees."""
    roots = {"0", "0.orig", "constant", "system", *extra_roots}
    for path in case_dir.iterdir():
        if path.is_file() or path.is_symlink():
            yield path
    for root in sorted(roots):
        directory = case_dir / root
        if not directory.is_dir() or directory.is_symlink():
            continue
        for current, directories, files in os.walk(directory, followlinks=False):
            directories[:] = [
                name for name in directories
                if not (Path(current) == case_dir / "constant" and name in GENERATED_CONSTANT_DIRS)
                and not (Path(current) / name).is_symlink()
            ]
            for name in files:
                yield Path(current) / name


class RunnerGuard:
    def __init__(
        self,
        case_dir: Path,
        editable_scripts: Iterable[str],
        extra_protected: Iterable[str] = (),
    ) -> None:
        self.case_dir = case_dir
        self.editable = set(editable_scripts)
        self.extra_protected = set(extra_protected)
        self.backup = case_dir / "task" / ".runtime" / f"guard-{uuid.uuid4()}"
        self.before: Dict[str, str] = {}

    def capture(self) -> None:
        self.backup.mkdir(parents=True)
        for path in input_files(self.case_dir, self.extra_protected):
            if not path.is_file() or not is_runner_protected(
                self.case_dir, path, self.editable, self.extra_protected
            ):
                continue
            relative = path.relative_to(self.case_dir)
            self.before[relative.as_posix()] = _digest(path)
            destination = self.backup / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)

    def restore_violations(self) -> List[str]:
        violations: List[str] = []
        current = {
            path.relative_to(self.case_dir).as_posix(): path
            for path in input_files(self.case_dir, self.extra_protected)
            if path.is_file()
            and is_runner_protected(
                self.case_dir, path, self.editable, self.extra_protected
            )
            and not path.is_relative_to(self.backup)
        }
        for relative, digest in self.before.items():
            path = self.case_dir / relative
            if relative not in current or _digest(path) != digest:
                violations.append(relative)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.backup / relative, path)
        for relative, path in current.items():
            if relative not in self.before:
                violations.append(relative)
                path.unlink()
        shutil.rmtree(self.backup)
        return sorted(set(violations))


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()
