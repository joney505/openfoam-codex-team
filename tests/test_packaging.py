"""Exercise a built wheel outside the source checkout, without downloading anything."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


class PackagingTests(unittest.TestCase):
    def test_wheel_installs_schema_and_initialization_template(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            for name in ("setup.py", "pyproject.toml", "MANIFEST.in", "submit_task.sh"):
                shutil.copy2(repo / name, source / name)
            for name in ("src", "schemas"):
                shutil.copytree(
                    repo / name,
                    source / name,
                    ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"),
                )
            built = subprocess.run(
                [sys.executable, "setup.py", "bdist_wheel"],
                cwd=source,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            wheel = next((source / "dist").glob("*.whl"))
            with zipfile.ZipFile(wheel) as archive:
                self.assertEqual(
                    len(
                        [
                            name
                            for name in archive.namelist()
                            if name.endswith(".schema.json")
                        ]
                    ),
                    3,
                )
            target = root / "installed"
            installed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--no-deps",
                    "--target",
                    str(target),
                    str(wheel),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(installed.returncode, 0, installed.stderr)
            case = root / "case"
            case.mkdir()
            environment = {**os.environ, "PYTHONPATH": str(target)}
            initialized = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "openfoam_team.cli",
                    "init",
                    "--case",
                    str(case),
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            self.assertTrue((case / "task/submit_task.sh").is_file())
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import json; from openfoam_team.resources import schema_path; "
                    "print(json.dumps([str(schema_path(n)) for n in "
                    "('agent_result','timestep_result','force_coeffs_discovery')]))",
                ],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            for path in json.loads(probe.stdout):
                self.assertTrue(Path(path).is_relative_to(target))
