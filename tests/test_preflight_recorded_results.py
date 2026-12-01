import unittest
from pathlib import Path
from unittest.mock import patch

from uia_core.common import UiaError, summary
from uia_core.environment_gate import block_run, restore_preflight_results
from uia_core import workflow


class PreflightRecordedResultsTests(unittest.TestCase):
    def test_pass_rate_uses_only_attempts_on_current_version(self):
        run = {'cases': {'current': {'work_status': 'finished', 'result': 'passed', 'version': 'new',
                                      'attempts': [{'executed': True, 'version': 'new'}]},
                         'old': {'work_status': 'finished', 'result': 'passed', 'version': 'new',
                                 'attempts': [{'executed': True, 'version': 'old'}]}}}
        result = summary(run)
        self.assertEqual(result['executed'], 1)
        self.assertEqual(result['pass_rate'], 1.0)

    def test_refresh_reopens_pass_without_execution_on_current_version(self):
        case = {'case_id': 'C', 'stage': 'finished', 'work_status': 'finished', 'result': 'passed',
                'stability': 'stable', 'pass_streak': 1, 'version': 'new', 'registration': {'script': 'test'},
                'fixture_ids': [], 'attempts': [{'executed': True, 'result': 'passed', 'version': 'old'}]}
        config = {'auth': {}}
        run = {'config_path': 'config', 'config': config, 'config_hash': 'h', 'cases': {'C': case},
               'sources': [], 'questions': {}, 'preflight': None}
        with patch.object(workflow, 'run_config', return_value=config), \
             patch.object(workflow, 'execution_config_fingerprint', return_value='h'), \
             patch.object(workflow, 'case_version', return_value='new'):
            workflow.refresh(Path('/private/tmp'), run)
        self.assertIsNone(case['result'])
        self.assertEqual(case['work_status'], 'runnable')
        self.assertEqual(case['invalidation_reason'], 'recorded_pass_version_mismatch')
        self.assertEqual(case['attempts'][0]['result'], 'passed')

    def test_block_preserves_completed_result_and_records_unexecuted_blocker(self):
        case = {'case_id': 'done', 'result': 'passed', 'work_status': 'finished',
                'stage': 'finished', 'attempts': [{'batch_id': 'B', 'result': 'passed', 'version': 'v1'}]}
        pending = {'case_id': 'new', 'work_status': 'pending', 'attempts': []}
        run = {'config': {}, 'cases': {'done': case, 'new': pending}, 'history': []}
        block_run(run, UiaError('preflight timeout'))
        self.assertEqual(case['result'], 'passed')
        self.assertEqual(pending['result'], 'environment_blocked')
        self.assertEqual(run['preflight']['status'], 'blocked')

    def test_restore_only_preflight_overwritten_recorded_attempts(self):
        run = {'config': {'execution': {'stability_passes': 1}}, 'preflight': {'status': 'blocked', 'errors': ['timeout']},
               'history': [], 'cases': {'done': {'result': 'environment_blocked', 'work_status': 'finished',
               'stage': 'finished', 'version': 'new', 'classification': {'reason': 'timeout', 'failure_class': 'environment'},
               'attempts': [{'batch_id': 'B', 'result': 'passed', 'version': 'old'}]},
               'pending': {'result': 'environment_blocked', 'attempts': [], 'classification': {'reason': 'timeout'}}}}
        result = restore_preflight_results(run)
        self.assertEqual(result['restored'], ['done'])
        self.assertEqual(run['cases']['done']['result'], 'passed')
        self.assertEqual(run['cases']['done']['version'], 'old')
        self.assertEqual(run['cases']['pending']['result'], 'environment_blocked')
        self.assertEqual(run['preflight']['status'], 'blocked')
        self.assertEqual(len(run['cases']['done']['attempts']), 1)
