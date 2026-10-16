"""DOCX content-preservation and visible-limitation acceptance checks; no network/DB."""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.ingest import uploads as staged
P = '<w:p><w:r><w:t>电视型号75C655的可读正文BODY_KEEP_91。</w:t></w:r></w:p>'
CELL = '<w:tc><w:p><w:r><w:t>外层单元格</w:t></w:r></w:p>{}</w:tc>'


class DocxWarningsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-docx-warning-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(patch.stopall)
        patch.object(staged, 'UPLOAD_ROOT', self.root).start()
        patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')).start()
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('Database forbidden')).start()

    def parse(self, body, parts=None):
        path = self.root / 'structure.docx'
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + body + '</w:body></w:document>'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('word/document.xml', xml)
            for key, value in (parts or {}).items():archive.writestr(key, value)
        before = path.read_bytes()
        doc = staged.parse_upload(path, path.name, 'tv')
        self.assertEqual(path.read_bytes(), before)
        self.assertIn('BODY_KEEP_91', doc.plain_text)
        return doc, doc.meta['upload'].get('warnings', [])

    def test_auxiliary_parts_are_explicitly_marked_as_unindexed(self):
        parts = {f'word/{name}.xml': '<part>AUX_ONLY_37</part>' for name in ('header1','footer1','footnotes','endnotes')}
        doc, warnings = self.parse(P, parts)
        self.assertNotIn('AUX_ONLY_37', doc.plain_text)
        for label in ('页眉','页脚','脚注','尾注'):
            self.assertTrue(any(label in text and '尚未进入检索' in text for text in warnings))

    def test_drawing_picture_and_embedded_objects_each_produce_a_visible_warning(self):
        for tag in ('drawing','pict','object'):
            with self.subTest(tag=tag):
                doc, warnings = self.parse(P + f'<w:p><w:r><w:{tag}/></w:r></w:p>')
                self.assertTrue(any('图像与对象内容尚未识别' in text for text in warnings))

    def test_nested_table_does_not_silently_claim_fulltext_was_indexed(self):
        inner = '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>NESTED_ONLY_31</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        outer = '<w:tbl><w:tr>' + CELL.format(inner) + '</w:tr></w:tbl>'
        doc, warnings = self.parse(P + outer)
        self.assertIn('外层单元格', doc.plain_text)
        self.assertNotIn('NESTED_ONLY_31', doc.plain_text)
        self.assertTrue(any('内层表格文字尚未进入检索' in text for text in warnings))

    def test_hyperlink_display_text_is_retained_and_only_target_is_unindexed(self):
        link = '<w:p><w:hyperlink><w:r><w:t>VISIBLE_LINK_LABEL_67</w:t></w:r></w:hyperlink></w:p>'
        doc, warnings = self.parse(P + link)
        self.assertIn('VISIBLE_LINK_LABEL_67', doc.plain_text)
        self.assertTrue(any('链接目标' in text for text in warnings))
        self.assertFalse(any('超链接文字尚未进入检索' in text for text in warnings))

    def test_body_content_control_that_is_not_read_is_explicit(self):
        control = '<w:sdt><w:sdtContent><w:p><w:r><w:t>CONTROL_ONLY_43</w:t></w:r></w:p></w:sdtContent></w:sdt>'
        doc, warnings = self.parse(P + control)
        self.assertNotIn('CONTROL_ONLY_43', doc.plain_text)
        self.assertTrue(any('内容控件' in text for text in warnings))

    def test_ordinary_paragraph_and_simple_table_do_not_get_invented_loss_warnings(self):
        table = '<w:tbl><w:tr>' + CELL.format('') + '</w:tr></w:tbl>'
        _, warnings = self.parse(P + table + '<w:sectPr/>')
        self.assertEqual(warnings, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
