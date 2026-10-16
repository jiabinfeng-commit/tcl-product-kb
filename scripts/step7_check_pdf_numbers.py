"""Prevent decimal specifications being consumed as list numbering. Offline."""
from __future__ import annotations
import importlib.util
import importlib
from pathlib import Path
import sys
import tempfile
import unittest
import fitz

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent if (HERE.parent / 'src/tclkb').exists() else Path(
    '/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0, str(PROJECT / 'src'))
formal = '--formal' in sys.argv or not (HERE / 'pdf_parser.py').exists()
if '--formal' in sys.argv:
    sys.argv.remove('--formal')
if formal:
    module = importlib.import_module('tclkb.ingest.pdf_parser')
else:
    spec = importlib.util.spec_from_file_location('tclkb.ingest.pdf_parser_numeric_test',
                                                HERE / 'pdf_parser.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)


class NumericPreservation(unittest.TestCase):
    def test_decimal_values_do_not_match_list_markers(self):
        values = ['1.10A', '1.5W', '222.7kW•h/y', '0.63kWh/24h',
                  '1.23.4', '1.Open cover', '12.3', '-1.5A', '.5A']
        for value in values:
            with self.subTest(value=value):
                self.assertIsNone(module.BULLET.match(value))
                self.assertEqual(module.BULLET.sub('', value, count=1), value)

    def test_unambiguous_real_lists_still_strip(self):
        values = {'1. Open cover': 'Open cover', '12.\tOpen cover': 'Open cover',
                  '1、打开盖板': '打开盖板', '1)Open cover': 'Open cover',
                  '(1) Open cover': 'Open cover', '（1）打开盖板': '打开盖板',
                  '• Open cover': 'Open cover', '▪打开盖板': '打开盖板'}
        for raw, expected in values.items():
            with self.subTest(raw=raw):
                self.assertEqual(module.BULLET.sub('', raw, count=1), expected)

    def test_real_fridge_source_preserves_decimal_integer_parts(self):
        path = PROJECT / 'data/raw/manuals/refrigerator_BCD-285KEPR50.pdf'
        parsed, quality = module.parse_pdf(path, category_id='refrigerator')
        self.assertIsNotNone(parsed, quality)
        page = '\n'.join(b.text for b in parsed.blocks if b.page == 8)
        for value in ('1.10A', '1.5W', '222.7kW•h/y'):
            self.assertIn(value, page)
        # This checks parsing preservation only. It does not re-evaluate or
        # replace the frozen once-test extraction metrics.

    def test_generated_pdf_decimal_source_survives_parse(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'numeric.pdf'
            doc = fitz.open()
            page = doc.new_page()
            for y, value in enumerate(['1.10A', '1.5W', '222.7kWh/y'], 1):
                page.insert_text((40, y*40), value)
            doc.save(path)
            doc.close()
            parsed, _ = module.parse_pdf(path, min_avg_chars=0)
            content = '\n'.join(b.text for b in parsed.blocks)
            for value in ['1.10A', '1.5W', '222.7kWh/y']:
                self.assertIn(value, content)


if __name__ == '__main__':
    unittest.main(verbosity=2)
