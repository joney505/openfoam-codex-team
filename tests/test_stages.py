import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.storage import initialize_case
from openfoam_team.stages import request_contract, check_stage_run, progress_route, stage_stop_reason, resume_stage
from openfoam_team.validation import preflight, REPORT
from openfoam_team.workflow import empty_result, build_workflow


def contract(case):
    return dict(id='baseline-1', phase='baseline', owner='writer', goal='取得基线时间跨度和热流',
                case_dir=str(case.resolve()), allowed_purposes=['diagnostic'], max_end_time=0.2,
                max_ranks=2, max_wall_seconds=60, max_runs=2,
                parameter_bounds={'0/alpha.air:internalField': [0, 0.2]}, stop_patterns=['FOAM FATAL ERROR'])


def delivery():
    return dict(question='检查同一问题', metric='目标量及时间跨度', criterion='来自用户目标',
                evidence=[], decision='advance', next_action='推进已授权的下一阶段')


def state(case):
    return dict(case_dir=str(case), task_id='stage-test', request='有界验证；禁止自动生产',
                cycle=0, max_cycles=8, last_agent='human', last_status='submitted', finished=False,
                result_summary='', run_id='', model=None, run_timeout=60, compile_allowed=False,
                solver_library=str(case.parent/'localSolver'), coder_mode='auto', reader_directories=[],
                reader_calls=0, coder_calls=0, stage_contract=contract(case))


class StageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)/'case'
        self.case.mkdir()
        initialize_case(self.case, [])

    def test_contract_is_explicit_and_production_prohibition_wins(self):
        c = contract(self.case)
        self.assertEqual(request_contract(self.case, '普通任务'), {})
        with self.assertRaises(ValueError):
            request_contract(self.case, 'STAGE_CONTRACT: broken JSON')
        self.assertEqual(request_contract(self.case, 'STAGE_CONTRACT: '+json.dumps(c)), c)
        c['allowed_purposes'] = ['production']
        with self.assertRaisesRegex(ValueError, '禁止条件'):
            request_contract(self.case, '不得自动启动四组150 s生产。\nSTAGE_CONTRACT: '+json.dumps(c))
        c['case_dir'] = '/other/case'
        with self.assertRaises(ValueError):
            request_contract(self.case, 'STAGE_CONTRACT: '+json.dumps(c))

    def test_stage_limits_and_pending_scientific_acceptance(self):
        c = contract(self.case)
        values = {'system/controlDict:endTime': 0.1, '0/alpha.air:internalField': 0.2}
        with patch('openfoam_team.stages.dictionary_number', side_effect=lambda case, key: values[key]):
            check_stage_run(self.case, c, 'diagnostic', 60, [])
            for purpose, timeout in [('production', 60), ('diagnostic', 0), ('diagnostic', 61)]:
                with self.subTest(purpose=purpose, timeout=timeout), self.assertRaises(ValueError):
                    check_stage_run(self.case, c, purpose, timeout, [])
            values['system/controlDict:endTime'] = 150
            with self.assertRaisesRegex(ValueError, 'endTime'):
                check_stage_run(self.case, c, 'diagnostic', 60, [])
            values['system/controlDict:endTime'] = 0.1
            values['0/alpha.air:internalField'] = 0.21
            with self.assertRaisesRegex(ValueError, 'alpha.air'):
                check_stage_run(self.case, c, 'diagnostic', 60, [])

    def test_run_budget_survives_watcher_recovery(self):
        c = contract(self.case)
        runs = [dict(run_id=str(i), task_policy={'stage_contract': c}) for i in range(2)]
        with patch('openfoam_team.stages.dictionary_number', return_value=0.1):
            with self.assertRaisesRegex(ValueError, '运行预算'):
                check_stage_run(self.case, c, 'diagnostic', 60, runs)
            check_stage_run(self.case, c, 'diagnostic', 60, runs, current_run_id='1')

    def test_only_declared_scalar_changes_preserve_physical_scope(self):
        from openfoam_team.stages import stage_scope
        for directory in ('0', 'system', 'constant'):
            (self.case/directory).mkdir(exist_ok=True)
        alpha = self.case/'0/alpha.air'
        alpha.write_text('internalField uniform 0.1;\n')
        control = self.case/'system/controlDict'
        control.write_text('endTime 0.1;\ndeltaT 0.001;\n')
        properties = self.case/'constant/transportProperties'
        properties.write_text('rho 1000;\n')
        c = contract(self.case)
        scope = stage_scope(self.case, c)
        alpha.write_text('internalField uniform 0.2;\n')
        control.write_text('endTime 0.2;\ndeltaT 0.001;\n')
        self.assertEqual(stage_scope(self.case, c), scope)
        previous = dict(run_id='previous', task_policy={'stage_contract':c, 'stage_scope':scope})
        properties.write_text('rho 1;\n')
        with self.assertRaisesRegex(ValueError, '物理输入或网格变化'):
            check_stage_run(self.case, c, 'diagnostic', 60, [previous])

    def test_terminal_audit_block_preserves_previous_stage_delivery(self):
        progress = {"last_delivery": delivery()}
        blocked = empty_result("blocked", "编排器回滚了受保护文件。")
        blocked["details"] = ["customSolver.C"]

        destination, after = progress_route(
            self.case, contract(self.case), progress, "writer", "human", blocked, ""
        )

        self.assertEqual(destination, "human")
        self.assertEqual(after, progress)
        self.assertEqual(blocked["details"], ["customSolver.C"])

    def test_log_timestamp_and_wallclock_changes_are_not_new_evidence(self):
        log = self.case/'log/metric.log'
        log.write_text('Date : Nov 15\nTime = 0.1\nheat flux = 10\nExecutionTime = 2 s\n')
        value = empty_result('need_analysis', '核对指标')
        value['stage_delivery'] = {**delivery(), 'evidence':['log/metric.log']}
        _, progress = progress_route(self.case, contract(self.case), {}, 'writer', 'analyzer', value, '')
        log.write_text('Date : Nov 16\nTime = 0.1\nheat flux = 10\nExecutionTime = 4 s\n')
        destination, _ = progress_route(self.case, contract(self.case), progress, 'writer', 'analyzer', value, '')
        self.assertEqual(destination, 'writer')

    def test_repeated_handoff_goes_to_owner_then_pauses_without_false_physics_failure(self):
        backend = Mock()
        def invoke(role, *args):
            value = empty_result('need_analysis' if role == 'writer' else 'proposal_ready', '尚有后续工作')
            value['stage_delivery'] = delivery()
            return value
        backend.invoke.side_effect = invoke
        final = build_workflow(backend).invoke(state(self.case))
        self.assertEqual(final['last_status'], 'scheduling_paused')
        self.assertTrue(final['stage_progress']['paused'])
        saved = json.loads((self.case/'task/.runtime/stage.json').read_text())
        self.assertEqual(saved['stage_contract'], contract(self.case))
        self.assertLess(backend.invoke.call_count, 10)
        with patch('openfoam_team.workflow._invoke_persistent', return_value={'resumed': True}) as resume:
            resume_stage(self.case, 5)
        restored = resume.call_args.args[2]
        self.assertEqual(restored['stage_contract'], contract(self.case))
        self.assertFalse(restored['stage_progress']['paused'])
        self.assertEqual(restored['max_cycles'], 5)

    def test_new_evidence_content_unblocks_repetition_but_new_filename_does_not(self):
        evidence = self.case/'log/validation/metric.txt'
        evidence.parent.mkdir(exist_ok=True)
        evidence.write_text('heat flux=1')
        value = empty_result('need_analysis', '待审查')
        value['stage_delivery'] = {**delivery(), 'evidence':['log/validation/metric.txt']}
        _, progress = progress_route(self.case, contract(self.case), {}, 'writer', 'analyzer', value, '')
        evidence.write_text('heat flux=2')
        destination, progress = progress_route(self.case, contract(self.case), progress, 'writer', 'analyzer', value, '')
        self.assertEqual(destination, 'analyzer')
        copy = evidence.with_name('copy.txt')
        copy.write_bytes(evidence.read_bytes())
        value['stage_delivery']['evidence'] = ['log/validation/copy.txt']
        destination, _ = progress_route(self.case, contract(self.case), progress, 'writer', 'analyzer', value, '')
        self.assertEqual(destination, 'writer')

    def test_startup_reuse_checks_coverage_and_artifact_and_force(self):
        report = dict(status='passed', artifact_id='', checks={'smoke': {'steps_observed':10}})
        (self.case/REPORT).parent.mkdir(parents=True, exist_ok=True)
        (self.case/REPORT).write_text(json.dumps(report))
        with patch('openfoam_team.validation.check_preflight', return_value=[]), patch('openfoam_team.validation._preflight', return_value={'reran':True}) as run:
            self.assertTrue(preflight(self.case)['reused'])
            run.assert_not_called()
            self.assertTrue(preflight(self.case, steps=11)['reran'])
            self.assertTrue(preflight(self.case, artifact_id='new-library')['reran'])
            with self.assertRaisesRegex(ValueError, '--reason'):
                preflight(self.case, force=True)
            self.assertTrue(preflight(self.case, force=True, reason='新发现的启动异常')['reran'])
        with patch('openfoam_team.validation.check_preflight', return_value=['hash changed']), patch('openfoam_team.validation._preflight', return_value={'reran':True}):
            self.assertTrue(preflight(self.case)['reran'])

    def test_stop_marker_is_not_scientific_acceptance(self):
        path = self.case/'log/run-test.log'
        path.write_text('Time = 1\nFOAM FATAL ERROR: bad field\n')
        run = dict(log_path='log/run-test.log', task_policy={'stage_contract':contract(self.case)})
        self.assertIn('停止条件', stage_stop_reason(self.case, run))

    def test_prohibition_cannot_be_bypassed_by_diagnostic_label(self):
        from openfoam_team.stages import check_request_restrictions
        request = '当前不自动启动四组150 s生产，不清理旧版。'
        with self.assertRaisesRegex(ValueError, '禁止自动生产'):
            check_request_restrictions(self.case, request, 'production')
        with patch('openfoam_team.stages.dictionary_number', return_value=150):
            with self.assertRaisesRegex(ValueError, 'diagnostic'):
                check_request_restrictions(self.case, request, 'diagnostic')
        with patch('openfoam_team.stages.dictionary_number', return_value=0.1):
            check_request_restrictions(self.case, request, 'diagnostic')

    def test_authorized_baseline_launch_does_not_require_final_scientific_acceptance(self):
        from test_workflow import write_contract_scripts
        write_contract_scripts(self.case)
        backend = Mock()
        ready = empty_result('ready_for_run', '启动验证通过，科学验收未完成')
        ready.update(run_purpose='diagnostic', stage_delivery=delivery())
        launch = empty_result('launch_requested', '执行已授权基线阶段')
        launch.update(run_purpose='diagnostic', run_command='bash run_case.sh', timeout_seconds=60, stage_delivery=delivery())
        backend.invoke.side_effect = [ready, launch]
        with patch('openfoam_team.workflow.queue_and_spawn', return_value={'run_id':'baseline-run', 'log_path':'log/baseline.log'}) as queue:
            final = build_workflow(backend).invoke(state(self.case))
        self.assertEqual(final['next_agent'], 'watcher')
        self.assertEqual(final['stage_progress']['scientific_acceptance'], 'pending')
        self.assertEqual(final['stage_progress']['startup_check'], 'passed')
        self.assertEqual(queue.call_args.kwargs['task_policy']['stage_contract'], contract(self.case))

    def test_incident_header_read_preserves_coder_to_analyzer_handoff(self):
        backend = Mock()
        candidate = empty_result('need_analysis', '配套库构建完成，交分析审查')
        candidate['_trace_commands'] = ["/bin/bash -lc 'tail -n 16 logs/build.log\ncat /opt/OpenFOAM/src/include/gh.H\ncat solvers/demo.C | tail -n 65'"]
        backend.invoke.side_effect = [candidate, empty_result('completed', '本轮源码审查完成')]
        initial = state(self.case)
        initial.update(stage_contract={}, compile_allowed=True)
        final = build_workflow(backend, entry_point='coder').invoke(initial)
        self.assertEqual([call.args[0] for call in backend.invoke.call_args_list], ['coder','analyzer'])
        events = [json.loads(line) for line in (self.case/'task/events.jsonl').read_text().splitlines()]
        self.assertEqual((events[0]['from'], events[0]['to']), ('coder','analyzer'))
        self.assertEqual(final['last_status'], 'completed')

    def test_component_reuse_requires_unchanged_dependencies_environment_and_logs(self):
        import hashlib
        from openfoam_team.validation import reusable_component
        log = self.case/'log/validation/mesh.log'
        log.parent.mkdir(exist_ok=True)
        log.write_text('Mesh OK.')
        check = dict(passed=True, dependencies={'mesh':'digest'}, log='log/validation/mesh.log', sha256=hashlib.sha256(log.read_bytes()).hexdigest())
        previous = dict(schema='openfoam-preflight/v1', environment={'version':'10'}, checks={'mesh':check})
        self.assertEqual(reusable_component(self.case, previous, 'mesh', {'mesh':'digest'}, {'version':'10'}), check)
        self.assertFalse(reusable_component(self.case, previous, 'mesh', {'mesh':'changed'}, {'version':'10'}))
        self.assertFalse(reusable_component(self.case, previous, 'mesh', {'mesh':'digest'}, {'version':'2412'}))
        log.write_text('tampered')
        self.assertFalse(reusable_component(self.case, previous, 'mesh', {'mesh':'digest'}, {'version':'10'}))

    def test_analyzer_workspace_writes_only_analysis_and_dedicated_logs(self):
        from openfoam_team.codex_backend import CodexCliBackend, CodexInvocationError
        from openfoam_team.resources import schema_path
        backend = CodexCliBackend(schema_path('agent_result'))
        directory = self.case/'analysis/test'
        directory.mkdir(parents=True)
        def invoke(command, **kwargs):
            output = Path(command[command.index('--output-last-message')+1])
            output.write_text(json.dumps(empty_result('completed', '完成')))
            return subprocess.CompletedProcess(command, 0, stderr='')
        with patch('openfoam_team.codex_backend.run_agent', side_effect=invoke) as run:
            backend.invoke('analyzer', self.case, '分析', workspace_dir=directory)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--cd')+1], str(directory))
        self.assertEqual(command[command.index('--sandbox')+1], 'workspace-write')
        roots = next(item for item in command if item.startswith('sandbox_workspace_write.writable_roots='))
        self.assertEqual(json.loads(roots.split('=',1)[1]), [str(self.case/'log/postprocess/test')])
        self.assertIn('sandbox_workspace_write.network_access=false', command)
        with self.assertRaises(CodexInvocationError):
            backend.invoke('analyzer', self.case, '越界', workspace_dir=self.case)
