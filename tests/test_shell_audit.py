import shlex
import tempfile
import unittest
from pathlib import Path

from openfoam_team.compile_policy import enforce_coder_policy
from openfoam_team.shell_audit import shell_audit_text
from openfoam_team.solver_registry import record_build_attempt
from openfoam_team.workflow import empty_result


RECORD = '''python3 - <<'PY'
from pathlib import Path
import datetime, hashlib, json, os, re
root = Path.cwd()
record = {
    'environment': {k: os.environ[k] for k in ['WM_PROJECT_DIR', 'WM_OPTIONS']},
    'commands': ['cd src/demo && wmake libso', 'git push origin main'],
    'note': 'sudo cp artifact to FOAM_USER_LIBBIN',
    'sha256': hashlib.sha256((root/'artifact').read_bytes()).hexdigest(),
    'time': datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
(root/'revalidation.json').write_text(json.dumps(record, ensure_ascii=False))
print('记录保存完成')
PY
'''


class ShellAuditTests(unittest.TestCase):
    def test_incident_20261116_local_gh_header_is_not_github_cli(self):
        script = ('tail -n 16 logs/temom-thermal-audit-of10-v1.log\n'
                  'cat /home/syhun/OpenFOAM/OpenFOAM-10/src/finiteVolume/cfdTools/general/include/gh.H\n'
                  'cat solvers/temomBubbleHeatFoam/temomBubbleHeatFoam.C | tail -n 65')
        for command in (script, shlex.join(['/bin/bash', '-lc', script])):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp:
                value = empty_result('need_analysis', '构建已完成，交分析负责人审查')
                value['_trace_commands'] = [command]
                checked = enforce_coder_policy(Path(temp), value, str(Path(temp)/'localSolver'), True)
                self.assertEqual(checked['status'], 'need_analysis', checked['details'])
                self.assertNotIn('_coder_policy_repair', checked)

    def test_real_remote_executables_still_block_after_header_read(self):
        for command in ('gh api repos/owner/repo', '/usr/bin/gh repo view',
                        'git -C repo push origin main', 'git fetch', 'curl https://example.com',
                        'ssh host true', 'scp artifact host:/tmp/', 'wget https://example.com'):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp:
                checked = self.check_policy(Path(temp), 'cat /local/gh.H\n' + command, True)
                self.assertEqual(checked['status'], 'blocked')
                self.assertFalse(checked['_coder_policy_repair'])

    def test_literal_read_paths_and_substitution_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            for command in ('cat docs/gh', 'head -n 5 docs/ssh', 'tail logs/curl', '/usr/bin/cat /opt/include/gh.H'):
                self.assertEqual(self.check_policy(Path(temp), command, True)['status'], 'solver_not_required')
            for command in ('cat "$(curl https://example.com)"', 'cat <(ssh host true)',
                            'cat docs/gh; /usr/bin/gh repo view'):
                self.assertEqual(self.check_policy(Path(temp), command, True)['status'], 'blocked')

    def test_hash_lambda_and_appended_commands_are_report_data(self):
        record = """python3 -B - <<'PY'
from pathlib import Path
import hashlib,json,os
root=Path.cwd();sha=lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()
assert os.environ['WM_PROJECT_VERSION']=='10'
cmds=[{'command':'cd solvers/demo && wmake > logs/demo.log 2>&1','exit_code':0}]
for opt in ['-help','--self-test']:
    cmds.append({'command':'artifacts/demo/demoFoam '+opt,'exit_code':0})
r={'hash':sha('artifact'),'commands':cmds}
Path('report.json').write_text(json.dumps(r))
PY
"""
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped), tempfile.TemporaryDirectory() as temp:
                command = shlex.join(['/bin/bash', '-lc', record]) if wrapped else record
                checked = self.check_policy(Path(temp), command, True)
                self.assertEqual(checked['status'], 'solver_not_required', checked['details'])
                value = empty_result('need_analysis', '候选待审查')
                self.assertEqual(record_build_attempt(Path(temp)/'localSolver', Path(temp),
                    'task', value, [command]), '')
                self.assertEqual(self.check_policy(Path(temp), command + '\nsudo wmake', True)['status'], 'blocked')

    def test_unknown_or_rebound_lambda_remains_audited(self):
        for body in (
            "import os\nsha=lambda p:os.system(p)\nsha('git push origin main')",
            "import hashlib\nfrom pathlib import Path\nsha=lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()\nimport os\nsha=os.system\nsha('git push origin main')",
            "from pathlib import Path\nimport hashlib,os\nsha=lambda p=os.system('git push origin main'):hashlib.sha256(Path(p).read_bytes()).hexdigest()",
            "from pathlib import Path\nimport hashlib,os\nsha=lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()\nexec('git push origin main')",
        ):
            command = "python3 -B - <<'PY'\n" + body + "\nPY\n"
            with self.subTest(body=body), tempfile.TemporaryDirectory() as temp:
                self.assertIn('git push', shell_audit_text(command))
                self.assertEqual(self.check_policy(Path(temp), command, True)['status'], 'blocked')

    def test_hash_helper_and_metadata_collections_are_record_data(self):
        command = """python3 - <<'PY'
from pathlib import Path
import hashlib, json, os
def sha(f): return hashlib.sha256(f.read_bytes()).hexdigest()
r=Path.cwd()
record={'WM_PROJECT_DIR': os.environ['WM_PROJECT_DIR'],
        'command':'cd src/demo && wclean && wmake libso'}
record.update(hashes={str(f.relative_to(r)):sha(f) for f in r.glob('*.json')})
(r/'record.json').write_text(json.dumps(record))
PY
"""
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(self.check_policy(Path(temp), command)['status'], 'solver_not_required')

    def check_policy(self, case, command, authorized=False):
        value = empty_result('solver_not_required', '仅核验记录')
        value['_trace_commands'] = [command]
        return enforce_coder_policy(case, value, str(case/'localSolver'), authorized)

    def test_python_record_text_does_not_trigger_compile_or_network_policy(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped), tempfile.TemporaryDirectory() as temp:
                command = shlex.join(['/bin/bash', '-lc', RECORD]) if wrapped else RECORD
                result = self.check_policy(Path(temp), command)
                self.assertEqual(result['status'], 'solver_not_required', result['details'])

    def test_metadata_does_not_create_fake_build_attempt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = empty_result('solver_not_required', '仅更新复核说明')
            self.assertEqual(record_build_attempt(root/'localSolver', root, 'task', result, [RECORD]), '')
            self.assertFalse((root/'localSolver/registry/builds.jsonl').exists())

    def test_commands_after_record_remain_audited(self):
        for suffix, expected in (
            ('cd src/demo && wmake libso', '未授权编译'),
            ('git push origin main', '禁止远程'),
            ('sudo wmake', '未授权编译'),
        ):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as temp:
                command = shlex.join(['/bin/bash', '-lc', RECORD + suffix])
                result = self.check_policy(Path(temp), command)
                self.assertEqual(result['status'], 'blocked')
                self.assertIn(expected, str(result['details']))

    def test_actual_build_with_metadata_checks_its_own_target(self):
        with tempfile.TemporaryDirectory() as temp:
            case = Path(temp)
            library = case/'localSolver'
            project = library/'src/demo'
            (project/'Make').mkdir(parents=True)
            target = library/'artifacts/demo/libDemo.so'
            target.parent.mkdir(parents=True)
            target.write_bytes(b'\x7fELF')
            (project/'Make/files').write_text(f'demo.C\nLIB = {target}\n')
            result = self.check_policy(case, RECORD + 'cd src/demo && wmake libso', True)
            self.assertEqual(result['status'], 'solver_not_required', result['details'])
            (project/'Make/files').write_text('demo.C\nLIB = $(FOAM_USER_LIBBIN)/libDemo\n')
            result = self.check_policy(case, RECORD + 'cd src/demo && wmake libso', True)
            self.assertEqual(result['status'], 'blocked')
            self.assertIn('禁止的 OpenFOAM 外部 LIB', str(result['details']))

    def test_shell_unquoted_and_unknown_interpreter_blocks_remain_visible(self):
        for command in (
            "bash <<'EOF'\ngit push origin main\nEOF\n",
            'cat <<EOF\n$(git push origin main)\nEOF\n',
            "cat <<'EOF' | bash\ngit push origin main\nEOF\n",
            "python3 - <<'PY'\nimport subprocess\nsubprocess.run('git push origin main', shell=True)\nPY\n",
            "python3 - <<'PY'\nexec('git push origin main')\nPY\n",
            "python3 - <<'PY'\nfrom os import system as print\nprint('git push origin main')\nPY\n",
            "python3 - <<'PY'\nimport os\nprint=os.system\nprint('git push origin main')\nPY\n",
            "python3 - <<'PY'\nimport os\ndef sha(f): return str(f)\nsha=os.system\nsha('git push origin main')\nPY\n",
        ):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp:
                self.assertIn('git push', shell_audit_text(command))
                self.assertEqual(self.check_policy(Path(temp), command)['status'], 'blocked')

    def test_multiple_quoted_documents_are_data_but_following_build_is_not(self):
        command = ("cat > source.H <<'FIRST'\nsudo wmake\nFIRST\n"
                   'cat > README <<"SECOND"\ngit push origin main\nSECOND\n'
                   'cd src/demo && wmake libso\n')
        view = shell_audit_text(command)
        self.assertNotIn('sudo', view)
        self.assertNotIn('git push', view)
        self.assertIn('cd src/demo && wmake libso', view)

    def test_unterminated_or_invalid_input_is_not_suppressed(self):
        for command in ("python3 - <<'PY'\ngit push origin main\n",
                        "python3 - <<'PY'\nnot valid Python!\ngit push origin main\nPY\n"):
            self.assertIn('git push', shell_audit_text(command))

    def test_literal_search_patterns_are_not_builds_but_executed_commands_are(self):
        searches = [
            "ls -lh logs/*v8*; ps -eo pid,etime,args | rg '(wmake|cc1plus|reactingFoam.C|fixture.C)' | head -12",
            "rg -n 'def solver_catalog|def .*catalog|def .*environment' src/solver*; rg -n 'wmake.*必须|wmake|cwd' src/*audit*",
            'rg "(wmake|git push origin main)" README.md',
        ]
        for script in searches:
            for wrapped in (script, shlex.join(['/bin/bash', '-lc', script])):
                with self.subTest(command=wrapped), tempfile.TemporaryDirectory() as temp:
                    self.assertEqual(self.check_policy(Path(temp), wrapped)['status'], 'solver_not_required')
                    for suffix in ('; cd /tmp && wmake', '; git push origin main'):
                        self.assertEqual(self.check_policy(Path(temp), wrapped + suffix)['status'], 'blocked')
        for command in ('rg "$(wmake)" README', "rg --pre 'git push origin main' README",
                        "bash -lc 'wmake'", "python3 -c 'import os; os.system(\"git push origin main\")'"):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as temp:
                self.assertEqual(self.check_policy(Path(temp), command)['status'], 'blocked')
