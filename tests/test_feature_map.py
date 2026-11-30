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
