import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from openfoam_team.agent_status import human_status, write_agent_status
from openfoam_team.compile_policy import enforce_coder_policy
from openfoam_team.storage import initialize_case, load_config, append_event
from openfoam_team.workflow import build_workflow, empty_result


class CoderRepairTests(unittest.TestCase):
    def test_clean_then_build_preserves_local_directory_for_each_invocation(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            library = case/'localSolver'
            project = library/'src/demo'
            (project/'Make').mkdir(parents=True)
            target = library/'artifacts/demo/libDemo.so'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'\x7fELF')
            (project/'Make/files').write_text(f'demo.C\nLIB = {target}\n')
            command = f'cd src/demo && wclean >> {library}/logs/demo.log 2>&1 && wmake libso >> {library}/logs/demo.log 2>&1'
            for wrapped in (False, True):
                value = empty_result('solver_ready', '等待接入')
                value['commands'] = [shlex.join(['/bin/bash', '-lc', command]) if wrapped else command]
                self.assertEqual(enforce_coder_policy(case,value,str(library),True)['status'], 'solver_ready')
            for command in ('cd src/demo && wclean && cd /tmp && wmake',
                            '(cd src/demo && wclean); wmake',
                            'cd src/demo && wclean && pushd /tmp && wmake'):
                value = empty_result('solver_ready', '越界构建')
                value['commands'] = [command]
                self.assertEqual(enforce_coder_policy(case,value,str(library),True)['status'], 'blocked')

    def test_mixed_quote_trace_setup_then_build_is_correlated(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp) / 'case'
            case.mkdir()
            initialize_case(case, [], case_collection_dir=temp)
            library = Path(load_config(case)['solver_library'])
            project = library / 'src/demo'
            (project / 'Make').mkdir(parents=True)
            target = library / 'artifacts/demo/libDemo.so'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'\x7fELF')
            (project / 'Make/files').write_text(f'demo.C\nLIB = {target}\n')
            script = ("cat > src/demo/demo.C <<'EOF'\n"
                      'const char* text = "hello";\nEOF\n'
                      f'wmake libso > {library}/logs/demo.log 2>&1')
            value = empty_result('solver_ready', '待登记')
            value['files_changed'] = ['src/demo/demo.C']
            value['_trace_commands'] = [shlex.join(['/bin/bash', '-lc', script])]
            checked = enforce_coder_policy(case, value, str(library), True)
            self.assertEqual(checked['status'], 'solver_ready', checked['details'])
            # Quoting support must not make an explicit outside cd acceptable.
            value = empty_result('solver_ready', '外部构建')
            value['files_changed'] = ['src/demo/demo.C']
            value['commands'] = [shlex.join(['/bin/bash', '-lc', 'cd /tmp && wmake'])]
            checked = enforce_coder_policy(case, value, str(library), True)
            self.assertEqual(checked['status'], 'blocked')

    def test_authorized_repair_retries_and_stops_at_budget(self):
        for resolves in (True, False):
            with self.subTest(resolves=resolves), tempfile.TemporaryDirectory() as temp:
                case = Path(temp) / 'case'
                case.mkdir()
                initialize_case(case, [], case_collection_dir=temp)
                roles = []
                def invoke(role, case_dir, prompt):
                    roles.append(role)
                    if role == 'writer':
                        return empty_result('blocked', '测试在接入前结束')
                    if resolves and len(roles) == 2:
                        self.assertIn('执行责任：coder', prompt)
                        return empty_result('solver_not_required', '原生能力足够')
                    value = empty_result('solver_not_required', '缺少工程关联')
                    value['commands'] = ['wmake']
                    value['details'] = ['编译代码功能：测试模型', '需要编译的原因：补充能力']
                    return value
                backend = Mock()
                backend.invoke.side_effect = invoke
                state = dict(case_dir=str(case), task_id='repair', request='修复构建',
                             cycle=0, max_cycles=3, last_agent='human', last_status='submitted',
                             finished=False, result_summary='', run_id='', model=None,
                             run_timeout=-1, compile_allowed=True, coder_mode='auto',
                             solver_library=load_config(case)['solver_library'],
                             reader_directories=[], coder_calls=0, reader_calls=0)
                final = build_workflow(backend, entry_point='coder').invoke(state)
                events = [json.loads(line) for line in (case/'task/events.jsonl').read_text().splitlines()]
                self.assertEqual(events[0]['to'], 'coder')
                self.assertNotIn('_coder_policy_repair', events[0])
                self.assertEqual(roles, ['coder', 'coder', 'writer'] if resolves else ['coder'] * 3)
                self.assertTrue(final['finished'])
                if not resolves:
                    self.assertIn('调用预算', events[-1]['next_request'])
                    self.assertIn('ADJUSTMENT_TARGET_AGENT=coder', events[-1]['next_request'])

    def test_no_retry_for_missing_authorization_or_network(self):
        for authorized, command in ((False, 'wmake'), (True, 'git push origin main')):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp:
                value = empty_result('solver_not_required', '不合规')
                value['commands'] = [command]
                checked = enforce_coder_policy(Path(temp), value, str(Path(temp)/'localSolver'), authorized)
                self.assertEqual(checked['status'], 'blocked')
                self.assertFalse(checked['_coder_policy_repair'])

    def test_status_displays_full_request_from_legacy_event(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            initialize_case(case, [])
            request = '请提供出口压力，单位 Pa。\n回复格式：出口压力=数值 Pa，来源=说明。'
            append_event(case, dict(task_id='legacy', kind='handoff', to='human', next_request=request))
            write_agent_status(case, task_id='legacy', phase='waiting_for_human', waiting_for='检查并提交调整')
            self.assertIn(request, human_status(case))
