import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.agent_status import write_agent_status
from openfoam_team.storage import initialize_case, append_event, load_config
from openfoam_team.workflow import build_workflow, empty_result, resolve_entry_agent
from openfoam_team.maintenance import project_workspace, validate_maintenance


class MaintenanceTests(unittest.TestCase):
    def state(self, case):
        return dict(case_dir=str(case), task_id='repair', request='完成原有验证，禁止生产计算',
                    cycle=0, max_cycles=5, last_agent='human', last_status='submitted',
                    finished=False, result_summary='', run_id='', model=None,
                    run_timeout=-1, compile_allowed=False, coder_mode='auto',
                    solver_library=load_config(case)['solver_library'],
                    solver_artifact_id='accepted-v1', candidate_artifact_id='candidate-v8',
                    reader_directories=[], reader_calls=0, reader_request='')

    def test_repair_returns_to_origin_preserves_goals_and_candidate_then_continues(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            repair = empty_result('maintenance_required', '搜索命令被误判')
            repair['next_request'] = '修复命令识别，然后返回coder继续候选验证'
            repair['pending_actions'] = ['writer验证候选开启与关闭路径，不重复编译']
            done = empty_result('completed', '维护及验证完成')
            handoff = empty_result('need_writer', '继续未完成的候选验证')
            handoff['next_request'] = '交 writer：验证候选'
            backend = Mock()
            backend.invoke.side_effect = [repair, done, handoff, empty_result('completed', '本轮验证结束')]
            with patch('openfoam_team.maintenance.validate_maintenance', side_effect=lambda r:r), patch('openfoam_team.workflow.queue_and_spawn') as launch:
                final = build_workflow(backend, entry_point='coder').invoke(self.state(case))
            calls = backend.invoke.call_args_list
            self.assertEqual([c.args[0] for c in calls], ['coder', 'maintenance', 'coder', 'writer'])
            self.assertEqual(calls[1].kwargs['workspace_dir'], project_workspace())
            self.assertIn('不重复编译', calls[1].args[2])
            self.assertIn('不重复编译', calls[2].args[2])
            self.assertEqual(final['solver_artifact_id'], 'accepted-v1')
            self.assertEqual(final['candidate_artifact_id'], 'candidate-v8')
            self.assertEqual(final['maintenance_calls'], 1)
            self.assertEqual(final['suspended_tasks'], [])
            launch.assert_not_called()

    def test_maintenance_can_designate_review_then_return_original_work(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            repair = empty_result('maintenance_required', '维护接口')
            done = empty_result('completed', '修复完成，需要分析负责人复核')
            done['next_request'] = '交 analyzer：核对修复结果'
            review = empty_result('completed', '专项复核结束')
            backend = Mock()
            backend.invoke.side_effect = [repair, done, review, empty_result('need_writer', '继续原工作'), empty_result('completed', '结束')]
            with patch('openfoam_team.maintenance.validate_maintenance', side_effect=lambda r:r):
                final = build_workflow(backend, entry_point='coder').invoke(self.state(case))
            self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['coder', 'maintenance', 'analyzer', 'coder', 'writer'])
            self.assertEqual(final['suspended_tasks'], [])

    def test_failed_validation_retries_maintenance_with_finite_budget(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            backend.invoke.side_effect = [empty_result('maintenance_required', '修复项目')] + [empty_result('completed', '尝试修复')] * 2
            def failed(result):
                result['status'] = 'issue'
                return result
            state = self.state(case)
            state['max_cycles'] = 2
            with patch('openfoam_team.maintenance.validate_maintenance', side_effect=failed):
                final = build_workflow(backend, entry_point='writer').invoke(state)
            self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['writer', 'maintenance', 'maintenance'])
            self.assertEqual(final['next_agent'], 'human')
            self.assertEqual(final['suspended_tasks'][0]['agent'], 'writer')

    def test_existing_handoff_precedes_sticky_config_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            write_agent_status(case, task_id='old', phase='routing', next_agent='writer')
            append_event(case, dict(task_id='old', kind='handoff', **{'from':'coder', 'to':'writer'}, status='need_writer'))
            self.assertEqual(resolve_entry_agent(case, '继续原任务', [], True, 'coder'), ('writer', False, 'unfinished_workflow_handoff'))
            self.assertEqual(resolve_entry_agent(case, '新任务', [], False), ('writer', False, 'reader_disabled'))

    def test_validation_runs_real_command_and_failure_is_not_human_parameter_request(self):
        with patch('openfoam_team.maintenance.subprocess.run') as run:
            run.return_value.returncode = 1
            run.return_value.stdout = 'regression failure'
            result = validate_maintenance(empty_result('completed', '修复结束'))
        self.assertEqual(run.call_args.args[0], ['bash', 'workflow_scripts/test_project.sh'])
        self.assertEqual(result['status'], 'issue')
        self.assertIn('regression failure', str(result['details']))

    def test_fresh_process_continuation_loads_state_and_preserves_candidate(self):
        import os
        import sys
        from openfoam_team.codex_backend import CodexCliBackend
        from openfoam_team.maintenance import continue_in_fresh_process
        from openfoam_team.resources import schema_path
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp) / 'case'
            case.mkdir()
            initialize_case(case, [])
            commands = Path(temp) / 'bin'
            commands.mkdir()
            fake = commands / 'codex'
            reply = empty_result('completed', '原任务验证范围完成，未启动计算')
            fake.write_text('#!' + sys.executable + '\nimport json,sys\nfrom pathlib import Path\n'
                            + 'Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text('
                            + repr(json.dumps(reply)) + ')\n')
            fake.chmod(0o755)
            state = self.state(case)
            state.update(next_agent='writer', refresh_runtime=True,
                         suspended_tasks=[dict(agent='writer', request='继续原验证，不重新编译', pending_actions=[])])
            with patch.dict(os.environ, {'PATH': str(commands) + os.pathsep + os.environ['PATH']}):
                result = continue_in_fresh_process(case, 'fresh', state,
                    CodexCliBackend(schema_path('agent_result')), 30, False)
            self.assertEqual(result['last_agent'], 'writer')
            self.assertEqual(result['last_status'], 'completed')
            self.assertEqual(result['candidate_artifact_id'], 'candidate-v8')
            self.assertEqual(result['solver_artifact_id'], 'accepted-v1')
            self.assertEqual(result['suspended_tasks'], [])
            self.assertFalse(result['refresh_runtime'])

    def test_adjustment_retains_checkpoint_goals_and_last_handoff(self):
        from openfoam_team.maintenance import load_continuation_context
        from openfoam_team.workflow import _invoke_persistent
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            backend = Mock()
            backend.invoke.return_value = empty_result('completed', '范围完成')
            _invoke_persistent(case, 'repair', self.state(case), backend, 'writer', 30)
            context = load_continuation_context(case)
            self.assertEqual(context['request'], self.state(case)['request'])
            self.assertEqual(context['candidate_artifact_id'], 'candidate-v8')
            self.assertEqual(context['solver_artifact_id'], 'accepted-v1')
            self.assertEqual(context['inherited_events'][-1]['from'], 'writer')

    def test_audit_preserves_maintenance_for_repairable_errors_but_not_violations(self):
        from openfoam_team.compile_policy import enforce_coder_policy
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            for command, expected in [('cd /tmp && wmake', 'maintenance_required'),
                                      ('git push origin main', 'blocked')]:
                value = empty_result('maintenance_required', '修复项目的命令审计')
                value['next_request'] = '修复解析器，然后返回coder'
                value['commands'] = [command]
                result = enforce_coder_policy(case, value, str(case/'localSolver'), True)
                self.assertEqual(result['status'], expected)
                self.assertFalse(result['_coder_policy_repair'])
