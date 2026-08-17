from __future__ import annotations

import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List

COMPILE_COMMAND = re.compile(
    r"(?:^|[;&|()\n]|\b(?:bash|sh)\s+-[A-Za-z]*c\s+['\"])\s*"
    r"(?:(?:if|then|while|until|sudo|env|command|exec|time)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|()]+\s+)*"
    r"(?:[^\s;&|()]+/)?"
    r"(?P<tool>wmake|wclean|make|cmake|ninja|gcc|g\+\+|clang|clang\+\+)"
    r"(?=$|[\s;&|()<>\"'])",
    re.MULTILINE,
)
REMOTE_COMMAND = re.compile(
    r"\b(git\b.{0,200}\b(push|pull|fetch)\b|gh\b|scp\b|sftp\b|ssh\b|"
    r"rsync\b|curl\b|wget\b|git\b.{0,200}\bremote\s+(add|set-url))",
    re.IGNORECASE,
)
SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".C", ".H"}
BUILD_SUFFIXES = {".o", ".obj", ".a", ".so", ".dep", ".d"}
RELOCATION_COMMAND = re.compile(r"(?<![\w.-])(cp|mv|install|ln)(?![\w.-])")


class SolverSourceGuard:
    def __init__(self, case_dir: Path, solver_workspace: str) -> None:
        self.case_dir = case_dir.resolve()
        self.workspace = (self.case_dir / solver_workspace).resolve()
        self.backup = (
            self.case_dir / "task" / ".runtime" / f"solver-guard-{uuid.uuid4()}"
        )
        self.before: dict[str, bytes] = {}

    def capture(self) -> None:
        self.backup.mkdir(parents=True)
        for path in self._outside_protected_files():
            relative = path.relative_to(self.case_dir).as_posix()
            self.before[relative] = path.read_bytes()

    def restore_violations(self) -> List[str]:
        violations: List[str] = []
        current = {
            path.relative_to(self.case_dir).as_posix(): path
            for path in self._outside_protected_files()
        }
        for relative, content in self.before.items():
            path = self.case_dir / relative
            if relative not in current or path.read_bytes() != content:
                violations.append(relative)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        for relative, path in current.items():
            if relative not in self.before:
                violations.append(relative)
                path.unlink()
        shutil.rmtree(self.backup)
        return sorted(set(violations))

    def _outside_protected_files(self) -> List[Path]:
        return [
            path
            for path in self.case_dir.rglob("*")
            if path.is_file()
            and (_is_solver_source(path) or _is_compiled_artifact(path))
            and not _inside(path.resolve(), self.workspace)
            and "task/.runtime" not in path.relative_to(self.case_dir).as_posix()
        ]


def enforce_coder_policy(
    case_dir: Path,
    result: Dict[str, Any],
    solver_workspace: str,
    compile_allowed: bool,
    restored_outside_sources: Iterable[str] = (),
) -> Dict[str, Any]:
    workspace = (case_dir / solver_workspace).resolve()
    solver_bin = (workspace / "bin").resolve()
    traces = result.pop("_trace_commands", [])
    commands = list(result.get("commands") or []) + list(traces)
    violations: List[str] = []
    active_projects: set[Path] = set()
    built_projects: set[Path] = set()
    for relative in restored_outside_sources:
        violations.append(f"已回滚本地求解器工作区之外的源码/编译产物改动：{relative}")
    configured_workspace = case_dir / solver_workspace
    for directory in (
        configured_workspace,
        configured_workspace / "src",
        configured_workspace / "bin",
    ):
        if directory.is_symlink() or not _inside(
            directory.resolve(), case_dir.resolve()
        ):
            violations.append(f"本地求解器目录是越界符号链接：{directory}")

    for command in commands:
        if REMOTE_COMMAND.search(command):
            violations.append(f"禁止远程 Git/网络传输命令：{_short(command)}")
        compile_matches = list(COMPILE_COMMAND.finditer(command))
        for match in compile_matches:
            tool = match.group("tool").lower()
            if not compile_allowed:
                violations.append(f"本轮未授权编译：{_short(command)}")
                break
            if tool not in {"wmake", "wclean"}:
                violations.append(
                    f"授权后仍只允许本地 wmake/wclean：{_short(command)}"
                )
            elif not (
                project := _local_wmake_project(
                    command, solver_workspace, workspace, tool
                )
            ):
                violations.append(
                    f"{tool} 必须在 {solver_workspace}/src/<project> 中执行："
                    f"{_short(command)}"
                )
            else:
                active_projects.add(project)
                if tool == "wmake":
                    built_projects.add(project)
        if compile_matches and compile_allowed:
            if re.search(
                r"\bsudo\b|FOAM_(?:USER_)?(?:APP|LIB)BIN|WM_PROJECT", command
            ):
                violations.append(f"编译命令包含禁止的外部/提权目标：{_short(command)}")
            if RELOCATION_COMMAND.search(command):
                violations.append(
                    f"编译命令不得复制、移动或链接产物：{_short(command)}"
                )

    for relative_text in result.get("files_changed") or []:
        relative = Path(relative_text)
        if relative.is_absolute() or ".." in relative.parts:
            violations.append(f"改动文件不是安全的算例相对路径：{relative_text}")
            continue
        path = (case_dir / relative).resolve()
        if _is_solver_source(path) and not _inside(path, workspace):
            violations.append(f"求解器源码位于本地工作区之外：{relative_text}")
        elif project := _build_project_for_path(path, workspace):
            active_projects.add(project)

    for project in sorted(active_projects, key=lambda item: item.as_posix()):
        make_files = project / "Make" / "files"
        if not make_files.is_file():
            violations.append(f"本轮构建工程缺少 Make/files：{project}")
            continue
        target_violations = list(_validate_make_files(make_files, solver_bin))
        violations.extend(target_violations)
        if project in built_projects and not target_violations:
            violations.extend(_validate_built_target(make_files))

    if violations:
        result["status"] = "blocked"
        result["summary"] = "coder 本地编译/上传策略审计未通过。"
        result["details"] = list(result.get("details") or []) + sorted(set(violations))
        needs_authorization = any(
            item.startswith("本轮未授权编译：") for item in violations
        )
        result["next_request"] = (
            "人类需明确设置编译授权后重新提交。"
            if needs_authorization
            else "按详情修正本轮构建目标、目录或命令后重新提交；无需重复授权。"
        )
    return result


def _validate_make_files(make_files: Path, solver_bin: Path) -> Iterable[str]:
    violations: List[str] = []
    text = make_files.read_text(encoding="utf-8", errors="replace")
    targets = re.findall(
        r"^\s*(EXE|LIB)\s*=\s*(\S+)", text, flags=re.MULTILINE
    )
    if not targets:
        return [f"{make_files} 缺少显式 EXE 或 LIB 目标。"]
    if len(targets) != 1:
        return [f"{make_files} 必须且只能声明一个 EXE 或 LIB 目标。"]
    kind, target = targets[0]
    if any(
        marker in target
        for marker in (
            "FOAM_USER_APPBIN",
            "FOAM_USER_LIBBIN",
            "FOAM_APPBIN",
            "FOAM_LIBBIN",
            "WM_PROJECT",
        )
    ):
        violations.append(f"禁止的 OpenFOAM 外部 {kind} 目标：{target}")
    else:
        candidate = Path(target)
        if not candidate.is_absolute() or not _inside(
            candidate.resolve(), solver_bin
        ):
            violations.append(
                f"{kind} 必须是 {solver_bin}/ 下的绝对路径：{target}"
            )
    return violations


def _validate_built_target(make_files: Path) -> Iterable[str]:
    text = make_files.read_text(encoding="utf-8", errors="replace")
    targets = re.findall(
        r"^\s*(EXE|LIB)\s*=\s*(\S+)", text, flags=re.MULTILINE
    )
    if len(targets) != 1:
        return []
    kind, target = targets[0]
    path = Path(target)
    if kind == "EXE":
        if not path.is_file() or not os.access(path, os.X_OK):
            return [f"wmake 后未生成可执行 EXE 目标：{path}"]
        return []
    candidates = (
        [path] if path.suffix == ".so" else [path, Path(str(path) + ".so")]
    )
    if not any(candidate.is_file() and _is_elf(candidate) for candidate in candidates):
        return [f"wmake 后未生成 ELF 共享库 LIB 目标：{target}[.so]"]
    return []


def _local_wmake_project(
    command: str, relative: str, absolute: Path, tool: str
) -> Path | None:
    normalized = command.replace("\\", "/")
    roots = [
        re.escape(relative.rstrip("/") + "/src"),
        re.escape(str(absolute / "src")),
    ]
    pattern = (
        r"\bcd\s+['\"]?(?P<project>(?:"
        + "|".join(roots)
        + r")(?:/[^\s;&|()'\"]+)+)['\"]?\s*&&\s*"
        + re.escape(tool)
        + r"\b"
    )
    match = re.search(pattern, normalized)
    if not match:
        return None
    project = Path(match.group("project"))
    if not project.is_absolute():
        project = absolute.parent / project
    project = project.resolve()
    source_root = (absolute / "src").resolve()
    return project if project != source_root and _inside(project, source_root) else None


def _build_project_for_path(path: Path, workspace: Path) -> Path | None:
    source_root = (workspace / "src").resolve()
    if not _inside(path, source_root):
        return None
    current = path if path.is_dir() else path.parent
    while current != source_root and _inside(current, source_root):
        if (current / "Make" / "files").is_file():
            return current
        current = current.parent
    return None


def _is_solver_source(path: Path) -> bool:
    return path.suffix in SOURCE_SUFFIXES or path.as_posix().endswith(
        ("/Make/files", "/Make/options")
    )


def _is_compiled_artifact(path: Path) -> bool:
    if path.suffix in BUILD_SUFFIXES or ".so." in path.name:
        return True
    return _is_elf(path)


def _is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(4) == b"\x7fELF"
    except OSError:
        return False


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _short(value: str, limit: int = 300) -> str:
    return value if len(value) <= limit else value[:limit] + "..."
