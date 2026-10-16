"""Native layout evidence checks: no extraction evaluation/cloud/DB calls."""
from __future__ import annotations
import importlib.util
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent if (HERE.parent / 'src/tclkb').exists() else Path(
    '/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0, str(PROJECT / 'src'))
import fitz

formal = '--formal' in sys.argv or not (HERE / 'native_layout.py').exists()
if '--formal' in sys.argv:
    sys.argv.remove('--formal')
if formal:
    module = importlib.import_module('tclkb.ingest.native_layout')
else:
    spec = importlib.util.spec_from_file_location('tclkb.ingest.native_layout',
                                                HERE / 'native_layout.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
native_page_table = module.native_page_table
native_grid_tables = module.native_grid_tables


class NativeLayoutChecks(unittest.TestCase):
    def test_original_decimals_and_sparse_fragments(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((20, 30), 'A wide chapter title', fontsize=15)
        page.insert_text((40, 80), 'Current', fontsize=10)
        page.insert_text((180, 80), '1.10A', fontsize=10)
        page.insert_text((40, 100), 'Power', fontsize=10)
        page.insert_text((180, 100), '1.5W', fontsize=10)
        page.insert_text((40, 120), 'Energy', fontsize=10)
        page.insert_text((180, 120), '222.7kWh/y', fontsize=10)
        table = native_page_table(page, 7)
        values = {cell.text: cell for cell in table.cells}
        self.assertEqual(table.page, 7)
        self.assertEqual(table.source, 'native_fragments')
        self.assertEqual(table.col_bounds, [])
        self.assertIn('1.10A', values)
        self.assertIn('1.5W', values)
        self.assertIn('222.7kWh/y', values)
        self.assertEqual(values['Current'].row, values['1.10A'].row)
        self.assertEqual(values['Current'].col, 0)
        self.assertEqual(values['1.10A'].col, 1)
        self.assertEqual(len({(c.row, c.col) for c in table.cells}), len(table.cells))
        self.assertEqual(sum(bool(s) for row in table.grid() for s in row), len(table.cells))
        doc.close()

    def test_spaces_split_only_visibly_separated_text(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((20, 30), 'ordinary single space', fontsize=10)
        page.insert_text((20, 60), 'Alpha    Beta', fontsize=10)
        table = native_page_table(page, 1)
        texts = [cell.text for cell in table.cells]
        self.assertIn('ordinary single space', texts)
        self.assertIn('Alpha', texts)
        self.assertIn('Beta', texts)
        doc.close()

    def test_empty_page(self):
        doc = fitz.open()
        page = doc.new_page()
        table = native_page_table(page, 1)
        self.assertEqual(table.cells, [])
        self.assertEqual(table.grid(), [])
        doc.close()

    def test_real_pages_preserve_all_nonspace_native_characters(self):
        samples = [('tv_LE32C11_B32F729B_Y32G1B_Y32G33_L32F1B.pdf', 23),
                   ('refrigerator_BCD-285KEPR50.pdf', 8)]
        output = []
        for filename, number in samples:
            doc = fitz.open(PROJECT / 'data/raw/manuals' / filename)
            page = doc[number-1]
            table = native_page_table(page, number)
            native_chars = sorted(c['c'] for b in page.get_text('rawdict')['blocks']
                if b.get('type') == 0 for line in b['lines'] for span in line['spans']
                for c in span['chars'] if c['c'].strip())
            actual_chars = sorted(c for cell in table.cells for c in cell.text if c.strip())
            self.assertEqual(actual_chars, native_chars, filename)
            self.assertEqual(len({(c.row, c.col) for c in table.cells}), len(table.cells))
            self.assertTrue(all(c.x0 < c.x1 and c.y0 < c.y1 for c in table.cells))
            output.append({'filename': filename, 'page': number,
                'cells': [{'row': c.row, 'col': c.col, 'text': c.text,
                           'bbox': [c.x0,c.y0,c.x1,c.y1]} for c in table.cells]})
            doc.close()
        Path(__file__).with_name('native-page-layout-evidence.json').write_text(
            json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')

    def test_physical_shared_grid_cell_is_preserved_without_model_inference(self):
        path = PROJECT / 'data/raw/manuals/tv_LE32C11_B32F729B_Y32G1B_Y32G33_L32F1B.pdf'
        doc = fitz.open(path)
        tables = native_grid_tables(doc[22], 23)
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertEqual(table.source, 'native_grid')
        model = next(c for c in table.cells if 'L32F1B' in c.text)
        value = next(c for c in table.cells if c.text == '45W')
        header = next(c for c in table.cells if '额定消' in c.text)
        self.assertEqual(len(model.text.splitlines()), 9)
        self.assertEqual(model.row, value.row)
        self.assertEqual(header.col, value.col)
        self.assertEqual((model.y0, model.y1), (value.y0, value.y1))
        self.assertEqual((header.x0, header.x1), (value.x0, value.x1))
        self.assertEqual((model.row_span, model.col_span), (1, 1))
        self.assertTrue(all(c.text == doc[22].get_textbox((c.x0,c.y0,c.x1,c.y1)).strip()
                            for c in table.cells))
        doc.close()

    def test_physical_grid_does_not_hide_multiple_labels_inside_one_cell(self):
        path = PROJECT / 'data/raw/manuals/refrigerator_BCD-285KEPR50.pdf'
        doc = fitz.open(path)
        tables = native_grid_tables(doc[7], 8)
        cell = next(c for table in tables for c in table.cells if '总容积' in c.text)
        self.assertEqual(cell.text, '星级标志\n总容积')
        # Evidence is deliberately ambiguous; the helper must not manufacture
        # an isolated "总容积" label or assign 285L to either label itself.
        self.assertTrue(all(c.text != '总容积' for table in tables for c in table.cells))
        doc.close()

    def test_sparse_grid_addresses_and_spans_use_same_boundary_system(self):
        # A gap's right/bottom edge need not be any other cell's start. Finder
        # reports two start ordinals; the canonical physical grid has gaps too.
        page = SimpleNamespace(rect=fitz.Rect(0,0,100,100),
            find_tables=lambda: SimpleNamespace(tables=[SimpleNamespace(cells=[
                (0,0,20,10), (30,20,40,30)])]), get_textbox=lambda box: str(box))
        table = native_grid_tables(page, 1)[0]
        self.assertEqual((table.n_rows, table.n_cols), (3, 3))
        self.assertEqual([(c.row,c.col) for c in table.cells], [(0,0), (2,2)])
        for cell in table.cells:
            self.assertEqual(table.col_bounds[cell.col], cell.x0)
            self.assertEqual(table.col_bounds[cell.col+cell.col_span], cell.x1)
            self.assertEqual(table.row_bounds[cell.row], cell.y0)
            self.assertEqual(table.row_bounds[cell.row+cell.row_span], cell.y1)

    def test_true_physical_merged_cell_has_span_in_canonical_grid(self):
        boxes = [(0,0,20,20), (20,0,40,10), (20,10,40,20)]
        page = SimpleNamespace(rect=fitz.Rect(0,0,100,100),
            find_tables=lambda: SimpleNamespace(tables=[SimpleNamespace(cells=boxes)]),
            get_textbox=lambda box: 'raw')
        table = native_grid_tables(page, 1)[0]
        self.assertEqual((table.n_rows, table.n_cols), (2, 2))
        self.assertEqual([(c.row,c.col,c.row_span,c.col_span) for c in table.cells],
                         [(0,0,2,1), (0,1,1,1), (1,1,1,1)])

    def test_finder_exception_keeps_native_fragment_fallback(self):
        doc = fitz.open()
        original = doc.new_page()
        original.insert_text((20,30), '1.10A')

        def bad_finder():
            raise RuntimeError('malformed drawing paths')

        page = SimpleNamespace(rect=original.rect, find_tables=bad_finder,
                               get_text=original.get_text)
        self.assertEqual(native_grid_tables(page, 1), [])
        self.assertEqual([c.text for c in native_page_table(page, 1).cells], ['1.10A'])
        doc.close()

    def test_bad_grid_does_not_discard_another_valid_grid(self):
        invalid = [(-500,0,20,10), (0,0,float('nan'),10),
                   (20,0,10,10), (0,0,20), (0,0,20,10,11)]
        for rectangle in invalid:
            with self.subTest(rectangle=rectangle):
                page = SimpleNamespace(rect=fitz.Rect(0,0,100,100),
                    find_tables=lambda: SimpleNamespace(tables=[
                        SimpleNamespace(cells=[rectangle]),
                        SimpleNamespace(cells=[(0,0,20,10)])]),
                    get_textbox=lambda box: 'valid')
                tables = native_grid_tables(page, 1)
                self.assertEqual(len(tables), 1)
                self.assertEqual(tables[0].cells[0].text, 'valid')

    def test_textbox_error_or_conflicting_addresses_reject_grid(self):
        def fail_clip(box):
            raise ValueError('text clip failed')

        page = SimpleNamespace(rect=fitz.Rect(0,0,100,100),
            find_tables=lambda: SimpleNamespace(tables=[SimpleNamespace(cells=[(0,0,20,10)])]),
            get_textbox=fail_clip)
        self.assertEqual(native_grid_tables(page, 1), [])
        page.get_textbox = lambda box: 'raw'
        page.find_tables = lambda: SimpleNamespace(tables=[SimpleNamespace(cells=[
            (0,0,20,10), (0,0,30,20)])])
        self.assertEqual(native_grid_tables(page, 1), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
