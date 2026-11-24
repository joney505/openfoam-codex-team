import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from openfoam_team.run_store import RunStore
from openfoam_team.storage import initialize_case, load_config
from openfoam_team.watcher import _start_child, queue_and_spawn
from openfoam_team.workflow import build_workflow, empty_result
from openfoam_team.stages import progress_route, resume_stage
from test_stages import delivery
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

    def test_review_survives_pause_resume_and_watcher(self):
        for pause in ('repeated_handoff', 'scheduling_budget'):
            for purpose in ('diagnostic', 'production'):
                with self.subTest(pause=pause, purpose=purpose):
                    writer = empty_result('ready_for_run', '有限范围启动审核通过')
                    writer.update(run_purpose=purpose, stage_delivery=delivery())
                    resumed_writer = copy.deepcopy(writer)
                    initial = self.state()
                    initial.update(approved_run_purpose='production' if purpose == 'diagnostic' else 'diagnostic',
                                   run_timeout=86400)
                    if pause == 'repeated_handoff':
                        # Seed the same content signature and its first recovery;
                        # the next real writer handoff must take the pause path.
                        c = dict(owner='writer', phase='startup', goal=initial['request'])
                        _, progress = progress_route(self.case, c, {}, 'writer', 'runner', writer, '')
                        progress['recoveries'] = list(progress['signatures'])
                        initial['stage_progress'] = progress
                    else:
                        initial.update(cycle=3, max_cycles=3)
                    backend = Mock()
                    backend.invoke.return_value = writer
                    with patch('openfoam_team.workflow.queue_and_spawn') as queue:
                        paused = build_workflow(backend).invoke(initial)
                    queue.assert_not_called()
                    self.assertEqual(paused['last_status'], 'scheduling_paused')
                    saved = json.loads((self.case/'task/.runtime/stage.json').read_text())
                    self.assertEqual(saved['approved_run_purpose'], purpose)
                    self.assertEqual(saved['run_timeout'], 86400)
                    # Resume still requires useful progress, not replaying the
                    # same paused decision. Supply a compact owner review.
                    evidence = self.case/'log/validation/resume-review.txt'
                    evidence.parent.mkdir(exist_ok=True)
                    evidence.write_text(f'恢复交接已合并：{pause}，审核用途{purpose}，保持原范围。')
                    resumed_writer['stage_delivery']['evidence'] = ['log/validation/resume-review.txt']

                    runner = empty_result('launch_requested', '执行已审核有限范围')
                    runner.update(run_purpose=purpose, run_command='bash ./run_case.sh',
                                  timeout_seconds=86400, stage_delivery=delivery())
                    resumed_backend = Mock()
                    resumed_backend.invoke.side_effect = (
                        [resumed_writer, runner] if pause == 'repeated_handoff' else [runner])

                    def invoke(case, thread, restored, unused_backend, entry, limit):
                        self.assertEqual(restored['approved_run_purpose'], purpose)
                        self.assertEqual(entry, 'writer' if pause == 'repeated_handoff' else 'runner')
                        return build_workflow(resumed_backend, entry_point=entry).invoke(restored)

                    # Exercise the supported resume loader and real queue/store;
                    # replace only external agent execution and process creation.
                    with patch('openfoam_team.workflow._invoke_persistent', side_effect=invoke), patch(
                        'openfoam_team.watcher.spawn_watcher'
                    ):
                        final = resume_stage(self.case, 5)
                    self.assertEqual(final['next_agent'], 'watcher')
                    prompt = resumed_backend.invoke.call_args.args[2]
                    self.assertIn(f'writer 已审核的本次运行用途：{purpose}', prompt)
                    store = RunStore(self.case)
                    run = store.get(final['run_id'])
                    self.assertEqual(run['task_policy']['run_purpose'], purpose)
                    self.assertEqual(run['timeout_seconds'], 86400)
                    self.assertEqual(run['command'], '/bin/bash ./run_case.sh')
                    with patch('openfoam_team.watcher.subprocess.Popen', return_value=Mock(pid=os.getpid())) as launch:
                        _start_child(self.case, store, run)
                    env = launch.call_args.kwargs['env']
                    self.assertEqual(env['OPENFOAM_TEAM_RUN_PURPOSE'], purpose)
                    self.assertEqual(env['OPENFOAM_TEAM_RECONSTRUCT_POLICY'],
                                     'none' if purpose == 'diagnostic' else 'latest')
                    store.update(run['run_id'], status='completed')

    def test_failed_admission_does_not_approve_purpose(self):
        for failure in ('preflight', 'scripts', 'delivery', 'purpose'):
            with self.subTest(failure=failure):
                writer = empty_result('ready_for_run', '请求启动审核')
                writer.update(run_purpose='diagnostic', stage_delivery=delivery())
                initial = self.state()
                initial.update(approved_run_purpose='production', max_cycles=1, cycle=1)
                if failure == 'scripts':
                    (self.case/'run_case.sh').unlink()
                elif failure == 'delivery':
                    from test_stages import contract
                    initial['stage_contract'] = contract(self.case)
                    writer['stage_delivery'] = None
                elif failure == 'purpose':
                    writer['run_purpose'] = 'unknown'
                backend = Mock()
                backend.invoke.return_value = writer
                with patch('openfoam_team.workflow.check_preflight',
                           return_value=['输入身份失效'] if failure == 'preflight' else []), patch(
                    'openfoam_team.workflow.queue_and_spawn'
                ) as queue:
                    final = build_workflow(backend).invoke(initial)
                queue.assert_not_called()
                self.assertEqual(final['approved_run_purpose'], 'production')
                if failure == 'scripts':
                    write_contract_scripts(self.case)
                    record_preflight_fixture(self.case)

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
