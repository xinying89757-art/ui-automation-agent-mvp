import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from uia_core import common, feature_maps, knowledge, knowledge_review


class FeatureMapEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.kb = root / 'knowledge'
        self.base = root / 'runs' / 'R'
        self.base.mkdir(parents=True)
        self.map = self.kb / 'features' / 'link.md'
        self.map.parent.mkdir(parents=True)
        self.map.write_text('### F1 Open\n### F2 Clean up\n', encoding='utf-8')
        self.feature = {'name': 'link', 'aliases': [], 'knowledge_refs': ['entry.editor'],
                        'environment': 'production', 'map_file': 'features/link.md', 'status': 'draft'}
        self.manifest = {'run_id': 'R', 'config': {'environment': {'id': 'production'}}}
        common.atomic_write(self.kb / 'feature-map.yaml',
                            {'schema_version': 'uia-feature-map.v1', 'features': {'link': self.feature}}, as_yaml=True)
        self._patch_root()
        knowledge.sync_layout(entries={'entries': {'editor': {'label': 'editor', 'status': 'stable'}}})
        self.proof = {'feature_id': 'link', 'map_sha256': common.file_hash(self.map),
                      'duration_ms': 10000, 'exploration_ms': 2000, 'human_prompts': 0,
                      'independent_operator': True, 'cleanup_verified': True, 'steps': []}
        for step in ('F1', 'F2'):
            path = f'evidence/{step}.json'
            common.atomic_write(self.base / path, {'observed': step})
            self.proof['steps'].append({'id': step, 'outcome': 'passed', 'evidence': path})

    def _patch_root(self):
        override = patch.object(knowledge, 'ROOT', self.kb)
        override.start()
        self.addCleanup(override.stop)

    def proposal(self, receipt):
        return {'id': 'link', 'kind': 'feature', 'scope': 'editor',
                'after': dict(self.feature, status='verified'), 'evidence': [receipt['evidence']]}

    def test_validator_accepts_legacy_and_rejects_missing_refs_and_unsafe_paths(self):
        legacy = {key: self.feature[key] for key in ('name', 'aliases', 'knowledge_refs')}
        feature_maps.validate_entry(self.kb, legacy, {'entry.editor'})
        with self.assertRaisesRegex(common.UiaError, 'knowledge reference'):
            feature_maps.validate_entry(self.kb, legacy, set())
        with self.assertRaisesRegex(common.UiaError, 'invalid feature map path'):
            feature_maps.validate_entry(self.kb, dict(self.feature, map_file='../outside.md'), {'entry.editor'})
        with self.assertRaisesRegex(common.UiaError, 'verification record'):
            feature_maps.validate_entry(self.kb, dict(self.feature, status='verified'), {'entry.editor'})

    def test_pass_without_independence_cannot_be_proposed(self):
        receipt = feature_maps.record(self.base, self.manifest, dict(self.proof, independent_operator=False))
        self.assertFalse(receipt['eligible'])
        with self.assertRaisesRegex(common.UiaError, 'eligible independent check'):
            knowledge_review.propose(self.base, self.manifest, self.proposal(receipt))
        self.assertEqual(knowledge.catalog('feature-map.yaml')['features']['link']['status'], 'draft')

    def test_run_evidence_is_required_and_changed_map_invalidates_review(self):
        with self.assertRaisesRegex(common.UiaError, 'invalid run evidence'):
            broken = copy.deepcopy(self.proof)
            broken['steps'][0]['evidence'] = 'evidence/missing.json'
            feature_maps.record(self.base, self.manifest, broken)
        receipt = feature_maps.record(self.base, self.manifest, self.proof)
        self.assertTrue(receipt['eligible'])
        self.assertEqual(feature_maps.record(self.base, self.manifest, self.proof), receipt)
        candidate = knowledge_review.propose(self.base, self.manifest, self.proposal(receipt))['candidate']
        review_path = self.base / 'review.json'
        review_path.write_text(json.dumps({'schema_version': 'uia-knowledge-review.v1', 'run_id': 'R',
            'items': [{'id': 'link', 'version': candidate['version'], 'decision': 'approve'}]}))
        self.map.write_text('### F1 Different instructions\n### F2 Clean up\n', encoding='utf-8')
        with self.assertRaisesRegex(common.UiaError, 'regenerate report'):
            knowledge_review.writeback(self.base, self.manifest, review_path)
        self.assertEqual(knowledge.catalog('feature-map.yaml')['features']['link']['status'], 'draft')

    def test_approval_publishes_only_an_eligible_version(self):
        receipt = feature_maps.record(self.base, self.manifest, self.proof)
        candidate = knowledge_review.propose(self.base, self.manifest, self.proposal(receipt))['candidate']
        review_path = self.base / 'review.json'
        review_path.write_text(json.dumps({'schema_version': 'uia-knowledge-review.v1', 'run_id': 'R',
            'items': [{'id': 'link', 'version': candidate['version'], 'decision': 'approve'}]}))
        self.assertEqual(knowledge.catalog('feature-map.yaml')['features']['link']['status'], 'draft')
        result = knowledge_review.writeback(self.base, self.manifest, review_path)
        self.assertEqual([row['id'] for row in result['applied']], ['link'])
        updated = knowledge.catalog('feature-map.yaml')['features']['link']
        self.assertEqual(updated['status'], 'verified')
        self.assertEqual(updated['verification']['map_sha256'], receipt['map_sha256'])

    def test_nested_map_supports_reviewed_writeback(self):
        nested = self.kb / 'features/link/map.md'
        nested.parent.mkdir(parents=True)
        self.map.rename(nested)
        self.feature['map_file'] = 'features/link/map.md'
        common.atomic_write(self.kb / 'feature-map.yaml',
                            {'schema_version': 'uia-feature-map.v1', 'features': {'link': self.feature}}, as_yaml=True)
        receipt = feature_maps.record(self.base, self.manifest, self.proof)
        candidate = knowledge_review.propose(self.base, self.manifest, self.proposal(receipt))['candidate']
        review_path = self.base / 'review.json'
        review_path.write_text(json.dumps({'schema_version': 'uia-knowledge-review.v1', 'run_id': 'R',
            'items': [{'id': 'link', 'version': candidate['version'], 'decision': 'approve'}]}))
        knowledge_review.writeback(self.base, self.manifest, review_path)
        updated = knowledge.catalog('feature-map.yaml')['features']['link']
        self.assertEqual(updated['map_file'], 'features/link/map.md')
        self.assertEqual(updated['verification']['map_sha256'], common.file_hash(nested))

    def test_map_links_are_resolved_from_the_map_directory(self):
        nested = self.kb / 'features/link/map.md'
        nested.parent.mkdir(parents=True)
        resource = self.kb / 'flows/entry.yaml'
        resource.parent.mkdir(parents=True, exist_ok=True)
        resource.write_text('label: entry\n')
        nested.write_text('[entry](../../flows/entry.yaml)\n### F1 Open\n')
        feature = dict(self.feature, map_file='features/link/map.md')
        feature_maps.validate_entry(self.kb, feature, {'entry.editor'})
        nested.write_text('[entry](../flows/entry.yaml)\n### F1 Open\n')
        with self.assertRaisesRegex(common.UiaError, 'feature map link'):
            feature_maps.validate_entry(self.kb, feature, {'entry.editor'})
