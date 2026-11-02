import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from openfoam_team.run_store import RunStore
from openfoam_team.storage import initialize_case, load_config
from openfoam_team.watcher import _start_child, queue_and_spawn
from openfoam_team.workflow import build_workflow, empty_result
from test_workflow import write_contract_scripts, record_preflight_fixture


class RunPurposeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)/'case'
        self.case.mkdir()
        initialize_case(self.case, [])
        write_contract_scripts(self.case)
        record_preflight_fixture(self.case)
        self.library = load_config(self.case)['solver_library']

    def state(self):
        return dict(case_dir=str(self.case), task_id='purpose', request='执行已审核计算',
                    cycle=0, max_cycles=3, last_agent='human', last_status='submitted',
                    finished=False, result_summary='', run_id='', model=None, run_timeout=60,
                    compile_allowed=False, coder_mode='disabled', solver_library=self.library,
                    solver_artifact_id='', requested_solver_artifact_id='', coder_calls=0,
                    reader_directories=[], reader_calls=0)

    def test_review_persistence_reload_and_child_environment(self):
        for purpose in ('diagnostic', 'production'):
            with self.subTest(purpose=purpose):
                writer = empty_result('ready_for_run', '准备完成')
                writer['run_purpose'] = purpose
                runner = empty_result('launch_requested', '核对通过')
                runner.update(run_purpose=purpose, run_command='bash run_case.sh')
                backend = Mock()
                backend.invoke.side_effect = [writer, runner]
                with patch('openfoam_team.watcher.spawn_watcher'):
                    final = build_workflow(backend).invoke(self.state())
                self.assertEqual(final['approved_run_purpose'], purpose)
                self.assertIn(f'writer 已审核的本次运行用途：{purpose}', backend.invoke.call_args_list[1].args[2])
                self.assertEqual(final['next_agent'], 'watcher')
                store = RunStore(self.case)
                run = store.get(final['run_id'])
                self.assertEqual(run['task_policy']['run_purpose'], purpose)
                child = Mock(pid=os.getpid())
                with patch.dict(os.environ, {'OPENFOAM_TEAM_RUN_PURPOSE': 'opposite-parent-value'}), patch(
                    'openfoam_team.watcher.subprocess.Popen', return_value=child
                ) as launch:
                    _start_child(self.case, store, run)
                environment = launch.call_args.kwargs['env']
                self.assertEqual(environment['OPENFOAM_TEAM_RUN_PURPOSE'], purpose)
                self.assertEqual(environment['OPENFOAM_TEAM_MANAGED'], '1')
                self.assertEqual(environment['OPENFOAM_TEAM_RUN_ID'], run['run_id'])
                self.assertEqual(environment['OPENFOAM_TEAM_LOG_PATH'], str(self.case/run['log_path']))
                self.assertEqual(environment['OPENFOAM_TEAM_RECONSTRUCT_POLICY'],
                                 'none' if purpose == 'diagnostic' else 'latest')
                child.stdin.write.assert_called_once_with(b'START\n')
                store.update(run['run_id'], status='completed')

    def test_runner_cannot_change_writer_reviewed_purpose(self):
        for reviewed, proposed in [('diagnostic', 'production'), ('production', 'diagnostic')]:
            with self.subTest(reviewed=reviewed):
                writer = empty_result('ready_for_run', '准备完成')
                writer['run_purpose'] = reviewed
                runner = empty_result('launch_requested', '尝试改变用途')
                runner.update(run_purpose=proposed, run_command='bash run_case.sh')
                backend = Mock()
                backend.invoke.side_effect = [writer, runner, empty_result('blocked', '复核范围')]
                with patch('openfoam_team.workflow.queue_and_spawn') as launch:
                    final = build_workflow(backend).invoke(self.state())
                launch.assert_not_called()
                self.assertEqual([x.args[0] for x in backend.invoke.call_args_list], ['writer','runner','writer'])
                self.assertEqual(final['next_agent'], 'human')

    def test_invalid_persisted_purpose_never_starts_child(self):
        store = RunStore(self.case)
        run = store.create('test', 'invalid', 'bash run_case.sh', 60, 3, 0, None,
                           task_policy={'run_purpose': 'unknown'})
        with patch('openfoam_team.watcher.subprocess.Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'invalid persisted run purpose'):
                _start_child(self.case, store, run)
        launch.assert_not_called()

    def test_invalid_queue_purpose_rejected_before_persistence(self):
        with self.assertRaisesRegex(ValueError, 'invalid reviewed run purpose'):
            queue_and_spawn(self.case, 'test', 'bad', 'bash run_case.sh', 60, 3, 0,
                            None, False, self.library, task_policy={'run_purpose': 'unknown'})
        self.assertEqual(RunStore(self.case).list(), [])
