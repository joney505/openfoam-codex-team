from __future__ import annotations

import json
import os
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from .storage import case_paths


class CodexInvocationError(RuntimeError):
    pass


class CodexCliBackend:
    def __init__(self, schema_path: Path, model: Optional[str] = None) -> None:
        self.schema_path = schema_path.resolve()
        self.model = model

    def invoke(self, role: str, case_dir: Path, prompt: str) -> Dict[str, Any]:
        return self._invoke(role, case_dir, prompt, read_only=False)

    def invoke_read_only(
        self, role: str, case_dir: Path, prompt: str
    ) -> Dict[str, Any]:
        return self._invoke(role, case_dir, prompt, read_only=True)

    def _invoke(
        self, role: str, case_dir: Path, prompt: str, *, read_only: bool
    ) -> Dict[str, Any]:
        runtime = case_paths(case_dir)["runtime"]
        run_id = uuid.uuid4().hex
        output_path = runtime / f"{run_id}-{role}-result.json"
        trace_path = runtime / f"{run_id}-{role}-codex.jsonl"
        local_tmp = runtime / "tmp"
        local_tmp.mkdir(exist_ok=True)
        sandbox = (
            "read-only"
            if read_only or role in {"analyzer", "reader"}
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
            "sandbox_workspace_write.network_access=false",
            "--config",
            "sandbox_workspace_write.exclude_slash_tmp=true",
            "--cd",
            str(case_dir.resolve()),
            "--output-schema",
            str(self.schema_path),
            "--output-last-message",
            str(output_path),
        ]
        if self.model:
            command.extend(["--model", self.model])
        environment = os.environ.copy()
        environment["TMPDIR"] = str(local_tmp)
        with trace_path.open("w", encoding="utf-8") as trace:
            process = subprocess.run(
                command,
                input=prompt,
                text=True,
                stdout=trace,
                stderr=subprocess.PIPE,
                env=environment,
                check=False,
            )
        if process.returncode != 0:
            raise CodexInvocationError(
                f"{role} Codex exited {process.returncode}: {process.stderr[-2000:]}"
            )
        try:
            result = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CodexInvocationError(f"Invalid structured output from {role}: {exc}")
        result["_trace_commands"] = _read_trace_commands(trace_path)
        return result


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
