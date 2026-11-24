import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from openfoam_team.agent_status import human_status, write_agent_status
from openfoam_team.run_store import RunStore
from openfoam_team.storage import initialize_case


class FastStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name) / 'case'
        self.case.mkdir()
        initialize_case(self.case, [])
        write_agent_status(self.case, task_id='test', phase='waiting_for_agent', current_agent='writer')

    def test_cli_status_does_not_import_workflow_or_model_dependencies(self):
        code = '''
import sys
from openfoam_team.cli import main
main(['agent-status', '--case', sys.argv[1]])
assert not any(x in sys.modules for x in (
    'openfoam_team.workflow', 'openfoam_team.submission', 'langchain_core', 'langgraph'))
'''
        subprocess.run([sys.executable, '-c', code, str(self.case)],
                       check=True, capture_output=True, text=True, timeout=5)

    def test_query_does_not_initialize_database_or_recover_jobs(self):
        database = self.case / 'task/runs.sqlite3'
        self.assertFalse(database.exists())
        job = self.case / 'task/.runtime/submission-stale.json'
        job.write_text(json.dumps({'task_id': 'stale', 'created_at': 'now',
                                  'status': 'running', 'worker_pid': 99999999}))
        before = job.read_bytes()
        human_status(self.case)
        self.assertFalse(database.exists())
        self.assertEqual(job.read_bytes(), before)

    def test_database_write_lock_does_not_block_status_for_30_seconds(self):
        RunStore(self.case)
        database = self.case / 'task/runs.sqlite3'
        with contextlib.closing(sqlite3.connect(database)) as writer:
            writer.execute('PRAGMA journal_mode=DELETE')
            writer.execute('BEGIN EXCLUSIVE')
            try:
                started = time.monotonic()
                display = human_status(self.case)
                self.assertLess(time.monotonic() - started, 2)
                self.assertIn('无法读取计算状态数据库', display)
                self.assertIn('当前 Agent：writer', display)
            finally:
                writer.rollback()

    def test_shell_queries_once_without_codex_or_submission_contract_check(self):
        root = Path(__file__).resolve().parents[1]
        commands = Path(self.temp.name) / 'bin'
        commands.mkdir()
        stub = commands / 'openfoam-team'
        calls = Path(self.temp.name) / 'calls'
        stub.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$STATUS_CALLS"\necho ready\n')
        stub.chmod(0o755)
        config = Path(self.temp.name) / 'workflow.conf'
        config.write_text(f'CASE_DIR="{self.case}"\nOPENFOAM_BASHRC=/missing\nRUN_SCRIPT=different.sh\n')
        env = dict(os.environ, WORKFLOW_CONFIG=str(config),
                   PATH=f'{commands}:/usr/bin:/bin', STATUS_CALLS=str(calls))
        result = subprocess.run(['bash', str(root/'workflow_scripts/agent_status.sh')],
                                env=env, check=True, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.stdout.strip(), 'ready')
        self.assertEqual(calls.read_text().splitlines(), [f'agent-status --case {self.case}'])

    def test_run_progress_uses_registered_logs_and_keeps_solver_timing_in_reconstruct(self):
        from openfoam_team.run_progress import run_progress

        database = self.case / 'task/runs.sqlite3'
        self.assertIn('暂无已登记的计算', run_progress(self.case))
        self.assertFalse(database.exists())
        store = RunStore(self.case)
        previous = store.create('previous', '', 'bash run_case.sh', 120, 3, 0, None)
        store.update(
            previous['run_id'], status='completed', exit_code=0,
            started_at='2026-11-23T10:00:00+08:00', ended_at='2026-11-23T10:00:15+08:00',
        )
        run = store.create('current', '', 'bash run_case.sh', 120, 3, 0, None)
        self.assertIn('日志尚不可用', run_progress(self.case))
        store.update(run['run_id'], status='running')
        path = self.case / run['log_path']
        path.write_text(
            'OPENFOAM_TEAM_STAGE stage=mesh status=start\n'
            'Time = 0s\n'
            'OPENFOAM_TEAM_STAGE stage=solve status=start\n'
            'Time = 25s\n'
            'ExecutionTime = 12.4 s  ClockTime = 13 s\n'
            'Time = 26s\n'
            'OPENFOAM_TEAM_STAGE stage=solve status=completed\n'
            'OPENFOAM_TEAM_STAGE stage=reconstruct status=start\n'
            'Time = 0s\n'
            'partial output'
        )
        display = run_progress(self.case, tail_lines=1)
        self.assertIn(run['run_id'], display)
        self.assertIn('并行重构 · 进行中', display)
        self.assertIn('（Time）：26s', display)
        self.assertIn('墙钟 13 s，CPU 12.4 s（记录于 Time = 25s）', display)
        self.assertIn('最近 1 行原始日志\nTime = 0s', display)
        self.assertNotIn('partial output', display)
        past = run_progress(self.case, previous['run_id'], tail_lines=0)
        self.assertIn('工作流运行耗时：15 s', past)
        self.assertIn('退出码：0', past)
