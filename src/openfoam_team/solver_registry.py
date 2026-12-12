from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .compile_policy import COMPILE_COMMAND
from .shell_audit import shell_audit_text


ARTIFACT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")


class ArtifactIdentityConflict(ValueError):
    """An immutable artifact ID cannot be reused for this build."""


def initialize_solver_library(root: Path) -> None:
    if root.is_symlink():
        raise ValueError("shared solver library must not be a symlink")
    root = root.resolve()
    for relative in (
        "solvers",
        "src",
        "artifacts",
        "registry/solvers",
        "registry",
        "docs/solvers",
        "docs/models",
        "logs",
        "validation",
        ".locks",
    ):
        (root / relative).mkdir(parents=True, exist_ok=True)
    index = root / "registry" / "index.json"
    if not index.exists():
        _atomic_json(index, {"schema": "openfoam-solver-index/v1", "artifacts": []})
    models = root / "docs" / "models" / "README.md"
    template = (
            "# 求解器与依赖库技术档案\n\n"
            "按用途列出当前应用、配套库、诊断候选和历史版本。每个制品链接一份中文正文。\n\n"
            "|用途与应用或库|制品 ID|SHA256|依赖|技术说明|验收状态|\n"
            "|---|---|---|---|---|---|\n"
    )
    if models.is_symlink() or not models.resolve().is_relative_to(root):
        raise ValueError("invalid model index path")
    if not models.exists():
        models.write_text(template, encoding="utf-8")
    elif models.read_text(encoding="utf-8") == template.replace("\n", r"\n"):
        # Only migrate a byte-for-byte untouched legacy template.
        models.write_text(template, encoding="utf-8")
    readme = root / "docs" / "README.md"
    if readme.exists():
        if readme.is_symlink() or not readme.resolve().is_relative_to(root):
            raise ValueError("invalid solver documentation homepage")
        with readme.open("a+", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            if "](models/README.md)" not in stream.read():
                stream.write("\n\n[求解器与依赖库技术档案](models/README.md)\n")
    else:
        readme.write_text(
            "# 本地求解器目录\n\n"
            "[求解器与依赖库技术档案](models/README.md) · 按用途查找控制方程、源码和验证边界。\n\n"
            "本目录由 OpenFOAM Agent 工作流维护。`solvers/` 存放自定义求解器工程，"
            "`src/` 存放运行时库和其他模型；每个构建工程的最终产物进入 `artifacts/`。"
            "`registry/` 是机器事实来源，"
            "`registry/builds.jsonl` 记录每次编译尝试及其用途、原因和结果；"
            "`docs/solvers/` 是由 manifest 生成的人类可读说明。\n",
            encoding="utf-8",
        )


def environment_identity() -> dict[str, str]:
    return {
        "project": os.environ.get("WM_PROJECT", ""),
        "version": os.environ.get("WM_PROJECT_VERSION", ""),
        "options": os.environ.get("WM_OPTIONS", ""),
        "compiler": os.environ.get("WM_COMPILER", ""),
    }


def catalog_summary(root: Path, selected_artifact_id: str = "") -> list[dict[str, Any]]:
    root = root.resolve()
    initialize_solver_library(root)
    identity = environment_identity()
    records: list[dict[str, Any]] = []
    paths = sorted((root / "registry" / "solvers").glob("*.json"))
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if selected_artifact_id and value.get("artifact_id") != selected_artifact_id:
            continue
        records.append(
            {
                "artifact_id": value.get("artifact_id", ""),
                "solver_name": value.get("solver_name", ""),
                "kind": value.get("kind", ""),
                "capabilities": value.get("capabilities", []),
                "applicability": value.get("applicability", []),
                "artifact_path": value.get("artifact_path", ""),
                "validation_status": value.get("validation_status", ""),
                "environment_match": value.get("openfoam_identity") == identity,
            }
        )
    return records


def verify_artifact(root: Path, artifact_id: str) -> dict[str, Any]:
    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise ValueError("invalid artifact ID")
    record = json.loads((root / "registry" / "solvers" / f"{artifact_id}.json").read_text())
    artifact = root / record["artifact_path"]
    if artifact.is_symlink() or not artifact.is_file() or not artifact.resolve().is_relative_to((root / "artifacts").resolve()):
        raise ValueError("registered artifact is missing or unsafe")
    if record["openfoam_identity"] != environment_identity():
        raise ValueError("registered artifact OpenFOAM environment does not match")
    if _sha256(artifact) != record["artifact_sha256"]:
        raise ValueError("registered artifact content has changed")
    return record


def add_artifact_references(
    root: Path, artifact_id: str, expected_sha256: str, references: list[str]
) -> dict[str, Any]:
    """Append local documentation links without changing identity or validation."""
    initialize_solver_library(root)
    root = root.resolve()
    if not references:
        raise ValueError("at least one documentation reference is required")
    additions = []
    for value in references:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("documentation reference must be a nonempty path")
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts or relative.parts[0] != "docs":
            raise ValueError("new documentation reference must be relative under docs/")
        path = root / relative
        if not path.is_file() or not path.resolve().is_relative_to(root / "docs"):
            raise ValueError("documentation reference is missing or outside docs/")
        additions.append(relative.as_posix())
    with (root / ".locks" / "registry.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        previous = verify_artifact(root, artifact_id)
        if previous["artifact_sha256"] != expected_sha256:
            raise ArtifactIdentityConflict("reference update expected hash does not match registered artifact")
        merged = list(dict.fromkeys([*previous["references"], *additions]))
        record = {**previous, "references": merged}
        # Keep identity, applicability and validation exactly as registered.
        if merged != previous["references"]:
            _atomic_json(root / "registry" / "solvers" / f"{artifact_id}.json", record)
        # Refresh derived views even on an idempotent retry.
        _write_human_doc(root, record)
        _write_index(root)
        if merged != previous["references"]:
            event = {
                "schema": "openfoam-artifact-reference-update/v1",
                "artifact_id": artifact_id, "artifact_sha256": expected_sha256,
                "added_references": [item for item in merged if item not in previous["references"]],
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            with (root / "registry" / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        return record


def register_solver_result(root: Path, result: dict[str, Any]) -> str:
    manifest = result.get("solver_manifest")
    if result.get("status") not in {"solver_ready", "need_analysis", "need_writer"}:
        return ""
    # A candidate can be identity-bound before scientific review, without
    # becoming the workflow's active artifact or gaining run authorization.
    if result.get("status") in {"need_analysis", "need_writer"} and manifest is None:
        return ""
    if not isinstance(manifest, dict):
        raise ValueError("coder solver_ready result must include solver_manifest")
    required = (
        "artifact_id",
        "solver_name",
        "kind",
        "artifact_path",
        "capabilities",
        "algorithms",
        "implementation",
        "applicability",
        "references",
    )
    missing = [key for key in required if not manifest.get(key)]
    if missing:
        raise ValueError("solver manifest is incomplete: " + ", ".join(missing))
    artifact_id = str(manifest["artifact_id"])
    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise ValueError("artifact_id must use 3-80 lowercase safe characters")
    kind = manifest["kind"]
    if kind not in {"application", "library"}:
        raise ValueError("solver manifest kind must be application or library")
    root = root.resolve()
    initialize_solver_library(root)
    artifact = Path(str(manifest["artifact_path"]))
    if not artifact.is_absolute():
        artifact = root / artifact
    if artifact.is_symlink():
        raise ValueError("registered artifact must not be a symlink")
    artifact = artifact.resolve()
    artifacts_root = (root / "artifacts").resolve()
    if artifacts_root not in artifact.parents or not artifact.is_file() or artifact.is_symlink():
        raise ValueError("registered artifact must be a real file under localSolver/artifacts")
    if (artifacts_root / artifact_id) not in artifact.parents:
        raise ValueError("artifact_path must be under artifacts/<artifact_id>/; rebuild to the new version target")
    if kind == "application" and not os.access(artifact, os.X_OK):
        raise ValueError("registered solver application is not executable")
    identity = environment_identity()
    if not all(identity.values()):
        raise ValueError("OpenFOAM identity is incomplete; source the selected environment")
    record = {
        "schema": "openfoam-local-solver/v1",
        **manifest,
        "artifact_id": artifact_id,
        "artifact_path": artifact.relative_to(root).as_posix(),
        "artifact_sha256": _sha256(artifact),
        "openfoam_identity": identity,
        "validation_status": manifest.get("validation_status", "build_verified"),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    lock_path = root / ".locks" / "registry.lock"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        manifest_path = root / "registry" / "solvers" / f"{artifact_id}.json"
        if manifest_path.exists():
            previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            if previous.get("artifact_sha256") != record["artifact_sha256"]:
                raise ArtifactIdentityConflict("artifact_id already identifies different binary content")
            for key in ("openfoam_identity", "artifact_path", "kind"):
                if previous.get(key) != record[key]:
                    raise ArtifactIdentityConflict(f"artifact_id has immutable {key}; rebuild under a new ID")
            verify_artifact(root, artifact_id)
            return manifest_path.relative_to(root).as_posix()
        if not all(str(manifest.get(key, "")).strip() for key in ("build_purpose", "build_rationale")):
            raise ValueError("new solver manifest requires build_purpose and build_rationale")
        _atomic_json(manifest_path, record)
        _write_index(root)
        _write_human_doc(root, record)
        with (root / "registry" / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return manifest_path.relative_to(root).as_posix()


def record_build_attempt(
    root: Path, case_dir: Path, task_id: str, result: dict[str, Any],
    commands: list[str],
) -> str:
    build_commands = [
        command for command in commands
        if any(match.group("tool").lower() != "wclean"
               for match in COMPILE_COMMAND.finditer(shell_audit_text(command)))
    ]
    if not build_commands:
        return ""
    manifest = result.get("solver_manifest") or {}
    details = result.get("details") or []

    def description(key: str, label: str) -> str:
        value = manifest.get(key) if isinstance(manifest, dict) else ""
        if isinstance(value, str) and value.strip():
            return value.strip()
        for detail in details:
            if isinstance(detail, str) and detail.startswith(label):
                return detail[len(label):].strip()
        return ""

    purpose = description("build_purpose", "编译代码功能：")
    rationale = description("build_rationale", "需要编译的原因：")
    missing = []
    if not purpose:
        missing.append("代码功能")
    if not rationale:
        missing.append("编译原因")
    if missing:
        result["status"] = "blocked"
        result["summary"] = "编译记录不完整：缺少" + "、".join(missing) + "。"
        result["next_request"] = "coder 需补充本次编译代码的功能和编译原因后重新提交；无需重复授权。"
        result.setdefault("details", []).insert(
            0, "编译记录缺少" + "、".join(missing) + "；不得视为已通过算例验证。"
        )
    root = root.resolve()
    initialize_solver_library(root)
    record = {
        "schema": "openfoam-build-attempt/v1",
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "task_id": task_id,
        "case_dir": str(case_dir.resolve()),
        "status": result["status"],
        "artifact_id": manifest.get("artifact_id", "") if isinstance(manifest, dict) else "",
        "build_purpose": purpose,
        "build_rationale": rationale,
        "commands": build_commands,
        "log_files": result.get("log_files") or [],
        "summary": result.get("summary", ""),
    }
    path = root / "registry" / "builds.jsonl"
    with (root / ".locks" / "registry.lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    if purpose:
        result.setdefault("details", []).insert(0, f"编译代码功能：{purpose}")
    if rationale:
        result.setdefault("details", []).insert(1 if purpose else 0, f"需要编译的原因：{rationale}")
    result.setdefault("details", []).insert(2, "共享编译记录：registry/builds.jsonl")
    return "registry/builds.jsonl"


def _write_index(root: Path) -> None:
    artifacts = []
    for path in sorted((root / "registry" / "solvers").glob("*.json")):
        value = json.loads(path.read_text(encoding="utf-8"))
        artifacts.append(
            {
                "artifact_id": value["artifact_id"],
                "solver_name": value["solver_name"],
                "kind": value["kind"],
                "validation_status": value["validation_status"],
                "openfoam_identity": value["openfoam_identity"],
                "manifest": path.relative_to(root).as_posix(),
            }
        )
    _atomic_json(
        root / "registry" / "index.json",
        {"schema": "openfoam-solver-index/v1", "artifacts": artifacts},
    )


def _write_human_doc(root: Path, record: dict[str, Any]) -> None:
    def lines(values: list[Any]) -> str:
        return "\n".join(f"- {value}" for value in values)

    identity = record["openfoam_identity"]
    text = (
        f"# {record['solver_name']}\n\n"
        f"- Artifact ID：`{record['artifact_id']}`\n"
        f"- 类型：`{record['kind']}`\n"
        f"- 产物：`{record['artifact_path']}`\n"
        f"- 验证状态：`{record['validation_status']}`\n"
        f"- OpenFOAM：`{identity['project']} {identity['version']} {identity['options']}`\n"
        f"- 编译器：`{identity['compiler']}`\n\n"
        f"## 代码功能\n\n{record.get('build_purpose', '历史产物未记录')}\n\n"
        f"## 编译原因\n\n{record.get('build_rationale', '历史产物未记录')}\n\n"
        "## 功能\n\n" + lines(record["capabilities"]) + "\n\n"
        "## 算法\n\n" + lines(record["algorithms"]) + "\n\n"
        f"## 实现方法\n\n{record['implementation']}\n\n"
        "## 适用条件\n\n" + lines(record["applicability"]) + "\n\n"
        "## 参考文献与证据\n\n" + lines(record["references"]) + "\n"
    )
    (root / "docs" / "solvers" / f"{record['artifact_id']}.md").write_text(
        text, encoding="utf-8"
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.replace(path)
@contextmanager
def build_lock(root: Path):
    initialize_solver_library(root)
    path = root.resolve() / ".locks" / "build.lock"
    with path.open("a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
