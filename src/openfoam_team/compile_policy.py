from __future__ import annotations

import os
import re
import shlex
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List
from .guard import _digest, _is_time_dir
from .shell_audit import shell_audit_text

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
    # Match complete executable words, not gh.H, ssh_config or path components.
    # Keep interpreter bodies visible: shell_audit_text suppresses only proven data.
    r"(?<![\w./-])(?:[^\s;|&()'\"]*/)?"
    r"(?:git\s+[^\n;|&]{0,200}?(?:push|pull|fetch|remote\s+(?:add|set-url))"
    r"|gh|scp|sftp|ssh|rsync|curl|wget)(?=$|[\s;|&()'\"])",
    re.IGNORECASE,
)
SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".C", ".H"}
BUILD_SUFFIXES = {".o", ".obj", ".a", ".so", ".dep", ".d"}
RELOCATION_COMMAND = re.compile(r"(?<![\w.-])(cp|mv|install|ln)(?![\w.-])")
OBJ_COORDINATE = rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
SURFACE_CHECK_VERTEX = re.compile(rb"v(?:[ \t]+" + OBJ_COORDINATE + rb"){3}[ \t]*\r?\n?")


def _is_surface_check_output(path: Path) -> bool:
    """Foundation surfaceCheck writes an empty file or one OBJ vertex per hit."""
    if path.is_symlink() or path.stat().st_mode & 0o111:
        return False
    with path.open("rb") as stream:
        for line in iter(lambda: stream.readline(256), b""):
            if len(line) == 256 or not SURFACE_CHECK_VERTEX.fullmatch(line):
                return False
    return True


class SolverSourceGuard:
    """Protect solver-like files inside a case from the case writer role."""

    def __init__(self, case_dir: Path) -> None:
        self.case_dir = case_dir.resolve()
        self.backup = (
            self.case_dir / "task" / ".runtime" / f"solver-guard-{uuid.uuid4()}"
        )
        self.before: dict[str, str] = {}

    def capture(self) -> None:
        self.backup.mkdir(parents=True)
        for path in self._protected_files():
            relative = path.relative_to(self.case_dir).as_posix()
            self.before[relative] = _digest(path)
            backup = self.backup / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)

    def restore_violations(self) -> List[str]:
        violations: List[str] = []
        current = {
            path.relative_to(self.case_dir).as_posix(): path
            for path in self._protected_files()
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

    def _protected_files(self) -> List[Path]:
        protected: List[Path] = []
        for path in self._source_candidates():
            if not path.is_file():
                continue
            relative = path.relative_to(self.case_dir)
            if "task/.runtime" in relative.as_posix():
                continue
            if relative == Path("selfInterPoints.obj") and _is_surface_check_output(path):
                continue
            legacy_solver_file = relative.parts[0] == "localSolver"
            if (
                _is_solver_source(path)
                or path.suffix in BUILD_SUFFIXES
                or ".so." in path.name
                or (legacy_solver_file and _is_elf(path))
            ):
                protected.append(path)
        return protected

    def _source_candidates(self):
        for current, directories, files in os.walk(self.case_dir, followlinks=False):
            if Path(current) == self.case_dir:
                directories[:] = [name for name in directories
                                  if name not in {"task", "log", "postProcessing"}
                                  and not name.startswith("processor")
                                  and (name == "0" or not _is_time_dir(name))]
            for name in files:
                yield Path(current) / name


def enforce_coder_policy(
    case_dir: Path,
    result: Dict[str, Any],
    solver_library: str,
    compile_allowed: bool,
) -> Dict[str, Any]:
    workspace = Path(solver_library).resolve()
    solver_artifacts = (workspace / "artifacts").resolve()
    traces = result.pop("_trace_commands", [])
    commands = list(result.get("commands") or []) + list(traces)
    violations: List[str] = []
    active_projects: set[Path] = set()
    built_projects: set[Path] = set()
    unscoped_wmake: list[str] = []
    configured_workspace = Path(solver_library)
    for directory in (
        configured_workspace,
        configured_workspace / "solvers",
        configured_workspace / "src",
        configured_workspace / "artifacts",
    ):
        if directory.is_symlink() or not _inside(
            directory.resolve(), workspace
        ):
            violations.append(f"本地求解器目录是越界符号链接：{directory}")

    for command in commands:
        audit_command = shell_audit_text(command)
        if REMOTE_COMMAND.search(audit_command):
            violations.append(f"禁止远程 Git/网络传输命令：{_short(command)}")
        compile_matches = list(COMPILE_COMMAND.finditer(audit_command))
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
                    audit_command, workspace, tool, match.start("tool")
                )
            ):
                if _unscoped_local_wmake(audit_command, tool, workspace):
                    # Codex command traces omit the tool workdir. Correlate
                    # these calls with this turn's projects and build outputs.
                    unscoped_wmake.append(command)
                else:
                    violations.append(
                        f"{tool} 必须在共享 localSolver/solvers/<project>（求解器）或 "
                        "localSolver/src/<project>（其他模型）中执行："
                        f"{_short(command)}"
                    )
            else:
                active_projects.add(project)
                if tool == "wmake":
                    built_projects.add(project)
        if compile_matches and compile_allowed:
            if re.search(
                r"\bsudo\b|FOAM_(?:USER_)?(?:APP|LIB)BIN|WM_PROJECT", audit_command
            ):
                violations.append(f"编译命令包含禁止的外部/提权目标：{_short(command)}")
            if RELOCATION_COMMAND.search(audit_command):
                violations.append(
                    f"编译命令不得复制、移动或链接产物：{_short(command)}"
                )

    for relative_text in result.get("files_changed") or []:
        relative = Path(relative_text)
        if relative.is_absolute() or ".." in relative.parts:
            violations.append(f"改动文件不是安全的共享库相对路径：{relative_text}")
            continue
        path = (workspace / relative).resolve()
        if _is_solver_source(path) and not _inside(path, workspace):
            violations.append(f"求解器源码位于共享库之外：{relative_text}")
        elif project := _build_project_for_path(path, workspace):
            active_projects.add(project)

    for project in sorted(active_projects, key=lambda item: item.as_posix()):
        make_files = project / "Make" / "files"
        if not make_files.is_file():
            violations.append(f"本轮构建工程缺少 Make/files：{project}")
            continue
        violations.extend(_validate_project_location(make_files, workspace))
        target_violations = list(_validate_make_files(make_files, solver_artifacts))
        violations.extend(target_violations)
        if project in built_projects and not target_violations:
            violations.extend(_validate_built_target(make_files))

    if unscoped_wmake:
        if not active_projects:
            violations.append("wmake/wclean 命令未关联任何 localSolver 工程。")
        else:
            if any(re.search(r"\bwmake\b", item) for item in unscoped_wmake):
                if not any(
                    not list(_validate_built_target(project / "Make" / "files"))
                    for project in active_projects
                    if (project / "Make" / "files").is_file()
                    and not list(_validate_make_files(project / "Make" / "files", solver_artifacts))
                ):
                    violations.append("wmake 后本轮工程均未生成 localSolver/artifacts 内的有效产物。")

    if violations:
        maintenance_request = dict(result) if result.get("status") == "maintenance_required" else None
        result["status"] = "blocked"
        result["summary"] = "coder 本地编译/上传策略审计未通过。"
        result["details"] = list(result.get("details") or []) + sorted(set(violations))
        needs_authorization = any(
            item.startswith("本轮未授权编译：") for item in violations
        )
        result["next_request"] = (
            "人类待办：决定是否允许本地编译。\n"
            "原因：本任务 compile_allowed=false，coder 不能自行扩大权限。\n"
            "允许时：请明确设置编译授权，在 workflow.local.conf 设置 ALLOW_SOLVER_COMPILE=true，执行 ./initialize.sh 后重新提交；"
            "不允许时：回复禁止编译，要求评估原生求解器方案。"
            if needs_authorization
            else "执行责任：coder。修正以下审计问题，按现有授权重新核验构建；"
            "通过后交 writer 接入并完成算例级验证。具体问题见本次 details，命令与证据保留在机器事件中。"
            "不得直接启动生产计算。"
        )
        # Internal routing hint, removed by the orchestrator before persistence.
        # Never retry an unauthorized build or a network/privilege violation.
        repairable = (
            "wmake 必须在", "wclean 必须在", "本轮构建工程缺少 Make/files：",
            "求解器 EXE 必须位于", "运行时库或模型 LIB 必须位于",
            "EXE 必须是", "LIB 必须是", "wmake 后", "wmake/wclean 命令未关联",
        )
        result["_coder_policy_repair"] = compile_allowed and all(
            item.startswith(repairable)
            or re.search(r"/Make/files (?:缺少显式 EXE 或 LIB 目标。|必须且只能声明一个 EXE 或 LIB 目标。)$", item)
            for item in violations
        )
        if maintenance_request and result["_coder_policy_repair"]:
            # Repairable audit failures must not erase a concrete project repair
            # request and send a solver-only role into another build loop.
            result["status"] = "maintenance_required"
            result["summary"] = maintenance_request["summary"]
            result["next_request"] = maintenance_request.get("next_request", "")
            result["_coder_policy_repair"] = False
        if result["status"] != "maintenance_required" and not needs_authorization and not result["_coder_policy_repair"]:
            result["next_request"] = (
                "人类待办：检查以下权限边界问题，决定采用合规的本地方案或暂停。\n"
                "原因：本次包含不能自动重试的审计违规，编排器不会扩大权限；无需手工修改机器 JSON。\n"
                "已有本地编译授权无需重复授权，但不允许写入全局 bin/lib 或执行网络传输。\n"
                "具体违规类别：" + "；".join(sorted({item.split("：", 1)[0] for item in violations})) + "。"
            )
    return result


def _validate_project_location(make_files: Path, workspace: Path) -> Iterable[str]:
    text = make_files.read_text(encoding="utf-8", errors="replace")
    targets = re.findall(r"^\s*(EXE|LIB)\s*=\s*(\S+)", text, flags=re.MULTILINE)
    if len(targets) != 1:
        return []
    kind = targets[0][0]
    project = make_files.parent.parent.resolve()
    required_root = (workspace / ("solvers" if kind == "EXE" else "src")).resolve()
    if not _inside(project, required_root):
        category = "求解器 EXE" if kind == "EXE" else "运行时库或模型 LIB"
        return [f"{category} 必须位于 {required_root}/<project>：{project}"]
    return []


def _validate_make_files(make_files: Path, solver_artifacts: Path) -> Iterable[str]:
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
            candidate.resolve(), solver_artifacts
        ):
            violations.append(
                f"{kind} 必须是 {solver_artifacts}/ 下的绝对路径：{target}"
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


def _local_wmake_project(command: str, absolute: Path, tool: str, position: int | None = None) -> Path | None:
    if position is not None:
        # Resolve each invocation separately, including cd && wclean && wmake.
        # Do not borrow an earlier local cd across a subshell exit or another cd.
        prefix = command[:position]
        changes = list(re.finditer(r"\bcd\s+(['\"]?)([^\s;&|()'\"]+)\1", prefix))
        if changes:
            change = changes[-1]
            between = prefix[change.end():]
            redirect = r"(?:\s*>>?\s*[^\s;&|]+(?:\s*2>&1)?)?"
            if re.fullmatch(r"\s*&&\s*(?:(?:wclean|wmake)(?:\s+(?:libso|-j\s*\d+|\d+))*"
                            + redirect + r"\s*&&\s*)*", between):
                project = Path(change.group(2))
                if not project.is_absolute():
                    project = absolute / project
                project = project.resolve()
                roots = [(absolute / name).resolve() for name in ("src", "solvers")]
                return project if any(project != root and _inside(project, root) for root in roots) else None
            return None
        return None
    normalized = command.replace("\\", "/")
    roots = [
        re.escape(root)
        for root in (
            "src",
            "solvers",
            str(absolute / "src"),
            str(absolute / "solvers"),
        )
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
        project = absolute / project
    project = project.resolve()
    source_roots = [(absolute / name).resolve() for name in ("src", "solvers")]
    return project if any(project != root and _inside(project, root) for root in source_roots) else None


def _unscoped_local_wmake(command: str, tool: str, workspace: Path) -> bool:
    command = command.strip()
    try:
        wrapper = shlex.split(command)
    except ValueError:
        return False
    if len(wrapper) == 3 and wrapper[:2] == ["/bin/bash", "-lc"]:
        command = wrapper[2].strip()
    # A trace may contain a setup heredoc followed by wmake. Only a final,
    # standalone invocation is eligible; an explicit cd must remain local.
    if re.search(r"(?:^|[;&\n])\s*cd\s+([^\s;&|]+)", command):
        return False
    final_line = command.splitlines()[-1].strip()
    match = re.fullmatch(
        rf"{tool}(?:\s+(?:-j\s*\d+|libso|[0-9]+))*"
        r"(?:\s*>>?\s*([^\s;&|]+)\s*2>&1)?", final_line
    )
    if not match:
        return False
    log_path = match.group(1)
    return not log_path or _inside(Path(log_path).resolve(), (workspace / "logs").resolve())


def _build_project_for_path(path: Path, workspace: Path) -> Path | None:
    source_roots = [(workspace / name).resolve() for name in ("src", "solvers")]
    source_root = next((root for root in source_roots if _inside(path, root)), None)
    if source_root is None:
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
