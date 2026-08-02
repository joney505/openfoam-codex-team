from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List

COMPILE_COMMAND = re.compile(
    r"(?<![\w.-])(wmake|make|cmake|ninja|gcc|g\+\+|clang|clang\+\+)(?![\w.-])"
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
            if not compile_allowed:
                violations.append(f"本轮未授权编译：{_short(command)}")
                break
            if match.group(1).lower() != "wmake":
                violations.append(f"授权后仍只允许本地 wmake：{_short(command)}")
            elif not _is_local_wmake(command, solver_workspace, workspace):
                violations.append(
                    f"wmake 必须在 {solver_workspace}/src/<solver> 中执行：{_short(command)}"
                )
        if compile_matches and compile_allowed:
            if re.search(r"\bsudo\b|FOAM_USER_APPBIN|WM_PROJECT", command):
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

    for make_files in workspace.rglob("Make/files"):
        violations.extend(_validate_make_files(make_files, solver_bin))

    if violations:
        result["status"] = "blocked"
        result["summary"] = "coder 求解器编译/上传策略审计未通过。"
        result["details"] = list(result.get("details") or []) + sorted(set(violations))
        result["next_request"] = "修正本地编译目录或由人类重新明确授权后再提交。"
    return result


def _validate_make_files(make_files: Path, solver_bin: Path) -> Iterable[str]:
    violations: List[str] = []
    text = make_files.read_text(encoding="utf-8", errors="replace")
    targets = re.findall(r"^\s*EXE\s*=\s*(\S+)", text, flags=re.MULTILINE)
    if not targets:
        return [f"{make_files} 缺少显式 EXE 目标。"]
    for target in targets:
        if "FOAM_USER_APPBIN" in target or "WM_PROJECT" in target:
            violations.append(f"禁止的 OpenFOAM 外部 EXE 目标：{target}")
            continue
        candidate = Path(target)
        if not candidate.is_absolute() or not _inside(candidate.resolve(), solver_bin):
            violations.append(f"EXE 必须是 {solver_bin}/ 下的绝对路径：{target}")
    return violations


def _is_local_wmake(command: str, relative: str, absolute: Path) -> bool:
    normalized = command.replace("\\", "/")
    roots = [re.escape(relative.rstrip("/") + "/src"), re.escape(str(absolute / "src"))]
    pattern = (
        r"\bcd\s+['\"]?(?:"
        + "|".join(roots)
        + r")(?:/[^\s;&|()'\"]+)+['\"]?\s*&&\s*wmake\b"
    )
    return re.search(pattern, normalized) is not None


def _is_solver_source(path: Path) -> bool:
    return path.suffix in SOURCE_SUFFIXES or path.as_posix().endswith(
        ("/Make/files", "/Make/options")
    )


def _is_compiled_artifact(path: Path) -> bool:
    if path.suffix in BUILD_SUFFIXES or ".so." in path.name:
        return True
    try:
        with path.open("rb") as stream:
            return stream.read(4) == b"\x7fELF"
    except OSError:
        return False


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _short(value: str, limit: int = 300) -> str:
    return value if len(value) <= limit else value[:limit] + "..."
