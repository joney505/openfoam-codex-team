import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.agent_process import run_agent
from openfoam_team.codex_backend import (
    CodexCliBackend,
    CodexInvocationError,
    _trace_has_command_execution,
)
from openfoam_team.guard import RunnerGuard, input_files
from openfoam_team.locking import case_lock
from openfoam_team.run_store import RunStore
from openfoam_team.solver_registry import register_solver_result, verify_artifact
from openfoam_team.storage import initialize_case
from openfoam_team.timestep import (
    apply_recommendation,
    _invoke_writer_approval,
    read_timestep_controls,
    assess_risks,
)
from openfoam_team.validation import check_preflight, case_manifest
from openfoam_team.watcher import monitor_run, validate_run_command, queue_and_spawn
from openfoam_team.workflow import (
    continue_after_run,
    enforce_script_contracts,
    _invoke_persistent,
)
from test_workflow import (
    result,
    write_contract_scripts,
    record_preflight_fixture,
    FakeAnalyzerBackend,
)


class SafetyRegressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.case = self.root / "case"
        self.case.mkdir()
        initialize_case(self.case, [])

    def test_guard_restores_initial_fields_and_prunes_results(self):
        for name in ("0", "0.orig", "system", "constant", "processor0/100", "100"):
            (self.case / name).mkdir(parents=True, exist_ok=True)
        field = self.case / "0/U"
        field.write_text("original")
        (self.case / "processor0/100/U").write_text("large result")
        guard = RunnerGuard(self.case, [])
        guard.capture()
        field.write_text("changed")
        (self.case / "0/p").write_text("new")
        self.assertEqual(guard.restore_violations(), ["0/U", "0/p"])
        self.assertEqual(field.read_text(), "original")
        self.assertNotIn(self.case / "processor0/100/U", list(input_files(self.case)))

    def test_runner_rechecks_full_script_contract(self):
        write_contract_scripts(self.case)
        (self.case / "run_case.sh").write_text("#!/bin/bash\ntrue\n")
        checked = enforce_script_contracts(
            self.case,
            "run_case.sh",
            "validate_mesh.sh",
            "clean_case.sh",
            str(self.root / "localSolver"),
            result("launch_requested", "go"),
            "runner",
        )
        self.assertEqual(checked["status"], "issue")

    def test_command_validation_rejects_shell_expansion_and_alternate_interpreter(self):
        for command in (
            "/tmp/untrusted/bash run_case.sh",
            '"$(printf /bin)/bash" run_case.sh',
            "bash run_case.sh; true",
            "bash run_case.sh > output",
            "bash -c run_case.sh",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                validate_run_command(command, "run_case.sh")
        self.assertEqual(
            validate_run_command("./run_case.sh", "run_case.sh"),
            "/bin/bash ./run_case.sh",
        )

    def test_terminal_policy_and_call_budgets_are_preserved(self):
        policy = {
            "coder_mode": "disabled",
            "solver_artifact_id": "fixed-id",
            "coder_calls": 2,
            "reader_calls": 1,
            "reader_directories": [],
        }
        store = RunStore(self.case)
        run = store.create(
            "policy", "request", "bash run_case.sh", 10, 3, 1, None, task_policy=policy
        )
        store.update(run["run_id"], status="completed", exit_code=0)
        with patch(
            "openfoam_team.workflow._invoke_persistent",
            side_effect=lambda case, thread, state, *a, **kw: state,
        ):
            state = continue_after_run(self.case, run["run_id"], Mock())
        for key, value in policy.items():
            self.assertEqual(state[key], value)

    def test_two_watchers_only_start_once(self):
        store = RunStore(self.case)
        run = store.create("race", "request", "bash run_case.sh", 0, 3, 0, None)
        entered, release = threading.Event(), threading.Event()

        def start(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            child = Mock()
            child.poll.return_value = 0
            return child

        with patch("openfoam_team.watcher._start_child", side_effect=start) as launch:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(monitor_run, self.case, run["run_id"], 0.001, False)
                self.assertTrue(entered.wait(5))
                second = pool.submit(
                    monitor_run, self.case, run["run_id"], 0.001, False
                )
                second.result(timeout=5)
                release.set()
                first.result(timeout=5)
            self.assertEqual(launch.call_count, 1)

    def test_launch_handshake_does_not_execute_on_eof(self):
        marker = self.case / "launched"
        script = self.case / "run_case.sh"
        script.write_text(f"touch '{marker}'\n")
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "openfoam_team.launch_worker",
                "/bin/bash",
                str(script),
            ],
            input=b"",
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 125)
        self.assertFalse(marker.exists())

    def test_modified_input_cannot_launch_approved_run(self):
        write_contract_scripts(self.case)
        with patch("openfoam_team.watcher.spawn_watcher", return_value=1):
            run = queue_and_spawn(
                self.case,
                "seal",
                "request",
                "bash run_case.sh",
                5,
                3,
                0,
                None,
                False,
                str(self.root / "localSolver"),
                "run_case.sh",
            )
        (self.case / "run_case.sh").write_text("true\n")
        with patch("openfoam_team.watcher.subprocess.Popen") as launch:
            terminal = monitor_run(self.case, run["run_id"], 0.001, False)
        launch.assert_not_called()
        self.assertEqual(terminal["status"], "failed")

    def test_artifact_cannot_be_relabelled_or_silently_modified(self):
        library = self.root / "localSolver"
        artifact = library / "artifacts" / "demo-v1" / "demoFoam"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("#!/bin/sh\nexit 0\n")
        artifact.chmod(0o755)
        manifest = {
            "artifact_id": "demo-v1",
            "solver_name": "demoFoam",
            "kind": "application",
            "artifact_path": "artifacts/demo-v1/demoFoam",
            "capabilities": ["fixture"],
            "algorithms": ["fixture"],
            "implementation": "fixture",
            "build_purpose": "Provide fixture solver behavior.",
            "build_rationale": "Exercise artifact integrity checks.",
            "applicability": ["fixture"],
            "references": ["fixture"],
            "validation_status": "build_verified",
        }
        payload = {"status": "solver_ready", "solver_manifest": manifest}
        identity = {
            "WM_PROJECT": "OpenFOAM",
            "WM_PROJECT_VERSION": "10",
            "WM_OPTIONS": "test",
            "WM_COMPILER": "Gcc",
        }
        with patch.dict(os.environ, identity):
            register_solver_result(library, payload)
            verify_artifact(library, "demo-v1")
        with patch.dict(os.environ, {**identity, "WM_PROJECT_VERSION": "13"}):
            with self.assertRaisesRegex(ValueError, "immutable"):
                register_solver_result(library, payload)
        artifact.write_text("changed")
        with (
            patch.dict(os.environ, identity),
            self.assertRaisesRegex(ValueError, "content"),
        ):
            verify_artifact(library, "demo-v1")

    def prepare_controls(self):
        (self.case / "system").mkdir()
        control = self.case / "system/controlDict"
        baseline = "deltaT 0.01;\nadjustTimeStep yes;\nmaxCo 0.5;\nmaxDeltaT 0.1;\nendTime 10;\n"
        old = self.case / "task/before.controlDict"
        old.write_text(baseline)
        control.write_text(
            baseline.replace("maxCo 0.5", "maxCo 0.6").replace(
                "endTime 10", "endTime 20"
            )
        )
        return (
            control,
            old,
            {
                "rollback_snapshot": "task/before.controlDict",
                "controls_after": read_timestep_controls(control),
            },
        )

    def test_timestep_rollback_preserves_other_edits(self):
        control, old, pending = self.prepare_controls()
        with patch("openfoam_team.timestep.shutil.which", return_value="/bin/true"):
            apply_recommendation(self.case, "rollback", {"action": "rollback"}, pending)
        self.assertIn("endTime 20", control.read_text())
        self.assertEqual(read_timestep_controls(control)["maxCo"], 0.5)

    def test_timestep_rollback_refuses_conflicting_edit(self):
        control, old, pending = self.prepare_controls()
        control.write_text(control.read_text().replace("maxCo 0.6", "maxCo 0.7"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            apply_recommendation(self.case, "rollback", {"action": "rollback"}, pending)
        self.assertEqual(read_timestep_controls(control)["maxCo"], 0.7)

    def test_review_failure_restores_actual_modifications(self):
        control, _, _ = self.prepare_controls()
        original = control.read_text()

        class FailedBackend:
            def invoke(inner, *args):
                control.write_text("corrupt\n")
                raise CodexInvocationError("failure after write")

        checked = _invoke_writer_approval(
            FailedBackend(),
            self.case,
            {},
            {
                "action": "set_delta_t",
                "delta_t": 0.01,
                "risk_level": "low",
                "reference_constraint": {},
            },
        )
        self.assertEqual(checked["status"], "blocked")
        self.assertEqual(control.read_text(), original)

    def test_retry_refuses_file_changes_unknown_tools_and_truncated_trace(self):
        trace = self.root / "trace.jsonl"
        for item in ("file_change", "mcp_tool_call", "future_tool"):
            trace.write_text(
                json.dumps({"item": {"type": item, "status": "completed"}})
            )
            self.assertTrue(_trace_has_command_execution(trace))
        trace.write_text('{"item":')
        self.assertTrue(_trace_has_command_execution(trace))

    def test_backend_timeout_never_retries_and_runner_is_readonly(self):
        backend = CodexCliBackend(self.root / "schema.json")
        with patch(
            "openfoam_team.codex_backend.run_agent",
            side_effect=subprocess.TimeoutExpired("codex", 1),
        ) as run:
            with self.assertRaisesRegex(CodexInvocationError, "时限"):
                backend.invoke("runner", self.case, "review")
        self.assertEqual(run.call_count, 1)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")

    def test_agent_timeout_terminates_process_group(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run_agent(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                input="",
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=os.environ.copy(),
                check=False,
                timeout=0.1,
            )

    def test_preflight_rejects_stale_or_missing_evidence(self):
        self.assertTrue(check_preflight(self.case))
        write_contract_scripts(self.case)
        self.assertEqual(check_preflight(self.case), [])
        (self.case / "constant").mkdir()
        (self.case / "constant/physicalProperties").write_text("changed")
        self.assertTrue(check_preflight(self.case))
        record_preflight_fixture(self.case)
        (self.case / "log/workflow/preflight-mesh.log").write_text("tampered")
        self.assertTrue(check_preflight(self.case))

    def test_stop_only_analyzes_and_never_restarts(self):
        store = RunStore(self.case)
        run = store.create("stopped", "request", "bash run_case.sh", 10, 3, 0, None)
        store.update(run["run_id"], status="stopped")
        backend = Mock()
        backend.invoke.return_value = result("proposal_ready", "try again")
        state = continue_after_run(self.case, run["run_id"], backend)
        self.assertTrue(state["finished"])
        self.assertEqual(backend.invoke.call_count, 1)

    def test_case_lock_covers_workflow_and_config_writes(self):
        with case_lock(self.case):
            with self.assertRaisesRegex(RuntimeError, "正在执行"):
                with case_lock(self.case):
                    self.fail("concurrent lock acquired")

    def test_direct_cli_workflow_refuses_active_run(self):
        RunStore(self.case).create(
            "active", "request", "bash run_case.sh", 10, 3, 0, None
        )
        with self.assertRaisesRegex(RuntimeError, "活动计算"):
            _invoke_persistent(
                self.case, "new", {}, FakeAnalyzerBackend(), "writer", 10
            )

    def test_stop_requested_before_start_never_launches(self):
        store = RunStore(self.case)
        run = store.create("stop", "request", "bash run_case.sh", 10, 3, 0, None)
        store.update(run["run_id"], status="stop_requested")
        with patch("openfoam_team.watcher._start_child") as launch:
            final = monitor_run(self.case, run["run_id"], 0.01, False)
        launch.assert_not_called()
        self.assertEqual(final["status"], "stopped")

    def test_state_compare_and_swap_preserves_stop_request(self):
        store = RunStore(self.case)
        run = store.create("stop", "request", "bash run_case.sh", 10, 3, 0, None)
        store.update(run["run_id"], status="stop_requested")
        self.assertFalse(
            store.update(run["run_id"], status="running", expected_status="queued")
        )
        self.assertEqual(store.get(run["run_id"])["status"], "stop_requested")

    def test_second_active_run_is_rejected(self):
        store = RunStore(self.case)
        store.create("one", "request", "bash run_case.sh", 10, 3, 0, None)
        with self.assertRaisesRegex(ValueError, "活动计算"):
            store.create("two", "request", "bash run_case.sh", 10, 3, 0, None)

    def test_capped_timestep_does_not_trigger_false_rollback(self):
        metrics = {
            "fatal_markers": [],
            "delta_t_median": 0.01,
            "current_controls": {"maxDeltaT": 0.01},
        }
        pending = {
            "recommendation": {"action": "set_max_co"},
            "metrics": {"delta_t_median": 0.01},
        }
        self.assertNotIn("effective_timestep_unchanged", assess_risks(metrics, pending))

    def test_preflight_requires_selected_artifact(self):
        write_contract_scripts(self.case)
        self.assertTrue(check_preflight(self.case, "other-artifact"))
