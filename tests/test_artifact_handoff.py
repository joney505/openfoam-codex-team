import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from openfoam_team.solver_registry import register_solver_result, ArtifactIdentityConflict, add_artifact_references
from openfoam_team.storage import initialize_case, load_config
from openfoam_team.workflow import build_workflow, empty_result

IDENTITY = dict(WM_PROJECT='OpenFOAM', WM_PROJECT_VERSION='10',
                WM_OPTIONS='test', WM_COMPILER='Gcc')


class ArtifactHandoffTests(unittest.TestCase):
    @patch.dict(os.environ, IDENTITY)
    def test_need_writer_registers_candidate_without_switching_active_application(self):
        for ready in (False, True):
            with self.subTest(ready=ready), tempfile.TemporaryDirectory() as temp:
                case, root, template, _ = self.prepare(Path(temp))
                candidate = copy.deepcopy(template)
                candidate['status'] = 'need_writer'
                candidate['next_request'] = '交算例配置负责人（writer）：验证指定候选'
                target = root/'artifacts/new-candidate/newFoam'
                target.parent.mkdir()
                target.write_bytes(b'new application')
                target.chmod(0o755)
                candidate['solver_manifest'].update(
                    artifact_id='new-candidate', kind='application', artifact_path='artifacts/new-candidate/newFoam')
                writer = empty_result('ready_for_run' if ready else 'blocked', '候选预检结果')
                backend = Mock()
                backend.invoke.side_effect = [candidate, writer, empty_result('blocked', '停在runner')]
                state = self.state(case, root)
                state.update(solver_artifact_id='old-active', requested_solver_artifact_id='')
                with patch('openfoam_team.workflow.check_preflight', return_value=[]) as preflight, patch(
                    'openfoam_team.workflow.enforce_script_contracts', side_effect=lambda *args: args[5]
                ), patch(
                    'openfoam_team.workflow.enforce_case_conditions_contract', side_effect=lambda case, value: value
                ), patch('openfoam_team.workflow.queue_and_spawn') as launch:
                    final = build_workflow(backend, entry_point='coder').invoke(state)
                launch.assert_not_called()
                self.assertTrue((root/'registry/solvers/new-candidate.json').is_file())
                self.assertEqual(final['solver_artifact_id'], 'new-candidate' if ready else 'old-active')
                self.assertEqual(final['candidate_artifact_id'], '' if ready else 'new-candidate')
                if ready:
                    self.assertEqual(preflight.call_args.args[1], 'new-candidate')
                else:
                    preflight.assert_not_called()
                doc_only = empty_result('need_writer', '只更新说明')
                self.assertEqual(register_solver_result(root, doc_only), '')
                broken = copy.deepcopy(candidate)
                broken['solver_manifest'] = {'artifact_id': 'missing-fields'}
                with self.assertRaises(ValueError):
                    register_solver_result(root, broken)

    @patch.dict(os.environ, IDENTITY)
    def test_need_writer_candidate_respects_pinned_artifact(self):
        with tempfile.TemporaryDirectory() as temp:
            case, root, value, _ = self.prepare(Path(temp))
            value['status'] = 'need_writer'
            value['solver_manifest'].update(artifact_id='different-app', kind='application')
            backend = Mock()
            backend.invoke.return_value = value
            final = build_workflow(backend, entry_point='coder').invoke(self.state(case, root, pinned='demo-v1'))
            backend.invoke.assert_called_once()
            self.assertEqual(final['last_status'], 'blocked')
            self.assertEqual(final['solver_artifact_id'], 'demo-v1')
            self.assertFalse((root/'registry/solvers/different-app.json').exists())

    @patch.dict(os.environ, IDENTITY)
    def test_reference_updates_preserve_identity_validation_and_existing_links(self):
        with tempfile.TemporaryDirectory() as temp:
            _, root, _, before = self.prepare(Path(temp))
            (root/'artifacts/demo-v1/libDemo.so').write_bytes(b'\x7fELFold')
            original = json.loads(before)
            doc = root/'docs/models/demo.md'
            self.assertTrue(doc.parent.is_dir())
            doc.write_text('控制方程与来源')
            updated = add_artifact_references(root, 'demo-v1', original['artifact_sha256'], ['docs/models/demo.md'])
            self.assertEqual(updated['references'], ['test', 'docs/models/demo.md'])
            self.assertEqual({k:v for k,v in updated.items() if k != 'references'},
                             {k:v for k,v in original.items() if k != 'references'})
            log_before = (root/'registry/events.jsonl').read_bytes()
            self.assertEqual(add_artifact_references(root, 'demo-v1', original['artifact_sha256'], ['docs/models/demo.md']), updated)
            self.assertEqual((root/'registry/events.jsonl').read_bytes(), log_before)
            self.assertIn('docs/models/demo.md', (root/'docs/solvers/demo-v1.md').read_text())
            for references, digest in [(['../outside.md'], original['artifact_sha256']),
                                       (['docs/missing.md'], original['artifact_sha256']),
                                       (['docs/models/demo.md'], '0'*64)]:
                with self.subTest(references=references, digest=digest):
                    with self.assertRaises(ValueError):
                        add_artifact_references(root, 'demo-v1', digest, references)
            self.assertEqual(json.loads((root/'registry/solvers/demo-v1.json').read_text()), updated)
            (root/'artifacts/demo-v1/libDemo.so').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                add_artifact_references(root, 'demo-v1', original['artifact_sha256'], ['docs/models/demo.md'])

    def prepare(self, collection):
        case = collection/'case'
        case.mkdir()
        initialize_case(case, [], case_collection_dir=str(collection))
        library = Path(load_config(case)['solver_library'])
        target = library/'artifacts/demo-v1/libDemo.so'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'\x7fELFold')
        value = empty_result('solver_ready', '构建级验证通过')
        value['solver_manifest'] = dict(
            artifact_id='demo-v1', solver_name='Demo', kind='library',
            artifact_path='artifacts/demo-v1/libDemo.so', capabilities=['test'],
            algorithms=['test'], implementation='test', applicability=['test'],
            references=['test'], build_purpose='测试功能', build_rationale='测试登记')
        register_solver_result(library, value)
        before = (library/'registry/solvers/demo-v1.json').read_bytes()
        target.write_bytes(b'\x7fELFchanged')
        return case, library, value, before

    def state(self, case, library, authorized=True, pinned=''):
        return dict(case_dir=str(case), task_id='versions', request='继续验证开启、关闭与回退路径',
                    cycle=0, max_cycles=3, last_agent='human', last_status='submitted',
                    finished=False, result_summary='', run_id='', model=None,
                    run_timeout=-1, compile_allowed=authorized, coder_mode='auto',
                    solver_library=str(library), solver_artifact_id='demo-v1',
                    requested_solver_artifact_id=pinned,
                    reader_directories=[], coder_calls=0, reader_calls=0)

    @patch.dict(os.environ, IDENTITY)
    def test_dependency_registration_keeps_application_and_matching_preflight(self):
        for pinned in ('', 'demo-app'):
            with self.subTest(pinned=pinned), tempfile.TemporaryDirectory() as temp:
                collection = Path(temp)
                case, library, template, _ = self.prepare(collection)
                application = copy.deepcopy(template)
                app_path = library/'artifacts/demo-app/demoFoam'
                app_path.parent.mkdir()
                app_path.write_bytes(b'application')
                app_path.chmod(0o755)
                application['solver_manifest'].update(artifact_id='demo-app', kind='application',
                    artifact_path='artifacts/demo-app/demoFoam')
                register_solver_result(library, application)
                dependency = copy.deepcopy(template)
                dep_path = library/'artifacts/demo-support/libSupport.so'
                dep_path.parent.mkdir()
                dep_path.write_bytes(b'dependency')
                dependency['solver_manifest'].update(artifact_id='demo-support',
                    artifact_path='artifacts/demo-support/libSupport.so')
                writer = empty_result('ready_for_run', '指定应用的 preflight 已通过')
                runner = empty_result('blocked', '测试停在 runner，未运行求解器')
                backend = Mock()
                backend.invoke.side_effect = [dependency, writer, runner]
                state = self.state(case, library, pinned=pinned)
                state['solver_artifact_id'] = 'demo-app'
                with patch('openfoam_team.workflow.enforce_script_contracts', side_effect=lambda *args: args[5]), patch(
                    'openfoam_team.workflow.enforce_case_conditions_contract', side_effect=lambda case, value: value
                ), patch('openfoam_team.workflow.check_preflight', return_value=[]) as preflight:
                    final = build_workflow(backend, entry_point='coder').invoke(state)
                self.assertEqual([c.args[0] for c in backend.invoke.call_args_list], ['coder','writer','runner'])
                self.assertEqual(final['solver_artifact_id'], 'demo-app')
                preflight.assert_called_once_with(case, 'demo-app', production=True)
                self.assertTrue((library/'registry/solvers/demo-support.json').is_file())
                self.assertEqual(final['requested_solver_artifact_id'], pinned)

    @patch.dict(os.environ, IDENTITY)
    def test_primary_runtime_library_still_selected_without_application(self):
        with tempfile.TemporaryDirectory() as temp:
            case, library, template, _ = self.prepare(Path(temp))
            target = library/'artifacts/demo-new/libDemo.so'
            target.parent.mkdir()
            target.write_bytes(b'runtime-library')
            template['solver_manifest'].update(artifact_id='demo-new',
                artifact_path='artifacts/demo-new/libDemo.so')
            backend = Mock()
            backend.invoke.side_effect = [template, empty_result('blocked', '停在 writer')]
            state = self.state(case, library)
            state['solver_artifact_id'] = ''
            final = build_workflow(backend, entry_point='coder').invoke(state)
            self.assertEqual(final['solver_artifact_id'], 'demo-new')

    @patch.dict(os.environ, IDENTITY)
    def test_review_candidate_registration_preserves_identity_guards(self):
        with tempfile.TemporaryDirectory() as temp:
            case, library, value, before = self.prepare(Path(temp))
            value['status'] = 'need_analysis'
            # Changed binary under an existing ID must still be rejected.
            with self.assertRaises(ArtifactIdentityConflict):
                register_solver_result(library, value)
            self.assertEqual((library/'registry/solvers/demo-v1.json').read_bytes(), before)
            target = library/'artifacts/demo-v2/libDemo.so'
            target.parent.mkdir()
            target.write_bytes(b'candidate')
            value['solver_manifest'].update(artifact_id='demo-v2',
                artifact_path='artifacts/demo-v2/libDemo.so', validation_status='build_verified')
            registered = register_solver_result(library, value)
            record = json.loads((library/registered).read_text())
            self.assertEqual(record['validation_status'], 'build_verified')
            self.assertEqual(value['status'], 'need_analysis')
            self.assertEqual(register_solver_result(library, empty_result('need_analysis', '仅审查问题')), '')

    @patch.dict(os.environ, IDENTITY)
    def test_registry_conflict_retries_then_routes_new_version_to_writer(self):
        with tempfile.TemporaryDirectory() as temp:
            case, library, value, before = self.prepare(Path(temp))
            new_target = library/'artifacts/demo-v2/libDemo.so'
            new_target.parent.mkdir(parents=True)
            new_target.write_bytes(b'\x7fELFnew')
            newer = copy.deepcopy(value)
            newer['solver_manifest'].update(artifact_id='demo-v2', artifact_path='artifacts/demo-v2/libDemo.so')
            roles = []
            def invoke(role, case_dir, prompt):
                roles.append(role)
                if len(roles) == 1:
                    return copy.deepcopy(value)
                if len(roles) == 2:
                    self.assertIn('不得修改或删除旧登记', prompt)
                    self.assertIn('artifacts/<新ID>/', prompt)
                    return copy.deepcopy(newer)
                self.assertEqual(role, 'writer')
                return empty_result('blocked', '测试停在 writer，未启动生产')
            backend = Mock()
            backend.invoke.side_effect = invoke
            final = build_workflow(backend, entry_point='coder').invoke(self.state(case, library))
            self.assertEqual(roles, ['coder', 'coder', 'writer'])
            events = [json.loads(line) for line in (case/'task/events.jsonl').read_text().splitlines()]
            self.assertEqual([(e['from'], e['to']) for e in events], [('coder','coder'), ('coder','writer'), ('writer','human')])
            self.assertNotIn('_coder_registry_repair', events[0])
            self.assertEqual(final['solver_artifact_id'], 'demo-v2')
            self.assertEqual(final['requested_solver_artifact_id'], '')
            self.assertEqual((library/'registry/solvers/demo-v1.json').read_bytes(), before)
            self.assertTrue((library/'registry/solvers/demo-v2.json').is_file())

    @patch.dict(os.environ, IDENTITY)
    def test_pinned_or_unauthorized_conflict_does_not_retry(self):
        for authorized, pinned, phrase in ((True, 'demo-v1', '解除 SOLVER_ARTIFACT_ID'),
                                           (False, '', '当前编译未授权')):
            with self.subTest(pinned=pinned), tempfile.TemporaryDirectory() as temp:
                case, library, value, before = self.prepare(Path(temp))
                backend = Mock()
                backend.invoke.side_effect = lambda *args: copy.deepcopy(value)
                final = build_workflow(backend, entry_point='coder').invoke(self.state(case, library, authorized, pinned))
                self.assertEqual(backend.invoke.call_count, 1)
                self.assertEqual(final['next_agent'], 'human')
                event = json.loads((case/'task/events.jsonl').read_text().splitlines()[-1])
                self.assertIn(phrase, event['next_request'])
                self.assertEqual((library/'registry/solvers/demo-v1.json').read_bytes(), before)

    @patch.dict(os.environ, IDENTITY)
    def test_repeated_conflict_stops_at_budget_with_resume_instructions(self):
        with tempfile.TemporaryDirectory() as temp:
            case, library, value, before = self.prepare(Path(temp))
            backend = Mock()
            backend.invoke.side_effect = lambda *args: copy.deepcopy(value)
            final = build_workflow(backend, entry_point='coder').invoke(self.state(case, library))
            self.assertEqual(backend.invoke.call_count, 3)
            self.assertEqual(final['next_agent'], 'human')
            event = json.loads((case/'task/events.jsonl').read_text().splitlines()[-1])
            self.assertIn('调用预算', event['next_request'])
            self.assertIn('ADJUSTMENT_TARGET_AGENT=coder', event['next_request'])

    @patch.dict(os.environ, IDENTITY)
    def test_new_id_cannot_alias_old_binary_path(self):
        with tempfile.TemporaryDirectory() as temp:
            case, library, value, before = self.prepare(Path(temp))
            with self.assertRaises(ArtifactIdentityConflict):
                register_solver_result(library, value)
            value['solver_manifest']['artifact_id'] = 'demo-v2'
            with self.assertRaisesRegex(ValueError, 'artifacts/<artifact_id>'):
                register_solver_result(library, value)
            self.assertFalse((library/'registry/solvers/demo-v2.json').exists())
            self.assertEqual((library/'registry/solvers/demo-v1.json').read_bytes(), before)


class SolverDossierTests(unittest.TestCase):
    def test_index_navigation_and_preservation(self):
        from openfoam_team.solver_registry import initialize_solver_library
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            initialize_solver_library(root)
            homepage = root / 'docs/README.md'
            models = root / 'docs/models/README.md'
            self.assertIn('(models/README.md)', homepage.read_text())
            self.assertIn('验收状态', models.read_text())
            for path in (homepage, models):
                path.write_text('人工内容')
            initialize_solver_library(root)
            initialize_solver_library(root)
            self.assertTrue(homepage.read_text().startswith('人工内容'))
            self.assertEqual(homepage.read_text().count('(models/README.md)'), 1)
            self.assertEqual(models.read_text(), '人工内容')

    def test_common_prompt_covers_dossier_sections(self):
        from openfoam_team.prompts import COMMON
        spec = Path(__file__).resolve().parents[1] / 'docs/SOLVER_DOSSIER.md'
        sections = [row.split('|')[2] for row in spec.read_text().splitlines()
                    if row.startswith('|') and row.split('|')[1].isdigit()]
        self.assertEqual(len(sections), 14)
        for section in sections:
            self.assertIn(section, COMMON)
        self.assertIn('逐项方程追溯表', COMMON)
