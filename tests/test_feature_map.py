import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from uia_core import common, knowledge, retrieval


class FeatureMapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.override = patch.object(knowledge, 'ROOT', self.root)
        self.override.start()
        self.addCleanup(self.override.stop)
        common.atomic_write(self.root / 'feature-map.yaml', {
            'schema_version': 'uia-feature-map.v1', 'features': {
                'link': {'name': '已有链接', 'aliases': ['nofollow'], 'area': '产品',
                         'environment': 'production', 'knowledge_refs': ['entry.product']},
                'faq': {'name': 'FAQ', 'aliases': ['问答组件'], 'area': '产品',
                        'environment': 'production', 'knowledge_refs': ['entry.product']},
            }}, as_yaml=True)

    def test_match_scope_ambiguity_and_no_match(self):
        hit = retrieval.match_features('保存后检查 nofollow', 'production')
        self.assertTrue(hit[0]['adopted'])
        self.assertEqual(hit[0]['matched_terms'], ['nofollow'])
        self.assertFalse(retrieval.match_features('文章 nofollow', 'production')[0]['adopted'])
        self.assertFalse(retrieval.match_features('nofollow', 'gray')[0]['adopted'])
        self.assertTrue(all(not x['adopted'] for x in retrieval.match_features('FAQ nofollow', 'production')))
        self.assertEqual(retrieval.match_features('没有相关功能', 'production'), [])

    def test_run_and_query_share_feature_and_spec_references(self):
        base = self.root / 'run'
        base.mkdir()
        common.atomic_write(base / 'source.json', {'title': 'nofollow', 'steps': ['保存']})
        common.atomic_write(base / 'spec.yaml', {'start_page': 'content-admin', 'route': ['other'],
                             'steps': [], 'assertions': []}, as_yaml=True)
        items = [
            {'id': ident, 'page': page, 'frame': '', 'version': '*', 'status': 'stable',
             'route': '', 'tags': [], 'summary': ident, 'path': ident + '.yaml'}
            for ident, page in [('entry.product', 'product'), ('entry.other', 'content-admin')]]
        for item in items:
            common.atomic_write(self.root / item['path'], {'id': item['id']}, as_yaml=True)
        manifest = {'run_id': 'R', 'config': {'environment': {'id': 'production'}},
                    'cases': {'C': {'source': 'source.json', 'case_spec': 'spec.yaml', 'title': 'nofollow'}}}
        with patch.object(knowledge, 'load_index', return_value=items):
            direct = knowledge.query_case(base, manifest, 'C')
            run = knowledge.match_run(base, manifest)
        self.assertEqual({x['id'] for x in direct['selected']}, {'entry.product', 'entry.other'})
        self.assertEqual(set(run['matched']['C']), {x['id'] for x in direct['selected']})
        self.assertEqual(run['features']['C'][0]['loaded_refs'], ['entry.product'])

    def test_expected_behavior_and_action_both_supply_features(self):
        base = self.root / 'run'
        base.mkdir()
        common.atomic_write(base / 'source.json', {'title': '导入', 'steps': ['FAQ'], 'expected': ['nofollow 状态']})
        manifest = {'config': {'environment': {'id': 'production'}},
                    'cases': {'C': {'source': 'source.json', 'title': '导入'}}}
        rows = knowledge.query_case(base, manifest, 'C')['features']
        self.assertEqual({r['id'] for r in rows if r['adopted']}, {'faq', 'link'})

    def test_feature_references_respect_status_and_budget(self):
        item = {'id': 'entry.product', 'page': 'product', 'frame': '', 'version': '*',
                'status': 'stable', 'route': '', 'tags': [], 'summary': '产品',
                'path': 'item.yaml'}
        common.atomic_write(self.root / 'item.yaml', {'id': 'entry.product', 'label': '产品'}, as_yaml=True)
        with patch.object(knowledge, 'load_index', return_value=[item]):
            hit = retrieval.select({'page': 'content-admin', 'feature_ids': ['entry.product']})
            self.assertEqual([x['id'] for x in hit['selected']], ['entry.product'])
            self.assertEqual(retrieval.select({'feature_ids': ['entry.product']}, budget=1)['selected'], [])
            item['status'] = 'stale'
            self.assertEqual(retrieval.select({'feature_ids': ['entry.product']})['selected'], [])
