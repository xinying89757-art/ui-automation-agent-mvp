import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from uia_core.runtime import repair

class ReclassifiedRepairTest(unittest.TestCase):
    def test_evidence_backed_automation_reclassification_allows_repair_preserving_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'proof.json').write_text('{}')
            attempt = {'result': 'save_not_persisted', 'cleanup_verified': True, 'batch_id': 'B'}
            case = {'attempts': [attempt], 'result': 'automation_failure', 'classification': {'evidence': 'proof.json'}, 'repair_rounds': 0}
            run = {'cases': {'C': case}, 'config': {'execution': {'repair_rounds': 2}}, 'history': [], 'batches': []}
            self.assertEqual(repair(base, run, 'C', 'proof.json')['repair_round'], 1)
            self.assertEqual(attempt['result'], 'save_not_persisted')

    def test_unclassified_save_failure_cannot_be_repaired_as_automation(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'proof.json').write_text('{}')
            case = {'attempts': [{'result': 'save_not_persisted', 'cleanup_verified': True}], 'result': 'save_not_persisted', 'repair_rounds': 0}
            run = {'cases': {'C': case}, 'config': {'execution': {'repair_rounds': 2}}, 'history': []}
            with self.assertRaises(Exception): repair(base, run, 'C', 'proof.json')

if __name__ == '__main__': unittest.main()

class RepairCycleTest(unittest.TestCase):
    def test_new_cycle_requires_new_evidence_and_preserves_history(self):
        import json
        from uia_core.common import UiaError
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'observation.json').write_text('{}')
            diagnosis = {'case_id': 'C', 'batch_id': 'B', 'observation': 'toolbar absent',
                         'change': 'wait for editor', 'evidence': ['observation.json']}
            (base / 'diagnosis.json').write_text(json.dumps(diagnosis))
            attempt = {'result':'automation_failure', 'cleanup_verified':True, 'batch_id':'B'}
            case = {'case_id':'C', 'attempts':[attempt], 'result':'automation_failure',
                    'repair_rounds':2, 'fixture_ids':[]}
            run = {'cases':{'C':case}, 'config':{'execution':{'repair_rounds':2}},
                   'history':[], 'batches':[], 'contaminated_fixtures':{}}
            with self.assertRaises(UiaError):
                repair(base, run, 'C', 'diagnosis.json')
            self.assertEqual(repair(base, run, 'C', 'diagnosis.json', new_cycle=True)['repair_round'], 1)
            self.assertEqual(case['repair_cycles'][0]['rounds'], 2)
            self.assertEqual(case['repair_cycles'][1]['rounds'], 1)
            case['result'] = 'automation_failure'
            with self.assertRaises(UiaError):
                repair(base, run, 'C', 'diagnosis.json', new_cycle=True)
            self.assertEqual(case['repair_rounds'], 1)
            case['result'] = 'business_failure'
            attempt['result'] = 'business_failure'
            with self.assertRaises(UiaError):
                repair(base, run, 'C', 'diagnosis.json', new_cycle=True)


    def test_cycle_checks_diagnosis_and_fixture_recovery(self):
        import json
        from uia_core.common import UiaError
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'proof.json').write_text('{}')
            evidence = {'case_id':'C', 'batch_id':'B', 'observation':'new',
                        'change':'fix', 'evidence':['proof.json']}
            (base / 'diagnosis.json').write_text(json.dumps(evidence))
            case = {'case_id':'C', 'attempts':[{'result':'automation_failure',
                    'cleanup_verified':False, 'setup_started':True, 'batch_id':'B'}],
                    'result':'automation_failure', 'repair_rounds':2, 'fixture_ids':['F']}
            independent = {'case_id':'D', 'work_status':'runnable'}
            run = {'cases':{'C':case,'D':independent}, 'history':[], 'batches':[],
                   'contaminated_fixtures':{'F':{}}, 'config':{'execution':{'repair_rounds':2}}}
            with self.assertRaises(UiaError):
                repair(base, run, 'C', 'diagnosis.json', new_cycle=True)
            self.assertEqual(independent['work_status'], 'runnable')
            case['attempts'][0]['cleanup_verified'] = True
            run['contaminated_fixtures'] = {}
            evidence.pop('observation')
            (base / 'diagnosis.json').write_text(json.dumps(evidence))
            with self.assertRaises(UiaError):
                repair(base, run, 'C', 'diagnosis.json', new_cycle=True)
            self.assertEqual(case['repair_rounds'], 2)
