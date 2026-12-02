import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from uia_core import common, reports, runtime, workflow


class IsolatedRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uia-isolated-')
        self.root = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def create_run(self, run_id, sample):
        base = self.root / run_id
        config = {'auth': {}, 'targets': {}, 'network': {'mode': 'direct'},
                  'mutation': {'allowed': False, 'scope': []},
                  'execution': {'batch_size': 10, 'workers': 1, 'stability_passes': 1,
                                'repair_rounds': 2, 'timeout_ms': 30000}}
        common.atomic_write(base / 'run.json', {'runner_layout': 'isolated.v1'})
        workflow.scaffold(base)
        script = base / 'runner/tests/generated/C1.spec.ts'
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("""import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
test('[C1] verifies frozen sample', async ({}, info) => {
  const file = path.join(process.env.UIA_BATCH_FILES_DIR!, 'tests/generated/sample.txt');
  await test.step('assert:A1', async () => expect(fs.readFileSync(file, 'utf8')).toBe('SAMPLE'));
  await info.attach('uia-lifecycle', {body: Buffer.from(JSON.stringify({
    batch_id: process.env.UIA_BATCH_ID, setup_verified: true, cleanup_verified: true
  })), contentType: 'application/json'});
});
""".replace('SAMPLE', sample), encoding='utf-8')
        (script.parent / 'sample.txt').write_text(sample, encoding='utf-8')
        evidence = base / 'evidence/preflight.json'
        common.atomic_write(evidence, {})
        case = {'case_id': 'C1', 'work_status': 'runnable', 'stage': 'execution',
                'original_id': 'C1', 'title': 'Example', 'module': 'Example',
                'priority': 'P1', 'sheet': 'Sheet', 'rows': [1],
                'result': None, 'pass_streak': 0, 'repair_rounds': 0, 'attempts': [],
                'isolated': True, 'fixture_ids': [], 'flow_ids': [], 'daily_spec': True,
                'registration': {'script': 'runner/tests/generated/C1.spec.ts',
                                 'fixture': {'hooks': 'fixtures/case-spec.mjs', 'mutates': False},
                                 'dependencies': ['tests/generated/sample.txt']}}
        manifest = {'run_id': run_id, 'created_at': common.now(), 'runner_layout': 'isolated.v1', 'pipeline': 'case-spec.v1',
                    'config': config, 'config_hash': 'config', 'config_path': str(base / 'private.local.json'),
                    'preflight': {'status': 'passed', 'config_hash': 'config', 'evidence': 'evidence/preflight.json',
                                  'sha256': common.file_hash(evidence), 'auth_sha256': None},
                    'cases': {'C1': case}, 'batches': [], 'active_batch': None, 'questions': {},
                    'history': [], 'exploration': [], 'sources': [], 'delivery': {}, 'contaminated_fixtures': {}}
        return base, manifest

    def test_private_scripts_frozen_execution_and_repeat(self):
        first, run = self.create_run('first', 'first sample')
        second, other = self.create_run('second', 'second sample')
        self.assertFalse((first / 'runner/results/manual/case-results.json').exists())
        first_script = first / 'runner/tests/generated/C1.spec.ts'
        second_script = second / 'runner/tests/generated/C1.spec.ts'
        self.assertNotEqual(common.file_hash(first_script), common.file_hash(second_script))
        before = workflow.code_files(second, other['cases']['C1']['registration'])
        (first / 'runner/tests/generated/sample.txt').write_text('changed', encoding='utf-8')
        self.assertEqual(before, workflow.code_files(second, other['cases']['C1']['registration']))
        (first / 'runner/tests/generated/sample.txt').write_text('first sample', encoding='utf-8')

        def version(base, _manifest, case):
            return common.digest(workflow.code_files(base, case['registration']))

        with patch.object(runtime, 'refresh'), patch.object(runtime, 'case_errors', return_value=([], [])), \
             patch.object(runtime, 'case_version', side_effect=version), \
             patch.object(workflow, 'absorb_locators', return_value=None), \
             patch('uia_core.remote_checks.hold_path', return_value=self.root / 'no-hold'), \
             patch('uia_core.remote_checks.collect'):
            for index in range(2):
                run['cases']['C1']['work_status'] = 'runnable'
                batch = runtime.begin_batch(first, run, ['C1'])
                frozen = first / batch['directory'] / 'snapshot/files/tests/generated/C1.spec.ts'
                original = first_script.read_text(encoding='utf-8')
                if index == 0:
                    frozen.write_text('tampered', encoding='utf-8')
                    with self.assertRaisesRegex(common.UiaError, 'changed before execution'):
                        runtime.execute_process(first, batch, run['config'])
                    frozen.write_text(original, encoding='utf-8')
                    first_script.write_text("throw new Error('mutable working script ran');", encoding='utf-8')
                code = runtime.execute_process(first, batch, run['config'])
                if index == 0:
                    first_script.write_text(original, encoding='utf-8')
                self.assertEqual(code, 0, (first / batch['directory'] / 'process.log').read_text())
                result = runtime.consume_batch(first, run, code)
                self.assertEqual(result['results']['C1'], 'passed')
                common.save(first / 'run.json', run)
                self.assertFalse((first / batch['directory'] / 'snapshot/files').exists())
                self.assertTrue((first / batch['directory'] / 'snapshot/versions.json').is_file())
            self.assertEqual(run['cases']['C1']['attempts'][0]['version'], run['cases']['C1']['attempts'][1]['version'])
            self.assertEqual(before, workflow.code_files(second, other['cases']['C1']['registration']))
            second_batch = runtime.begin_batch(second, other, ['C1'])
            second_code = runtime.execute_process(second, second_batch, other['config'])
            self.assertEqual(second_code, 0, (second / second_batch['directory'] / 'process.log').read_text())
            self.assertEqual(runtime.consume_batch(second, other, second_code)['results']['C1'], 'passed')
            common.save(second / 'run.json', other)
            self.assertNotEqual(run['cases']['C1']['attempts'][0]['version'], other['cases']['C1']['attempts'][0]['version'])
            context = reports.proof_batch_context(first, run, 'C1', run['cases']['C1']['attempts'][-1])
            self.assertEqual(context['script_sha256'], common.file_hash(first_script))
            other_script = first / 'runner/tests/generated/other-request.spec.ts'
            other_script.write_text('UNRELATED SCRIPT', encoding='utf-8')
            (other_script.parent / 'other-request.txt').write_text('UNRELATED SAMPLE', encoding='utf-8')
            reports.make_report(first, run)
            with zipfile.ZipFile(first / 'reports/scripts.zip') as archive:
                names = set(archive.namelist())
                self.assertIn('runner/tests/generated/C1.spec.ts', names)
                self.assertIn('runner/tests/generated/sample.txt', names)
                self.assertNotIn('runner/tests/generated/other-request.spec.ts', names)
                self.assertNotIn('runner/tests/generated/other-request.txt', names)
            run['cases']['C1']['registration']['dependencies'].append('tests/generated/missing.txt')
            delivery = reports.make_report(first, run)
            self.assertFalse(delivery['delivery_complete'])
            self.assertIn('C1', delivery['artifacts']['scripts_warnings'][0])
            self.assertIn('脚本包不能完整复跑', (first / 'reports/index.html').read_text())

    def test_legacy_link_is_left_untouched(self):
        base = self.root / 'legacy'
        common.atomic_write(base / 'run.json', {'pipeline': 'case-spec.v1'})
        workflow.scaffold(base)
        self.assertTrue((base / 'runner').is_symlink())
        workflow.scaffold(base)

    def test_shared_updates_sync_without_overwriting_local_edits(self):
        project = self.root / 'project'
        shared = project / 'assets/playwright-runner/support/helper.mjs'
        shared.parent.mkdir(parents=True)
        shared.write_text('v1', encoding='utf-8')
        base = project / 'runs/R'
        common.atomic_write(base / 'run.json', {'runner_layout': 'isolated.v1'})
        with patch.object(workflow, 'ROOT', project):
            workflow.scaffold(base)
            local = base / 'runner/support/helper.mjs'
            self.assertEqual(local.read_text(), 'v1')
            shared.write_text('v2', encoding='utf-8')
            workflow.scaffold(base)
            self.assertEqual(local.read_text(), 'v2')
            local.write_text('local change', encoding='utf-8')
            shared.write_text('v3', encoding='utf-8')
            workflow.scaffold(base)
            self.assertEqual(local.read_text(), 'local change')

    def test_business_failure_rerun_uses_recorded_hash_after_temporary_files_removed(self):
        base, run = self.create_run('failed', 'sample')
        case = run['cases']['C1']
        script = base / case['registration']['script']
        spec = {'case_id': 'C1', 'assertions': []}
        common.atomic_write(base / 'cases/C1/case-spec.yaml', spec, as_yaml=True)
        case.update(result='business_failure', work_status='finished', case_spec='cases/C1/case-spec.yaml',
                    attempts=[{'batch_id': 'B', 'result': 'business_failure', 'executed': True, 'cleanup_verified': True}])
        snap = base / 'batches/B/snapshot'
        common.atomic_write(snap / 'cases.json', {'C1': {'spec': spec}})
        from uia_core.metrics import assertion_signature
        common.atomic_write(snap / 'versions.json', {'files': {'tests/generated/C1.spec.ts': common.file_hash(script)},
                            'assertion_signatures': {'C1': common.digest(assertion_signature(script))}})
        run['batches'] = [{'id': 'B', 'directory': 'batches/B', 'isolated_execution': True,
                           'cases_snapshot_sha256': common.file_hash(snap / 'cases.json'),
                           'versions_snapshot_sha256': common.file_hash(snap / 'versions.json')}]
        runtime.require_rerunnable(run, case, base)
        script.write_text(script.read_text() + '\n// changed', encoding='utf-8')
        with self.assertRaisesRegex(common.UiaError, 'unchanged spec'):
            runtime.require_rerunnable(run, case, base)


if __name__ == '__main__':
    unittest.main()
