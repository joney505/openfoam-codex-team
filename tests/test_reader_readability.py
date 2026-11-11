import tempfile
import unittest
from pathlib import Path

from openfoam_team.storage import initialize_case, render_reader_report
from openfoam_team.workflow import enforce_reader_result


class ReaderReadabilityTests(unittest.TestCase):
    def test_invalid_reader_output_retries_and_returns_to_requester(self):
        self._exercise_output_repair(always_invalid=False)

    def test_repeated_invalid_output_stops_after_two_repairs(self):
        self._exercise_output_repair(always_invalid=True)

    def _exercise_output_repair(self, always_invalid):
        from unittest.mock import Mock, patch
        from openfoam_team.workflow import build_workflow, empty_result
        from openfoam_team.storage import load_config, read_events
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / 'references').mkdir()
            (case / 'references/paper.md').write_text('source')
            roles = []
            def invoke(role, case_dir, prompt):
                roles.append(role)
                if role == 'reader':
                    citation = 'references/missing.md 第1行' if always_invalid or roles.count('reader') == 1 else 'references/paper.md 第1行'
                    return self.evidence([citation])
                return empty_result('blocked', '真实参数待确认')
            backend = Mock()
            backend.invoke.side_effect = invoke
            state = {
                'case_dir': str(case), 'task_id': 'repair', 'request': '查找入口条件',
                'cycle': 0, 'max_cycles': 5, 'last_agent': 'coder', 'last_status': 'need_evidence',
                'finished': False, 'result_summary': '', 'run_id': '', 'model': None,
                'run_timeout': -1, 'compile_allowed': False,
                'solver_library': load_config(case)['solver_library'],
                'reader_directories': ['references'], 'reader_request': '查找入口条件',
                'reader_return_to': 'coder', 'reader_requester': 'coder', 'reader_calls': 0,
            }
            with patch('openfoam_team.workflow.prepare_reader_materials', return_value={}):
                final = build_workflow(backend, entry_point='reader').invoke(state)
            events = read_events(case, 'repair')
            self.assertEqual(events[0]['to'], 'reader')
            self.assertNotIn('_reader_output_repair', events[0])
            if always_invalid:
                self.assertEqual(roles, ['reader', 'reader', 'reader'])
                self.assertEqual(final['next_agent'], 'human')
                self.assertIn('达到上限', events[-1]['next_request'])
            else:
                self.assertEqual(roles, ['reader', 'reader', 'coder'])
                self.assertEqual(events[1]['to'], 'coder')
                self.assertEqual(final['reader_output_repairs'], 0)
            self.assertEqual(final['reader_requester'], 'coder')

    def evidence(self, sources):
        return {
            "status": "evidence_ready", "summary": "已找到入口条件，还需确定出口压力。",
            "next_request": "请提供出口压力或确认出口处理方式。",
            "request_or_discovery": ["查找入口条件"],
            "data_or_evidence": ["总温 1600 K" for _ in sources],
            "source_analysis": sources, "details": ["仅适用于连续相。"],
        }

    def test_sources_with_chinese_label_and_equals_prefix_are_recognized(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            (case / "references/paper.md").write_text("evidence")
            for citation in ["原始来源references/paper.md，第42行。", "parsed_file=references/paper.md，第42行。"]:
                checked = enforce_reader_result(case, self.evidence([citation]), "入口", ["references"])
                self.assertEqual(checked["status"], "evidence_ready")

    def test_invalid_source_reports_item_and_action_without_trusting_data(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            (case / "references/paper.md").write_text("evidence")
            checked = enforce_reader_result(case, self.evidence([
                "`references/paper.md` 第1行", "`references/missing.md` 第2行"
            ]), "入口", ["references"])
            self.assertEqual(checked["status"], "blocked")
            self.assertIn("第 2 项", checked["summary"])
            self.assertIn("对应输出条目", checked["next_request"])
            diagnostic = "\n".join(checked["details"])
            self.assertIn("source_analysis[1]", diagnostic)
            self.assertIn("references/missing.md", diagnostic)
            self.assertIn("对应内容（未采信）：总温 1600 K", diagnostic)
            self.assertIn("没有识别到获准目录", diagnostic)
            self.assertIn("修正责任：reader", diagnostic)
            self.assertNotIn("1600", str(checked["data_or_evidence"]))
            for source in ["/outside/references/paper.md 第1行", "other/references/paper.md 第1行"]:
                checked = enforce_reader_result(case, self.evidence([source]), "入口", ["references"])
                self.assertEqual(checked["status"], "blocked")

    def test_report_puts_next_action_first_and_pairs_evidence_with_source(self):
        value = self.evidence(["来源甲，第1行", "来源乙，第2行"])
        value["data_or_evidence"] = ["数据甲", "数据乙"]
        report = render_reader_report(value, "task/evidence/example.json")
        self.assertLess(report.index(value["next_request"]), report.index("数据甲"))
        self.assertLess(report.index("数据甲"), report.index("来源甲"))
        self.assertLess(report.index("来源甲"), report.index("数据乙"))
        self.assertIn("资料核对通过", report)
        self.assertIn("仅适用于连续相", report)
        value["next_request"] = "请依次处理：\n\n1. 确认出口压力。\n2. 确认几何。"
        report = render_reader_report(value, "task/evidence/example.json")
        self.assertIn("\n\n1. 确认出口压力。\n\n2. 确认几何。", report)

    def test_acknowledged_request_bypasses_document_evidence_audit(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            result = {
                "status": "acknowledged", "summary": "已收到确认请求。",
                "request_or_discovery": ["请确认已收到本轮请求"],
                "data_or_evidence": [], "source_analysis": [], "details": ["未读取文献。"],
                "next_request": "本轮无需人类操作。",
            }
            checked = enforce_reader_result(case, result, "确认", ["references"])
            self.assertEqual(checked["status"], "acknowledged")
            report = render_reader_report(checked, "task/evidence/ack.json")
            self.assertIn("请求已确认", report)
            self.assertIn("不用于建模", report)

    def test_acknowledgement_cannot_carry_unverified_modeling_data(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            result = self.evidence(["并不存在的文献 第1行"])
            result["status"] = "acknowledged"
            checked = enforce_reader_result(case, result, "入口数据", ["references"])
            self.assertEqual(checked["status"], "blocked")
            self.assertNotIn("1600", str(checked["data_or_evidence"]))

    def test_confirmation_finishes_at_human_without_writer_or_solver(self):
        from unittest.mock import Mock, patch
        from openfoam_team.workflow import build_workflow, empty_result
        from openfoam_team.storage import load_config
        from openfoam_team.agent_status import read_agent_status
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            config = load_config(case)
            value = empty_result("acknowledged", "已收到请求，本轮确认完成。")
            value["request_or_discovery"] = ["确认收到请求并返回人类"]
            value["next_request"] = "无需人类补充；不推进建模。"
            backend = Mock()
            backend.invoke.return_value = value
            state = {
                "case_dir": str(case), "task_id": "confirmation", "request": "确认请求",
                "cycle": 0, "max_cycles": 3, "last_agent": "human", "last_status": "submitted",
                "finished": False, "result_summary": "", "run_id": "", "model": None,
                "run_timeout": -1, "compile_allowed": False, "solver_library": config["solver_library"],
                "reader_directories": ["references"], "reader_request": "确认请求",
                "reader_return_to": "writer", "reader_requester": "human", "reader_calls": 0,
            }
            with patch("openfoam_team.workflow.prepare_reader_materials", return_value={}):
                final = build_workflow(backend, entry_point="reader").invoke(state)
            self.assertEqual(final["last_status"], "acknowledged")
            self.assertTrue(final["finished"])
            backend.invoke.assert_called_once()
            self.assertEqual(backend.invoke.call_args.args[0], "reader")
            self.assertEqual(read_agent_status(case)["phase"], "completed")
            self.assertIn("无需人类补充", (case / "task/history.md").read_text())

    def test_successful_reader_calls_do_not_exhaust_new_evidence_or_repair(self):
        from unittest.mock import Mock, patch
        from openfoam_team.storage import load_config, read_events
        from openfoam_team.workflow import build_workflow, empty_result
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            (case / "references").mkdir()
            (case / "references/paper.md").write_text("source")
            backend = Mock()
            backend.invoke.side_effect = [
                self.evidence(["references/missing.md 第1行"]),
                self.evidence(["references/paper.md 第1行"]),
                empty_result("completed", "已完成新增材料核验"),
            ]
            state = dict(case_dir=str(case), task_id="new-evidence", request="核验新资料",
                         cycle=0, max_cycles=10, last_agent="writer", last_status="need_evidence",
                         finished=False, run_id="", run_timeout=-1, compile_allowed=False,
                         solver_library=load_config(case)["solver_library"],
                         reader_directories=["references"], reader_return_to="writer",
                         reader_requester="writer", reader_calls=10)
            with patch("openfoam_team.workflow.prepare_reader_materials", return_value={}):
                final = build_workflow(backend, entry_point="reader").invoke(state)
            self.assertEqual([c.args[0] for c in backend.invoke.call_args_list],
                             ["reader", "reader", "writer"])
            self.assertEqual(final["reader_calls"], 12)
            self.assertEqual([e["to"] for e in read_events(case, "new-evidence")[:2]],
                             ["reader", "writer"])

    def test_reader_execution_failure_is_not_an_evidence_validation_failure(self):
        from unittest.mock import Mock, patch
        from openfoam_team.codex_backend import CodexInvocationError
        from openfoam_team.storage import load_config, read_events
        from openfoam_team.workflow import build_workflow
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            backend.invoke.side_effect = CodexInvocationError("Codex CLI 未返回结果")
            state = dict(case_dir=str(case), task_id="cli-failure", request="核验新资料",
                         cycle=0, max_cycles=10, last_agent="writer", last_status="need_evidence",
                         finished=False, run_id="", run_timeout=-1, compile_allowed=False,
                         solver_library=load_config(case)["solver_library"],
                         reader_directories=[], reader_return_to="writer", reader_calls=0)
            with patch("openfoam_team.workflow.prepare_reader_materials", return_value={}):
                final = build_workflow(backend, entry_point="reader").invoke(state)
            backend.invoke.assert_called_once()
            self.assertEqual(final["result_summary"], "Codex CLI 未返回结果")
            self.assertEqual(final["reader_calls"], 1)
            self.assertEqual(final["reader_output_repairs"], 0)
            self.assertEqual(read_events(case, "cli-failure")[-1]["evidence_file"], "")
