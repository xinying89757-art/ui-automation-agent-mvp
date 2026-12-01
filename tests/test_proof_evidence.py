import unittest
import tempfile
from pathlib import Path

from uia_core.assertion_evidence import proof_evidence, reconcile
from uia_core.common import UiaError, atomic_write, file_hash
from uia_core.proof_video import publish
from uia_core.reports import proof_batch_context


class ProofEvidenceTests(unittest.TestCase):
    def test_missing_and_wrong_sources_and_values_are_reported(self):
        assertion = {'id': 'A1', 'excel': '保存后链接状态保持', 'checks': [{'op': 'visible'}],
                     'proof': [{'id': 'address', 'label': '原地址回填', 'source': '重开链接面板'},
                               {'id': 'nofollow', 'label': 'nofollow 勾选', 'source': '重开链接面板', 'equals': False}]}
        cases = [
            ([], ['未记录', '未记录']),
            ([{'id': 'address', 'source': '空面板', 'value': 'https://example.test'},
              {'id': 'nofollow', 'source': '重开链接面板', 'value': True}], ['来源不符', '观察值不符']),
            ([{'id': 'address', 'source': '重开链接面板', 'value': 'https://example.test'},
              {'id': 'nofollow', 'source': '重开链接面板', 'value': False}], ['已记录', '已记录']),
        ]
        for values, expected in cases:
            with self.subTest(values=values):
                row = {'id': 'A1', 'passed': True, 'observations': [False], 'proof_observations': values}
                details, problems = reconcile({'spec': {'assertions': [assertion]}}, [row], [], '', {})
                self.assertEqual([item['status'] for item in details[0]['proof']], expected)
                self.assertEqual(details[0]['status'], 'passed')
                self.assertEqual(problems, [])

    def test_unrelated_import_toast_does_not_satisfy_declared_evidence(self):
        assertion = {'proof': [{'id': 'toast.md', 'label': 'md 导入提示',
                                'source': 'md 导入后提示', 'equals': '导入成功'}]}
        rows = [{'proof_observations': [{'id': 'toast.md', 'source': 'md 导入后提示', 'value': '保存成功'}]}]
        self.assertEqual(proof_evidence(assertion, rows, {})[0]['status'], '观察值不符')
        rows[0]['proof_observations'][0]['value'] = '导入成功'
        self.assertEqual(proof_evidence(assertion, rows, {})[0]['status'], '已记录')

    def test_duplicate_evidence_does_not_count_as_complete(self):
        assertion = {'proof': [{'id': 'link', 'label': '地址', 'source': '链接面板'}]}
        entry = {'id': 'link', 'source': '链接面板', 'value': 'https://example.test'}
        self.assertEqual(proof_evidence(assertion, [{'proof_observations': [entry, entry]}], {})[0]['status'], '重复')

    def test_published_video_is_bound_to_batch_assertion_and_inspected_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            candidate = base / 'proof-video-quarantine/B/C-A1.webm'
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b'example video bytes')
            sha = file_hash(candidate)
            atomic_write(candidate.with_suffix('.json'), {'batch_id': 'B', 'case_id': 'C', 'assertion_id': 'A1', 'clip_id': '',
                         'sha256': sha, 'file': 'proof-video-quarantine/B/C-A1.webm'})
            attempt = {'batch_id': 'B', 'assertion_evidence': [{'id': 'A1'}]}
            manifest = {'cases': {'C': {'attempts': [attempt]}}}
            with self.assertRaises(UiaError):
                publish(base, manifest, 'C', 'B', 'A1', '0' * 64)
            published = publish(base, manifest, 'C', 'B', 'A1', sha)
            publish(base, manifest, 'C', 'B', 'A1', sha)
            self.assertEqual(len(attempt['proof_videos']), 1)
            self.assertEqual(file_hash(base / published['path']), sha)
            candidate.write_bytes(b'changed')
            with self.assertRaises(UiaError):
                publish(base, manifest, 'C', 'B', 'A1', sha)

    def test_batch_context_uses_only_matching_frozen_spec_and_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            batch = base / 'batches/B'
            files = batch / 'snapshot/files'
            (files / 'tests').mkdir(parents=True)
            (files / 'tests/spec.ts').write_text('script')
            (files / 'tests/sample.md').write_text('sample')
            atomic_write(batch / 'config.json', {'environment': {'id': 'production'}})
            cases = batch / 'snapshot/cases.json'
            atomic_write(cases, {'C': {'spec': {'file_dependencies': ['tests/sample.md']}}})
            atomic_write(batch / 'snapshot/versions.json', {'versions': {'C': 'v1'}, 'files': {
                'tests/spec.ts': file_hash(files / 'tests/spec.ts'), 'tests/sample.md': file_hash(files / 'tests/sample.md')}})
            manifest = {'batches': [{'id': 'B', 'directory': 'batches/B', 'cases_snapshot_sha256': file_hash(cases)}]}
            attempt = {'batch_id': 'B', 'version': 'v1', 'script': 'runner/tests/spec.ts'}
            result = proof_batch_context(base, manifest, 'C', attempt)
            self.assertEqual(result['environment'], 'production')
            self.assertEqual(result['file_dependencies'][0]['sha256'], file_hash(files / 'tests/sample.md'))
            (files / 'tests/sample.md').write_text('tampered')
            self.assertIsNone(proof_batch_context(base, manifest, 'C', attempt)['file_dependencies'][0]['sha256'])
            cases.write_text('{}')
            self.assertEqual(proof_batch_context(base, manifest, 'C', attempt)['file_dependencies'], [])


if __name__ == '__main__':
    unittest.main()
