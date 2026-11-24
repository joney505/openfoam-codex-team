import json
import tempfile
import unittest
from pathlib import Path

from openfoam_team.force_discovery import _record_discovery
from openfoam_team.storage import append_history, initialize_case
from openfoam_team.timestep import _record_agent_result


class HumanHandoffTests(unittest.TestCase):
    def test_block_details_and_stage_delivery_are_readable(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            paths = initialize_case(case, [])
            append_history(case, "writer", {
                "status": "blocked", "summary": "算例文件审计中止了交接。",
                "details": ["已回滚 customSolver.C。"],
                "stage_delivery": {
                    "question": "窄区是否连通？", "metric": "最少一个单元。",
                    "criterion": "至少一个单元", "evidence": ["log/mesh/gap.log"],
                    "decision": "block", "next_action": "复核审计结果。",
                },
            }, destination="human")
            card = (case / "task/current_status.md").read_text()
            history = paths["history"].read_text()
            self.assertIn("## 问题详情", card)
            self.assertIn("已回滚 customSolver.C", card)
            self.assertNotIn("等待人类决定", card)
            for expected in ("核查问题", "最少一个单元", "至少一个单元", "log/mesh/gap.log", "复核审计结果"):
                self.assertIn(expected, history)

    def test_current_view_is_replaced_and_history_retains_full_details(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            append_history(case, 'coder', {
                'summary': '构建通过，等待算例验证。', 'status': 'solver_ready',
                'next_request': 'writer 接入新版本并验证功能开启和关闭。',
                'details': ['完整源码片段和历史诊断' * 200],
                'commands': ['cd src/demo && wmake libso'],
            }, destination='writer')
            card = (case/'task/current_status.md').read_text()
            self.assertIn('人类待办：无', card)
            self.assertIn('执行责任：writer', card)
            self.assertNotIn('完整源码', card)
            self.assertLess(len(card), 600)
            history = (case/'task/history.md').read_text()
            self.assertNotIn('<details>', history)
            self.assertLess(history.index('**详情**'), history.index('完整源码'))
            append_history(case, 'writer', {
                'summary': '出口压力缺失。', 'status': 'blocked',
                'next_request': '请提供出口静压，单位 Pa。\n回复格式：压力=数值 Pa，来源=说明。',
                'details': [],
            }, destination='human')
            card = (case/'task/current_status.md').read_text()
            self.assertNotIn('构建通过', card)
            self.assertIn('回复格式：压力=数值 Pa，来源=说明。', card)

    def test_every_role_uses_five_sections_and_preserves_full_actions_and_evidence(self):
        for role in ('reader', 'writer', 'coder', 'runner', 'analyzer', 'watcher', 'orchestrator'):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                paths = initialize_case(case, [])
                append_history(case, role, {
                    'summary': '两步验证已完成，质量与能量守恒尚未验收。', 'status': 'proposal_ready',
                    'specific_request': '核验从0至2e-7秒内质量与能量的完整收支。',
                    'pending_actions': ['分析负责人核对每一步库存与边界流量，报告误差和单位。',
                                        '配置负责人据通过标准准备下一组验证，保持生产禁用。'],
                    'next_request': 'analyzer：核对质量、能量及所有缺项后交配置负责人。',
                    'details': ['边界流量不能代替瞬态质量守恒误差；必须计入域内库存变化。'],
                    'files_changed': [f'system/input_{i}' for i in range(15)],
                    'commands': [f'check-command-{i}' for i in range(12)],
                    'log_files': [f'log/check-{i}.log' for i in range(10)],
                }, destination='analyzer')
                history = paths['history'].read_text()
                positions = [history.index(f'**{label}**') for label in
                             ('当前进度','具体需求','交接对象','待办内容','详情')]
                self.assertEqual(positions, sorted(positions))
                self.assertGreater(positions[0], history.index('### 状态：'))
                for text in ('质量与能量的完整收支', '报告误差和单位', '保持生产禁用',
                             '域内库存变化', 'system/input_14', 'check-command-11', 'log/check-9.log'):
                    self.assertIn(text, history)
                self.assertNotIn('其余', history)
                self.assertIn('交接对象：结果分析负责人（analyzer）', history)

    def test_all_roles_preserve_complete_human_requests(self):
        for role in ('reader', 'writer', 'coder', 'runner', 'analyzer'):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                paths = initialize_case(case, [])
                append_history(case, role, {
                    'summary': '出口条件缺失，暂不能继续。', 'status': 'blocked',
                    'next_request': '请提供出口静压（Pa）。\n\n1. 回复数值和来源。\n2. 未知时请说明。',
                    'details': [f'待确认条件 {i}' for i in range(12)] + ['依据：\n# 保留为正文\n<source>'],
                }, destination='human')
                history = paths['history'].read_text()
                self.assertIn('交接对象：人类', history)
                self.assertIn('（Pa）。\n\n1. 回复数值和来源。\n2. 未知时请说明。', history)
                self.assertIn('待确认条件 11', history)
                self.assertIn('  \\# 保留为正文', history)
                self.assertIn('&lt;source&gt;', history)

    def test_agent_handoff_is_not_a_human_request(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            paths = initialize_case(case, [])
            append_history(case, 'reader', {'status': 'evidence_ready', 'summary': '证据齐备',
                'next_request': 'writer 核对出口条件。'}, destination='writer')
            history = paths['history'].read_text()
            self.assertIn('交接对象：算例配置负责人（writer）', history)
            self.assertNotIn('面向人类的需求', history)

    def test_blocked_timestep_goes_to_human_with_constraints(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            paths = initialize_case(case, [])
            _record_agent_result(case, 'task', 'run', 'analyzer', {
                'status': 'blocked', 'action': 'reduce', 'summary': '缺少允许的最大时间步。',
                'evidence': ['原文约束尚未核实。'], 'delta_t': 1e-6, 'max_co': 0.5,
                'risk_level': 'high', 'reference_constraint': {'value': 1e-6, 'unit': 's'},
            })
            event = json.loads(paths['events'].read_text().splitlines()[-1])
            self.assertEqual(event['to'], 'human')
            self.assertTrue(event['next_request'])
            history = paths['history'].read_text()
            self.assertIn(event['next_request'], history)
            self.assertIn('deltaT=1e-06 s', history)
            self.assertIn('文献约束', history)

    def test_force_ambiguities_and_all_candidates_reach_history(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            paths = initialize_case(case, [])
            _record_discovery(case, 'task', 'writer', {
                'status': 'needs_confirmation', 'summary': '需确认参考面积。',
                'ambiguous_parameters': ['Aref'],
                'candidates': [{'parameter': 'Aref', 'value': i, 'basis': '几何面积（m2）',
                                'risk': f'适用性待确认 {i}'} for i in range(12)],
            }, 'human')
            history = paths['history'].read_text()
            self.assertIn('请确认参数：Aref', history)
            self.assertIn('适用性待确认 11', history)
            self.assertIn('待人类确认：Aref', history)
