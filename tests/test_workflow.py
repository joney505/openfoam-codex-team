import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.codex_backend import (
    CodexCliBackend,
    CodexInvocationError,
    _read_trace_commands,
)
from openfoam_team.cli import main as cli_main
from openfoam_team.case_conditions import (
    CASE_CONDITIONS_HEADINGS,
    enforce_case_conditions_contract,
    validate_case_conditions_document,
)
from openfoam_team.agent_status import (
    human_status,
    read_agent_status,
    write_agent_status,
)
from openfoam_team.compile_policy import SolverSourceGuard, enforce_coder_policy
from openfoam_team.force_coeffs import (
    detect_force_coeffs_capability,
    parse_force_coefficients,
)
from openfoam_team.force_discovery import discover_force_coeffs
from openfoam_team.guard import RunnerGuard
from openfoam_team.run_store import RunStore
from openfoam_team.log_policy import prune_workflow_logs
from openfoam_team.log_analysis import analyze_existing_log, resolve_log_file
from openfoam_team.lifecycle import resume_workflow, shutdown_workflow
from openfoam_team.mineru import _materialize_response, prepare_reader_materials
from openfoam_team.performance_report import load_performance_report
from openfoam_team.solver_evidence import collect_solver_evidence, write_run_evidence
from openfoam_team.solver_registry import catalog_summary, record_build_attempt, register_solver_result
from openfoam_team.stage_index import write_stage_index
from openfoam_team.postprocessing_evidence import collect_postprocessing_evidence
from openfoam_team.prompts import CHINESE_OUTPUT_REQUIREMENT, build_prompt
from openfoam_team.service import make_service_files
from openfoam_team.storage import (
    append_event,
    append_history,
    initialize_case,
    load_config,
    reader_materials_manifest,
    save_reader_materials_manifest,
    validate_reader_directories,
)
from openfoam_team.submission import (
    list_submissions,
    queue_submission,
    recover_stale_submissions,
    run_job,
)
from openfoam_team.timestep import (
    assess_risks,
    collect_timestep_reference_evidence,
    detect_timestep_capability,
    latest_pending_adjustment,
    parse_solver_log,
    read_timestep_controls,
    review_timestep,
    validate_recommendation,
    verify_timestep,
)
from openfoam_team.watcher import monitor_run, validate_run_command
from openfoam_team.workflow import (
    _destination,
    _invoke_persistent,
    build_workflow,
    continue_after_run,
    enforce_reader_result,
    enforce_script_contracts,
    plan_reader_entry,
    resolve_entry_agent,
)
from openfoam_team.validation import case_manifest
from openfoam_team.solver_registry import environment_identity
from openfoam_team.guard import _digest


def record_preflight_fixture(case):
    """Synthetic evidence for graph unit tests; real commands are integration-tested."""
    checks = {}
    for name in ("dictionaries", "mesh", "smoke"):
        log = case / "log" / "workflow" / f"preflight-{name}.log"
        log.write_text("unit-test evidence\n")
        checks[name] = {"passed": True, "log": str(log.relative_to(case)), "sha256": _digest(log)}
    from openfoam_team.validation import solver_identity
    checks["smoke"].update(steps_requested=10, steps_observed=10)
    checks["dictionaries"]["recursive"] = True
    report = case / "task" / "validation" / "preflight.json"
    report.parent.mkdir(exist_ok=True)
    report.write_text(json.dumps({"schema": "openfoam-preflight/v1", "status": "passed",
                                  "environment": environment_identity(), "checks": checks, "solver": solver_identity("/bin/bash"),
                                  "inputs": case_manifest(case)}))


def result(status, summary):
    return {
        "status": status,
        "summary": summary,
        "details": [],
        "files_changed": [],
        "commands": [],
        "log_files": [],
        "next_request": "",
        "run_command": "",
        "timeout_seconds": 0,
        "request_or_discovery": [],
        "data_or_evidence": [],
        "source_analysis": [],
    }


def write_contract_scripts(case_dir, run_body="pimpleFoam"):
    document = case_dir / "task" / "case_conditions.md"
    if document.is_file():
        document.write_text(document.read_text().replace("| 文档状态 | 待建立 |", "| 文档状态 | 测试夹具 |"))
    (case_dir / "run_case.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        "mkdir -p log\n"
        "exec 9>log/run_case.lock\nflock -n 9\n"
        "start_from=$(foamDictionary system/controlDict -entry startFrom -value)\n"
        "[[ $start_from == latestTime ]]\nprocessor_pattern='processor[0-9]*'\n"
        "endTime=$(foamDictionary system/controlDict -entry endTime -value)\n"
        "purpose=${OPENFOAM_TEAM_RUN_PURPOSE:-production}\n"
        "policy=${OPENFOAM_TEAM_RECONSTRUCT_POLICY:-latest}\n"
        "main() {\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=mesh status=skipped reason=already_validated'\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=decompose status=skipped reason=serial_fixture'\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=solve status=start'\n"
        f"{run_body}\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=solve status=completed'\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=reconstruct status=start'\n"
        "if [[ $purpose == production && $policy == latest ]]; then reconstructPar -latestTime -newTimes; fi\n"
        "echo 'OPENFOAM_TEAM_STAGE stage=reconstruct status=completed'\n"
        "echo 'OPENFOAM_TEAM_HANDOFF target=human status=ready'\n"
        "}\n"
        "if [[ ${OPENFOAM_TEAM_MANAGED:-0} == 1 ]]; then\n"
        "    main\n"
        "else\n"
        "    [[ ! -f log/run-direct.log ]] || "
        "mv -f log/run-direct.log log/run-direct.previous.log\n"
        "    main 2>&1 | tee -a log/run-direct.log\n"
        "fi\n"
    )
    (case_dir / "validate_mesh.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        "blockMesh > log/blockMesh.log 2>&1\n"
        "checkMesh > log/checkMesh.log 2>&1\n"
    )
    (case_dir / "clean_case.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        "find . -maxdepth 1 -type d -name 'processor*' -print\n"
    )
    for name in ("run_case.sh", "validate_mesh.sh", "clean_case.sh"):
        (case_dir / name).chmod(0o755)
    record_preflight_fixture(case_dir)


class FakeBackend:
    def invoke(self, role, case_dir, prompt):
        if role == "writer":
            write_contract_scripts(case_dir)
            return result("ready_for_run", "case ready")
        if role == "runner":
            return result("completed", "run complete")
        raise AssertionError(f"unexpected role: {role}")


class FakeAnalyzerBackend:
    def invoke(self, role, case_dir, prompt):
        if role == "analyzer":
            return result("validated", "validated result")
        raise AssertionError(f"unexpected role: {role}")


class FakeReaderBackend(FakeBackend):
    def __init__(self):
        self.roles = []

    def invoke(self, role, case_dir, prompt):
        self.roles.append(role)
        if role == "reader":
            value = result("evidence_ready", "reference evidence extracted")
            value["request_or_discovery"] = [
                "人类要求提取入口速度和实验验证数据。"
            ]
            value["data_or_evidence"] = [
                "入口速度为 5 m/s，实验不确定度为 2%。"
            ]
            value["source_analysis"] = [
                "references/paper.md 第 2 节表 1：速度列；第 4 节：不确定度说明。"
            ]
            self.reader_prompt = prompt
            return value
        return super().invoke(role, case_dir, prompt)


class FakeOnDemandReaderBackend:
    def __init__(self):
        self.roles = []
        self.writer_calls = 0

    def invoke(self, role, case_dir, prompt):
        self.roles.append(role)
        if role == "writer":
            self.writer_calls += 1
            if self.writer_calls == 1:
                value = result("need_evidence", "need benchmark data")
                value["next_request"] = (
                    "查找 Re=100 时的 Strouhal 数、数据不确定性和原始表格位置。"
                )
                return value
            write_contract_scripts(case_dir)
            return result("ready_for_run", "case ready with evidence")
        if role == "reader":
            value = result("evidence_ready", "benchmark located")
            value["request_or_discovery"] = [
                "writer 请求 Re=100 的 Strouhal 数和不确定性。"
            ]
            value["data_or_evidence"] = ["St=0.164，报告不确定性 +/-0.003。"]
            value["source_analysis"] = [
                "references/benchmark.csv 第 12 行，Re=100、St 和 uncertainty 列。"
            ]
            return value
        if role == "runner":
            return result("completed", "run complete")
        raise AssertionError(f"unexpected role: {role}")


class FakeLaunchBackend:
    def invoke(self, role, case_dir, prompt):
        if role == "writer":
            write_contract_scripts(case_dir)
            return result("ready_for_run", "case ready")
        if role == "runner":
            value = result("launch_requested", "launch")
            value["run_command"] = "bash run_case.sh"
            value["timeout_seconds"] = 5
            return value
        raise AssertionError(f"unexpected role: {role}")


class FakeTimestepBackend:
    def __init__(self):
        self.recommendation = None

    def invoke(self, role, case_dir, prompt):
        if role == "analyzer":
            value = {
                "status": "proposal_ready",
                "summary": "increase within configured limit",
                "action": "set_max_co",
                "max_co": 0.8,
                "delta_t": None,
                "risk_level": "low",
                "evidence": ["stable recent window"],
                "reference_constraint": {
                    "status": "none",
                    "quantity": None,
                    "value": None,
                    "unit": None,
                    "applicability": "uncertain",
                    "source_path": None,
                    "source_location": None,
                },
            }
            self.recommendation = value
            return dict(value)
        if role == "writer":
            value = json.loads(prompt.rsplit("建议：", 1)[1])
            value["status"] = (
                "rollback_approved"
                if value["action"] == "rollback"
                else "apply_approved"
            )
            return value
        raise AssertionError(f"unexpected role: {role}")


def force_discovery_result(status="ready"):
    return {
        "status": status,
        "summary": "cylinder references derived from case geometry",
        "patches": ["cylinder"],
        "rho_inf": 998.2,
        "u_inf": 5.0,
        "area_ref": 0.02,
        "length_ref": 0.1,
        "center": [0.0, 0.0, 0.0],
        "lift_direction": [0.0, 1.0, 0.0],
        "drag_direction": [1.0, 0.0, 0.0],
        "pitch_axis": [0.0, 0.0, 1.0],
        "confidence": "high",
        "evidence": ["constant/polyMesh/boundary: cylinder is a wall patch"],
        "calculations": ["Aref = diameter 0.1 m * span 0.2 m = 0.02 m2"],
        "risks": [],
        "ambiguous_parameters": [],
        "candidates": [],
    }


class FakeForceDiscoveryBackend:
    def __init__(self, analyzer=None, writer=None):
        self.analyzer = analyzer or force_discovery_result()
        self.writer = writer or {**force_discovery_result(), "status": "approved"}
        self.roles = []

    def invoke(self, role, case_dir, prompt):
        self.roles.append(role)
        return dict(self.analyzer if role == "analyzer" else self.writer)

    def invoke_read_only(self, role, case_dir, prompt):
        return self.invoke(role, case_dir, prompt)


class WorkflowTests(unittest.TestCase):
    def test_performance_report_is_opt_in_and_compacted_for_agents(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / "agent_report" / "report.json"
            profile.parent.mkdir()
            profile.write_text(
                json.dumps(
                    {
                        "schema": "cpu-openfoam-benchmark/agent-report/v1",
                        "status": "partial",
                        "generated_at": "2026-09-22T10:00:00+08:00",
                        "topology": {"available_logical_cpus": 16},
                        "openfoam": {"status": "PARTIAL", "scaling": []},
                        "recommendation": {"ranks": 8, "validated_by_openfoam_scaling": False},
                        "unrelated_payload": "must not enter prompt",
                    }
                ),
                encoding="utf-8",
            )
            disabled = load_performance_report(
                {"use_performance_report": False, "performance_report_dir": temp}
            )
            self.assertFalse(disabled["enabled"])
            enabled = load_performance_report(
                {"use_performance_report": True, "performance_report_dir": temp}
            )
            self.assertEqual(enabled["recommendation"]["ranks"], 8)
            self.assertFalse(enabled["recommendation"]["validated_by_openfoam_scaling"])
            self.assertNotIn("unrelated_payload", enabled)

    def test_performance_report_directory_is_configurable(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp) / "case"
            case.mkdir()
            paths = initialize_case(case, [], use_performance_report=True, performance_report_dir=temp)
            self.assertEqual(
                load_config(case)["performance_report_dir"], temp,
            )
            self.assertFalse(paths["case_conditions"].is_symlink())

    def test_performance_report_missing_is_non_fatal(self):
        with tempfile.TemporaryDirectory() as temp:
            report = load_performance_report(
                {"use_performance_report": True, "performance_report_dir": temp}
            )
            self.assertTrue(report["enabled"])
            self.assertIn("不存在", report["status"])

    def test_case_conditions_template_is_created_and_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp) / "case-a"
            case.mkdir()
            paths = initialize_case(case, [])
            document = paths["case_conditions"]
            text = document.read_text(encoding="utf-8")
            self.assertEqual(validate_case_conditions_document(case), [])
            self.assertTrue(all(heading in text for heading in CASE_CONDITIONS_HEADINGS))
            self.assertEqual(
                load_config(case)["human_case_conditions"],
                "task/case_conditions.md",
            )

            document.write_text(text.replace("待建立", "已核对", 1), encoding="utf-8")
            initialize_case(case, [])
            self.assertIn("已核对", document.read_text(encoding="utf-8"))

    def test_writer_must_sync_case_conditions_after_condition_change(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            value = result("ready_for_run", "工况已修改")
            value["files_changed"] = ["system/controlDict"]
            blocked = enforce_case_conditions_contract(case, value)
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("task/case_conditions.md", blocked["details"][0])

            value["files_changed"].append("task/case_conditions.md")
            document = case / "task" / "case_conditions.md"
            document.write_text(document.read_text().replace("| 文档状态 | 待建立 |", "| 文档状态 | 已核对 |"))
            approved = enforce_case_conditions_contract(case, value)
            self.assertEqual(approved["status"], "ready_for_run")

    def test_case_conditions_fixed_headings_are_enforced(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            document = case / "task" / "case_conditions.md"
            document.write_text("# 自由格式工况\n", encoding="utf-8")
            errors = validate_case_conditions_document(case)
            self.assertTrue(any("固定章节" in item for item in errors))

    def test_case_shutdown_stops_records_and_blocks_new_submission(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            root = Path(__file__).resolve().parents[1]
            job_path = case / "task" / ".runtime" / "submission-paused.json"
            job_path.write_text(
                json.dumps(
                    {
                        "task_id": "paused",
                        "status": "queued",
                        "worker_pid": None,
                    }
                )
            )
            store = RunStore(case)
            run = store.create("paused", "request", "bash run_case.sh", 0, 3, 0, None)

            value = shutdown_workflow(case, grace_seconds=0)

            self.assertEqual(value["status"], "suspended")
            self.assertTrue((case / "task" / ".runtime" / "workflow-shutdown.json").is_file())
            self.assertEqual(json.loads(job_path.read_text())["status"], "cancelled")
            self.assertEqual(store.get(run["run_id"])["status"], "stopped")
            self.assertIn("已暂停", human_status(case))
            with self.assertRaisesRegex(RuntimeError, "工作流已暂停"):
                queue_submission(
                    case,
                    "request",
                    root / "schemas" / "agent_result.schema.json",
                    3,
                    None,
                    0,
                    False,
                )

            with patch(
                "openfoam_team.watcher.recover_active",
                return_value={"recovered": 1, "interrupted": 0},
            ):
                resumed = resume_workflow(case)
            self.assertEqual(resumed["status"], "active")
            self.assertFalse((case / "task" / ".runtime" / "workflow-shutdown.json").exists())
            self.assertEqual(resumed["recovered"], 1)

    def test_case_shutdown_terminates_recorded_submission_session(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            worker = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(60)",
                    "openfoam_team.submission",
                ],
                cwd=case,
                start_new_session=True,
            )
            try:
                job_path = case / "task" / ".runtime" / "submission-live.json"
                job_path.write_text(
                    json.dumps(
                        {
                            "task_id": "live",
                            "status": "running",
                            "worker_pid": worker.pid,
                        }
                    )
                )
                value = shutdown_workflow(case, grace_seconds=1)
                worker.wait(timeout=3)
                self.assertIn("live", value["submissions_stopped"])
                self.assertIsNotNone(worker.returncode)
            finally:
                if worker.poll() is None:
                    worker.terminate()
                    worker.wait(timeout=3)

    @patch("openfoam_team.mineru._call_mineru", side_effect=OSError("offline test"))
    def test_mineru_preprocessor_uses_cached_output_and_original_source(self, _call):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], mineru_retry_initial_delay=0, mineru_retry_max_delay=0)
            references = case / "references"
            references.mkdir()
            source = references / "paper.docx"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr(
                    "word/document.xml",
                    "<document><p>Velocity 5 m/s</p></document>",
                )
            first = prepare_reader_materials(case, ["references"], "")
            self.assertEqual(first["status"], "fallback")
            self.assertTrue(first["parsed_files"])
            self.assertTrue((case / first["parsed_files"][0]).is_file())
            self.assertEqual(
                first["source_map"][0]["source"], "references/paper.docx"
            )
            self.assertEqual(
                first["source_map"][0]["parsed_file"], first["parsed_files"][0]
            )
            manifest = reader_materials_manifest(case, ["references"])
            self.assertEqual(len(manifest["files"]), 1)
            second = prepare_reader_materials(case, ["references"], "")
            self.assertEqual(second["parsed_files"], first["parsed_files"])

    def test_mineru_preprocessor_retries_then_falls_back(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(
                case,
                [],
                mineru_retry_max_attempts=3,
                mineru_retry_initial_delay=0,
                mineru_retry_max_delay=0,
            )
            references = case / "references"
            references.mkdir()
            (references / "notes.html").write_text(
                "<html><body>Reynolds number 100</body></html>", encoding="utf-8"
            )
            with patch("openfoam_team.mineru._call_mineru", side_effect=OSError("offline")) as call, patch(
                "openfoam_team.mineru.time.sleep"
            ) as sleep:
                prepared = prepare_reader_materials(case, ["references"], "")
            self.assertEqual(call.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(prepared["status"], "fallback")
            self.assertIn("fallback", prepared["sources"][0]["parser"])

    def test_mineru_rejects_nested_error_response(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "out"
            output.mkdir()
            response = {
                "result": {
                    "content": [
                        {"type": "text", "text": '{"status":"error","message":"timed out"}'}
                    ]
                }
            }
            with self.assertRaises(RuntimeError):
                _materialize_response(output, "paper.pdf", response)

    def test_mineru_prefers_markdown_over_image_output(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "out"
            output.mkdir()
            (output / "aaa_image.jpg").write_bytes(b"image")
            (output / "full.md").write_text("# Paper\n", encoding="utf-8")
            selected = _materialize_response(output, "paper.pdf", {"result": {}})
            self.assertEqual(selected.name, "full.md")

    @patch("openfoam_team.mineru._call_mineru", side_effect=OSError("offline test"))
    def test_mineru_cache_invalidates_when_source_changes(self, _call):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], mineru_retry_initial_delay=0, mineru_retry_max_delay=0)
            references = case / "references"
            references.mkdir()
            source = references / "notes.html"
            source.write_text("<p>first</p>", encoding="utf-8")
            first = prepare_reader_materials(case, ["references"], "")
            source.write_text("<p>second</p>", encoding="utf-8")
            second = prepare_reader_materials(case, ["references"], "")
            self.assertNotEqual(first["sources"][0]["source_sha256"], second["sources"][0]["source_sha256"])
            self.assertNotEqual(first["parsed_files"][0], second["parsed_files"][0])

    @patch("openfoam_team.mineru.time.sleep", return_value=None)
    @patch("openfoam_team.mineru._call_mineru", side_effect=OSError("offline test"))
    def test_mineru_batch_limit_does_not_drop_sources(self, _call, _sleep):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], mineru_max_batch_files=1)
            references = case / "references"
            references.mkdir()
            for name in ("one.html", "two.html", "three.html"):
                (references / name).write_text(f"<p>{name}</p>", encoding="utf-8")
            prepared = prepare_reader_materials(case, ["references"], "")
            self.assertEqual(len(prepared["sources"]), 3)
            self.assertEqual(len(prepared["parsed_files"]), 3)

    def test_codex_transient_model_error_retries_before_tools_run(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(
                case,
                [],
                codex_retry_initial_delay=0,
                codex_retry_max_delay=0,
            )
            schema = case / "schema.json"
            schema.write_text("{}")
            calls = []

            def fake_run(command, **kwargs):
                calls.append(list(command))
                if len(calls) < 3:
                    return subprocess.CompletedProcess(
                        command,
                        1,
                        stderr="failed to refresh available models: timeout waiting for child process to exit",
                    )
                output = Path(command[command.index("--output-last-message") + 1])
                output.write_text(json.dumps(result("ready_for_run", "完成")))
                return subprocess.CompletedProcess(command, 0, stderr="")

            backend = CodexCliBackend(schema)
            with patch("openfoam_team.codex_backend.run_agent", fake_run), patch(
                "openfoam_team.codex_backend.time.sleep"
            ) as sleep:
                value = backend.invoke("coder", case, "test")

            self.assertEqual(len(calls), 3)
            self.assertEqual(sleep.call_count, 2)
            outputs = [
                command[command.index("--output-last-message") + 1]
                for command in calls
            ]
            self.assertEqual(len(set(outputs)), 3)
            self.assertIn("第 3 次尝试成功", value["details"][-1])
            retry_logs = list((case / "log" / "workflow").glob("codex-retry-*.log"))
            self.assertEqual(len(retry_logs), 1)
            self.assertIn("attempt=2", retry_logs[0].read_text())

    def test_codex_retry_is_blocked_after_any_command_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = case / "schema.json"
            schema.write_text("{}")

            def fake_run(command, **kwargs):
                kwargs["stdout"].write(
                    json.dumps(
                        {"item": {"type": "command_execution", "command": "pwd"}}
                    )
                    + "\n"
                )
                kwargs["stdout"].flush()
                return subprocess.CompletedProcess(
                    command, 1, stderr="failed to refresh available models"
                )

            backend = CodexCliBackend(schema)
            with patch(
                "openfoam_team.codex_backend.run_agent", side_effect=fake_run
            ) as run:
                with self.assertRaisesRegex(
                    CodexInvocationError, "检测到命令执行记录"
                ):
                    backend.invoke("coder", case, "test")
            self.assertEqual(run.call_count, 1)

    def test_codex_non_transient_error_is_not_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = case / "schema.json"
            schema.write_text("{}")
            process = subprocess.CompletedProcess(
                ["codex"], 1, stderr="authentication failed: unauthorized"
            )
            backend = CodexCliBackend(schema)
            with patch(
                "openfoam_team.codex_backend.run_agent", return_value=process
            ) as run:
                with self.assertRaisesRegex(
                    CodexInvocationError, "不属于允许自动重试"
                ):
                    backend.invoke("analyzer", case, "test")
            self.assertEqual(run.call_count, 1)

    def test_codex_trace_schema_error_overrides_transient_stderr(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = case / "schema.json"
            schema.write_text("{}")

            def fake_run(command, **kwargs):
                message = json.dumps(
                    {
                        "error": {
                            "message": "Invalid schema for response_format",
                            "type": "invalid_request_error",
                            "code": "invalid_json_schema",
                        }
                    }
                )
                kwargs["stdout"].write(
                    json.dumps({"type": "error", "message": message}) + "\n"
                )
                kwargs["stdout"].flush()
                return subprocess.CompletedProcess(
                    command,
                    1,
                    stderr=(
                        "failed to refresh available models: "
                        "timeout waiting for child process to exit"
                    ),
                )

            backend = CodexCliBackend(schema)
            with patch(
                "openfoam_team.codex_backend.run_agent", side_effect=fake_run
            ) as run, patch("openfoam_team.codex_backend.time.sleep") as sleep:
                with self.assertRaisesRegex(
                    CodexInvocationError, "trace 记录了确定性请求错误"
                ) as caught:
                    backend.invoke("writer", case, "test")

            self.assertEqual(run.call_count, 1)
            self.assertEqual(sleep.call_count, 0)
            self.assertFalse(caught.exception.retryable)
            diagnostic = case / caught.exception.diagnostic_log
            self.assertIn("invalid_json_schema", diagnostic.read_text())

    def test_codex_transient_error_stops_at_configured_attempt_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(
                case,
                [],
                codex_retry_max_attempts=2,
                codex_retry_initial_delay=0,
                codex_retry_max_delay=0,
            )
            schema = case / "schema.json"
            schema.write_text("{}")
            process = subprocess.CompletedProcess(
                ["codex"], 1, stderr="stream disconnected before completion"
            )
            backend = CodexCliBackend(schema)
            with patch(
                "openfoam_team.codex_backend.run_agent", return_value=process
            ) as run, patch("openfoam_team.codex_backend.time.sleep"):
                with self.assertRaisesRegex(CodexInvocationError, "2 次尝试") as caught:
                    backend.invoke("reader", case, "test")
            self.assertEqual(run.call_count, 2)
            self.assertTrue(caught.exception.retryable)
            self.assertTrue(caught.exception.diagnostic_log)

    def test_codex_retry_respects_total_time_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(
                case,
                [],
                codex_retry_max_attempts=3,
                codex_retry_initial_delay=15,
                codex_retry_max_delay=60,
                codex_retry_max_total_seconds=10,
            )
            schema = case / "schema.json"
            schema.write_text("{}")
            process = subprocess.CompletedProcess(
                ["codex"], 1, stderr="failed to decode models response"
            )
            backend = CodexCliBackend(schema)
            with patch(
                "openfoam_team.codex_backend.run_agent", return_value=process
            ) as run, patch("openfoam_team.codex_backend.time.sleep") as sleep:
                with self.assertRaisesRegex(CodexInvocationError, "1 次尝试"):
                    backend.invoke("coder", case, "test")
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()

    def test_agent_prompts_require_chinese_human_readable_records(self):
        prompt = build_prompt(
            role="coder",
            case_dir=Path("/tmp/example-case"),
            task_id="language-policy",
            request="prepare case",
            events=[],
            primary_run_script="run_case.sh",
            mesh_validation_script="validate_mesh.sh",
            clean_script="clean_case.sh",
            runner_scripts=["run_case.sh"],
            solver_library="/tmp/localSolver",
            compile_allowed=False,
            reader_directories=[],
            reader_request="",
        )

        self.assertIn(CHINESE_OUTPUT_REQUIREMENT, prompt)
        self.assertIn("summary、details、next_request", prompt)
        self.assertIn("命令、文件路径、配置键", prompt)

    def test_reader_prompt_uses_parsed_text_as_primary_input(self):
        prompt = build_prompt(
            role="reader",
            case_dir=Path("/tmp/example-case"),
            task_id="reader-input-policy",
            request="提取参考参数",
            events=[],
            primary_run_script="run_case.sh",
            mesh_validation_script="validate_mesh.sh",
            clean_script="clean_case.sh",
            runner_scripts=["run_case.sh"],
            solver_library="/tmp/localSolver",
            compile_allowed=False,
            reader_directories=["references"],
            reader_request="查找速度依据",
            reader_parsed_files=["papers/mineru_output/hash/paper.md"],
            reader_source_map=[
                {
                    "source": "references/paper.pdf",
                    "parsed_file": "papers/mineru_output/hash/paper.md",
                    "parser": "mineru",
                    "status": "success",
                }
            ],
        )

        self.assertIn("解析文本是唯一的全文检索和通读主输入", prompt)
        self.assertIn("不得再对对应原始 PDF", prompt)
        self.assertIn('"source": "references/paper.pdf"', prompt)
        self.assertIn("最小必要范围", prompt)

    def test_reader_evidence_requires_original_source_location(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            (references / "paper.pdf").write_bytes(b"pdf")
            parsed = case / "papers" / "mineru_output" / "hash" / "paper.md"
            parsed.parent.mkdir(parents=True)
            parsed.write_text("Velocity 5 m/s", encoding="utf-8")
            value = result("evidence_ready", "找到入口速度")
            value["request_or_discovery"] = ["查找入口速度。"]
            value["data_or_evidence"] = ["入口速度为 5 m/s。"]
            value["source_analysis"] = [
                "`papers/mineru_output/hash/paper.md` 第 2 行。"
            ]

            checked = enforce_reader_result(
                case,
                value,
                "查找入口速度",
                ["references"],
                [
                    {
                        "source": "references/paper.pdf",
                        "parsed_file": "papers/mineru_output/hash/paper.md",
                    }
                ],
            )

            self.assertEqual(checked["status"], "blocked")
            self.assertIn("原始获准材料", checked["summary"])

    def test_trace_audit_reads_only_executed_command(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            trace = root / "trace.jsonl"
            events = [
                {
                    "item": {
                        "type": "command_execution",
                        "command": "sed -n '1,240p' SKILL.md",
                        "aggregated_output": "wmake && git push origin main",
                    }
                },
                {
                    "item": {
                        "type": "command_execution",
                        "command": "sed -n '1,240p' SKILL.md",
                        "aggregated_output": "completed",
                    }
                },
                {
                    "item": {
                        "type": "command_execution",
                        "command": ["git", "status", "--short"],
                        "aggregated_output": "curl wget gcc",
                    }
                },
            ]
            trace.write_text("\n".join(json.dumps(event) for event in events))
            commands = _read_trace_commands(trace)
            self.assertEqual(
                commands,
                ["sed -n '1,240p' SKILL.md", "git status --short"],
            )

            case = root / "case"
            case.mkdir()
            initialize_case(case, [])
            audited = result("ready_for_run", "safe trace")
            audited["_trace_commands"] = commands
            enforce_coder_policy(case, audited, "localSolver", False)
            self.assertEqual(audited["status"], "ready_for_run")

    def test_workflow_script_suite_is_complete_and_executable(self):
        root = Path(__file__).resolve().parents[1]
        scripts = root / "workflow_scripts"
        expected = {
            "agent_status.sh",
            "analyze_log.sh",
            "check_environment.sh",
            "discover_force_coeffs.sh",
            "initialize.sh",
            "install_recovery_service.sh",
            "list_runs.sh",
            "run_progress.sh",
            "monitor.sh",
            "recover.sh",
            "service_status.sh",
            "stop_run.sh",
            "submit_adjustment.sh",
            "submit_task.sh",
            "test_project.sh",
            "review_timestep.sh",
            "shutdown_workflow.sh",
            "resume_workflow.sh",
        }
        for name in expected:
            path = scripts / name
            self.assertTrue(path.is_file(), name)
            self.assertTrue(path.stat().st_mode & 0o100, name)
        workflow_config = (scripts / "workflow.conf").read_text()
        self.assertIn("CASE_DIR=", workflow_config)
        self.assertIn('PYTHON_ENV_MODE="venv"', workflow_config)
        self.assertIn('PYTHON_COMMAND="python3"', workflow_config)
        self.assertIn('RUN_SCRIPT="run_case.sh"', workflow_config)
        self.assertIn('MESH_SCRIPT="validate_mesh.sh"', workflow_config)
        self.assertIn('CLEAN_SCRIPT="clean_case.sh"', workflow_config)
        self.assertIn("READER_ENABLED=false", workflow_config)
        self.assertIn("READER_DIRECTORIES=()", workflow_config)
        self.assertIn("FORCE_COEFFS_AUTO_DISCOVER=false", workflow_config)
        self.assertIn("WORKFLOW_LOG_MAX_MB=1024", workflow_config)
        self.assertIn("ANALYZER_EVIDENCE_BATCH_SCAN_MB=256", workflow_config)
        self.assertIn("ANALYZER_EVIDENCE_TOTAL_SCAN_MB=16384", workflow_config)
        self.assertIn("ANALYZER_EVIDENCE_MAX_SECONDS=900", workflow_config)
        self.assertIn("CODEX_RETRY_MAX_ATTEMPTS=3", workflow_config)
        self.assertIn("CODEX_RETRY_INITIAL_DELAY=15", workflow_config)
        self.assertIn("CODEX_RETRY_MAX_DELAY=60", workflow_config)
        self.assertIn("CODEX_RETRY_MAX_TOTAL_SECONDS=180", workflow_config)
        self.assertIn("MINERU_ENABLED=true", workflow_config)
        self.assertIn('MINERU_OUTPUT_DIR="papers/mineru_output"', workflow_config)
        self.assertIn("MINERU_RETRY_MAX_ATTEMPTS=3", workflow_config)
        self.assertIn("MINERU_FALLBACK_ENABLED=true", workflow_config)
        self.assertNotIn("ANALYZER_EVIDENCE_MAX_SCAN_MB", workflow_config)
        self.assertIn('ADJUSTMENT_TARGET_AGENT="auto"', workflow_config)
        self.assertIn("auto、writer、coder、analyzer、reader", workflow_config)
        self.assertIn("--detach", (scripts / "_common.sh").read_text())
        build_requirements = (root / "requirements-build.txt").read_text()
        self.assertIn("setuptools>=68", build_requirements)
        self.assertIn(
            'requires = ["setuptools>=68"]', (root / "pyproject.toml").read_text()
        )
        setup_compat = (root / "setup.py").read_text()
        self.assertIn('name="openfoam-codex-team"', setup_compat)
        self.assertIn('version="0.4.0"', setup_compat)
        self.assertIn('"openfoam-team=openfoam_team.cli:main"', setup_compat)
        self.assertIn("EDIT_REQUIRED", (scripts / "request.md").read_text())
        self.assertIn("EDIT_REQUIRED", (scripts / "adjustment.md").read_text())
        force_schema = json.loads(
            (root / "schemas" / "force_coeffs_discovery.schema.json").read_text()
        )
        self.assertIn("ambiguous_parameters", force_schema["required"])
        for schema_path in (root / "schemas").glob("*.json"):
            schema = json.loads(schema_path.read_text())
            pending = [("$", schema)]
            while pending:
                location, value = pending.pop()
                if isinstance(value, dict):
                    properties = value.get("properties")
                    if properties is not None:
                        self.assertEqual(
                            set(properties),
                            set(value.get("required", [])),
                            f"{schema_path.name} {location} 必须将所有 properties 列入 required",
                        )
                    pending.extend(
                        (f"{location}.{key}", child)
                        for key, child in value.items()
                    )
                elif isinstance(value, list):
                    pending.extend(
                        (f"{location}[{index}]", child)
                        for index, child in enumerate(value)
                    )
        misspelled_runner = "run" + "nner"
        checked_files = [
            *list((root / "src").rglob("*.py")),
            *list((root / "tests").rglob("*.py")),
            *list((root / "schemas").rglob("*.json")),
            *[
                path
                for path in scripts.iterdir()
                if path.is_file() and path.suffix in {".sh", ".md", ".conf"}
                and path.name != "workflow.local.conf"
            ],
            root / "README_CN.md",
            root / "完整操作手册.md",
            root / "submit_task.sh",
        ]
        for path in checked_files:
            self.assertNotIn(misspelled_runner, path.read_text(), str(path))

    def test_local_workflow_config_overrides_defaults_and_inherits_new_keys(self):
        root = Path(__file__).resolve().parents[1]
        common = root / "workflow_scripts" / "_common.sh"
        defaults = root / "workflow_scripts" / "workflow.conf"
        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "workflow.local.conf"
            local.write_text(
                'CASE_DIR="/local/case"\nREADER_ENABLED=true\n',
                encoding="utf-8",
            )
            completed = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; printf "%s\\n" "$CASE_DIR" "$READER_ENABLED" '
                    '"$MINERU_ENABLED" "$RUN_SCRIPT"',
                    "_",
                    str(common),
                ],
                env={
                    **os.environ,
                    "WORKFLOW_DEFAULT_CONFIG": str(defaults),
                    "WORKFLOW_CONFIG": str(local),
                },
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(
            completed.stdout.splitlines(),
            ["/local/case", "true", "true", "run_case.sh"],
        )

    def test_routes(self):
        self.assertEqual(_destination("writer", "ready_for_run"), "runner")
        self.assertEqual(_destination("writer", "need_solver"), "coder")
        self.assertEqual(_destination("coder", "solver_ready"), "writer")
        self.assertEqual(_destination("runner", "issue"), "analyzer")
        self.assertEqual(_destination("runner", "need_writer"), "writer")
        self.assertEqual(_destination("runner", "launch_requested"), "watcher")
        self.assertEqual(_destination("analyzer", "proposal_ready"), "writer")
        self.assertEqual(_destination("analyzer", "validated"), "human")
        self.assertEqual(_destination("analyzer", "blocked"), "human")
        self.assertEqual(_destination("coder", "need_evidence"), "reader")
        self.assertEqual(_destination("analyzer", "need_evidence"), "reader")

    def test_authorized_compile_status_retries_coder_without_human_handoff(self):
        class AuthorizedCompileBackend:
            def __init__(self):
                self.roles = []

            def invoke(self, role, case_dir, prompt):
                self.roles.append(role)
                if role == "writer":
                    return result("need_solver", "需要已授权的修复构建。")
                if self.roles.count("coder") == 1:
                    return result(
                        "compile_authorization_required",
                        "误将已有授权识别为缺失授权。",
                    )
                return result("solver_not_required", "现有产物可继续使用。")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = AuthorizedCompileBackend()
            final = build_workflow(backend).invoke(
                {
                    "case_dir": str(case),
                    "task_id": "authorized-compile-retry",
                    "request": "继续任务",
                    "cycle": 0,
                    "max_cycles": 3,
                    "last_agent": "human",
                    "last_status": "submitted",
                    "finished": False,
                    "result_summary": "",
                    "run_id": "",
                    "model": None,
                    "run_timeout": -1,
                    "compile_allowed": True,
                    "solver_library": str(case.parent / "localSolver"),
                    "coder_mode": "auto",
                    "solver_artifact_id": "",
                    "coder_calls": 0,
                    "reader_directories": [],
                    "reader_request": "",
                    "reader_return_to": "writer",
                    "reader_requester": "human",
                    "reader_calls": 0,
                    "reader_parsed_files": [],
                }
            )
            self.assertEqual(backend.roles[:3], ["writer", "coder", "coder"])
            self.assertNotEqual(backend.roles[1], "human")
            self.assertEqual(final["last_status"], "blocked")

    def test_storage_and_history_signature(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            paths = initialize_case(case, ["run.sh"])
            config = load_config(case)
            self.assertEqual(config["primary_run_script"], "run_case.sh")
            self.assertEqual(config["mesh_validation_script"], "validate_mesh.sh")
            self.assertEqual(config["clean_script"], "clean_case.sh")
            self.assertEqual(config["schema"], "openfoam-codex-team/v11")
            self.assertEqual(Path(config["solver_library"]), case.parent / "localSolver")
            self.assertEqual(config["mineru_output_dir"], "papers/mineru_output")
            self.assertEqual(config["codex_retry_max_attempts"], 3)
            self.assertEqual(config["codex_retry_initial_delay"], 15)
            self.assertEqual(config["codex_retry_max_delay"], 60)
            self.assertEqual(config["codex_retry_max_total_seconds"], 180)
            self.assertEqual(config["workflow_logs"], "log/workflow/")
            self.assertEqual(config["reader_human_report"], "task/reader_report.md")
            self.assertEqual(
                config["runner_editable_scripts"], ["run.sh", "run_case.sh"]
            )
            self.assertTrue(paths["submit_script"].is_file())
            self.assertTrue(paths["submit_script"].stat().st_mode & 0o100)
            self.assertTrue(paths["reader_report"].is_file())
            self.assertTrue(paths["evidence"].is_dir())
            submit_script = paths["submit_script"].read_text()
            self.assertIn("AUTO_INITIALIZE=true", submit_script)
            self.assertIn('PYTHON_ENV_MODE="venv"', submit_script)
            self.assertIn('PYTHON_COMMAND="python3"', submit_script)
            self.assertIn('RUN_SCRIPT="run_case.sh"', submit_script)
            self.assertIn('MESH_SCRIPT="validate_mesh.sh"', submit_script)
            self.assertIn('CLEAN_SCRIPT="clean_case.sh"', submit_script)
            self.assertIn("READER_ENABLED=false", submit_script)
            self.assertIn("READER_DIRECTORIES=()", submit_script)
            self.assertIn("--detach", submit_script)
            self.assertIn("--initialize-only", submit_script)
            self.assertIn('workflow_config="$CASE_DIR/task/workflow.json"', submit_script)
            event = append_event(case, {"task_id": "t", "from": "coder"})
            self.assertEqual(event["schema"], "openfoam-agent-event/v1")
            json.loads(paths["events"].read_text().strip())
            result = {
                "status": "ready_for_run",
                "summary": "ready",
                "details": [],
                "files_changed": [],
                "commands": [],
                "log_files": [],
                "next_request": "run",
                "run_command": "",
                "timeout_seconds": 0,
            }
            append_history(case, "coder", result)
            history = paths["history"].read_text()
            self.assertRegex(
                history,
                r"^## \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} coder\n"
                r"### ready\n### 状态：\(ready_for_run\)\n",
            )
            multiline = dict(result, summary="line one\nline two")
            append_history(case, "analyzer", multiline)
            self.assertIn("### line one line two\n", paths["history"].read_text())

            unsafe = dict(
                result,
                summary="literal <summary> _value_",
                details=[
                    "wmake 必须在 localSolver/src/<project> 中执行：\n"
                    "# not a heading\ncommand -v wmake `probe`"
                ],
                files_changed=["system/control_Dict"],
                commands=["foamDictionary <active dictionaries> -expand"],
                run_command="bash run_case.sh",
            )
            append_history(case, "coder", unsafe)
            history = paths["history"].read_text()
            self.assertIn("### literal &lt;summary&gt; \\_value\\_", history)
            self.assertNotIn("\n# not a heading\n", history)
            self.assertIn("- wmake 必须在", history)
            self.assertIn(r"command -v wmake \`probe\`", history)
            self.assertIn("- ` system/control_Dict `", history)
            self.assertIn("- ` foamDictionary <active dictionaries> -expand `", history)
            self.assertIn("后台运行命令：` bash run_case.sh `", history)

            verbose = dict(
                result,
                summary="编译完成，算例尚未验证",
                status="blocked",
                next_request="需要对当前算例进行有界 smoke test。",
                details=[f"检查项 {index}" for index in range(12)],
                files_changed=[f"src/demo/file{index}.C" for index in range(20)],
                commands=[f"command {index}" for index in range(9)],
                log_files=[f"logs/{index}.log" for index in range(7)],
            )
            append_history(case, "coder", verbose)
            entry = paths["history"].read_text().split("## ")[-1]
            self.assertLess(entry.index("**待办内容**"), entry.index("说明："))
            self.assertLess(entry.index("说明："), entry.index("证据-文件"))
            self.assertIn("证据-文件（20 项）", entry)
            self.assertNotIn("其余 15 项见", entry)
            self.assertIn("src/demo/file19.C", entry)

    def test_reader_initial_route_writes_evidence_and_human_report(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            (references / "paper.md").write_text(
                "## Section 2\nTable 1: velocity 5 m/s\n"
                "## Section 4\nUncertainty 2%\n"
            )
            backend = FakeReaderBackend()
            state = {
                "case_dir": str(case),
                "task_id": "reader-initial",
                "request": "use references for case setup",
                "cycle": 0,
                "max_cycles": 3,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
                "reader_directories": ["references"],
                "reader_request": "extract relevant evidence",
                "reader_return_to": "writer",
                "reader_requester": "human",
                "reader_calls": 0,
            }
            final = build_workflow(backend, entry_point="reader").invoke(state)
            self.assertEqual(backend.roles, ["reader", "writer", "runner"])
            self.assertEqual(final["last_status"], "completed")
            report = (case / "task" / "reader_report.md").read_text()
            self.assertIn("## ", report)
            self.assertIn("reader\n### reference evidence extracted", report)
            self.assertIn("需求/发现：", report)
            self.assertIn("数据/证据：", report)
            self.assertIn("文档位置/分析：", report)
            self.assertIn("references/paper.md 第 2 节表 1", report)
            evidence_files = list((case / "task" / "evidence").glob("*.json"))
            self.assertEqual(len(evidence_files), 1)
            evidence = json.loads(evidence_files[0].read_text())
            self.assertEqual(evidence["requester"], "human")
            self.assertNotIn("task/reader_report.md", backend.reader_prompt.split("获准读取的目录：", 1)[1].splitlines()[0])

    def test_adjustment_reader_entry_requires_change_or_human_directive(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            paper = references / "paper.md"
            paper.write_text("baseline evidence\n")

            invoke, reason = plan_reader_entry(
                case, "initial task", ["references"], False
            )
            self.assertTrue(invoke)
            self.assertEqual(reason, "initial_submission")
            self.assertFalse((case / "task" / "reader-materials.json").exists())

            save_reader_materials_manifest(
                case, reader_materials_manifest(case, ["references"])
            )

            invoke, reason = plan_reader_entry(
                case, "ordinary adjustment", ["references"], True
            )
            self.assertFalse(invoke)
            self.assertEqual(reason, "materials_unchanged")

            paper.write_text("changed evidence\n")
            invoke, reason = plan_reader_entry(
                case, "ordinary adjustment", ["references"], True
            )
            self.assertTrue(invoke)
            self.assertEqual(reason, "materials_changed")

            invoke, reason = plan_reader_entry(
                case,
                "READER_REQUEST: true\n请重新提取对比数据。",
                ["references"],
                True,
            )
            self.assertTrue(invoke)
            self.assertEqual(reason, "human_requested")

            with self.assertRaisesRegex(ValueError, "requires at least one"):
                plan_reader_entry(
                    case, "READER_REQUEST: true", [], True
                )

    def test_explicit_adjustment_entry_agent_is_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            resolved = resolve_entry_agent(
                case, "analyze this issue", ["references"], True, "analyzer"
            )
            self.assertEqual(resolved, ("analyzer", False, "explicit_entry_analyzer"))
            resolved = resolve_entry_agent(
                case, "read these files", ["references"], True, "reader"
            )
            self.assertEqual(resolved, ("reader", True, "explicit_entry_reader"))
            with self.assertRaisesRegex(ValueError, "authorized --reader-dir"):
                resolve_entry_agent(case, "read", [], True, "reader")
            with self.assertRaisesRegex(ValueError, "one of"):
                resolve_entry_agent(case, "run", [], True, "runner")
            with self.assertRaisesRegex(ValueError, "only allowed for adjustments"):
                resolve_entry_agent(case, "prepare", [], False, "analyzer")

    def test_reader_directories_reject_protected_and_symlink_content(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            (references / "outside").symlink_to(Path(temp).parent)
            with self.assertRaisesRegex(ValueError, "must not contain symlinks"):
                validate_reader_directories(case, ["references"])
            with self.assertRaisesRegex(ValueError, "protected data"):
                validate_reader_directories(case, ["task"])

    def test_reader_is_not_invoked_without_explicit_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = FakeReaderBackend()
            state = {
                "case_dir": str(case),
                "task_id": "reader-disabled",
                "request": "prepare",
                "cycle": 0,
                "max_cycles": 3,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            build_workflow(backend).invoke(state)
            self.assertEqual(backend.roles, ["writer", "runner"])

            class UnauthorizedRequestBackend:
                def __init__(self):
                    self.roles = []

                def invoke(self, role, case_dir, prompt):
                    self.roles.append(role)
                    value = result("need_evidence", "request reader without consent")
                    value["next_request"] = "read references"
                    return value

            unauthorized = UnauthorizedRequestBackend()
            final = build_workflow(unauthorized).invoke(
                {**state, "task_id": "reader-unauthorized"}
            )
            self.assertEqual(unauthorized.roles, ["writer"])
            self.assertEqual(final["last_status"], "blocked")
            self.assertIn("未由人类显式启用", final["result_summary"])

    def test_writer_can_request_reader_only_after_human_enablement(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            (references / "benchmark.csv").write_text(
                "Re,St,uncertainty\n100,0.164,0.003\n"
            )
            backend = FakeOnDemandReaderBackend()
            state = {
                "case_dir": str(case),
                "task_id": "reader-on-demand",
                "request": "prepare using benchmark evidence",
                "cycle": 0,
                "max_cycles": 3,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
                "reader_directories": ["references"],
                "reader_request": "",
                "reader_return_to": "writer",
                "reader_requester": "human",
                "reader_calls": 0,
            }
            final = build_workflow(backend).invoke(state)
            self.assertEqual(
                backend.roles, ["writer", "reader", "writer", "runner"]
            )
            self.assertEqual(final["last_status"], "completed")
            evidence_path = next((case / "task" / "evidence").glob("*.json"))
            evidence = json.loads(evidence_path.read_text())
            self.assertEqual(evidence["requester"], "writer")
            self.assertIn("第 12 行", (case / "task" / "reader_report.md").read_text())
            self.assertTrue((case / "task" / "reader-materials.json").is_file())

    def test_incomplete_reader_evidence_is_blocked_and_recorded(self):
        class IncompleteReaderBackend:
            def invoke(self, role, case_dir, prompt):
                return result("evidence_ready", "unsupported claim")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            references = case / "references"
            references.mkdir()
            (references / "note.md").write_text("value without provenance")
            state = {
                "case_dir": str(case),
                "task_id": "reader-incomplete",
                "request": "extract evidence",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
                "reader_directories": ["references"],
                "reader_request": "find the value and its source",
                "reader_return_to": "writer",
                "reader_requester": "human",
                "reader_calls": 0,
            }
            final = build_workflow(
                IncompleteReaderBackend(), entry_point="reader"
            ).invoke(state)
            self.assertEqual(final["last_status"], "blocked")
            report = (case / "task" / "reader_report.md").read_text()
            self.assertIn("未形成可交付的数据或证据", report)
            self.assertIn("未采信任何材料位置", report)

    def test_detached_submission_is_persisted_and_returns_immediately(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            process = Mock(pid=4321)
            schema = (
                Path(__file__).resolve().parents[1]
                / "schemas"
                / "agent_result.schema.json"
            )
            with patch(
                "openfoam_team.submission.subprocess.Popen", return_value=process
            ) as popen:
                queued = queue_submission(
                    case,
                    "prepare",
                    schema,
                    3,
                    None,
                    60,
                    False,
                    ["references"],
                )
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(queued["worker_pid"], 4321)
            self.assertEqual(len(list_submissions(case)), 1)
            self.assertNotIn("request", list_submissions(case)[0])
            event = json.loads(
                (case / "task" / "events.jsonl").read_text().splitlines()[0]
            )
            self.assertEqual(event["task_id"], queued["task_id"])
            self.assertEqual(event["status"], "submitted")
            self.assertEqual(event["to"], "reader")
            self.assertEqual(event["reader_directories"], ["references"])
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            live = read_agent_status(case)
            self.assertEqual(live["phase"], "queued")
            self.assertEqual(live["next_agent"], "reader")

            save_reader_materials_manifest(
                case, reader_materials_manifest(case, ["references"])
            )
            with patch(
                "openfoam_team.submission.subprocess.Popen", return_value=process
            ):
                adjusted = queue_submission(
                    case,
                    "ordinary adjustment",
                    schema,
                    3,
                    None,
                    60,
                    False,
                    ["references"],
                    True,
                )
            adjusted_job = next(
                item
                for item in list_submissions(case)
                if item["task_id"] == adjusted["task_id"]
            )
            self.assertTrue(adjusted_job["is_adjustment"])
            self.assertFalse(adjusted_job["reader_initial_call"])
            self.assertEqual(adjusted_job["reader_trigger"], "materials_unchanged")
            adjusted_event = json.loads(
                (case / "task" / "events.jsonl").read_text().splitlines()[-1]
            )
            self.assertEqual(adjusted_event["to"], "writer")

            with patch("openfoam_team.submission.subprocess.Popen", return_value=process):
                targeted = queue_submission(
                    case,
                    "analyze an existing issue",
                    schema,
                    3,
                    None,
                    60,
                    False,
                    ["references"],
                    True,
                    "analyzer",
                )
            targeted_job = next(
                item
                for item in list_submissions(case)
                if item["task_id"] == targeted["task_id"]
            )
            self.assertEqual(targeted_job["requested_entry_agent"], "analyzer")
            self.assertEqual(targeted_job["entry_agent"], "analyzer")
            targeted_event = json.loads(
                (case / "task" / "events.jsonl").read_text().splitlines()[-1]
            )
            self.assertEqual(targeted_event["to"], "analyzer")
            self.assertEqual(targeted_event["entry_agent"], "analyzer")

    def test_submission_worker_completes_job_and_serializes_case_workflows(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = (
                Path(__file__).resolve().parents[1]
                / "schemas"
                / "agent_result.schema.json"
            )
            process = Mock(pid=4321)
            with patch(
                "openfoam_team.submission.subprocess.Popen", return_value=process
            ):
                queued = queue_submission(case, "prepare", schema, 3, None, 60, False)
            job_path = case / "task" / ".runtime" / f"submission-{queued['task_id']}.json"
            lock_path = case / "task" / ".runtime" / "submission.lock"
            lock_fd = os.open(lock_path, os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            workflow_result = {
                "last_agent": "runner",
                "last_status": "launch_requested",
                "result_summary": "watcher accepted",
            }
            try:
                with patch("openfoam_team.submission.submit", return_value=workflow_result):
                    self.assertEqual(run_job(job_path, lock_fd), 0)
                with self.assertRaisesRegex(RuntimeError, "已有 agent 提交工作流"):
                    queue_submission(case, "duplicate", schema, 3, None, 60, False)
            finally:
                os.close(lock_fd)
            completed = list_submissions(case)[0]
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(completed["last_status"], "launch_requested")

    def test_runner_guard_restores_case_input_but_allows_log(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, ["run.sh"])
            (case / "system").mkdir()
            control = case / "system" / "controlDict"
            control.write_text("original")
            script = case / "run.sh"
            script.write_text("old")
            guard = RunnerGuard(case, ["run.sh"])
            guard.capture()
            control.write_text("forbidden")
            script.write_text("allowed")
            (case / "log" / "solver.log").write_text("runtime")
            violations = guard.restore_violations()
            self.assertEqual(violations, ["system/controlDict"])
            self.assertEqual(control.read_text(), "original")
            self.assertEqual(script.read_text(), "allowed")

    def test_graph_runs_writer_then_runner(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            state = {
                "case_dir": str(case),
                "task_id": "task-1",
                "request": "prepare and run",
                "cycle": 0,
                "max_cycles": 3,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            final = build_workflow(FakeBackend()).invoke(state)
            self.assertEqual(final["last_agent"], "runner")
            self.assertEqual(final["last_status"], "completed")
            live = read_agent_status(case)
            self.assertEqual(live["phase"], "completed")
            self.assertEqual(live["previous_agent"], "runner")
            display = human_status(case)
            self.assertIn("当前 Agent：无", display)
            self.assertIn("本次提交已结束（不代表算例整体完成）", display)
            history = (case / "task" / "history.md").read_text()
            self.assertRegex(history, r"## .* writer\n### case ready")
            self.assertRegex(history, r"## .* runner\n### run complete")

    def test_human_status_names_running_agent_and_wait_target(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_agent_status(
                case,
                task_id="live-task",
                phase="waiting_for_agent",
                current_agent="coder",
                previous_agent="human",
                waiting_for="coder 返回结构化结果",
                summary="coder is preparing the case",
                worker_pid=os.getpid(),
            )
            display = human_status(case)
            self.assertIn("工作流：Agent 正在执行", display)
            self.assertIn("当前 Agent：coder", display)
            self.assertIn("当前等待：coder 返回结构化结果", display)
            self.assertIn("后台 worker：PID", display)
            self.assertIn("（运行中）", display)

    def test_status_reports_exited_worker_and_explicit_recovery_finalizes_it(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = (
                Path(__file__).resolve().parents[1]
                / "schemas"
                / "agent_result.schema.json"
            )
            with patch(
                "openfoam_team.submission.subprocess.Popen", return_value=Mock(pid=987654)
            ):
                queued = queue_submission(case, "prepare", schema, 3, None, 60, False)
            write_agent_status(
                case,
                task_id=queued["task_id"],
                phase="waiting_for_agent",
                current_agent="writer",
                waiting_for="writer 返回结构化结果",
                worker_pid=987654,
            )
            with patch("openfoam_team.submission.os.kill", side_effect=ProcessLookupError):
                display = human_status(case)
            self.assertIn("状态可能已过期", display)
            self.assertIn("recover.sh", display)
            # Recovery remains available explicitly; displaying status is read-only.
            job_path = case / "task/.runtime" / f"submission-{queued['task_id']}.json"
            self.assertEqual(json.loads(job_path.read_text())["status"], "queued")
            from openfoam_team.submission import recover_stale_submissions
            with patch("openfoam_team.submission.os.kill", side_effect=ProcessLookupError):
                recover_stale_submissions(case)
            job = list_submissions(case)[0]
            display = human_status(case)
            self.assertEqual(job["status"], "failed")
            self.assertIn("工作流异常", display)
            self.assertIn("人类检查提交日志", display)
            events = (case / "task" / "events.jsonl").read_text().splitlines()
            self.assertEqual(json.loads(events[-1])["kind"], "submission_stale_worker")
            self.assertIn("submission worker 已退出", (case / "task" / "history.md").read_text())

    def test_status_does_not_recover_locked_worker_hidden_from_process_lookup(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            schema = Path(__file__).resolve().parents[1] / "schemas" / "agent_result.schema.json"
            with patch("openfoam_team.submission.subprocess.Popen", return_value=Mock(pid=987654)):
                queued = queue_submission(case, "prepare", schema, 3, None, 60, False)
            runtime = case / "task" / ".runtime"
            job_path = runtime / f"submission-{queued['task_id']}.json"
            job_before = job_path.read_bytes()
            events_before = (case / "task" / "events.jsonl").read_bytes()
            with (runtime / "submission.lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch("openfoam_team.submission._process_exists", return_value=False):
                    human_status(case)
                self.assertEqual(job_path.read_bytes(), job_before)
                self.assertEqual((case / "task" / "events.jsonl").read_bytes(), events_before)
                with self.assertRaisesRegex(RuntimeError, "已有 agent 提交工作流"):
                    queue_submission(case, "duplicate", schema, 3, None, 60, False)

    def test_status_reports_failed_record_with_busy_lock_without_overwriting_it(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_agent_status(case, task_id="conflict", phase="failed", previous_agent="writer")
            runtime = case / "task" / ".runtime"
            before = (runtime / "agent-status.json").read_bytes()
            with (runtime / "submission.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                display = human_status(case)
                self.assertIn("提交锁仍被占用（状态记录不一致）", display)
                self.assertIn("不要删除锁文件", display)
                self.assertNotIn("工作流：工作流异常", display)
                self.assertEqual((runtime / "agent-status.json").read_bytes(), before)
                with self.assertRaises(BlockingIOError):
                    with (runtime / "submission.lock").open("r") as probe:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("工作流：工作流异常", human_status(case))

    def test_primary_run_script_contract_and_legacy_config(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(
                case,
                ["helper.sh"],
                primary_run_script="Allrun",
                mesh_validation_script="Allmesh",
                clean_script="Allclean",
            )
            config = load_config(case)
            self.assertEqual(config["primary_run_script"], "Allrun")
            self.assertEqual(config["mesh_validation_script"], "Allmesh")
            self.assertEqual(config["clean_script"], "Allclean")
            self.assertEqual(
                config["runner_editable_scripts"], ["Allrun", "helper.sh"]
            )
            self.assertEqual(validate_run_command("bash Allrun", "Allrun"), "/bin/bash ./Allrun")
            self.assertEqual(validate_run_command("./Allrun", "Allrun"), "/bin/bash ./Allrun")
            with self.assertRaisesRegex(ValueError, "configured primary script"):
                validate_run_command("bash helper.sh", "Allrun")
            with self.assertRaisesRegex(ValueError, "configured primary script"):
                validate_run_command("simpleFoam", "Allrun")

            workflow_path = case / "task" / "workflow.json"
            legacy = json.loads(workflow_path.read_text())
            legacy.pop("primary_run_script")
            for key in (
                "codex_retry_max_attempts",
                "codex_retry_initial_delay",
                "codex_retry_max_delay",
                "codex_retry_max_total_seconds",
            ):
                legacy.pop(key)
            legacy["runner_editable_scripts"] = ["legacy-run.sh", "helper.sh"]
            workflow_path.write_text(json.dumps(legacy))
            migrated = load_config(case)
            self.assertEqual(migrated["primary_run_script"], "legacy-run.sh")
            self.assertEqual(migrated["mesh_validation_script"], "Allmesh")
            self.assertEqual(migrated["clean_script"], "Allclean")
            self.assertEqual(migrated["codex_retry_max_attempts"], 3)
            self.assertEqual(migrated["codex_retry_initial_delay"], 15)
            self.assertEqual(migrated["codex_retry_max_delay"], 60)
            self.assertEqual(migrated["codex_retry_max_total_seconds"], 180)

    def test_script_names_must_be_distinct_and_runner_cannot_edit_auxiliary(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            with self.assertRaisesRegex(ValueError, "must be different"):
                initialize_case(case, [], mesh_validation_script="run_case.sh")
            with self.assertRaisesRegex(ValueError, "read-only for runner"):
                initialize_case(case, ["validate_mesh.sh"])

    def test_placeholder_scripts_block_writer_handoff(self):
        class PlaceholderBackend:
            def __init__(self, mode):
                self.mode = mode

            def invoke(self, role, case_dir, prompt):
                if role != "writer":
                    raise AssertionError(f"unexpected role: {role}")
                write_contract_scripts(case_dir)
                if self.mode == "run":
                    (case_dir / "run_case.sh").write_text(
                        "#!/usr/bin/env bash\necho pimpleFoam is ready\ntrue\n"
                    )
                elif self.mode == "redirect":
                    write_contract_scripts(
                        case_dir, "pimpleFoam > log/solver.log 2>&1"
                    )
                else:
                    (case_dir / "validate_mesh.sh").write_text(
                        "#!/usr/bin/env bash\ncheckMesh > log/checkMesh.log 2>&1\n"
                    )
                return result("ready_for_run", "claimed ready")

        state_template = {
            "task_id": "placeholder",
            "request": "prepare",
            "cycle": 0,
            "max_cycles": 2,
            "last_agent": "human",
            "last_status": "submitted",
            "finished": False,
            "result_summary": "",
            "run_id": "",
            "model": None,
            "run_timeout": -1,
            "compile_allowed": False,
        }
        for mode, expected in (
            ("run", "实际求解命令"),
            ("redirect", "watcher"),
            ("mesh", "实际网格生成或导入命令"),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                initialize_case(case, [])
                final = build_workflow(PlaceholderBackend(mode)).invoke(
                    {
                        **state_template,
                        "case_dir": str(case),
                        "solver_library": str(case.parent / "localSolver"),
                    }
                )
                self.assertEqual(final["last_status"], "blocked")
                self.assertIn(expected, final["result_summary"])

    def test_log_path_ending_in_foam_does_not_look_like_solver_redirect(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(
                case,
                "chemkinToFoam input.dat thermo.dat transport "
                "output.dat species.dat \\\n"
                '    > "log/chemkinToFoam.log" 2>&1\n'
                "pimpleFoam",
            )

            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                result("ready_for_run", "case ready"),
                "writer",
            )

            self.assertEqual(checked["status"], "ready_for_run")

    def test_solver_name_in_redirected_error_message_is_not_a_command(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(
                case,
                'echo "application must be pimpleFoam" >&2\n'
                "mpirun -np 2 pimpleFoam -parallel",
            )

            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                result("ready_for_run", "case ready"),
                "writer",
            )

            self.assertEqual(checked["status"], "ready_for_run")

    def test_primary_script_requires_direct_logging_and_restart_contract(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(case)
            ready = result("ready_for_run", "case ready")

            run_script = case / "run_case.sh"
            run_script.write_text("#!/usr/bin/env bash\npimpleFoam\n")
            run_script.chmod(0o755)
            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                ready,
                "writer",
            )
            self.assertEqual(checked["status"], "blocked")
            self.assertIn("人工日志模式", checked["summary"])

            write_contract_scripts(case)
            run_script.write_text(
                run_script.read_text().replace(
                    "[[ $start_from == latestTime ]]\n", ""
                )
            )
            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                ready,
                "writer",
            )
            self.assertEqual(checked["status"], "blocked")
            self.assertIn("latestTime", checked["summary"])

    def test_primary_script_accepts_indented_contract_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(case)
            run_script = case / "run_case.sh"
            run_script.write_text(
                run_script.read_text().replace("flock -n 9\n", "    flock -n 9\n")
            )

            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                result("ready_for_run", "case ready"),
                "writer",
            )

            self.assertEqual(checked["status"], "ready_for_run")

    def test_primary_script_accepts_wrapped_solver_and_dynamic_stages(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(case)
            run_script = case / "run_case.sh"
            text = run_script.read_text()
            text = text.replace(
                "main() {\n",
                "stage_run() {\n"
                "    local stage=$1\n"
                "    shift\n"
                "    echo \"OPENFOAM_TEAM_STAGE stage=$stage status=start\"\n"
                "    \"$@\"\n"
                "    echo \"OPENFOAM_TEAM_STAGE stage=$stage status=completed\"\n"
                "}\n"
                "stage_skip() {\n"
                "    local stage=$1\n"
                "    echo \"OPENFOAM_TEAM_STAGE stage=$stage status=skipped\"\n"
                "}\n"
                "main() {\n",
            )
            old_stages = (
                "echo 'OPENFOAM_TEAM_STAGE stage=mesh status=skipped reason=already_validated'\n"
                "echo 'OPENFOAM_TEAM_STAGE stage=decompose status=skipped reason=serial_fixture'\n"
                "echo 'OPENFOAM_TEAM_STAGE stage=solve status=start'\n"
                "pimpleFoam\n"
                "echo 'OPENFOAM_TEAM_STAGE stage=solve status=completed'\n"
                "echo 'OPENFOAM_TEAM_STAGE stage=reconstruct status=start'\n"
                "if [[ $purpose == production && $policy == latest ]]; then reconstructPar -latestTime -newTimes; fi\n"
                "echo 'OPENFOAM_TEAM_STAGE stage=reconstruct status=completed'\n"
            )
            new_stages = (
                "stage_skip mesh\n"
                "stage_skip decompose\n"
                "stage_run solve mpirun -np 2 pimpleFoam -parallel\n"
                "if [[ $purpose == production && $policy == latest ]]; then\n"
                "    stage_run reconstruct reconstructPar -latestTime -newTimes\n"
                "else\n"
                "    stage_skip reconstruct\n"
                "fi\n"
            )
            run_script.write_text(text.replace(old_stages, new_stages))

            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                result("ready_for_run", "case ready"),
                "writer",
            )

            self.assertEqual(checked["status"], "ready_for_run")

    def test_script_contract_reports_all_failures_at_once(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_contract_scripts(case)
            run_script = case / "run_case.sh"
            run_script.write_text("#!/usr/bin/env bash\necho placeholder\n")

            checked = enforce_script_contracts(
                case,
                "run_case.sh",
                "validate_mesh.sh",
                "clean_case.sh",
                "localSolver",
                result("ready_for_run", "case ready"),
                "writer",
            )

            self.assertEqual(checked["status"], "blocked")
            self.assertIn("实际求解命令", checked["summary"])
            self.assertIn("人工日志模式", checked["summary"])
            self.assertIn("latestTime", checked["summary"])
            self.assertIn("阶段标记", checked["summary"])
            self.assertIn("重构策略", checked["summary"])

    def test_missing_primary_run_script_blocks_writer_handoff(self):
        class MissingScriptBackend:
            def invoke(self, role, case_dir, prompt):
                if role == "writer":
                    self.prompt = prompt
                    return result("ready_for_run", "claimed ready")
                raise AssertionError(f"unexpected role: {role}")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], primary_run_script="scripts/production.sh")
            backend = MissingScriptBackend()
            state = {
                "case_dir": str(case),
                "task_id": "missing-script",
                "request": "prepare",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            final = build_workflow(backend).invoke(state)
            self.assertEqual(final["last_status"], "blocked")
            self.assertIn("scripts/production.sh", backend.prompt)
            self.assertIn("主运行脚本不存在", final["result_summary"])

    def test_runner_hands_known_configuration_fix_to_writer(self):
        class RepairBackend:
            def __init__(self):
                self.roles = []

            def invoke(self, role, case_dir, prompt):
                self.roles.append(role)
                if role == "writer":
                    write_contract_scripts(case_dir)
                    return result("ready_for_run", "case ready")
                if role == "runner" and self.roles.count("runner") == 1:
                    value = result("need_writer", "endTime remains 200")
                    value["next_request"] = "Set system/controlDict endTime to 100"
                    return value
                if role == "runner":
                    return result("completed", "run complete")
                raise AssertionError(f"unexpected role: {role}")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = RepairBackend()
            state = {
                "case_dir": str(case),
                "task_id": "runner-repair",
                "request": "run to 100 seconds",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            final = build_workflow(backend).invoke(state)
            self.assertEqual(backend.roles, ["writer", "runner", "writer", "runner"])
            self.assertEqual(final["last_status"], "completed")
            self.assertEqual(final["cycle"], 1)
            events = [json.loads(line) for line in (case / "task" / "events.jsonl").read_text().splitlines()]
            self.assertEqual(next(item for item in events if item["from"] == "runner")["to"], "writer")

    def test_runner_writer_handoff_stops_at_cycle_limit(self):
        class RepeatedRepairBackend(FakeBackend):
            def invoke(self, role, case_dir, prompt):
                if role == "runner":
                    value = result("need_writer", "endTime remains 200")
                    value["next_request"] = "Set system/controlDict endTime to 100"
                    return value
                return super().invoke(role, case_dir, prompt)

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            state = {
                "case_dir": str(case),
                "task_id": "runner-repair-limit",
                "request": "run to 100 seconds",
                "cycle": 0,
                "max_cycles": 1,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            final = build_workflow(RepeatedRepairBackend()).invoke(state)
            self.assertEqual(final["last_status"], "blocked")
            self.assertIn("最大接力循环次数", final["result_summary"])
            self.assertIn("原接力请求：Set system/controlDict endTime to 100", (case / "task" / "history.md").read_text())

    def test_runner_cannot_launch_after_breaking_primary_script(self):
        class BrokenRunnerBackend(FakeBackend):
            def invoke(self, role, case_dir, prompt):
                if role == "runner":
                    (case_dir / "run_case.sh").write_text("if then\n")
                    value = result("launch_requested", "launch")
                    value["run_command"] = "bash run_case.sh"
                    return value
                if role == "analyzer":
                    return result("blocked", "runner script requires repair")
                return super().invoke(role, case_dir, prompt)

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            state = {
                "case_dir": str(case),
                "task_id": "broken-runner-script",
                "request": "prepare and run",
                "cycle": 0,
                "max_cycles": 1,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            final = build_workflow(BrokenRunnerBackend()).invoke(state)
            self.assertEqual(final["last_status"], "blocked")
            events = [
                json.loads(line)
                for line in (case / "task" / "events.jsonl").read_text().splitlines()
            ]
            runner_event = next(item for item in events if item["from"] == "runner")
            self.assertEqual(runner_event["status"], "issue")
            self.assertIn("越权文件修改", runner_event["summary"])
            self.assertEqual(RunStore(case).list(), [])

    def test_user_timeout_overrides_agent_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            state = {
                "case_dir": str(case),
                "task_id": "task-timeout",
                "request": "run",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": 99,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            queued = {
                "run_id": "run-1",
                "log_path": "log/run-run-1.log",
            }
            with patch(
                "openfoam_team.workflow.queue_and_spawn", return_value=queued
            ) as call:
                final = build_workflow(FakeLaunchBackend()).invoke(state)
            self.assertEqual(call.call_args.kwargs["timeout_seconds"], 99)
            self.assertEqual(final["run_id"], "run-1")

    def test_sqlite_checkpoint_and_single_handler_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            state = {
                "case_dir": str(case),
                "task_id": "checkpoint-task",
                "request": "test",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            _invoke_persistent(case, "thread-1", state, FakeBackend(), "writer", 12)
            database = case / "task" / "workflow.sqlite3"
            with sqlite3.connect(database) as connection:
                count = connection.execute(
                    "SELECT COUNT(*) FROM checkpoints"
                ).fetchone()[0]
            self.assertGreater(count, 0)
            store = RunStore(case)
            self.assertEqual(store.database, case / "task" / "runs.sqlite3")
            self.assertNotEqual(store.database, database)
            run = store.create("t", "test", "true", 0, 2, 0, None)
            store.update(run["run_id"], status="completed", exit_code=0)
            self.assertTrue(store.claim_handler(run["run_id"]))
            self.assertFalse(store.claim_handler(run["run_id"]))
            store.release_handler(run["run_id"], "retry")
            self.assertTrue(store.claim_handler(run["run_id"]))

    def test_legacy_runs_are_migrated_to_independent_database(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            store = RunStore(case)
            legacy_run = store.create("legacy", "test", "true", 0, 2, 0, None)
            with sqlite3.connect(store.database) as source:
                source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            legacy_database = case / "task" / "workflow.sqlite3"
            legacy_database.write_bytes(store.database.read_bytes())
            store.database.unlink()
            migrated = RunStore(case)
            self.assertEqual(migrated.get(legacy_run["run_id"])["task_id"], "legacy")
            with sqlite3.connect(migrated.database) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_legacy_solver_workspace_column_is_migrated_and_hidden(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            store = RunStore(case)
            with sqlite3.connect(store.database) as connection:
                connection.execute(
                    "ALTER TABLE runs RENAME COLUMN solver_library TO solver_workspace"
                )
            migrated = RunStore(case)
            library = str(case.parent / "localSolver")
            run = migrated.create(
                "solver-library", "test", "true", 0, 2, 0, None, False, library
            )
            self.assertEqual(run["solver_library"], library)
            self.assertNotIn("solver_workspace", run)
            self.assertNotIn("solver_workspace", migrated.list()[0])

    def test_launch_can_register_run_while_checkpoint_connection_is_open(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            RunStore(case)
            state = {
                "case_dir": str(case),
                "task_id": "concurrent-sqlite-task",
                "request": "launch a harmless command",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": 5,
                "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
            }
            with patch("openfoam_team.watcher.spawn_watcher", return_value=12345):
                final = _invoke_persistent(
                    case,
                    "concurrent-sqlite-thread",
                    state,
                    FakeLaunchBackend(),
                    "writer",
                    12,
                )
            self.assertEqual(final["last_status"], "launch_requested")
            runs = RunStore(case).list()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["command"], "/bin/bash ./run_case.sh")

    def test_terminal_run_wakes_analyzer_once(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            store = RunStore(case)
            run = store.create("task", "validate", "true", 0, 2, 0, None)
            store.update(
                run["run_id"],
                status="completed",
                exit_code=0,
                termination_reason="done",
            )
            final = continue_after_run(case, run["run_id"], FakeAnalyzerBackend())
            self.assertEqual(final["last_agent"], "analyzer")
            self.assertEqual(final["last_status"], "validated")
            self.assertIsNone(
                continue_after_run(case, run["run_id"], FakeAnalyzerBackend())
            )
            self.assertIsNotNone(store.get(run["run_id"])["handled_at"])

    def test_pre_solver_failure_uses_current_log_and_hands_off_to_writer(self):
        class RepairBackend:
            def __init__(self):
                self.roles = []

            def invoke(self, role, case_dir, prompt):
                self.roles.append(role)
                if role == "analyzer":
                    self.assert_evidence(case_dir)
                    return result("proposal_ready", "修复 scotch 分解库配置")
                return result("blocked", "测试到达 writer")

            def assert_evidence(self, case_dir):
                evidence_files = list((case_dir / "task" / "evidence").glob("run-*-analysis.json"))
                self_evidence = json.loads(evidence_files[0].read_text())
                assert self_evidence["schema"] == "openfoam-run-failure-evidence/v1"
                assert self_evidence["log"]["path"].startswith("log/run-")
                assert "scotchDecomp" in self_evidence["failure_context"]["tail"]
                assert self_evidence["stage_index"]["latest_status"]["decompose"] == "failed"

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "log" / "old-solver.log").write_text(
                self._solver_steps(0, 4, 0.4, 1e-7)
            )
            store = RunStore(case)
            run = store.create("task", "repair", "true", 0, 3, 0, None)
            current_log = case / run["log_path"]
            current_log.write_text(
                "OPENFOAM_TEAM_STAGE stage=decompose status=start\n"
                "FOAM FATAL ERROR: Attempted to use <scotch> without the scotchDecomp library loaded\n"
                "OPENFOAM_TEAM_STAGE stage=decompose status=failed\n"
            )
            write_stage_index(case, current_log, run_id=run["run_id"])
            store.update(run["run_id"], status="failed", exit_code=1,
                         termination_reason="decomposePar failed")
            backend = RepairBackend()
            final = continue_after_run(case, run["run_id"], backend)
            self.assertEqual(backend.roles, ["analyzer", "writer"])
            self.assertEqual(final["last_agent"], "writer")
            self.assertEqual(final["last_status"], "blocked")
            evidence = json.loads(
                (case / "task" / "evidence" / f"run-{run['run_id']}-analysis.json").read_text()
            )
            self.assertEqual(evidence["log"]["path"], run["log_path"])
            self.assertEqual(evidence["coverage"]["steps_found"], 0)
            self.assertEqual(
                evidence["coverage"]["stop_reason"],
                "solver_steps_not_detected_in_recent_log",
            )
            self.assertIn("No solver time steps", evidence["analysis_limits"][0])

    def test_watcher_classifies_success_and_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            store = RunStore(case)
            script = case / "run_case.sh"
            script.write_text("#!/bin/bash\ntrue\n")
            record_preflight_fixture(case)
            success = store.create("t1", "test", "bash run_case.sh", 0, 2, 0, None)
            result_success = monitor_run(
                case, success["run_id"], poll_seconds=0.01, invoke_handler=False
            )
            self.assertEqual(result_success["status"], "completed")
            self.assertEqual(result_success["exit_code"], 0)
            script.write_text("#!/bin/bash\nexit 7\n")
            record_preflight_fixture(case)
            failed = store.create("t2", "test", "bash run_case.sh", 0, 2, 0, None)
            result_failed = monitor_run(
                case, failed["run_id"], poll_seconds=0.01, invoke_handler=False
            )
            self.assertEqual(result_failed["status"], "failed")
            self.assertEqual(result_failed["exit_code"], 7)
            script.write_text('printf "%s|%s|%s\\n" "$OPENFOAM_TEAM_MANAGED" '
                              '"$OPENFOAM_TEAM_RUN_ID" "$OPENFOAM_TEAM_LOG_PATH"')
            record_preflight_fixture(case)
            managed = store.create(
                "t3",
                "test",
                'bash run_case.sh',
                0,
                2,
                0,
                None,
            )
            result_managed = monitor_run(
                case, managed["run_id"], poll_seconds=0.01, invoke_handler=False
            )
            self.assertEqual(result_managed["status"], "completed")
            managed_log = (case / managed["log_path"]).read_text()
            self.assertIn(
                f"1|{managed['run_id']}|{(case / managed['log_path']).resolve()}",
                managed_log,
            )

    def test_watcher_timeout_and_service_files(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], "/bin/true")
            store = RunStore(case)
            (case / "run_case.sh").write_text("#!/bin/bash\nsleep 3\n")
            record_preflight_fixture(case)
            run = store.create("t", "test", "bash run_case.sh", 1, 2, 0, None)
            result_timeout = monitor_run(
                case, run["run_id"], poll_seconds=0.02, invoke_handler=False
            )
            self.assertEqual(result_timeout["status"], "timed_out")
            files = make_service_files(case)
            self.assertIn("recover --case", files["service"].read_text())
            self.assertIn("OnUnitActiveSec=60s", files["timer"].read_text())
            self.assertIn(f"Unit={files['service'].name}", files["timer"].read_text())

    def test_timestep_review_applies_human_value_and_rolls_back_on_risk(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "system").mkdir()
            control = case / "system" / "controlDict"
            control.write_text(
                "deltaT 0.0005;\nadjustTimeStep yes;\nmaxCo 0.5;\n"
                "maxDeltaT 0.0005;\n"
            )
            solver_log = case / "log" / "pimpleFoam-attempt-1.log"
            solver_log.write_text(self._solver_steps(0, 30, 0.45, 1e-7))
            store = RunStore(case)
            run = store.create("tune", "test", "true", 0, 2, 0, None)
            store.update(run["run_id"], status="running")
            backend = FakeTimestepBackend()
            with (
                patch("openfoam_team.timestep.shutil.which", return_value="/bin/true"),
                patch("openfoam_team.timestep.spawn_timestep_verifier", return_value=99),
            ):
                applied = review_timestep(
                    case,
                    run["run_id"],
                    apply=True,
                    fixed_max_co=0.6,
                    auto_verify=True,
                    backend=backend,
                )
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["verifier_pid"], 99)
            self.assertEqual(read_timestep_controls(control)["maxCo"], 0.6)
            self.assertIsNotNone(latest_pending_adjustment(case, run["run_id"]))
            live = read_agent_status(case)
            self.assertEqual(live["phase"], "waiting_for_run")
            self.assertEqual(live["previous_agent"], "writer")
            self.assertEqual(live["next_agent"], "analyzer")

            with solver_log.open("a") as stream:
                stream.write("\nFOAM FATAL ERROR\n")
                stream.write(self._solver_steps(30, 40, 0.95, 1e-3))
            backend = FakeTimestepBackend()
            with patch("openfoam_team.timestep.shutil.which", return_value="/bin/true"):
                rolled_back = review_timestep(
                    case,
                    run["run_id"],
                    apply=True,
                    auto_verify=False,
                    backend=backend,
                )
            self.assertEqual(rolled_back["recommendation"]["action"], "rollback")
            self.assertTrue(rolled_back["applied"])
            self.assertEqual(read_timestep_controls(control)["maxCo"], 0.5)
            self.assertIsNone(latest_pending_adjustment(case, run["run_id"]))

    def test_timestep_parser_and_single_increase_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            log.write_text(self._solver_steps(0, 20, 0.48, 1e-7))
            metrics = parse_solver_log(log, 10)
            self.assertEqual(metrics["steps"], 10)
            self.assertAlmostEqual(metrics["max_co_peak"], 0.48)
            self.assertEqual(metrics["fatal_markers"], [])

    def test_timestep_parser_derives_effective_delta_t_from_time_records(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            log.write_text(
                "\n".join(
                    f"Time = {value}\nExecutionTime = {index + 1} s  ClockTime = {index + 1} s"
                    for index, value in enumerate((0.1, 0.2, 0.3, 0.4))
                )
                + "\nEnd\n"
            )
            metrics = parse_solver_log(log, 10)
            self.assertAlmostEqual(metrics["delta_t_median"], 0.1)

    def test_custom_solver_defaults_to_max_co_and_requires_runtime_verification(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            (case / "system").mkdir()
            (case / "system" / "controlDict").write_text(
                "application activeNematicFoam;\n"
                "deltaT 5e-5;\nadjustTimeStep yes;\nmaxCo 0.5;\nmaxDeltaT 5e-5;\n"
            )
            initialize_case(case, [])
            source = (
                Path(load_config(case)["solver_library"])
                / "src"
                / "activeNematicFoam"
            )
            source.mkdir(parents=True, exist_ok=True)
            (source / "activeNematicFoam.C").write_text('#include "CourantNo.H"\n')
            capability = detect_timestep_capability(case)
            self.assertEqual(capability["set_max_co"], "supported")
            self.assertFalse(capability["adaptive_update_detected"])
            self.assertEqual(capability["support_basis"], "custom_solver_default")
            recommendation = {
                "status": "proposal_ready",
                "summary": "提高 maxCo",
                "action": "set_max_co",
                "max_co": 0.6,
                "delta_t": None,
                "risk_level": "low",
                "evidence": [],
                "reference_constraint": {
                    "status": "none", "quantity": None, "value": None,
                    "unit": None, "applicability": "uncertain",
                    "source_path": None, "source_location": None,
                },
            }
            checked = validate_recommendation(
                recommendation,
                read_timestep_controls(case / "system" / "controlDict"),
                None, None, [], 0.05, 0.8, 1.2, False, capability,
            )
            self.assertEqual(checked["status"], "proposal_ready")
            self.assertEqual(checked["action"], "set_max_co")

            risks = assess_risks(
                {
                    "fatal_markers": [],
                    "delta_t_median": 5e-5,
                    "residual_trend_ratio": 1.0,
                    "continuity_peak": 1e-9,
                },
                {
                    "recommendation": {"action": "set_max_co"},
                    "metrics": {"delta_t_median": 5e-5},
                    "controls_after": {"maxCo": 0.6},
                },
            )
            self.assertIn("effective_timestep_unchanged", risks)

    def test_explicit_reader_timestep_blocks_deviation_without_override(self):
        recommendation = {
            "status": "proposal_ready", "summary": "调整", "action": "set_delta_t",
            "max_co": None, "delta_t": 1e-4, "risk_level": "low", "evidence": [],
            "reference_constraint": {
                "status": "explicit", "quantity": "deltaT", "value": 5e-5,
                "unit": "s", "applicability": "applicable",
                "source_path": "papers/source.pdf", "source_location": "page 4 Table I",
            },
        }
        current = {"deltaT": 5e-5, "adjustTimeStep": "no", "maxCo": 0.5, "maxDeltaT": 5e-5}
        checked = validate_recommendation(
            recommendation, current, None, None, [], 0.05, 0.8, 1.2, False,
            {"set_max_co": "unknown"},
        )
        self.assertEqual(checked["status"], "blocked")
        self.assertEqual(checked["action"], "keep")

    def test_stage_index_references_single_log_offsets(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            log = case / "log" / "run-direct.log"
            log.write_text(
                "OPENFOAM_TEAM_STAGE stage=solve status=start\nsolver output\n"
                "OPENFOAM_TEAM_STAGE stage=solve status=completed\n"
                "OPENFOAM_TEAM_STAGE stage=reconstruct status=skipped reason=serial\n"
            )
            index = write_stage_index(case, log)
            payload = json.loads(index.read_text())
            self.assertEqual(payload["schema"], "openfoam-run-stage-index/v1")
            self.assertEqual(payload["latest_status"]["solve"], "completed")
            self.assertNotIn("solver output", index.read_text())

    def test_solver_evidence_is_bounded_and_targets_complete_steps(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            with log.open("wb") as stream:
                stream.truncate(32 * 1024 * 1024)
            with log.open("a", encoding="utf-8") as stream:
                stream.write(self._solver_steps(0, 8, 0.4, 1e-7))
            evidence = collect_solver_evidence(
                log,
                target_steps=200,
                batch_scan_bytes=4 * 1024 * 1024,
                total_scan_bytes=4 * 1024 * 1024,
            )
            self.assertEqual(evidence["coverage"]["steps_found"], 8)
            self.assertTrue(evidence["coverage"]["coverage_limited"])
            self.assertLessEqual(
                evidence["coverage"]["bytes_examined"], 4 * 1024 * 1024
            )
            self.assertEqual(evidence["coverage"]["stop_reason"], "total_scan_limit")

    def test_solver_evidence_resumes_batches_until_target(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            log = root / "solver.log"
            filler = (("x" * 4095) + "\n") * 512
            with log.open("w", encoding="utf-8") as stream:
                for index in range(6):
                    stream.write(self._solver_steps(index, index + 1, 0.4, 1e-7))
                    stream.write(filler)
                stream.write("End\n")
            cursor = root / "cursor.json"
            limited = collect_solver_evidence(
                log,
                target_steps=5,
                batch_scan_bytes=4 * 1024 * 1024,
                total_scan_bytes=4 * 1024 * 1024,
                cursor_path=cursor,
            )
            self.assertLess(limited["coverage"]["steps_found"], 5)
            self.assertEqual(limited["coverage"]["stop_reason"], "total_scan_limit")
            self.assertTrue(cursor.is_file())

            resumed = collect_solver_evidence(
                log,
                target_steps=5,
                batch_scan_bytes=4 * 1024 * 1024,
                total_scan_bytes=16 * 1024 * 1024,
                cursor_path=cursor,
            )
            self.assertEqual(resumed["coverage"]["steps_found"], 5)
            self.assertEqual(resumed["coverage"]["stop_reason"], "target_steps_reached")
            self.assertGreaterEqual(len(resumed["coverage"]["batches"]), 2)
            self.assertFalse(cursor.exists())

    def test_solver_evidence_aggregates_janaf_warning_storm(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            text = self._solver_steps(0, 4, 0.4, 1e-7)
            text += (
                "--> FOAM Warning :\n"
                "attempt to use janafThermo<EquationOfState> out of temperature "
                "range 200 -> 5000; T = 187.5\n"
                "End\n"
            )
            log.write_text(text)
            evidence = collect_solver_evidence(log, target_steps=4)
            warnings = evidence["warnings"]
            self.assertEqual(warnings["foam_warning_frames"], 1)
            self.assertEqual(warnings["janaf_out_of_range"], 1)
            self.assertEqual(warnings["janaf_below_range"], 1)
            self.assertEqual(warnings["janaf_temperature_min"], 187.5)
            self.assertEqual(
                warnings["dominant_warning"], "janaf_temperature_out_of_range"
            )

    def test_postprocessing_evidence_selects_latest_segment_and_200_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            old = case / "postProcessing" / "residualHistory" / "0"
            latest = case / "postProcessing" / "residualHistory" / "0.1"
            old.mkdir(parents=True)
            latest.mkdir(parents=True)
            (old / "residuals.dat").write_text("# Time p\n0 1\n")
            rows = "# Time p Ux\n" + "".join(
                f"{index / 1000:.3f} {1 / (index + 1):.8g} {2 / (index + 1):.8g}\n"
                for index in range(250)
            )
            (latest / "residuals.dat").write_text(rows)
            evidence = collect_postprocessing_evidence(case)
            self.assertEqual(evidence["selected_datasets"], 1)
            dataset = evidence["datasets"][0]
            self.assertEqual(
                dataset["path"],
                "postProcessing/residualHistory/0.1/residuals.dat",
            )
            self.assertEqual(dataset["rows_found"], 200)
            self.assertAlmostEqual(dataset["time_first"], 0.05)
            self.assertAlmostEqual(dataset["time_last"], 0.249)
            self.assertLess(
                dataset["column_metrics"]["p"]["last"],
                dataset["column_metrics"]["p"]["first"],
            )

    def test_run_evidence_includes_config_without_bulk_field_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "system").mkdir(exist_ok=True)
            (case / "system" / "controlDict").write_text(
                "application pimpleFoam;\ndeltaT 1e-4;\nmaxCo 0.5;\n"
            )
            solver_log = case / "log" / "run-test.log"
            solver_log.write_text(self._solver_steps(0, 4, 0.4, 1e-7) + "End\n")
            run = {
                "run_id": "test",
                "task_id": "task",
                "status": "completed",
                "exit_code": 0,
                "termination_reason": "done",
                "started_at": "now",
                "ended_at": "now",
                "timeout_seconds": 0,
                "log_path": "log/run-test.log",
            }
            output, evidence = write_run_evidence(case, run)
            self.assertTrue(output.is_file())
            self.assertEqual(evidence["coverage"]["steps_found"], 4)
            self.assertIn("system/controlDict", evidence["configuration"])

    def test_pre_solver_evidence_survives_invalid_stage_index(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            log = case / "log" / "run-test.log"
            log.write_text("FOAM FATAL ERROR: missing library\n")
            index = case / "log" / "workflow" / "run-test-stages.json"
            index.write_text("{invalid")
            run = {"run_id": "test", "log_path": "log/run-test.log",
                   "status": "failed", "exit_code": 1}
            _, evidence = write_run_evidence(case, run)
            self.assertEqual(evidence["schema"], "openfoam-run-failure-evidence/v1")
            self.assertEqual(evidence["stage_index"]["latest_status"], {})
            self.assertIn("FOAM FATAL ERROR", evidence["failure_context"]["tail"])

    def test_existing_log_analysis_auto_or_explicit_invokes_analyzer(self):
        class HistoricalAnalyzer:
            def __init__(self):
                self.prompts = []

            def invoke_read_only(self, role, case_dir, prompt):
                self.prompts.append((role, prompt))
                return result("validated", "bounded historical log is stable")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            log = case / "log" / "solver.log"
            log.write_text(self._solver_steps(0, 5, 0.4, 1e-7) + "End\n")
            backend = HistoricalAnalyzer()
            analyzed = analyze_existing_log(
                case,
                target_steps=200,
                batch_scan_bytes=4 * 1024 * 1024,
                total_scan_bytes=4 * 1024 * 1024,
                backend=backend,
            )
            self.assertEqual(analyzed["status"], "validated")
            self.assertEqual(analyzed["log_file"], "log/solver.log")
            self.assertEqual(analyzed["coverage"]["steps_found"], 5)
            self.assertTrue((case / analyzed["evidence_file"]).is_file())
            self.assertEqual(backend.prompts[0][0], "analyzer")
            self.assertIn(analyzed["evidence_file"], backend.prompts[0][1])
            self.assertIn(
                "bounded historical log is stable",
                (case / "task" / "history.md").read_text(),
            )
            self.assertEqual(resolve_log_file(case, "log/solver.log"), log)

            outside = case / "outside.log"
            outside.write_text("Time = 1\n")
            with self.assertRaisesRegex(ValueError, "log/"):
                resolve_log_file(case, "outside.log")

    def test_existing_log_analysis_auto_selects_direct_run_log(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            older = case / "log" / "run-older.log"
            older.write_text(self._solver_steps(0, 2, 0.3, 1e-7))
            direct = case / "log" / "run-direct.log"
            direct.write_text(self._solver_steps(2, 6, 0.4, 1e-7) + "End\n")
            os.utime(older, ns=(1, 1))
            os.utime(direct, ns=(2, 2))

            self.assertEqual(resolve_log_file(case), direct.resolve())

    def test_auxiliary_log_retention_does_not_delete_native_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            native = case / "log" / "run-native.log"
            native.write_text("native")
            auxiliary = case / "log" / "workflow"
            for index in range(5):
                (auxiliary / f"check-{index}.log").write_text("x" * 10)
            result_value = prune_workflow_logs(case, max_files=2, max_bytes=100)
            self.assertEqual(result_value["kept_files"], 2)
            self.assertTrue(native.is_file())

    def test_force_coeffs_capability_gates_foundation_esi_and_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            library_dir = Path(temp)
            (library_dir / "libforces.so").write_bytes(b"prefix forceCoeffs suffix")
            foundation = detect_force_coeffs_capability(
                {
                    "WM_PROJECT_VERSION": "10",
                    "WM_PROJECT_DIR": "/opt/OpenFOAM/OpenFOAM-10",
                    "FOAM_LIBBIN": str(library_dir),
                }
            )
            esi = detect_force_coeffs_capability(
                {
                    "WM_PROJECT_VERSION": "v2312",
                    "WM_PROJECT_DIR": "/opt/OpenFOAM/OpenFOAM-v2312",
                    "FOAM_LIBBIN": str(library_dir),
                }
            )
            unknown = detect_force_coeffs_capability(
                {
                    "WM_PROJECT_VERSION": "custom",
                    "WM_PROJECT_DIR": "/opt/custom",
                    "FOAM_LIBBIN": str(library_dir),
                }
            )
            self.assertTrue(foundation["supported"])
            self.assertEqual(foundation["family"], "foundation")
            self.assertTrue(esi["supported"])
            self.assertEqual(esi["family"], "openfoam-com")
            self.assertFalse(unknown["supported"])

    def test_force_coeffs_discovery_requires_unambiguous_writer_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            capability = {
                "supported": True,
                "family": "foundation",
                "version": "10",
                "library": "/opt/libforces.so",
                "reason": "supported",
            }
            backend = FakeForceDiscoveryBackend()
            configured = {
                "status": "configured_live",
                "changed": True,
                "log_file": "log/force-config.log",
            }
            with (
                patch(
                    "openfoam_team.force_discovery.detect_force_coeffs_capability",
                    return_value=capability,
                ),
                patch(
                    "openfoam_team.force_discovery.ensure_force_coeffs",
                    return_value=configured,
                ) as ensure,
            ):
                result_value = discover_force_coeffs(
                    case, configure=True, backend=backend
                )
            self.assertEqual(backend.roles, ["analyzer", "writer"])
            self.assertTrue(result_value["configured"])
            self.assertEqual(ensure.call_args.kwargs["patches"], ["cylinder"])
            self.assertEqual(ensure.call_args.kwargs["area_ref"], 0.02)
            history = (case / "task" / "history.md").read_text()
            self.assertIn("选定参数", history)
            self.assertIn("Aref = diameter", history)

            ambiguous = force_discovery_result("needs_confirmation")
            ambiguous["summary"] = "reference area is not unique"
            ambiguous["area_ref"] = None
            ambiguous["ambiguous_parameters"] = ["area_ref"]
            ambiguous["candidates"] = [
                {
                    "parameter": "area_ref",
                    "value": "0.02",
                    "basis": "actual span",
                    "risk": "may differ from unit-span literature convention",
                }
            ]
            backend = FakeForceDiscoveryBackend(analyzer=ambiguous)
            with (
                patch(
                    "openfoam_team.force_discovery.detect_force_coeffs_capability",
                    return_value=capability,
                ),
                patch(
                    "openfoam_team.force_discovery.ensure_force_coeffs"
                ) as ensure,
            ):
                result_value = discover_force_coeffs(
                    case, configure=True, backend=backend
                )
            self.assertEqual(result_value["status"], "needs_confirmation")
            self.assertEqual(backend.roles, ["analyzer"])
            ensure.assert_not_called()
            self.assertIn(
                "待人类确认：area\\_ref",
                (case / "task" / "history.md").read_text(),
            )

    def test_force_coeffs_parser_supports_foundation_and_esi_headers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            foundation = root / "foundation.dat"
            foundation.write_text(
                "# Time Cm Cd Cl Cl(f) Cl(r)\n"
                "0.1 0 1.0 -0.2 0 0\n"
                "0.2 0 1.1 0.2 0 0\n"
                "0.3 0 0.9 -0.2 0 0\n"
                "0.4 0 1.0 0.2 0 0\n"
            )
            esi = root / "esi.dat"
            esi.write_text(
                "# Time Cd Cs Cl CmRoll CmPitch CmYaw\n"
                "0.1 1.0 0 -0.2 0 0 0\n"
                "0.2 1.1 0 0.2 0 0 0\n"
                "0.3 0.9 0 -0.2 0 0 0\n"
                "0.4 1.0 0 0.2 0 0 0\n"
            )
            org = parse_force_coefficients(
                foundation, u_inf=5, length_ref=0.1
            )
            com = parse_force_coefficients(esi, u_inf=5, length_ref=0.1)
            self.assertAlmostEqual(org["cd_mean"], 1.0)
            self.assertAlmostEqual(com["cd_mean"], 1.0)
            self.assertAlmostEqual(org["cl_rms"], com["cl_rms"])
            self.assertIsNotNone(org["strouhal_estimate"])

    def test_timestep_parser_associates_controls_before_time_line(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            log.write_text(
                self._solver_steps(0, 3, 0.2, 1e-7)
                + self._solver_steps(3, 6, 0.7, 1e-7)
            )
            metrics = parse_solver_log(log, 3)
            self.assertAlmostEqual(metrics["max_co_median"], 0.7)
            self.assertAlmostEqual(metrics["max_co_peak"], 0.7)

    def test_timestep_parser_collects_ras_and_lagrangian_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "solver.log"
            log.write_text(
                self._solver_steps(0, 6, 0.4, 1e-7)
                + "smoothSolver: Solving for omega, Initial residual = 0.1, "
                "Final residual = 2e-6, No Iterations 2\n"
                + "Particle Courant Number mean: 0.2 max: 0.8\n"
                + "number of parcels = 120\n"
                + "mass in system = 0.004\n"
            )
            metrics = parse_solver_log(log, 6)
            self.assertIn("Ux", metrics["field_residual_medians"])
            self.assertTrue(metrics["lagrangian"]["detected"])
            self.assertAlmostEqual(
                metrics["lagrangian"]["particle_courant_peak"], 0.8
            )
            self.assertEqual(metrics["lagrangian"]["parcel_count_last"], 120)

    def test_timestep_verifier_records_insufficient_new_steps(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            solver_log = case / "log" / "solver.log"
            solver_log.write_text(self._solver_steps(0, 3, 0.4, 1e-7))
            store = RunStore(case)
            run = store.create("tune", "test", "true", 0, 2, 0, None)
            store.update(run["run_id"], status="running")
            record = {
                "review_id": "review-one",
                "run_id": run["run_id"],
                "log_file": "log/solver.log",
                "log_offset": solver_log.stat().st_size,
                "applied": True,
                "verification": "pending",
            }
            from openfoam_team.timestep import append_timestep_record

            append_timestep_record(case, record)
            result = verify_timestep(
                case,
                run["run_id"],
                "review-one",
                verify_steps=3,
                verify_timeout=0,
                window_steps=10,
                min_max_co=0.05,
                max_max_co=0.8,
                max_increase_factor=1.2,
                model=None,
                auto_rollback=True,
            )
            self.assertEqual(result["verification"], "blocked")
            self.assertIn("至少需要 3 个", (case / "task" / "history.md").read_text())

    @staticmethod
    def _solver_steps(start, stop, max_co, residual):
        lines = []
        for index in range(start, stop):
            lines.extend(
                [
                    f"Courant Number mean: 0.1 max: {max_co}",
                    "deltaT = 0.0001",
                    f"Time = {(index + 1) * 0.0001}s",
                    "PIMPLE: Iteration 1",
                    f"smoothSolver: Solving for Ux, Initial residual = 0.1, Final residual = {residual}, No Iterations 2",
                    "time step continuity errors : sum local = 1e-8, global = 1e-9, cumulative = 1e-9",
                    "ExecutionTime = 1 s  ClockTime = 1 s",
                ]
            )
        return "\n".join(lines) + "\n"

    def test_compile_policy_requires_authorization_and_blocks_upload(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            library = load_config(case)["solver_library"]
            denied = result("ready_for_run", "compile")
            denied["commands"] = ["cd src/demo && wmake"]
            enforce_coder_policy(case, denied, library, False)
            self.assertEqual(denied["status"], "blocked")
            self.assertIn("明确设置编译授权", denied["next_request"])

            denied_clean = result("ready_for_run", "clean build")
            denied_clean["commands"] = ["cd src/demo && wclean"]
            enforce_coder_policy(case, denied_clean, library, False)
            self.assertEqual(denied_clean["status"], "blocked")

            upload = result("ready_for_run", "upload")
            upload["commands"] = ["git push origin main"]
            enforce_coder_policy(case, upload, library, True)
            self.assertEqual(upload["status"], "blocked")

    def test_shared_solver_registry_records_identity_and_human_document(self):
        with tempfile.TemporaryDirectory() as temp:
            collection = Path(temp)
            case = collection / "case-a"
            case.mkdir()
            initialize_case(case, [], case_collection_dir=str(collection))
            library = Path(load_config(case)["solver_library"])
            artifact = library / "artifacts" / "demo-v1" / "demoFoam"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"\x7fELFdemo")
            artifact.chmod(0o755)
            value = result("solver_ready", "共享求解器构建验证完成。")
            value["solver_manifest"] = {
                "artifact_id": "demo-v1",
                "solver_name": "demoFoam",
                "kind": "application",
                "artifact_path": "artifacts/demo-v1/demoFoam",
                "capabilities": ["不可压缩瞬态流动"],
                "algorithms": ["PIMPLE"],
                "implementation": "基于已安装版本源码扩展一个输运方程。",
                "build_purpose": "提供瞬态输运方程求解能力。",
                "build_rationale": "现有求解器缺少当前算例需要的输运方程。",
                "applicability": ["Foundation 10，当前 WM_OPTIONS"],
                "references": ["reader evidence：paper.pdf 第 3 节"],
                "validation_status": "build_verified",
            }
            identity = {
                "WM_PROJECT": "OpenFOAM",
                "WM_PROJECT_VERSION": "10",
                "WM_OPTIONS": "linux64GccDPInt32Opt",
                "WM_COMPILER": "Gcc",
            }
            with patch.dict(os.environ, identity, clear=False):
                manifest_path = register_solver_result(library, value)
                catalog = catalog_summary(library, "demo-v1")
            self.assertEqual(manifest_path, "registry/solvers/demo-v1.json")
            self.assertTrue(catalog[0]["environment_match"])
            self.assertTrue((library / "docs" / "solvers" / "demo-v1.md").is_file())
            document = (library / "docs" / "solvers" / "demo-v1.md").read_text()
            self.assertIn("提供瞬态输运方程求解能力", document)
            self.assertIn("现有求解器缺少", document)

    def test_build_attempts_record_purpose_and_missing_information(self):
        with tempfile.TemporaryDirectory() as temp:
            collection = Path(temp)
            case = collection / "case"
            case.mkdir()
            initialize_case(case, [], case_collection_dir=str(collection))
            library = Path(load_config(case)["solver_library"])
            completed = result("solver_ready", "编译完成")
            completed["solver_manifest"] = {
                "artifact_id": "demo-v1",
                "build_purpose": "提供气泡矩闭合模型。",
                "build_rationale": "原生库没有当前所需闭合关系。",
            }
            record_build_attempt(library, case, "task-1", completed, ["wmake libso"])
            self.assertEqual(completed["status"], "solver_ready")
            self.assertIn("编译代码功能：提供气泡矩闭合模型。", completed["details"])
            self.assertIn("需要编译的原因：原生库没有当前所需闭合关系。", completed["details"])
            append_history(case, "coder", completed)
            history = (case / "task" / "history.md").read_text()
            self.assertIn("编译代码功能：提供气泡矩闭合模型。", history)
            self.assertIn("共享编译记录：registry/builds.jsonl", history)

            failed = result("issue", "wmake 失败")
            failed["details"] = ["编译代码功能：生成气泡矩库。", "需要编译的原因：现有库缺少该模型。"]
            record_build_attempt(library, case, "task-2", failed, ["wmake libso"])
            self.assertEqual(failed["status"], "issue")

            incomplete = result("issue", "wmake 失败")
            record_build_attempt(library, case, "task-3", incomplete, ["wmake libso"])
            self.assertEqual(incomplete["status"], "blocked")
            self.assertIn("补充", incomplete["next_request"])
            records = [json.loads(line) for line in (library / "registry" / "builds.jsonl").read_text().splitlines()]
            self.assertEqual([entry["task_id"] for entry in records], ["task-1", "task-2", "task-3"])
            self.assertEqual(records[1]["build_purpose"], "生成气泡矩库。")
            self.assertEqual(records[2]["build_rationale"], "")

    def test_new_solver_manifest_requires_build_explanation(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp) / "case"
            case.mkdir()
            initialize_case(case, [])
            library = Path(load_config(case)["solver_library"])
            artifact = library / "artifacts" / "demo-v1" / "demoFoam"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"\x7fELFdemo")
            artifact.chmod(0o755)
            value = result("solver_ready", "构建完成")
            value["solver_manifest"] = {
                "artifact_id": "demo-v1", "solver_name": "demoFoam",
                "kind": "application", "artifact_path": "artifacts/demo-v1/demoFoam",
                "capabilities": ["瞬态流动"], "algorithms": ["PIMPLE"],
                "implementation": "扩展求解器", "applicability": ["本地环境"],
                "references": ["安装源码"],
            }
            identity = {"WM_PROJECT": "OpenFOAM", "WM_PROJECT_VERSION": "10",
                        "WM_OPTIONS": "linux64GccDPInt32Opt", "WM_COMPILER": "Gcc"}
            with patch.dict(os.environ, identity, clear=False):
                with self.assertRaisesRegex(ValueError, "build_purpose and build_rationale"):
                    register_solver_result(library, value)

    def test_disabled_coder_routes_solver_gap_to_human(self):
        class SolverGapBackend:
            def invoke(self, role, case_dir, prompt):
                self.role = role
                value = result("need_solver", "需要新增求解器能力。")
                value["next_request"] = "需要自定义输运模型。"
                return value

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = SolverGapBackend()
            state = {
                "case_dir": str(case),
                "task_id": "coder-disabled",
                "request": "prepare",
                "cycle": 0,
                "max_cycles": 2,
                "last_agent": "human",
                "last_status": "submitted",
                "finished": False,
                "result_summary": "",
                "run_id": "",
                "model": None,
                "run_timeout": -1,
                "compile_allowed": False,
                "coder_mode": "disabled",
                "solver_artifact_id": "",
            }
            final = build_workflow(backend).invoke(state)
            self.assertEqual(backend.role, "writer")
            self.assertEqual(final["last_status"], "blocked")
            self.assertIn("CODER_MODE=disabled", final["result_summary"])

    def test_coder_calls_stop_at_max_cycles(self):
        class SolverLoopBackend:
            def __init__(self):
                self.roles = []

            def invoke(self, role, case_dir, prompt):
                self.roles.append(role)
                if role == "writer":
                    return result("need_solver", "仍缺少自定义能力。")
                return result("solver_not_required", "请重新核对原生求解器。")

        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = SolverLoopBackend()
            final = build_workflow(backend).invoke(
                {
                    "case_dir": str(case),
                    "task_id": "coder-limit",
                    "request": "resolve solver capability",
                    "cycle": 0,
                    "max_cycles": 2,
                    "last_agent": "human",
                    "last_status": "submitted",
                    "finished": False,
                    "result_summary": "",
                    "run_id": "",
                    "model": None,
                    "run_timeout": -1,
                    "compile_allowed": False,
                    "solver_library": str(case.parent / "localSolver"),
                    "coder_mode": "auto",
                    "solver_artifact_id": "",
                    "coder_calls": 0,
                    "reader_directories": [],
                    "reader_request": "",
                    "reader_return_to": "writer",
                    "reader_requester": "human",
                    "reader_calls": 0,
                    "reader_parsed_files": [],
                }
            )
            self.assertEqual(
                backend.roles, ["writer", "coder", "writer", "coder", "writer"]
            )
            self.assertEqual(final["last_status"], "blocked")
            self.assertIn("最大调用次数", final["result_summary"])

    def test_compile_policy_ignores_tool_discovery_and_plain_text(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            library = load_config(case)["solver_library"]
            inspected = result("ready_for_run", "environment inspection")
            inspected["_trace_commands"] = [
                "/bin/bash -lc \"mkdir -p log/workflow\n"
                "{\n"
                "  printf 'WM_PROJECT_DIR=%s\\n' \"${WM_PROJECT_DIR:-}\"\n"
                "  command -v foamDictionary blockMesh wmake wclean gcc\n"
                "  type -a cmake ninja\n"
                "  which clang clang++\n"
                "  echo 'make is available'\n"
                "}\""
            ]

            enforce_coder_policy(case, inspected, library, True)

            self.assertEqual(inspected["status"], "ready_for_run")
            self.assertNotIn("_trace_commands", inspected)
            self.assertEqual(inspected["details"], [])

            wrapped_compile = result("ready_for_run", "wrapped compile")
            wrapped_compile["commands"] = ['/bin/bash -lc "wmake"']
            enforce_coder_policy(case, wrapped_compile, library, False)
            self.assertEqual(wrapped_compile["status"], "blocked")
            self.assertTrue(
                any("本轮未授权编译" in item for item in wrapped_compile["details"])
            )

    def test_compile_policy_accepts_one_local_exe_or_lib_target(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            library = Path(load_config(case)["solver_library"])
            make_dir = library / "solvers" / "demo" / "Make"
            make_dir.mkdir(parents=True, exist_ok=True)
            make_files = make_dir / "files"
            make_files.write_text("demo.C\nEXE = $(FOAM_USER_APPBIN)/demo\n")
            denied = result("ready_for_run", "bad target")
            denied["files_changed"] = [
                "solvers/demo/Make/files"
            ]
            enforce_coder_policy(case, denied, str(library), True)
            self.assertEqual(denied["status"], "blocked")
            self.assertIn("无需重复授权", denied["next_request"])

            target = library / "artifacts" / "demo-v1" / "demo"
            target.parent.mkdir(parents=True, exist_ok=True)
            make_files.write_text(f"demo.C\nEXE = {target}\n")
            target.write_bytes(b"\x7fELF")
            target.chmod(0o755)
            allowed = result("ready_for_run", "local target")
            allowed["commands"] = ["cd solvers/demo && wmake"]
            enforce_coder_policy(case, allowed, str(library), True)
            self.assertEqual(allowed["status"], "ready_for_run")

            model_make_dir = library / "src" / "demo-model" / "Make"
            model_make_dir.mkdir(parents=True, exist_ok=True)
            model_make_files = model_make_dir / "files"
            library_target = library / "artifacts" / "demo-lib-v1" / "libDemo"
            library_target.parent.mkdir(parents=True, exist_ok=True)
            model_make_files.write_text(f"demo.C\nLIB = {library_target}\n")
            Path(str(library_target) + ".so").write_bytes(b"\x7fELF")
            library_result = result("ready_for_run", "local library")
            library_result["commands"] = [
                "(cd src/demo-model && wclean)",
                "(cd src/demo-model && wmake)",
            ]
            enforce_coder_policy(case, library_result, str(library), True)
            self.assertEqual(library_result["status"], "ready_for_run")

            Path(str(library_target) + ".so").unlink()
            missing_library = result("ready_for_run", "missing library output")
            missing_library["commands"] = [
                "(cd src/demo-model && wmake)"
            ]
            enforce_coder_policy(case, missing_library, str(Path(load_config(case)["solver_library"])), True)
            self.assertEqual(missing_library["status"], "blocked")
            self.assertTrue(
                any("未生成 ELF 共享库" in item for item in missing_library["details"])
            )

            model_make_files.write_text("demo.C\nLIB = $(FOAM_USER_LIBBIN)/libDemo\n")
            external_library = result("ready_for_run", "external library")
            external_library["files_changed"] = [
                "src/demo-model/Make/files"
            ]
            enforce_coder_policy(case, external_library, str(Path(load_config(case)["solver_library"])), True)
            self.assertEqual(external_library["status"], "blocked")

            make_files.write_text(
                f"demo.C\nEXE = {target}\nLIB = {library_target}\n"
            )
            ambiguous = result("ready_for_run", "two targets")
            ambiguous["files_changed"] = ["solvers/demo/Make/files"]
            enforce_coder_policy(case, ambiguous, str(Path(load_config(case)["solver_library"])), True)
            self.assertEqual(ambiguous["status"], "blocked")
            self.assertIn("必须且只能声明一个", ambiguous["details"][-1])

            misplaced_dir = library / "src" / "misplaced-solver" / "Make"
            misplaced_dir.mkdir(parents=True, exist_ok=True)
            misplaced_target = library / "artifacts" / "misplaced-v1" / "solver"
            misplaced_target.parent.mkdir(parents=True, exist_ok=True)
            (misplaced_dir / "files").write_text(
                f"solver.C\nEXE = {misplaced_target}\n"
            )
            misplaced = result("ready_for_run", "misplaced solver")
            misplaced["files_changed"] = ["src/misplaced-solver/Make/files"]
            enforce_coder_policy(case, misplaced, str(library), True)
            self.assertEqual(misplaced["status"], "blocked")
            self.assertTrue(any("求解器 EXE 必须位于" in item for item in misplaced["details"]))

            misplaced_model_dir = library / "solvers" / "misplaced-model" / "Make"
            misplaced_model_dir.mkdir(parents=True, exist_ok=True)
            misplaced_model_target = library / "artifacts" / "misplaced-model-v1" / "libModel"
            misplaced_model_target.parent.mkdir(parents=True, exist_ok=True)
            (misplaced_model_dir / "files").write_text(
                f"model.C\nLIB = {misplaced_model_target}\n"
            )
            misplaced_model = result("ready_for_run", "misplaced model")
            misplaced_model["files_changed"] = [
                "solvers/misplaced-model/Make/files"
            ]
            enforce_coder_policy(case, misplaced_model, str(library), True)
            self.assertEqual(misplaced_model["status"], "blocked")
            self.assertTrue(
                any(
                    "运行时库或模型 LIB 必须位于" in item
                    for item in misplaced_model["details"]
                )
            )

            compiler = result("ready_for_run", "direct compiler")
            compiler["commands"] = ["cd solvers/demo && gcc demo.C -o demo"]
            enforce_coder_policy(case, compiler, str(Path(load_config(case)["solver_library"])), True)
            self.assertEqual(compiler["status"], "blocked")

    def test_compile_policy_correlates_unscoped_trace_with_local_output(self):
        with tempfile.TemporaryDirectory() as temp:
            collection = Path(temp)
            case = collection / "case"
            case.mkdir()
            initialize_case(
                case, [], case_collection_dir=str(collection),
                solver_compile_allowed=True,
            )
            library = Path(load_config(case)["solver_library"])
            project = library / "solvers" / "demo"
            (project / "Make").mkdir(parents=True)
            target = library / "artifacts" / "demo" / "demo"
            target.parent.mkdir(parents=True)
            (project / "Make" / "files").write_text(f"demo.C\nEXE = {target}\n")
            target.write_bytes(b"\x7fELF")
            target.chmod(0o755)
            log = library / "logs" / "demo.log"

            allowed = result("ready_for_run", "编译完成，待 smoke")
            allowed["files_changed"] = ["solvers/demo/Make/files"]
            allowed["_trace_commands"] = [
                f"/bin/bash -lc 'wmake -j 2 >> {log} 2>&1'"
            ]
            enforce_coder_policy(case, allowed, str(library), True)
            self.assertEqual(allowed["status"], "ready_for_run")

            outside = result("ready_for_run", "external build")
            outside["files_changed"] = allowed["files_changed"]
            outside["commands"] = ["cd /tmp/outside && wmake"]
            enforce_coder_policy(case, outside, str(library), True)
            self.assertEqual(outside["status"], "blocked")

            unrelated = result("ready_for_run", "no project")
            unrelated["commands"] = ["wmake"]
            enforce_coder_policy(case, unrelated, str(library), True)
            self.assertEqual(unrelated["status"], "blocked")

            target.unlink()
            missing = result("ready_for_run", "missing output")
            missing["files_changed"] = allowed["files_changed"]
            missing["commands"] = ["wmake"]
            enforce_coder_policy(case, missing, str(library), True)
            self.assertEqual(missing["status"], "blocked")

    def test_submit_uses_persisted_compile_authorization(self):
        with tempfile.TemporaryDirectory() as temp:
            collection = Path(temp)
            case = collection / "case"
            case.mkdir()
            initialize_case(
                case, [], case_collection_dir=str(collection),
                solver_compile_allowed=True,
            )
            with patch("openfoam_team.cli.queue_submission", return_value={"task_id": "test"}) as queued:
                cli_main(["submit", "--case", str(case), "--request", "prepare", "--detach"])
            self.assertTrue(queued.call_args.kwargs["compile_allowed"])

            initialize_case(
                case, [], case_collection_dir=str(collection),
                solver_compile_allowed=False,
            )
            with patch("openfoam_team.cli.queue_submission", return_value={"task_id": "test"}) as queued:
                cli_main(["submit", "--case", str(case), "--request", "prepare", "--detach"])
            self.assertFalse(queued.call_args.kwargs["compile_allowed"])

    def test_compile_policy_ignores_dormant_make_projects(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            library = Path(load_config(case)["solver_library"])
            make_dir = library / "src" / "dormant" / "Make"
            make_dir.mkdir(parents=True, exist_ok=True)
            (make_dir / "files").write_text(
                "dormant.C\nLIB = $(FOAM_USER_LIBBIN)/libDormant\n"
            )
            unrelated = result("ready_for_run", "case-only change")
            unrelated["files_changed"] = ["system/controlDict"]
            enforce_coder_policy(case, unrelated, str(library), True)
            self.assertEqual(unrelated["status"], "ready_for_run")

    def test_compile_policy_blocks_symlink_and_restores_external_artifact(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            tempfile.TemporaryDirectory() as external,
        ):
            case = Path(temp)
            initialize_case(case, [])
            library = case / "solver-link"
            library.symlink_to(Path(external), target_is_directory=True)
            symlinked = result("ready_for_run", "symlink")
            enforce_coder_policy(case, symlinked, str(library), True)
            self.assertEqual(symlinked["status"], "blocked")
            guard = SolverSourceGuard(case)
            guard.capture()
            escaped_object = case / "escaped.o"
            escaped_object.write_bytes(b"compiled")
            self.assertEqual(guard.restore_violations(), ["escaped.o"])
            self.assertFalse(escaped_object.exists())

    def test_writer_guard_accepts_native_surface_check_output(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            diagnostic = case / "selfInterPoints.obj"
            for content in (b"", b"v -0.25 1e-4 2\nv 0 1 2\n"):
                guard = SolverSourceGuard(case)
                guard.capture()
                diagnostic.write_bytes(content)
                self.assertEqual(guard.restore_violations(), [])
                self.assertEqual(diagnostic.read_bytes(), content)

            guard = SolverSourceGuard(case)
            guard.capture()
            diagnostic.write_bytes(b"\x7fELF")
            (case / "custom.obj").write_bytes(b"object")
            self.assertEqual(guard.restore_violations(), ["custom.obj", "selfInterPoints.obj"])
            self.assertFalse(diagnostic.exists())

    def test_solver_source_guard_and_runner_guard_restore_outside_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            outside = case / "customSolver.C"
            outside.write_text("original")
            local = case / "localSolver" / "src" / "demo.C"
            local.parent.mkdir(parents=True)
            local.write_text("local-original")
            source_guard = SolverSourceGuard(case)
            source_guard.capture()
            outside.write_text("forbidden")
            local.write_text("local-allowed")
            self.assertEqual(
                source_guard.restore_violations(),
                ["customSolver.C", "localSolver/src/demo.C"],
            )
            self.assertEqual(outside.read_text(), "original")
            self.assertEqual(local.read_text(), "local-original")

            runner_guard = RunnerGuard(case, [], ["localSolver"])
            runner_guard.capture()
            local.write_text("runner-forbidden")
            self.assertEqual(
                runner_guard.restore_violations(), ["localSolver/src/demo.C"]
            )
            self.assertEqual(local.read_text(), "local-original")


if __name__ == "__main__":
    unittest.main()
