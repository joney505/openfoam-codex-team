from __future__ import annotations

import json
import os
import random
import shlex
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import case_paths, load_config
from .agent_process import run_agent


class CodexInvocationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        attempts: int = 1,
        diagnostic_log: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.diagnostic_log = diagnostic_log
        self.retryable = retryable


_TRANSIENT_MODEL_ERRORS = (
    "failed to refresh available models",
    "timeout waiting for child process to exit",
    "stream disconnected before completion",
    "failed to decode models response",
    "missing field `models`",
    'missing field "models"',
)

_NON_RETRYABLE_TRACE_ERRORS = (
    "invalid_json_schema",
    "invalid_request_error",
    "authentication_error",
    "permission_error",
)


class CodexCliBackend:
    def __init__(self, schema_path: Path, model: Optional[str] = None) -> None:
        self.schema_path = schema_path.resolve()
        self.model = model

    def invoke(
        self,
        role: str,
        case_dir: Path,
        prompt: str,
        workspace_dir: Path | None = None,
    ) -> Dict[str, Any]:
        return self._invoke(
            role, case_dir, prompt, read_only=False, workspace_dir=workspace_dir
        )

    def invoke_read_only(
        self,
        role: str,
        case_dir: Path,
        prompt: str,
        workspace_dir: Path | None = None,
    ) -> Dict[str, Any]:
        return self._invoke(
            role,
            case_dir,
            prompt,
            read_only=True,
            workspace_dir=workspace_dir,
        )

    def _invoke(
        self,
        role: str,
        case_dir: Path,
        prompt: str,
        *,
        read_only: bool,
        workspace_dir: Path | None,
    ) -> Dict[str, Any]:
        paths = case_paths(case_dir)
        runtime = paths["runtime"]
        config = load_config(case_dir)
        max_attempts = int(config["codex_retry_max_attempts"])
        initial_delay = int(config["codex_retry_initial_delay"])
        max_delay = int(config["codex_retry_max_delay"])
        max_total_seconds = int(config["codex_retry_max_total_seconds"])
        invocation_id = uuid.uuid4().hex
        diagnostic_path = (
            paths["workflow_log"] / f"codex-retry-{role}-{invocation_id}.log"
        )
        workspace = (workspace_dir or case_dir).resolve()
        analysis_mode = role == "analyzer" and workspace_dir is not None and not read_only
        if analysis_mode:
            analysis_root = case_dir.resolve() / "analysis"
            if (analysis_root.is_symlink() or not workspace.is_relative_to(analysis_root)
                    or workspace == analysis_root):
                raise CodexInvocationError("analyzer 写权限只能授予算例 analysis/ 的独立子目录")
        local_tmp = (
            workspace / "temp" if workspace_dir is not None else paths["temp"]
        )
        local_tmp.mkdir(exist_ok=True)
        paths["workflow_log"].mkdir(parents=True, exist_ok=True)
        sandbox = (
            "read-only"
            if read_only or role in {"reader", "runner"} or (role == "analyzer" and not analysis_mode)
            else "workspace-write"
        )
        command = [
            "codex",
            "exec",
            "-",
            "--ephemeral",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            sandbox,
            "--config",
            f"sandbox_workspace_write.network_access={str(role == 'writer' and not read_only).lower()}",
            "--config",
            "sandbox_workspace_write.exclude_slash_tmp=true",
            "--cd",
            str(workspace),
            "--output-schema",
            str(self.schema_path),
            "--output-last-message",
            str(runtime / f"{invocation_id}-{role}-result.json"),
        ]
        if self.model:
            command.extend(["--model", self.model])
        if analysis_mode:
            log_dir = case_dir / "log" / "postprocess" / workspace.name
            if not log_dir.resolve().is_relative_to(case_dir.resolve()):
                raise CodexInvocationError("analyzer 日志目录越界")
            log_dir.mkdir(parents=True, exist_ok=True)
            command.extend(["--config", "sandbox_workspace_write.writable_roots=" + json.dumps([str(log_dir.resolve())])])
            prompt += f"\n分析工作目录：{workspace}；唯一额外可写日志目录：{log_dir.resolve()}。原始算例只读。stage_delivery.evidence 中路径仍须相对于原始算例目录，而非分析工作目录。\n"
        environment = os.environ.copy()
        environment["TMPDIR"] = str(local_tmp)
        if analysis_mode:
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
        started = time.monotonic()
        for attempt in range(1, max_attempts + 1):
            attempt_id = f"{invocation_id}-attempt-{attempt}"
            output_path = runtime / f"{attempt_id}-{role}-result.json"
            trace_path = paths["workflow_log"] / f"{attempt_id}-{role}-codex.jsonl"
            attempt_command = list(command)
            output_index = attempt_command.index("--output-last-message") + 1
            attempt_command[output_index] = str(output_path)
            with trace_path.open("w", encoding="utf-8") as trace:
                try:
                    process = run_agent(
                        attempt_command,
                        input=prompt,
                        text=True,
                        stdout=trace,
                        stderr=subprocess.PIPE,
                        env=environment,
                        check=False,
                        timeout=int(config.get("agent_timeout_seconds", 1800)),
                    )
                except subprocess.TimeoutExpired as exc:
                    raise CodexInvocationError(
                        f"{role} 超过 Agent 调用时限；不自动重试，请检查 trace。",
                        attempts=attempt,
                    ) from exc
            if process.returncode == 0:
                try:
                    result = json.loads(output_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise CodexInvocationError(
                        f"{role} 的 Codex CLI 返回了无效的结构化结果：{exc}",
                        attempts=attempt,
                    ) from exc
                result["_trace_commands"] = _read_trace_commands(trace_path)
                if attempt > 1:
                    result.setdefault("details", []).append(
                        f"Codex CLI 模型服务瞬时故障后，第 {attempt} 次尝试成功；"
                        f"诊断日志：{diagnostic_path.relative_to(case_dir)}。"
                    )
                return result

            stderr = process.stderr or ""
            output_nonempty = output_path.is_file() and output_path.stat().st_size > 0
            trace_has_command = _trace_has_command_execution(trace_path)
            trace_error = _read_non_retryable_trace_error(trace_path)
            transient = _is_transient_model_error(stderr)
            retryable = (
                transient
                and not trace_has_command
                and not output_nonempty
                and not trace_error
            )
            _append_retry_diagnostic(
                diagnostic_path,
                role=role,
                attempt=attempt,
                returncode=process.returncode,
                retryable=retryable,
                trace_path=trace_path,
                output_path=output_path,
                stderr=stderr,
                trace_error=trace_error,
            )
            if not retryable:
                reason = (
                    "检测到命令执行记录或其他工具副作用，为避免重复修改文件而禁止自动重试"
                    if trace_has_command
                    else (
                        f"trace 记录了确定性请求错误：{trace_error}"
                        if trace_error
                        else "错误不属于允许自动重试的模型服务瞬时故障"
                    )
                )
                raise CodexInvocationError(
                    f"{role} 的 Codex CLI 调用失败，{reason}；诊断日志："
                    f"{diagnostic_path.relative_to(case_dir)}。",
                    attempts=attempt,
                    diagnostic_log=str(diagnostic_path.relative_to(case_dir)),
                    retryable=False,
                )
            if attempt >= max_attempts:
                break
            delay = min(max_delay, initial_delay * (2 ** (attempt - 1)))
            elapsed = time.monotonic() - started
            remaining = max_total_seconds - elapsed
            if max_total_seconds == 0 or delay > remaining:
                break
            jitter = random.uniform(0, min(3.0, delay * 0.1)) if delay else 0
            if delay + jitter > remaining:
                jitter = max(0.0, remaining - delay)
            _append_retry_wait(diagnostic_path, delay + jitter)
            time.sleep(delay + jitter)

        raise CodexInvocationError(
            f"{role} 的 Codex CLI 在 {attempt} 次尝试后仍无法刷新或解析模型列表；"
            f"诊断日志：{diagnostic_path.relative_to(case_dir)}。",
            attempts=attempt,
            diagnostic_log=str(diagnostic_path.relative_to(case_dir)),
            retryable=True,
        )


def _is_transient_model_error(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(pattern in lowered for pattern in _TRANSIENT_MODEL_ERRORS)


def _trace_has_command_execution(trace_path: Path) -> bool:
    try:
        content = trace_path.read_text(encoding="utf-8")
    except OSError:
        return True
    for line in content.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return True
        if not isinstance(event, dict):
            return True
        if event.get("type") not in {
            None, "thread.started", "turn.started", "turn.completed", "turn.failed",
            "error", "item.started", "item.updated", "item.completed",
        }:
            return True
        item = event.get("item")
        if item is not None and (
            not isinstance(item, dict)
            or item.get("type") not in {"reasoning", "agent_message", "todo_list", "error"}
        ):
            return True
    return False


def _read_non_retryable_trace_error(trace_path: Path) -> str:
    try:
        lines = trace_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            lowered = line.lower()
            for marker in _NON_RETRYABLE_TRACE_ERRORS:
                if marker in lowered:
                    return marker
            continue
        if event.get("type") not in {"error", "turn.failed"}:
            continue
        raw_error = event.get("error")
        if isinstance(raw_error, dict):
            message = raw_error.get("message", "")
        else:
            message = event.get("message", raw_error or "")
        if not isinstance(message, str):
            message = json.dumps(message, ensure_ascii=False)
        lowered = message.lower()
        for marker in _NON_RETRYABLE_TRACE_ERRORS:
            if marker in lowered:
                return marker
    return ""


def _append_retry_diagnostic(
    path: Path,
    *,
    role: str,
    attempt: int,
    returncode: int,
    retryable: bool,
    trace_path: Path,
    output_path: Path,
    stderr: str,
    trace_error: str,
) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] "
            f"role={role} attempt={attempt} returncode={returncode} "
            f"retryable={str(retryable).lower()}\n"
            f"trace={trace_path}\noutput={output_path}\n"
            f"trace_error={trace_error}\nstderr:\n{stderr}\n\n"
        )


def _append_retry_wait(path: Path, seconds: float) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"retry_wait_seconds={seconds:.3f}\n\n")


def _read_trace_commands(trace_path: Path) -> list[str]:
    commands: list[str] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item") or {}
        if item.get("type") == "command_execution":
            raw_command = item.get("command")
            if isinstance(raw_command, str):
                command = raw_command
            elif isinstance(raw_command, list) and all(
                isinstance(part, str) for part in raw_command
            ):
                command = shlex.join(raw_command)
            else:
                continue
            if command and command not in commands:
                commands.append(command)
    return commands


# Optional API/SDK alternative, deliberately inactive. The default workflow above
# uses the authenticated local Codex CLI. To switch later, implement the same
# invoke(role, case_dir, prompt) -> dict contract with the official Codex SDK:
#
# from openai_codex import Codex, Sandbox
#
# with Codex() as codex:
#     thread = codex.thread_start(
#         model="YOUR_CODEX_MODEL",
#         sandbox=(Sandbox.read_only if role == "analyzer"
#                  else Sandbox.workspace_write),
#         cwd=str(case_dir),
#     )
#     result = thread.run(prompt)
#     payload = json.loads(result.final_response)
#
# The Python Codex SDK requires Python >=3.10 and can be installed separately with:
# pip install openai-codex
#
# Lower-level Responses API syntax can also be retained for a future remote
# backend. Unlike Codex CLI/SDK, it does not gain shell and filesystem tools by
# itself; those tools and their approval policy must be implemented separately:
#
# from openai import OpenAI
#
# client = OpenAI()  # reads OPENAI_API_KEY
# schema = json.loads(Path("schemas/agent_result.schema.json").read_text())
# response = client.responses.create(
#     model="YOUR_API_MODEL",
#     instructions="Apply the selected role policy.",
#     input=prompt,
#     text={
#         "format": {
#             "type": "json_schema",
#             "name": "openfoam_agent_handoff",
#             "schema": schema,
#             "strict": True,
#         }
#     },
# )
# payload = json.loads(response.output_text)
