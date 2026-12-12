"""Opt-in Foundation 10 integration checks; no production case is touched."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from foam_fixture import write_case, foam_header
from openfoam_team.storage import initialize_case
from openfoam_team.validation import preflight, check_preflight, case_manifest
from openfoam_team.run_store import RunStore
from openfoam_team.watcher import monitor_run
from openfoam_team.stages import check_stage_run, stage_scope


@unittest.skipUnless(
    os.environ.get("OPENFOAM_TEAM_INTEGRATION") == "1",
    "explicit OpenFOAM integration opt-in required",
)
class OpenFOAMIntegration(unittest.TestCase):
    def setUp(self):
        self.assertEqual(
            os.environ.get("WM_PROJECT_VERSION"),
            "10",
            "fixture is verified on Foundation 10 only",
        )
        self.temp = tempfile.TemporaryDirectory(prefix="openfoam-team-integration-")
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name) / "case"
        self.case.mkdir()
        initialize_case(self.case, [])
        write_case(self.case)
        mesh = subprocess.run(
            ["blockMesh", "-case", str(self.case)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(mesh.returncode, 0, mesh.stderr)

    def test_serial_preflight_preserves_inputs_and_detects_changes(self):
        before = case_manifest(self.case)
        report = preflight(self.case, timeout=30, steps=10)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(case_manifest(self.case), before)
        self.assertEqual(check_preflight(self.case), [])
        self.assertEqual(report["checks"]["smoke"]["steps_observed"], 10)
        self.assertEqual(report["numerical_coverage"]["steps_found"], 10)
        self.assertIn("continuity_peak", report["numerical_summary"])
        self.assertTrue(preflight(self.case, timeout=30, steps=10)["reused"])
        (self.case / "0/U").write_text(
            (self.case / "0/U").read_text().replace("(1 0 0)", "(2 0 0)")
        )
        self.assertTrue(check_preflight(self.case))
        updated = preflight(self.case, timeout=30, steps=10)
        self.assertEqual(updated["status"], "passed", updated)
        self.assertTrue(updated["checks"]["mesh"]["reused"])
        self.assertNotEqual(updated["checks"]["smoke"]["log"], report["checks"]["smoke"]["log"])
        self.assertTrue((self.case / report["checks"]["smoke"]["log"]).exists())

    def test_nested_dictionary_is_checked(self):
        folder = self.case / "system" / "nested"
        folder.mkdir()
        (folder / "settings").write_text(foam_header("settings") + "a 1;")
        report = preflight(self.case, steps=2)
        self.assertEqual(report["status"], "passed", report)
        self.assertTrue(any(command[-1].endswith("/nested/settings") for command in report["commands"]))

    def test_mpi_solver_runs_through_watcher(self):
        self.assertIsNotNone(shutil.which("mpirun"))
        (self.case / "system/decomposeParDict").write_text(
            foam_header("decomposeParDict")
            + "numberOfSubdomains 2;\nmethod simple;\nsimpleCoeffs { n (2 1 1); delta 0.001; }\n"
        )
        (self.case / "run_case.sh").write_text(
            "#!/bin/bash\nset -euo pipefail\ndecomposePar\nmpirun -np 2 simpleFoam -parallel -noFunctionObjects\n"
        )
        report = preflight(self.case, timeout=30, steps=10)
        self.assertEqual(report["status"], "passed", report)
        contract = dict(id="mpi-baseline", phase="baseline", owner="writer",
                        goal="isolated baseline integration", case_dir=str(self.case.resolve()),
                        allowed_purposes=["diagnostic"], max_end_time=10, max_ranks=2,
                        max_wall_seconds=60, max_runs=1, parameter_bounds={},
                        stop_patterns=["FOAM FATAL ERROR"])
        check_stage_run(self.case, contract, "diagnostic", 60, [])
        store = RunStore(self.case)
        run = store.create(
            "mpi",
            "integration fixture",
            "bash run_case.sh",
            60,
            1,
            0,
            None,
            input_manifest=case_manifest(self.case),
            task_policy={"run_purpose": "diagnostic", "stage_contract": contract,
                         "stage_scope": stage_scope(self.case, contract)},
        )
        completed = monitor_run(self.case, run["run_id"], 0.05, False)
        self.assertEqual(completed["status"], "completed", completed)
        log = (self.case / run["log_path"]).read_text()
        self.assertIn("nProcs : 2", log)
        self.assertIn("End", log)
