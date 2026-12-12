import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openfoam_team.run_store import RunStore
from openfoam_team.solver_evidence import collect_solver_evidence
from openfoam_team.stages import stage_stop_reason
from openfoam_team.storage import initialize_case
from openfoam_team.validation import REPORT, check_preflight, complete_steps, preflight
from openfoam_team.watcher import _start_child, monitor_run, request_stop
from test_workflow import record_preflight_fixture


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.case = Path(temp.name)
        initialize_case(self.case, [])
        self.store = RunStore(self.case)

    def create(self):
        return self.store.create("task", "request", "bash run_case.sh", 10, 1, 0, None)

    def test_accepted_stop_wins_late_exit(self):
        key = self.create()["run_id"]
        self.store.update(key, status="running")
        self.assertTrue(request_stop(self.case, key)["stop_requested_at"])
        self.store.update(key, status="completed", exit_code=0)
        self.assertEqual(self.store.get(key)["status"], "stopped")

    def test_terminal_state_cannot_be_reopened(self):
        key = self.create()["run_id"]
        self.store.update(key, status="completed")
        self.assertEqual(request_stop(self.case, key)["status"], "completed")
        self.assertFalse(self.store.update(key, status="failed"))

    def test_recovered_exit_precedes_timeout(self):
        for code, status in [(0, "completed"), (7, "failed")]:
            (self.case / "run_case.sh").write_text(f"exit {code}\n")
            record_preflight_fixture(self.case)
            run = self.create()
            child = _start_child(self.case, self.store, run)
            self.assertEqual(child.wait(timeout=10), code)
            with patch("openfoam_team.watcher._elapsed_seconds", return_value=99):
                result = monitor_run(self.case, run["run_id"], 0.01, False)
            self.assertEqual(result["status"], status)
            self.assertEqual(result["exit_code"], code)
            self.assertEqual(result["ended_at"], result["worker_end"])

    def test_missing_exit_is_unknown(self):
        key = self.create()["run_id"]
        self.store.update(key, status="running")
        self.assertEqual(monitor_run(self.case, key, 0.01, False)["status"], "interrupted")

    def test_strict_timing(self):
        step = "Time = 1s\nExecutionTime = 0.2 s  ClockTime = 1 s\n"
        self.assertEqual(complete_steps(step + "End\n"), 1)
        for tail in ["Time = 2\nEnd", step + "End", "Time = inf\nEnd", ""]:
            with self.assertRaises(ValueError):
                complete_steps(step + tail)

    def test_reject_partial_stale_or_mismatched_evidence(self):
        record_preflight_fixture(self.case)
        path = self.case / REPORT
        for field in ("steps", "artifact", "solver", "recursive"):
            record_preflight_fixture(self.case)
            data = json.loads(path.read_text())
            if field == "steps":
                data["checks"]["smoke"].update(steps_requested=100, steps_observed=3)
            elif field == "artifact":
                data["artifact_id"] = "old"
            elif field == "recursive":
                del data["checks"]["dictionaries"]["recursive"]
            else:
                data["solver"]["sha256"] = "old"
            path.write_text(json.dumps(data))
            self.assertTrue(check_preflight(self.case), field)

    def test_total_budget(self):
        for name in ("0", "constant", "system"):
            (self.case / name).mkdir()
        with patch("openfoam_team.validation.environment_identity", return_value={"version": "10"}), \
                patch("openfoam_team.validation.time.monotonic", side_effect=[0, 2, 2]):
            report = preflight(self.case, total_timeout=1)
        self.assertIn("总时限", report["error"])
        self.assertFalse(report["commands"])

    def test_parallel_budget_across_polls_and_final_backlog(self):
        run = self.create()
        run["task_policy"] = {"stage_contract": {"max_ranks": 2}}
        path = self.case / run["log_path"]
        path.write_bytes(b"nProcs : 2\nnPro")
        self.assertFalse(stage_stop_reason(self.case, run))
        with path.open("ab") as stream:
            stream.write(b"cs : 8\n")
        self.assertIn("nProcs=8", stage_stop_reason(self.case, run))
        path.write_bytes(b"nProcs : 2\nnProcs : 2\n" + b"x\n" * 2700000 + b"nProcs : 4\n")
        self.assertIn("nProcs=4", stage_stop_reason(self.case, run, final=True))

    def test_infinite_residual(self):
        log = self.case / "log" / "solver.log"
        log.write_text("Time = 1\nFinal residual = -Inf\nEnd\n")
        self.assertIn("infinity", collect_solver_evidence(log)["fatal_markers"])
