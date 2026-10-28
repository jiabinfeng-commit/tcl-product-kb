"""核验真实来源及旧值保护，禁止访问数据库和网络。"""
import copy
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).with_name('step3_migrate_refrigerator_quality.py')
spec = importlib.util.spec_from_file_location('quality_migration', SCRIPT)
subject = importlib.util.module_from_spec(spec)
spec.loader.exec_module(subject)


class QualityMigrationTests(unittest.TestCase):
    def setUp(self):
        self.items = json.loads(subject.FIXTURE.read_text())['items']
        self.addCleanup(patch.stopall)
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('DB forbidden')).start()
        patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')).start()

    def test_every_real_source_cell_and_new_value_is_proven(self):
        for item in self.items:
            subject.validate_source(item, item['source']['path'])

    def test_stale_and_nullable_old_values_reject_before_any_update(self):
        for item in self.items:
            for key in item['before']:
                row = dict(item['before'])
                row[key] = 'unapproved change'
                with self.assertRaises(RuntimeError):
                    subject.select_change(item, row)

    def test_after_is_idempotent_and_leaves_unapproved_columns_intact(self):
        for item in self.items:
            row = dict(item['before'], id=7, confidence=.83, extra_marker='preserve')
            after = subject.select_change(item, row)
            self.assertEqual(after, {**row, **item['after']})
            self.assertIsNone(subject.select_change(item, after))
            self.assertEqual((after['id'], after['confidence'], after['extra_marker']), (7, .83, 'preserve'))

    def test_changed_pdf_identity_or_registered_path_aborts(self):
        item = copy.deepcopy(self.items[0])
        item['source']['sha256'] = '0' * 64
        with self.assertRaises(RuntimeError):
            subject.validate_source(item, item['source']['path'])
        with self.assertRaises(RuntimeError):
            subject.validate_source(self.items[0], '../other-project.pdf')

    def test_changed_cell_or_invented_value_aborts(self):
        for field in ['native_text', 'model_header_text', 'label']:
            item = copy.deepcopy(self.items[0])
            item['source'][field] = 'unproven value'
            with self.assertRaises(RuntimeError):
                subject.validate_source(item, item['source']['path'])
        item = copy.deepcopy(self.items[0])
        item['after']['value_num'] = 9999
        with self.assertRaises(RuntimeError):
            subject.validate_source(item, item['source']['path'])

    def test_graphics_cannot_become_literal_or_numeric_facts(self):
        item = copy.deepcopy(next(i for i in self.items if i['source']['value_kind'] == 'graphic'))
        for key, value in [('value_raw', '4'), ('value_num', 4), ('value_source', 'rule'), ('source_excerpt', 'literal 四星')]:
            bad = copy.deepcopy(item)
            bad['after'][key] = value
            with self.assertRaises(RuntimeError):
                subject.validate_source(bad, bad['source']['path'])

    def test_complete_row_digest_canonicalizes_equivalent_json_numbers(self):
        self.assertEqual(subject.digest([{'num': 38.0, 'bbox': [1.0, 2.5]}]),
                         subject.digest([{'num': 38, 'bbox': [1, 2.5]}]))
        self.assertNotEqual(subject.digest([{'num': 38}]), subject.digest([{'num': 39}]))


if __name__ == '__main__':
    unittest.main(verbosity=2)
