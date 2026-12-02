import unittest
import tempfile
from pathlib import Path

from uia_core.assertion_evidence import proof_evidence, reconcile
from uia_core.common import UiaError, atomic_write, file_hash
from uia_core.proof_video import publish
from uia_core.reports import batch_knowledge, cleanup_label, pending_preparation, proof_batch_context
from uia_core.metrics import mid_run_interactions
from uia_core.review_page import bind_answer, current_execution_answers
from uia_core.secrets import scrub_text


class ProofEvidenceTests(unittest.TestCase):
    def test_verified_media_digest_keeps_its_path_without_exempting_phone_numbers(self):
        digits = '139' + '0000' + '1234'
        digest = 'a' * 30 + digits + 'b' * 23
        path = f'proof-videos/batch/frame-{digest}.jpg'
        content = f'{path} 联系方式 {digits}'
        self.assertEqual(scrub_text(content, verified_hashes={digest}), f'{path} 联系方式 [phone]')
        self.assertNotIn(digits, scrub_text(content))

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

    def test_business_answer_binds_only_to_selected_assertion_and_freezes_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            source = base / 'cases/C/case-spec.yaml'
            source.parent.mkdir(parents=True)
            a1 = {'id': 'A1', 'excel': 'PRD 预期', 'checks': [{'op': 'text', 'value': '3/3'}]}
            a2 = {'id': 'A2', 'excel': '独立预期', 'checks': [{'op': 'visible'}]}
            spec = {'assertions': [a1, a2]}
            atomic_write(source, spec)
            case = {'case_id': 'C', 'case_spec': str(source.relative_to(base))}
            question = {'kind': 'product', 'status': 'answered', 'answer': '第三处',
                        'answered_at': '2026-12-02T06:00:00+00:00', 'case_ids': ['C']}
            run = {'cases': {'C': case}, 'questions': {'Q': question}, 'history': []}
            bind_answer(base, run, 'C', 'Q', ['A1'])
            bind_answer(base, run, 'C', 'Q', ['A1'])
            self.assertEqual(len(run['history']), 1)
            frozen = current_execution_answers(run, case, spec)
            self.assertEqual(list(frozen), ['A1'])
            self.assertEqual(len(frozen['A1']), 1)
            question['answer'] = '回到首处'
            with self.assertRaises(UiaError):
                current_execution_answers(run, case, spec)
            rows, _ = reconcile({'spec': spec, 'execution_answers': frozen}, [], [], '', {})
            self.assertEqual(rows[0]['execution_answers'][0]['answer'], '第三处')
            self.assertNotIn('execution_answers', rows[1])

    def test_mid_run_business_question_counts_are_deduplicated(self):
        run = {'batches': [{'started_at': '2026-12-02T06:00:00+00:00'}],
               'interaction_events': [{'kind': 'mid_run_question', 'question_id': 'runtime'}] * 2,
               'questions': {
                   'earlier': {'kind': 'product', 'created_at': '2026-12-02T05:00:00+00:00'},
                   'runtime': {'kind': 'product', 'created_at': '2026-12-02T06:01:00+00:00', 'status': 'answered'},
                   'login': {'kind': 'login', 'created_at': '2026-12-02T06:02:00+00:00'},
                   'explore': {'kind': 'exploration', 'status': 'open'},
               }}
        self.assertEqual(set(mid_run_interactions(run)), {'runtime', 'explore'})

    def test_report_distinguishes_retrieval_data_disposition_and_pending_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            snapshot = base / 'batches/B/snapshot/knowledge-match.json'
            snapshot.parent.mkdir(parents=True)
            atomic_write(snapshot, {'features': {'C': [{'id': 'faq'}]}, 'matched': {'C': {'entry.product': {}}}})
            run = {'batches': [{'id': 'B', 'directory': 'batches/B', 'knowledge_snapshot_sha256': file_hash(snapshot)}]}
            self.assertEqual(batch_knowledge(base, run, 'C', 'B', []), {
                'feature_matches': ['faq'], 'loaded_ids': ['entry.product'], 'verified_uses': []})
            self.assertEqual(cleanup_label({'cleanup_verified': True}), '处置未记录 · 已核验')
            self.assertEqual(cleanup_label({'cleanup_verified': True, 'data_disposition': 'retained'}), '保留 · 已核验')
            preparation = base / 'evidence/preparation-product.json'
            preparation.parent.mkdir()
            atomic_write(preparation, {'reason': 'missing image'})
            blocked = {'case_id': 'C', 'result': None, 'explore_attempts': [{
                'purpose': '测试数据准备', 'result': 'failed', 'target': '图片', 'note': '缺少测试图片',
                'evidence': str(preparation.relative_to(base)),
            }]}
            self.assertEqual(pending_preparation(blocked, run, base)[0]['reason'], '缺少测试图片')
            self.assertEqual(pending_preparation({'case_id': 'D', 'result': None}, run, base), [])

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
            versions = batch / 'snapshot/versions.json'
            atomic_write(versions, {'versions': {'C': 'v1'}, 'files': {
                'tests/spec.ts': file_hash(files / 'tests/spec.ts'), 'tests/sample.md': file_hash(files / 'tests/sample.md')}})
            manifest = {'batches': [{'id': 'B', 'directory': 'batches/B', 'cases_snapshot_sha256': file_hash(cases)}]}
            attempt = {'batch_id': 'B', 'version': 'v1', 'script': 'runner/tests/spec.ts'}
            result = proof_batch_context(base, manifest, 'C', attempt)
            self.assertEqual(result['environment'], 'production')
            self.assertEqual(result['file_dependencies'][0]['sha256'], file_hash(files / 'tests/sample.md'))
            (files / 'tests/sample.md').write_text('tampered')
            self.assertIsNone(proof_batch_context(base, manifest, 'C', attempt)['file_dependencies'][0]['sha256'])
            manifest['batches'][0]['versions_snapshot_sha256'] = file_hash(versions)
            self.assertIsNone(proof_batch_context(base, manifest, 'C', attempt)['file_dependencies'][0]['sha256'])
            (files / 'tests/spec.ts').unlink()
            self.assertEqual(proof_batch_context(base, manifest, 'C', attempt)['script_sha256'], result['script_sha256'])
            versions.write_text(versions.read_text() + '\n')
            self.assertIsNone(proof_batch_context(base, manifest, 'C', attempt)['script_sha256'])
            cases.write_text('{}')
            self.assertEqual(proof_batch_context(base, manifest, 'C', attempt)['file_dependencies'], [])


if __name__ == '__main__':
    unittest.main()
