import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.storage import initialize_case, load_config
from openfoam_team.workflow import build_workflow, empty_result, normalize_handoff, _destination


class HandoffRoutingTests(unittest.TestCase):
    def test_completed_with_pending_work_is_returned_for_continuation(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            premature = empty_result('completed', '局部核对完成，但主任务未完成')
            premature['pending_actions'] = ['writer：继续下一项验收']
            continued = empty_result('need_analysis', '进入下一项验收分析')
            continued['next_request'] = '交结果分析负责人（analyzer）：分析剩余验收缺项并给可执行方案。'
            stopped = empty_result('blocked', '确需人类决定物理输入')
            stopped['next_request'] = '人类：请提供入口温度，单位K。'
            backend = Mock()
            backend.invoke.side_effect = [premature, continued, stopped]
            with patch('openfoam_team.workflow.queue_and_spawn') as launch:
                build_workflow(backend).invoke(self.state(case, enabled=False))
            self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['writer', 'writer', 'analyzer'])
            launch.assert_not_called()

    def test_chinese_handoffs_enforce_same_boundary_as_role_ids(self):
        for text, status in [
            ('交算例配置负责人（writer）：准备配置', 'need_writer'),
            ('交计算执行负责人（runner）：修改脚本', 'ready_for_run'),
            ('交资料核查负责人（reader）：核验', 'need_writer'),
        ]:
            with self.subTest(text=text):
                value = empty_result(status, '测试中文交接')
                value['next_request'] = text
                checked = normalize_handoff('coder', value)
                self.assertEqual(checked.get('_handoff_repair', False), status != 'need_writer' or 'reader' in text)
        value = empty_result('blocked', '需内部修正')
        value['next_request'] = '人类：本轮无需回复或重复授权；本轮核对完成。'
        self.assertTrue(normalize_handoff('writer', value)['_handoff_repair'])
        value['next_request'] = '人类：请提供入口温度，单位K。'
        self.assertNotIn('_handoff_repair', normalize_handoff('writer', value))

    def test_terminal_boundaries_do_not_wait_for_human_or_run_solver(self):
        from openfoam_team.agent_status import human_status, read_agent_status
        for role, status, expected_phase in [
            ('writer', 'completed', 'completed'),
            ('analyzer', 'completed', 'completed'),
            ('writer', 'maintenance_required', 'waiting_for_maintenance'),
            ('coder', 'maintenance_required', 'waiting_for_maintenance'),
            ('analyzer', 'maintenance_required', 'waiting_for_maintenance'),
        ]:
            with self.subTest(role=role, status=status), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                initialize_case(case, [])
                value = empty_result(status, '仅本轮核对完成，production_ready=false')
                value['next_request'] = '项目维护：需要受支持的引用更新接口。' if status == 'maintenance_required' else '人类：无需回复，本轮核对完成；整体物理验收未完成。'
                backend = Mock()
                backend.invoke.return_value = value
                state = self.state(case, enabled=False)
                state.update(cycle=state['max_cycles'] - 1)
                with patch('openfoam_team.workflow.queue_and_spawn') as launch:
                    final = build_workflow(backend, entry_point=role).invoke(state)
                backend.invoke.assert_called_once()
                launch.assert_not_called()
                self.assertTrue(final['finished'])
                self.assertEqual(final['last_status'], status)
                self.assertEqual(read_agent_status(case)['phase'], expected_phase)
                text = human_status(case)
                self.assertNotIn('正在等待人类处理', text)
                if status == 'maintenance_required':
                    self.assertIn('当前不会自动继续', text)

    def test_no_reply_blocked_is_repaired_without_repeating_analysis(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            invalid = empty_result('blocked', '本轮核对已完成')
            invalid['next_request'] = '人类：本轮无需回复；现有数据不足，不再重复分析。'
            valid = empty_result('completed', '仅本轮核对完成，仍不具备生产准入')
            valid['next_request'] = '人类：本轮无需回复，结果供查阅。'
            backend = Mock()
            backend.invoke.side_effect = [invalid, valid]
            final = build_workflow(backend).invoke(self.state(case, enabled=False))
            self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['writer', 'writer'])
            self.assertEqual(final['last_status'], 'completed')

    def test_terminal_status_cannot_carry_execution_request(self):
        for status in ('completed', 'maintenance_required'):
            value = empty_result(status, '错误的结束请求')
            value['run_command'] = 'bash run_case.sh'
            self.assertTrue(normalize_handoff('writer', value)['_handoff_repair'])

    def test_coder_document_handoff_and_invalid_output_recovery(self):
        for invalid_count, budget in [(0, 5), (1, 5), (3, 5), (1, 1)]:
            with self.subTest(invalid_count=invalid_count, budget=budget), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                initialize_case(case, [])
                roles = []
                def invoke(role, case_dir, prompt):
                    roles.append(role)
                    if role == 'writer':
                        return empty_result('blocked', '在writer停止，不启动计算')
                    invalid = roles.count('coder') <= invalid_count
                    value = empty_result('ready_for_run' if invalid else 'need_writer', '技术说明补充完成')
                    value['next_request'] = '交计算执行负责人（runner）：处理已有数据' if invalid else '请转交 writer，准备已有数据处理。'
                    value['details'] = ['已完成说明，无需重编译']
                    return value
                backend = Mock()
                backend.invoke.side_effect = invoke
                state = self.state(case, enabled=False)
                state.update(max_cycles=budget, solver_artifact_id='accepted-v6')
                with patch('openfoam_team.workflow.queue_and_spawn') as launch:
                    final = build_workflow(backend, entry_point='coder').invoke(state)
                launch.assert_not_called()
                self.assertEqual(final['solver_artifact_id'], 'accepted-v6')
                if invalid_count < 3 and budget > invalid_count:
                    self.assertEqual(roles, ['coder'] * (invalid_count + 1) + ['writer'])
                else:
                    self.assertEqual(roles, ['coder'] * min(3, budget))
                events = [json.loads(s) for s in (case/'task/events.jsonl').read_text().splitlines()]
                self.assertTrue(all('_handoff_repair' not in e for e in events))
                if invalid_count:
                    self.assertIn('已完成说明', str(events[0]['details']))

    def test_compile_retry_respects_authorization_and_call_budget(self):
        for authorized, resolves, expected_roles, expected_status in [
            (False, False, ['coder'], 'compile_authorization_required'),
            (True, True, ['coder', 'coder', 'writer'], 'blocked'),
            (True, False, ['coder', 'coder', 'coder'], 'blocked'),
        ]:
            with self.subTest(authorized=authorized, resolves=resolves), tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                initialize_case(case, [])
                roles = []

                def invoke(role, case_dir, prompt):
                    roles.append(role)
                    if role == 'writer':
                        return empty_result('blocked', '验证在 writer 处停止。')
                    status = 'solver_not_required' if resolves and len(roles) == 2 else 'compile_authorization_required'
                    return empty_result(status, '验证编译授权路由。')

                backend = Mock()
                backend.invoke.side_effect = invoke
                state = self.state(case, enabled=False)
                state.update(compile_allowed=authorized, coder_calls=0)
                final = build_workflow(backend, entry_point='coder').invoke(state)
                self.assertEqual(roles, expected_roles)
                self.assertEqual(final['last_status'], expected_status)
                self.assertTrue(final['finished'])
                self.assertEqual(final['next_agent'], 'human')
                events = [json.loads(line) for line in (case / 'task/events.jsonl').read_text().splitlines()]
                if authorized:
                    self.assertEqual((events[0]['from'], events[0]['to']), ('coder', 'coder'))
                    self.assertIn('编译授权已由本任务配置提供', str(events[0]['details']))
                else:
                    self.assertEqual([(e['from'], e['to']) for e in events], [('coder', 'human')])

    def state(self, case, role='writer', enabled=True):
        return {
            'case_dir': str(case), 'task_id': 'handoff', 'request': '请 reader 核验后返回人类',
            'cycle': 0, 'max_cycles': 3, 'last_agent': 'human', 'last_status': 'submitted',
            'finished': False, 'result_summary': '', 'run_id': '', 'model': None,
            'run_timeout': -1, 'compile_allowed': False,
            'solver_library': load_config(case)['solver_library'], 'coder_mode': 'auto',
            'reader_directories': ['references'] if enabled else [], 'reader_request': '',
            'reader_return_to': role, 'reader_requester': role, 'reader_calls': 0,
        }

    def dispatch(self, status='acknowledged'):
        result = empty_result(status, '请交给 reader 核验。')
        result['next_request'] = '编排器：请将本请求转交 reader，并在校验后将 reader 回复返回人类。'
        return result

    def test_all_safe_role_dispatches_normalize_terminal_mismatch(self):
        for role, target, expected in [
            ('writer', 'reader', 'need_evidence'), ('coder', 'reader', 'need_evidence'),
            ('analyzer', 'reader', 'need_evidence'), ('writer', 'analyzer', 'need_analysis'),
            ('coder', 'analyzer', 'need_analysis'),
            ('writer', 'coder', 'need_solver'), ('runner', 'writer', 'need_writer'),
            ('runner', 'analyzer', 'issue'), ('analyzer', 'writer', 'proposal_ready'),
        ]:
            with self.subTest(role=role, target=target):
                value = self.dispatch()
                value['next_request'] = f'编排器：请将本请求转交 {target}。'
                fixed = normalize_handoff(role, value)
                self.assertEqual(fixed['status'], expected)
                self.assertEqual(_destination(role, fixed['status']), target)

    def test_coder_review_reaches_analyzer_then_writer_without_running(self):
        for manifest_present in (False, True):
            with self.subTest(manifest_present=manifest_present), tempfile.TemporaryDirectory() as temp:
                case = Path(temp) / 'case'
                case.mkdir()
                initialize_case(case, [])
                value = empty_result('need_analysis', '候选构建完成，物理映射待审查。')
                value['next_request'] = 'analyzer：复核候选实现，之后交 writer 准备验证。'
                if manifest_present:
                    value['solver_manifest'] = {'artifact_id': 'candidate-v2'}
                analysis = empty_result('proposal_ready', '审查方案已形成。')
                analysis['next_request'] = 'writer：准备独立验证。'
                backend = Mock()
                backend.invoke.side_effect = [value, analysis, empty_result('blocked', '测试在 writer 停止')]
                state = self.state(case, enabled=False)
                state.update(solver_artifact_id='accepted-v1', requested_solver_artifact_id='', coder_calls=0)
                with patch('openfoam_team.workflow.register_solver_result', return_value='') as register, patch(
                    'openfoam_team.workflow.queue_and_spawn'
                ) as launch:
                    final = build_workflow(backend, entry_point='coder').invoke(state)
                self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['coder', 'analyzer', 'writer'])
                self.assertEqual(final['solver_artifact_id'], 'accepted-v1')
                self.assertEqual(final['coder_calls'], 1)
                self.assertEqual(final['cycle'], 1)
                self.assertEqual(register.call_args.args[1]['status'], 'need_analysis')
                launch.assert_not_called()
                events = [json.loads(line) for line in (case/'task/events.jsonl').read_text().splitlines()]
                self.assertEqual([(e['from'], e['to']) for e in events],
                                 [('coder', 'analyzer'), ('analyzer', 'writer'), ('writer', 'human')])
                self.assertEqual(events[0]['next_request'], value['next_request'])

    def test_coder_review_does_not_bypass_audit_or_call_budget(self):
        for over_budget in (False, True):
            with self.subTest(over_budget=over_budget), tempfile.TemporaryDirectory() as temp:
                case = Path(temp) / 'case'
                case.mkdir()
                initialize_case(case, [])
                value = empty_result('need_analysis', '请求审查')
                value['next_request'] = 'analyzer：审查实现。'
                value['commands'] = ['cd /tmp && wmake']
                backend = Mock()
                backend.invoke.return_value = value
                state = self.state(case, enabled=False)
                state.update(coder_calls=3 if over_budget else 0, compile_allowed=False)
                final = build_workflow(backend, entry_point='coder').invoke(state)
                self.assertEqual(final['last_status'], 'blocked')
                self.assertEqual(final['next_agent'], 'human')
                self.assertEqual(backend.invoke.call_count, 0 if over_budget else 1)

    def test_writer_really_calls_reader_and_reader_returns_to_human(self):
        for role in ('writer', 'coder', 'analyzer'):
            with tempfile.TemporaryDirectory() as temp:
                case = Path(temp)
                initialize_case(case, [])
                reader = empty_result('evidence_ready', '证据已核验。')
                (case / 'references').mkdir()
                (case / 'references/paper.md').write_text('geometry')
                reader.update(request_or_discovery=['核验几何'], data_or_evidence=['长度 1 m'],
                              source_analysis=['`references/paper.md` 第1行'])
                backend = Mock()
                backend.invoke.side_effect = [self.dispatch(), reader]
                with patch('openfoam_team.workflow.prepare_reader_materials', return_value={}):
                    final = build_workflow(backend, entry_point=role).invoke(self.state(case, role))
                self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], [role, 'reader'])
                self.assertEqual(final['last_status'], 'evidence_ready')
                self.assertEqual(final['reader_return_to'], 'human')
                self.assertTrue(final['finished'])
                events = [json.loads(line) for line in (case / 'task/events.jsonl').read_text().splitlines()]
                self.assertEqual([(e['from'], e['to']) for e in events], [(role, 'reader'), ('reader', 'human')])
                self.assertIn('编排器路由纠正', (case / 'task/history.md').read_text())

    def test_normalized_request_still_requires_reader_authorization(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            backend.invoke.return_value = self.dispatch()
            final = build_workflow(backend).invoke(self.state(case, enabled=False))
            self.assertEqual(final['last_status'], 'blocked')
            backend.invoke.assert_called_once()
            self.assertEqual(final['next_agent'], 'human')

    def test_blocked_or_ambiguous_messages_do_not_start_agents(self):
        for request in ['不要转交 reader。', '文献提到了 reader；请人类确认。',
                        '请先询问人类是否转交 reader。', '请将本请求转交 runner。']:
            value = self.dispatch()
            value['next_request'] = request
            self.assertEqual(normalize_handoff('writer', value)['status'], 'blocked')
        value = self.dispatch('blocked')
        self.assertEqual(normalize_handoff('writer', value)['status'], 'blocked')

    def test_conflicting_canonical_route_fails_with_diagnostic(self):
        value = self.dispatch('need_solver')
        fixed = normalize_handoff('writer', value)
        self.assertEqual(fixed['status'], 'blocked')
        self.assertIn('next_request=', str(fixed['details']))

    def test_normalized_solver_handoff_respects_disabled_coder(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            value = self.dispatch()
            value['next_request'] = '编排器：请将本请求转交 coder。'
            backend.invoke.return_value = value
            state = self.state(case)
            state['coder_mode'] = 'disabled'
            final = build_workflow(backend).invoke(state)
            self.assertEqual(final['last_status'], 'blocked')
            self.assertEqual(final['next_agent'], 'human')
            backend.invoke.assert_called_once()

    def test_reader_can_reply_to_coder_without_false_status_conflict(self):
        value = empty_result('evidence_ready', '原始证据已核验。')
        value['next_request'] = '请转交 coder。'
        fixed = normalize_handoff('reader', value, reader_return_to='coder')
        self.assertEqual(fixed['status'], 'evidence_ready')

    def test_cycle_limit_keeps_intended_handoff_and_reports_waiting(self):
        from openfoam_team.agent_status import read_agent_status
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            backend.invoke.return_value = self.dispatch()
            state = self.state(case)
            state['cycle'] = state['max_cycles']
            final = build_workflow(backend).invoke(state)
            self.assertEqual(final['last_status'], 'blocked')
            backend.invoke.assert_called_once()
            history = (case / 'task/history.md').read_text()
            self.assertIn('原接力对象：reader', history)
            self.assertIn('原接力请求：编排器', history)
            self.assertEqual(read_agent_status(case)['phase'], 'waiting_for_human')

    def test_negative_human_return_does_not_override_writer_target(self):
        from openfoam_team.workflow import _reader_returns_to_human
        self.assertFalse(_reader_returns_to_human('取证完成后返回 writer；本次不要求校验后直接返回人类。'))
        self.assertTrue(_reader_returns_to_human('请转交 reader，校验后直接返回人类。'))

    def test_preparsed_blocker_addresses_human_with_choices_and_data_units(self):
        from openfoam_team.workflow import clarify_reader_human_request
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            directory = case / 'references'
            directory.mkdir()
            (directory / '对比.pptx').write_bytes(b'placeholder')
            value = empty_result('blocked', '缺少 PPTX 解析输入。')
            value['next_request'] = '请编排器补齐对比.pptx 的逐页解析正文后继续。'
            fixed = clarify_reader_human_request(case, value, {'reader_document_mode': 'preparsed'}, ['references'])
            self.assertTrue(fixed['next_request'].startswith('需要人类接手'))
            for text in ['已有解析目录=', '允许解析', '质量流量（kg/s）', '总温/静温', '未知', '不会自动解析']:
                self.assertIn(text, fixed['next_request'])
            self.assertIn('尚未确认', str(fixed['details']))
            self.assertEqual(value['next_request'], '请编排器补齐对比.pptx 的逐页解析正文后继续。')
            unchanged = clarify_reader_human_request(case, value, {'reader_document_mode': 'preprocess'}, ['references'])
            self.assertIs(unchanged, value)
