"""Opt-in Foundation 10 integration checks; no production case is touched."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from openfoam_team.parallel_benchmark import _write_case, _foam_header
from openfoam_team.storage import initialize_case
from openfoam_team.validation import preflight, check_preflight, case_manifest
from openfoam_team.run_store import RunStore
from openfoam_team.watcher import monitor_run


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
        _write_case(self.case, 1000, 10)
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
        self.assertGreaterEqual(report["checks"]["smoke"]["steps_observed"], 3)
        (self.case / "0/U").write_text(
            (self.case / "0/U").read_text().replace("(1 0 0)", "(2 0 0)")
        )
        self.assertTrue(check_preflight(self.case))

    def test_mpi_solver_runs_through_watcher(self):
        self.assertIsNotNone(shutil.which("mpirun"))
        (self.case / "system/decomposeParDict").write_text(
            _foam_header("decomposeParDict")
            + "numberOfSubdomains 2;\nmethod simple;\nsimpleCoeffs { n (2 1 1); delta 0.001; }\n"
        )
        (self.case / "run_case.sh").write_text(
            "#!/bin/bash\nset -euo pipefail\ndecomposePar\nmpirun -np 2 simpleFoam -parallel -noFunctionObjects\n"
        )
        report = preflight(self.case, timeout=30, steps=10)
        self.assertEqual(report["status"], "passed", report)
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
        )
        completed = monitor_run(self.case, run["run_id"], 0.05, False)
        self.assertEqual(completed["status"], "completed", completed)
        log = (self.case / run["log_path"]).read_text()
        self.assertIn("nProcs : 2", log)
        self.assertIn("End", log)
