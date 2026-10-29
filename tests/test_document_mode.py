import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.cli import main
from openfoam_team.mineru import document_status, prepare_reader_materials
from openfoam_team.storage import initialize_case, load_config, reader_materials_manifest
from openfoam_team.workflow import build_workflow, enforce_reader_result


class DocumentModeTests(unittest.TestCase):
    def test_preparsed_reads_text_and_keeps_attachments_without_reparsing(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], reader_document_mode="preparsed")
            directory = case / "references"
            directory.mkdir()
            (directory / "paper.md").write_text("# Evidence\nVelocity 5 m/s\n")
            (directory / "figure.jpg").write_bytes(b"attachment")
            (directory / "original.pdf").write_bytes(b"original")
            before = {p: p.read_bytes() for p in case.rglob("*") if p.is_file()}
            with patch("openfoam_team.mineru._call_mineru") as mineru, patch(
                "openfoam_team.mineru._fallback_parse"
            ) as fallback:
                result = prepare_reader_materials(case, ["references"], "")
            mineru.assert_not_called()
            fallback.assert_not_called()
            self.assertEqual(result["status"], "preparsed")
            self.assertEqual(result["parsed_files"], ["references/paper.md"])
            self.assertEqual(before, {p: p.read_bytes() for p in case.rglob("*") if p.is_file()})
            evidence = {
                "status": "evidence_ready", "request_or_discovery": ["velocity"],
                "data_or_evidence": ["5 m/s"],
                "source_analysis": ["`references/paper.md` 第 2 行"],
            }
            self.assertEqual(enforce_reader_result(case, evidence, "velocity", ["references"])["status"], "evidence_ready")

    def test_preparsed_rejects_directory_with_only_images_or_empty_text(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], reader_document_mode="preparsed")
            directory = case / "references"
            directory.mkdir()
            (directory / "figure.jpg").write_bytes(b"attachment")
            (directory / "empty.md").touch()
            with self.assertRaisesRegex(ValueError, "没有非空"):
                prepare_reader_materials(case, ["references"], "")

    def test_preparsed_can_authorize_previous_mineru_output_and_track_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], reader_document_mode="preparsed")
            source = case / "papers/mineru_output/paper.md"
            source.write_text("parsed evidence")
            result = prepare_reader_materials(case, ["papers/mineru_output"], "")
            self.assertEqual(result["parsed_files"], ["papers/mineru_output/paper.md"])
            first = reader_materials_manifest(case, ["papers/mineru_output"])
            self.assertEqual(len(first["files"]), 1)
            source.write_text("changed evidence")
            self.assertNotEqual(first, reader_materials_manifest(case, ["papers/mineru_output"]))

    def test_document_status_uses_latest_submission_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], reader_document_mode="preparsed")
            (case / "references").mkdir()
            (case / "references/paper.md").write_text("evidence")
            runtime = case / "task/.runtime"
            (runtime / "submission-old.json").write_text(json.dumps({
                "task_id": "old", "created_at": "2026-01-01", "reader_directories": []}))
            (runtime / "submission-new.json").write_text(json.dumps({
                "task_id": "new", "created_at": "2026-10-19", "reader_directories": ["references"]}))
            before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in case.rglob("*") if p.is_file()}
            with contextlib.redirect_stdout(io.StringIO()) as output:
                main(["document-status", "--case", str(case)])
            status = json.loads(output.getvalue())
            self.assertEqual(status["task_id"], "new")
            self.assertFalse(status["uses_mineru"])
            self.assertEqual(status["parsed_files"], ["references/paper.md"])
            self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in case.rglob("*") if p.is_file()})

    def test_legacy_mode_and_local_fallback_are_distinguished(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            config_path = case / "task/workflow.json"
            config = json.loads(config_path.read_text())
            del config["reader_document_mode"]
            config_path.write_text(json.dumps(config))
            self.assertEqual(load_config(case)["reader_document_mode"], "preprocess")
            self.assertTrue(document_status(case, ["references"])["uses_mineru"])
            config["mineru_enabled"] = False
            config_path.write_text(json.dumps(config))
            self.assertIn("本地回退", document_status(case, ["references"])["description"])

    def test_invalid_mode_rejected_before_initialization(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            with self.assertRaisesRegex(ValueError, "reader document mode"):
                initialize_case(case, [], reader_document_mode="guess")
            self.assertFalse((case / "task").exists())

    def test_reader_graph_reports_mode_and_calls_reader_without_parser(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [], reader_document_mode="preparsed")
            (case / "references").mkdir()
            (case / "references/paper.md").write_text("incomplete evidence")
            backend = Mock()

            def invoke(role, case_dir, prompt):
                self.assertEqual(role, "reader")
                self.assertIn("本轮文档模式：preparsed", prompt)
                self.assertIn("references/paper.md", prompt)
                return {
                    "status": "blocked", "summary": "缺少入口条件",
                    "request_or_discovery": ["入口条件"],
                    "data_or_evidence": ["未找到"],
                    "source_analysis": ["references/paper.md 第 1 行"],
                    "files_changed": [], "log_files": [], "commands": [],
                    "details": [], "next_request": "提供入口条件",
                    "run_command": "", "timeout_seconds": 0,
                }

            backend.invoke.side_effect = invoke
            state = {
                "case_dir": str(case), "task_id": "direct-reader",
                "request": "读取文档", "cycle": 0, "max_cycles": 3,
                "last_agent": "human", "last_status": "submitted",
                "finished": False, "result_summary": "", "run_id": "",
                "model": None, "run_timeout": -1, "compile_allowed": False,
                "solver_library": str(case.parent / "localSolver"),
                "reader_directories": ["references"], "reader_request": "入口条件",
                "reader_return_to": "writer", "reader_requester": "human", "reader_calls": 0,
            }
            with patch("openfoam_team.mineru._call_mineru") as parser:
                result = build_workflow(backend, entry_point="reader").invoke(state)
            parser.assert_not_called()
            backend.invoke.assert_called_once()
            self.assertEqual(result["last_status"], "blocked")
