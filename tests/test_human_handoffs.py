import json
import tempfile
import unittest
from pathlib import Path

from openfoam_team.force_discovery import _record_discovery
from openfoam_team.storage import append_history, initialize_case
from openfoam_team.timestep import _record_agent_result


class HumanHandoffTests(unittest.TestCase):
    def test_current_view_is_replaced_and_technical_details_are_folded(self):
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
            self.assertLess(history.index('<details>'), history.index('完整源码'))
            append_history(case, 'writer', {
                'summary': '出口压力缺失。', 'status': 'blocked',
                'next_request': '请提供出口静压，单位 Pa。\n回复格式：压力=数值 Pa，来源=说明。',
                'details': [],
            }, destination='human')
            card = (case/'task/current_status.md').read_text()
            self.assertNotIn('构建通过', card)
            self.assertIn('回复格式：压力=数值 Pa，来源=说明。', card)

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
            self.assertIn('交接对象：writer', history)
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
