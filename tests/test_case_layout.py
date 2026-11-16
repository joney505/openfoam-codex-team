import tempfile,unittest
from pathlib import Path
from openfoam_team.case_layout import organize,log_path

class CaseLayoutTests(unittest.TestCase):
    def test_migration_is_lossless_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            c=Path(d);(c/'log.solver').write_bytes(b'actual solver output')
            (c/'.mpi').mkdir();(c/'.mpi/session').write_bytes(b'scratch')
            planned=organize(c);self.assertFalse(planned['applied']);self.assertTrue((c/'log.solver').exists())
            organize(c,True)
            self.assertEqual((c/'log/solver/log.solver').read_bytes(),b'actual solver output')
            self.assertEqual((c/'temp/legacy/.mpi/session').read_bytes(),b'scratch')
            self.assertEqual(organize(c,True)['moves'],[])
            self.assertTrue((c/'log/layout-migration.json').is_file())
    def test_conflict_refuses_before_moving_any_file(self):
        with tempfile.TemporaryDirectory() as d:
            c=Path(d);(c/'logs').mkdir();(c/'logs/log.solver').write_text('a');(c/'log.solver').write_text('b')
            with self.assertRaises(FileExistsError):organize(c,True)
            self.assertEqual((c/'log.solver').read_text(),'b')
            self.assertEqual((c/'logs/log.solver').read_text(),'a')
    def test_prune_only_redundant_auxiliary_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            c=Path(d)
            for name in ('log.parse.a','log.parse.b'): (c/name).write_text('same dictionary output')
            for name in ('log.parse.fail1','log.parse.fail2'): (c/name).write_text('Fatal error: same failure')
            for name in ('log.solver.one','log.solver.two'): (c/name).write_text('same native output')
            for name in ('log.tool.a','log.tool.b'): (c/name).write_text('OpenFOAM: native tool output')
            result=organize(c,True,True)
            self.assertEqual(len(result['removed_duplicates']),1)
            self.assertEqual(len(list((c/'log/solver').iterdir())),2)
            self.assertTrue((c/'log/validation/log.parse.fail2').exists())
            self.assertTrue((c/'log/workflow/log.tool.b').exists())
            self.assertTrue((c/result['removed_duplicates'][0]['retained']).exists())
    def test_writer_uses_case_local_categories_and_temp(self):
        with tempfile.TemporaryDirectory() as d:
            c=Path(d)
            self.assertEqual(log_path(c,'log.checkMesh'),c/'log/mesh/log.checkMesh')
            self.assertTrue((c/'temp').is_dir())
            with self.assertRaises(ValueError):log_path(c,'../outside.log')

    def test_analyzer_finds_categorized_native_log(self):
        from openfoam_team.solver_evidence import find_solver_log
        with tempfile.TemporaryDirectory() as d:
            c=Path(d);p=log_path(c,'log.solver')
            p.write_text('Time = 0.1\nExecutionTime = 0.2 s\n')
            self.assertEqual(find_solver_log(c),p)
