import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from openfoam_team.cli import main
from openfoam_team.dossier import SECTIONS, TRACE, dossier_errors
from openfoam_team.solver_registry import register_solver_result
from openfoam_team.storage import initialize_case, load_config
from openfoam_team.validation import REPORT, check_preflight
from openfoam_team.workflow import build_workflow, empty_result
from test_workflow import record_preflight_fixture


class DossierTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, WM_PROJECT="OpenFOAM", WM_PROJECT_VERSION="10",
                         WM_OPTIONS="test", WM_COMPILER="Gcc")
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.case = Path(temp.name) / "case"
        self.case.mkdir()
        initialize_case(self.case, [], case_collection_dir=temp.name)
        self.root = Path(load_config(self.case)["solver_library"])
        self.models = self.root / "docs/models"
        self.index = self.models / "README.md"
        self.body = self.models / "demo.md"
        self.register("demo")

    def register(self, key):
        binary = self.root / f"artifacts/{key}/libDemo.so"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"library")
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        manifest = dict(artifact_id=key, solver_name="Demo", kind="library",
                        artifact_path=str(binary), capabilities=["test"], algorithms=["test"],
                        implementation="test", applicability=["test"], build_purpose="test",
                        build_rationale="test", references=[f"docs/models/{key}.md"])
        register_solver_result(self.root, dict(status="solver_ready", solver_manifest=manifest))
        (self.root / "src/model.C").write_text("void solve() {}")
        (self.root / "validation/test.log").write_text("error = 0")
        with self.index.open("a") as stream:
            stream.write(f"|模型库|{key}|{digest}|无|[正文]({key}.md)|已验证|\n")
        text = "".join(f"## {s}\n模型说明\n" for s in SECTIONS)
        text = text.replace("版本身份\n", f"版本身份\n{key} {digest}\n")
        text += "|" + "|".join(TRACE) + "|\n" + "|---"*6 + "|\n"
        text += "|EQ1 新增|式1|隐式 n|[solve](../../src/model.C)|k=1|[实测](../../validation/test.log) 通过|\n"
        (self.models / f"{key}.md").write_text(text)

    def test_cli_reports_final_and_pending(self):
        args = ["solver-dossier-check", "--case", str(self.case), "--artifact-id", "demo"]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            main(args + ["--final"])
        self.assertTrue(json.loads(output.getvalue())["passed"])
        self.body.write_text(self.body.read_text().replace("[实测](../../validation/test.log) 通过", "待验证，缺基准"))
        self.assertEqual(dossier_errors(self.root, "demo"), [])
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
            main(args + ["--final"])
        self.assertEqual(exc.exception.code, 1)
        self.assertIn("EQ1", output.getvalue())

    def test_body_errors(self):
        text = self.body.read_text()
        for before, after in [("控制方程", "遗漏"), ("## 基本假设\n模型说明", "## 基本假设\n待填"),
                              ("k=1", ""),
                              ("../../src/model.C", "missing.C")]:
            self.body.write_text(text.replace(before, after))
            self.assertTrue(dossier_errors(self.root, "demo"), before)
        self.body.write_text(text + text.splitlines()[-1])
        self.assertIn("重复", str(dossier_errors(self.root, "demo")))

    def test_index_and_dependencies(self):
        self.index.write_text(self.index.read_text().replace("|无|", "|support|"))
        self.assertIn("support", str(dossier_errors(self.root, "demo")))
        self.register("support")
        self.assertEqual(dossier_errors(self.root, "demo", final=True), [])
        (self.models / "support.md").unlink()
        self.assertIn("support", str(dossier_errors(self.root, "demo")))
        self.index.write_text(self.index.read_text().replace("(demo.md)", "(wrong.md)"))
        self.assertIn("索引", str(dossier_errors(self.root, "demo")))

    def test_production_rechecks_after_validation(self):
        record_preflight_fixture(self.case)
        path = self.case / REPORT
        report = json.loads(path.read_text())
        report["artifact_id"] = "demo"
        path.write_text(json.dumps(report))
        self.assertEqual(check_preflight(self.case, "demo", production=True), [])
        self.body.unlink()
        self.assertEqual(check_preflight(self.case, "demo"), [])
        self.assertTrue(check_preflight(self.case, "demo", production=True))

    def test_analyzer_cannot_validate_incomplete_documentation(self):
        self.body.unlink()
        backend = Mock()
        backend.invoke.return_value = empty_result("validated", "完成验收")
        state = dict(case_dir=str(self.case), task_id="review", request="验收", cycle=0,
                     max_cycles=2, last_agent="human", last_status="submitted", finished=False,
                     result_summary="", run_id="", model=None, run_timeout=-1, compile_allowed=False,
                     coder_mode="auto", solver_library=str(self.root), solver_artifact_id="demo",
                     reader_directories=[], coder_calls=0, reader_calls=0)
        result = build_workflow(backend, entry_point="analyzer").invoke(state)
        self.assertEqual(result["last_status"], "blocked")
        self.assertIn("档案", result["result_summary"])

    def test_missing_reference(self):
        path = self.root / "registry/solvers/demo.json"
        data = json.loads(path.read_text())
        data["references"] = ["docs/models/other.md"]
        path.write_text(json.dumps(data))
        self.assertIn("references", str(dossier_errors(self.root, "demo")))

    def test_only_untouched_legacy_template_migrates(self):
        from openfoam_team.solver_registry import initialize_solver_library
        root = self.root.parent / "old-library"
        initialize_solver_library(root)
        index = root / "docs/models/README.md"
        original = index.read_text()
        self.assertIn("\n|", original)
        legacy = original.replace("\n", r"\n")
        index.write_text(legacy)
        initialize_solver_library(root)
        self.assertEqual(index.read_text(), original)
        index.write_text(legacy + "人工条目")
        initialize_solver_library(root)
        self.assertEqual(index.read_text(), legacy + "人工条目")
