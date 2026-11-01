import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from openfoam_team.solver_evidence import collect_solver_evidence, write_run_evidence
from openfoam_team.grouped_evidence import find_receipt


def sha(data):
    return hashlib.sha256(data).hexdigest()


class GroupedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)
        (self.case / 'log').mkdir()
        self.receipt = self.case / 'task/.runtime/validation/execution.json'
        self.receipt.parent.mkdir(parents=True)
        manifest = self.receipt.with_name('manifest.json')
        manifest.write_text('{}')
        self.data = {'manifest_sha256': sha(manifest.read_bytes()), 'cases': {}}
        for name, log_name in [('dt', 'old'), ('half-dt', 'new')]:
            group = self.receipt.parent / name
            table = group / 'postProcessing/gasMass/0/values.dat'
            table.parent.mkdir(parents=True)
            table.write_text('# Time mass\n0 1\n1e-6 2\n0.02 999\n')
            segment = (b'sigFpe : Enabling floating point exception trapping (FOAM_SIGFPE).\n'
                       b'Time = 1e-6\nExecutionTime = 1 s  ClockTime = 1 s\nEnd\n')
            log = self.case / f'log/{log_name}.log'
            prefix = b'FOAM FATAL ERROR in unrelated earlier run\n'
            log.write_bytes(prefix + segment + b'Floating point exception outside segment\n')
            self.data['cases'][name] = {
                'case_path': str(group.relative_to(self.case)),
                'physical_time_range_s': [0, 1e-6], 'returncode': 0,
                'log': str(log.relative_to(self.case)),
                'log_byte_start': len(prefix), 'log_byte_end': len(prefix) + len(segment),
                'log_segment_sha256': sha(segment),
                'postprocessing': [{'path': str(table.relative_to(self.case)),
                                    'sha256': sha(table.read_bytes())}],
            }
        root_table = self.case / 'postProcessing/gasMass/0/values.dat'
        root_table.parent.mkdir(parents=True)
        root_table.write_text('# Time mass\n0.02 888\n')
        self.save()
        self.run = {'run_id': 'test', 'log_path': 'log/new.log', 'status': 'completed'}

    def save(self):
        self.receipt.write_text(json.dumps(self.data))

    def test_group_sources_intervals_times_and_original_preserved(self):
        output, evidence = write_run_evidence(self.case, self.run)
        original = output.read_bytes()
        second, _ = write_run_evidence(self.case, self.run)
        self.assertNotEqual(output, second)
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual(evidence['schema'], 'openfoam-grouped-solver-evidence/v1')
        self.assertEqual(evidence['fatal_markers'], [])
        self.assertTrue(evidence['postprocessing']['root_case_excluded'])
        self.assertEqual(evidence['coverage']['steps_found'], 2)
        self.assertEqual(evidence['groups']['dt']['log']['path'], 'log/old.log')
        for group in evidence['groups'].values():
            table = group['postprocessing']['datasets'][0]
            self.assertEqual(table['rows_found'], 2)
            self.assertEqual(table['time_last'], 1e-6)
            self.assertEqual(table['column_metrics']['mass']['last'], 2)

    def test_explicit_log_analysis_uses_same_groups(self):
        from openfoam_team.log_analysis import _write_evidence
        (self.case / 'task/evidence').mkdir()
        path = _write_evidence(self.case, self.case / 'log/new.log', 'test',
            target_steps=200, batch_scan_bytes=4*1024*1024,
            total_scan_bytes=8*1024*1024, max_scan_seconds=10)
        evidence = json.loads(path.read_text())
        self.assertEqual(evidence['schema'], 'openfoam-grouped-solver-evidence/v1')
        self.assertEqual(evidence['fatal_markers'], [])
        self.assertTrue(evidence['postprocessing']['root_case_excluded'])

    def test_incomplete_receipt_is_actionable_error(self):
        del self.data['cases']['dt']['log_byte_start']
        self.save()
        with self.assertRaisesRegex(ValueError, 'invalid execution receipt'):
            write_run_evidence(self.case, self.run)

    def test_tampered_log_table_and_manifest_fail_closed(self):
        for field in ['log_segment_sha256', 'postprocessing', 'manifest_sha256']:
            with self.subTest(field=field):
                original = json.loads(json.dumps(self.data))
                if field == 'manifest_sha256':
                    self.data[field] = 'invalid'
                elif field == 'postprocessing':
                    self.data['cases']['dt'][field][0]['sha256'] = 'invalid'
                else:
                    self.data['cases']['dt'][field] = 'invalid'
                self.save()
                with self.assertRaisesRegex(ValueError, 'hash mismatch'):
                    write_run_evidence(self.case, self.run)
                self.data = original
        self.save()

    def test_root_table_cannot_be_used_as_group_evidence(self):
        self.data['cases']['dt']['postprocessing'][0]['path'] = 'postProcessing/gasMass/0/values.dat'
        self.save()
        with self.assertRaisesRegex(ValueError, 'outside group'):
            write_run_evidence(self.case, self.run)

    def test_ambiguous_receipt_requires_explicit_selection(self):
        other = self.case / 'task/.runtime/other/execution.json'
        other.parent.mkdir()
        other.write_bytes(self.receipt.read_bytes())
        with self.assertRaisesRegex(ValueError, 'multiple execution receipts'):
            find_receipt(self.case, 'log/new.log')
        _, evidence = write_run_evidence(self.case, self.run, execution_receipt=self.receipt)
        self.assertEqual(len(evidence['groups']), 2)

    def test_real_fpe_detected_but_trapping_banner_ignored(self):
        log = self.case / 'fpe.log'
        for message, expected in [
            ('Enabling floating point exception trapping (FOAM_SIGFPE).', False),
            ('Enabling floating point exception\ttrapping (FOAM_SIGFPE).', False),
            ('Floating point exception (core dumped)', True),
            ('Enabling floating point exception trapping\nFloating point exception', True),
        ]:
            with self.subTest(message=message):
                log.write_text(message + '\nTime = 1\nExecutionTime = 1 s  ClockTime = 1 s\nEnd\n')
                evidence = collect_solver_evidence(log)
                self.assertEqual('floating_point_exception' in evidence['fatal_markers'], expected)
