#!/usr/bin/env python3
"""Independent upload variants; all files and injected cloud results are temporary.

These are acceptance assertions, not snapshots of today's implementation. The
fixtures vary real table shapes observed in the manual corpus, using other full
model identities and isolated spec values. They never publish fictitious specs.
No production DB write, HTTP request, model download or cloud call is allowed.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import socket
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.ingest import uploads
from tclkb.ingest.uif import BlockKind
from tclkb.retrieve.chunker import chunk_document_by_page
from tclkb.serve import llm


class UploadVariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-upload-variants-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(patch.stopall)
        patch.object(uploads, 'ROOT', self.root).start()
        patch.object(uploads, 'UPLOAD_ROOT', self.root / 'originals').start()
        uploads.UPLOAD_ROOT.mkdir()
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('No real database')).start()
        patch('socket.socket.connect', side_effect=AssertionError('No real network')).start()
        patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('No real HTTP')).start()
        patch.object(llm, 'chat', side_effect=AssertionError('Cloud output must be explicitly injected')).start()
        self.serial = 0

    def parse(self, content, suffix='txt', category='tv', name=None, limits=uploads.DEFAULT_LIMITS):
        self.serial += 1
        name = name or f'isolated-{self.serial}.{suffix}'
        path = uploads.UPLOAD_ROOT / name
        path.write_bytes(content.encode('utf-8') if isinstance(content, str) else content)
        before = path.read_bytes()
        doc = uploads.parse_upload(path, name, category, limits=limits)
        self.assertEqual(path.read_bytes(), before, 'Parsing mutated the immutable original')
        return path, doc

    def table(self, rows, suffix='csv', prefix='', category='tv'):
        if suffix == 'csv':
            buffer = io.StringIO(); csv.writer(buffer).writerows(rows)
            return self.parse(buffer.getvalue(), suffix, category)
        if suffix == 'html':
            table = '<table>' + ''.join('<tr>' + ''.join('<td>' + escape(cell) + '</td>'
                    for cell in row) + '</tr>' for row in rows) + '</table>'
            return self.parse('<html><body><main><p>' + escape(prefix) + '</p>' + table +
                              '</main></body></html>', suffix, category)
        self.assertEqual(suffix, 'docx')
        paragraph = '<w:p><w:r><w:t>' + escape(prefix) + '</w:t></w:r></w:p>'
        table = '<w:tbl>' + ''.join('<w:tr>' + ''.join('<w:tc><w:p><w:r><w:t>' + escape(cell) +
                '</w:t></w:r></w:p></w:tc>' for cell in row) + '</w:tr>' for row in rows) + '</w:tbl>'
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + paragraph + table + '</w:body></w:document>'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('word/document.xml', xml)
        return self.parse(buffer.getvalue(), suffix, category)

    def records(self, path, doc, **kwargs):
        return uploads.extract_upload(doc, path, use_llm=False, **kwargs)

    def values(self, records, key):
        return {r.model_normalized: r.value_num if r.value_num is not None else r.value_text
                for r in records if r.param_key == key}

    def assert_preserved(self, path, doc, markers):
        chunks = chunk_document_by_page(doc, min_chars=1)
        searchable = '\n'.join(chunk.text for chunk in chunks)
        self.assertTrue(chunks)
        for marker in markers:
            self.assertIn(marker, doc.plain_text, f'Parsed original lost {marker!r}')
            self.assertIn(marker, searchable, f'Retrievable chunks lost {marker!r}')
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), doc.meta['upload']['file_sha256'])

    def row(self, model, label, key, value, excerpt, order, page=None):
        return {'model_raw': model, 'category_id': 'tv', 'parameter_key': key,
                'parameter_name_raw': label, 'value_raw': value, 'excerpt': excerpt,
                'block_order': order, 'page': page}

    def with_rows(self, path, doc, rows, **kwargs):
        with patch.object(llm, 'chat', return_value=json.dumps({'records': rows})):
            return uploads.extract_upload(doc, path, use_llm=True, **kwargs)

    def test_row_models_reordered_fields_and_three_distinct_screen_sizes(self):
        rows = [['型号', '音响功率', '分辨率', '刷新率'], ['65C655', '20W', '4K', '120Hz'],
                ['75C655', '40W', '4K', '144Hz'], ['85C655', '60W', '8K', '240Hz']]
        for suffix in ('csv', 'html', 'docx'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix)
                records = self.records(path, doc)
                self.assertEqual(self.values(records, 'refresh_rate'), {'65C655':120, '75C655':144, '85C655':240})
                self.assertEqual(self.values(records, 'speaker_power'), {'65C655':20, '75C655':40, '85C655':60})

    def test_column_models_keep_values_attached_after_field_reordering(self):
        rows = [['参数', 'LE32C11', 'Y49P1A', 'D43A561U'], ['音响功率', '16W', '20W', '12W'],
                ['刷新率', '60Hz', '120Hz', '100Hz'], ['分辨率', '720P', '4K', '1080P']]
        path, doc = self.table(rows)
        records = self.records(path, doc)
        self.assertEqual(self.values(records, 'refresh_rate'), {'LE32C11':60, 'Y49P1A':120, 'D43A561U':100})

    def test_section_title_before_row_model_header_is_not_a_data_header(self):
        rows = [['规格参数表', '', ''], ['型号', '刷新率', '分辨率'],
                ['65C655', '120Hz', '4K'], ['75C655', '144Hz', '4K']]
        for suffix in ('csv', 'docx', 'html'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix)
                self.assertEqual(self.values(self.records(path, doc), 'refresh_rate'), {'65C655':120, '75C655':144})
                self.assert_preserved(path, doc, ['规格参数表', '65C655', '144Hz'])

    def test_section_title_before_column_model_header_keeps_column_mapping(self):
        rows = [['电视技术规格', '', ''], ['参数/型号', '65C655', '75C655'],
                ['分辨率', '4K', '8K'], ['刷新率', '120Hz', '144Hz']]
        path, doc = self.table(rows)
        self.assertEqual(self.values(self.records(path, doc), 'refresh_rate'), {'65C655':120, '75C655':144})

    def test_whitespace_inside_enum_value_is_content_not_a_list_separator(self):
        rows = [['型号', '85C655'], ['面板类型', 'Mini LED'], ['HDMI版本', 'HDMI 2.1'], ['刷新率', '144Hz']]
        for suffix in ('csv', 'docx', 'html'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix)
                records = self.records(path, doc)
                self.assertEqual(self.values(records, 'panel_type'), {'85C655':'Mini LED'})
                self.assertEqual(self.values(records, 'hdmi_version'), {'85C655':'HDMI 2.1'})

    def test_whitespace_cannot_hide_a_physically_incompatible_numeric_unit(self):
        for suffix in ('csv', 'docx', 'html'):
            with self.subTest(format=suffix):
                path, doc = self.table([['型号', '85C655'], ['音响功率', '65 V'], ['分辨率', '4K']], suffix)
                records = self.records(path, doc)
                self.assertEqual(self.values(records, 'speaker_power'), {}, 'Volts were truncated to a bare number and mislabeled watts')
                self.assert_preserved(path, doc, ['65 V'])

    def test_unhandled_scale_unit_must_not_be_silently_reinterpreted(self):
        path, doc = self.table([['型号', '85C655'], ['音响功率', '0.065 kW'], ['分辨率', '4K']])
        records = self.records(path, doc)
        speaker = [r for r in records if r.param_key == 'speaker_power']
        self.assertTrue(not speaker or all(r.value_num == 65 for r in speaker), '0.065 kW became 0.065 W')
        self.assert_preserved(path, doc, ['0.065 kW'])

    def test_number_and_supported_unit_with_space_preserve_literal_raw_value(self):
        path, doc = self.table([['型号', '85C655'], ['音响功率', '65 W'], ['分辨率', '4K']])
        speaker = [r for r in self.records(path, doc) if r.param_key == 'speaker_power']
        self.assertEqual(len(speaker), 1); self.assertEqual(speaker[0].value_num, 65)
        self.assertEqual(speaker[0].value_raw, '65 W', 'Original numeric unit was discarded')

    def test_one_cell_explicitly_lists_two_models_with_shared_specification(self):
        path, doc = self.table([['型号', '65C655 75C655'], ['刷新率', '120Hz'], ['分辨率', '4K']])
        self.assertEqual(self.values(self.records(path, doc), 'refresh_rate'), {'65C655':120, '75C655':120})

    def test_cell_with_ambiguous_multi_values_is_not_collapsed_to_first_number(self):
        path, doc = self.table([['型号', '85C655'], ['刷新率', '120Hz 144Hz'], ['分辨率', '4K']])
        self.assertEqual(self.values(self.records(path, doc), 'refresh_rate'), {})
        self.assert_preserved(path, doc, ['120Hz 144Hz'])

    def test_unconfigured_fields_remain_searchable_but_do_not_become_parameters(self):
        path, doc = self.parse('电视型号：85C655\n刷新率：144Hz\n天线插孔颜色：琥珀色\n存储芯片批号：TEST_ONLY_7Q')
        records = self.records(path, doc)
        self.assertEqual({r.param_key for r in records}, {'refresh_rate'})
        self.assert_preserved(path, doc, ['天线插孔颜色', '琥珀色', 'TEST_ONLY_7Q'])

    def test_model_in_filename_is_not_evidence_of_a_product(self):
        path, doc = self.parse('电视规格资料\n刷新率：144Hz', name='85C655.txt')
        self.assertEqual(self.records(path, doc), [])
        self.assert_preserved(path, doc, ['144Hz'])

    def test_cloud_same_value_on_wrong_parameter_is_not_accepted_from_broad_excerpt(self):
        content = '电视型号85C655的额定消耗功率为120W，音响功率为20W。'
        path, doc = self.parse(content)
        row = self.row('85C655', '音响功率', 'speaker_power', '120W', content, doc.blocks[0].order)
        records = self.with_rows(path, doc, [row])
        self.assertEqual(self.values(records, 'speaker_power'), {}, 'A real value belonging to another field was accepted')

    def test_explicitly_negated_cloud_value_is_not_an_exact_specification(self):
        content = '电视型号85C655的音响功率不是120W，而是20W。'
        path, doc = self.parse(content)
        row = self.row('85C655', '音响功率', 'speaker_power', '120W', content, doc.blocks[0].order)
        self.assertEqual(self.values(self.with_rows(path, doc, [row]), 'speaker_power'), {},
                         'A value explicitly denied in the original became a stored specification')
        self.assert_preserved(path, doc, ['不是120W', '20W'])

    def test_cloud_cannot_drop_the_original_unit_and_invent_the_configured_unit(self):
        for literal in ('65 V', '65-85W', '65 ～ 85 W'):
            with self.subTest(literal=literal):
                content = '电视型号85C655的音响功率为' + literal + '。'
                path, doc = self.parse(content)
                row = self.row('85C655', '音响功率', 'speaker_power', '65', content, doc.blocks[0].order)
                self.assertEqual(self.values(self.with_rows(path, doc, [row]), 'speaker_power'), {},
                                 'A partial number dropped its original unit or range')
                self.assert_preserved(path, doc, [literal])

    def test_cloud_cannot_drop_a_numeric_sign_present_in_the_original(self):
        content = '电视型号85C655的音响功率-65W。'
        path, doc = self.parse(content)
        row = self.row('85C655', '音响功率', 'speaker_power', '65W', content, doc.blocks[0].order)
        records = self.with_rows(path, doc, [row])
        self.assertFalse(any(r.param_key == 'speaker_power' and r.value_num == 65 for r in records),
                         'A numeric substring lost its sign during cloud-candidate verification')
        self.assert_preserved(path, doc, ['-65W'])

    def test_cloud_bound_and_approximation_must_not_become_an_exact_number(self):
        for qualifier in ('不超过', '至少', '约'):
            with self.subTest(qualifier=qualifier):
                content = '电视型号85C655的音响功率' + qualifier + '120W。'
                path, doc = self.parse(content)
                row = self.row('85C655', '音响功率', 'speaker_power', '120W', content, doc.blocks[0].order)
                records = self.with_rows(path, doc, [row])
                self.assertFalse(any(r.param_key == 'speaker_power' and r.value_num == 120 for r in records),
                                 'A bound or approximate value became an exact stored quantity')
                self.assert_preserved(path, doc, [qualifier + '120W'])

    def test_cloud_complete_signed_spaced_and_direct_values_remain_accepted(self):
        cases = [('为', '65 W', 65), ('是', '-65W', -65), ('达到', '120W', 120)]
        for connector, literal, expected in cases:
            with self.subTest(connector=connector, literal=literal):
                content = '电视型号85C655的音响功率' + connector + literal + '。'
                path, doc = self.parse(content)
                row = self.row('85C655', '音响功率', 'speaker_power', literal, content, doc.blocks[0].order)
                self.assertEqual(self.values(self.with_rows(path, doc, [row]), 'speaker_power'),
                                 {'85C655':expected}, 'Evidence verification rejected an explicit complete quantity')
        content = '电视型号85C655的面板类型采用Mini LED。'
        path, doc = self.parse(content)
        row = self.row('85C655', '面板类型', 'panel_type', 'Mini LED', content, doc.blocks[0].order)
        self.assertEqual(self.values(self.with_rows(path, doc, [row]), 'panel_type'), {'85C655':'Mini LED'})

    def test_cloud_cannot_borrow_value_from_another_model_even_when_it_occurs(self):
        content = '电视型号65C655刷新率120Hz；电视型号75C655刷新率144Hz。'
        path, doc = self.parse(content)
        row = self.row('65C655', '刷新率', 'refresh_rate', '144Hz', content, doc.blocks[0].order)
        self.assertEqual(self.with_rows(path, doc, [row]), [])

    def test_cloud_narrow_unambiguous_clauses_are_accepted_for_each_model(self):
        clauses = ['电视型号65C655刷新率120Hz。', '电视型号75C655刷新率144Hz。']
        path, doc = self.parse('\n\n'.join(clauses))
        rows = [self.row(model, '刷新率', 'refresh_rate', value, block.text, block.order)
                for model, value, block in zip(['65C655', '75C655'], ['120Hz', '144Hz'], doc.blocks)]
        self.assertEqual(self.values(self.with_rows(path, doc, rows), 'refresh_rate'), {'65C655':120, '75C655':144})

    def test_pdf_actual_page_number_varies_and_never_uses_a_fixed_sample_page(self):
        import pymupdf
        for physical in (5, 9):
            with self.subTest(physical_page=physical):
                buffer = pymupdf.open()
                for number in range(1, physical+1):
                    page = buffer.new_page()
                    page.insert_text((40, 50), 'This native page is a temporary test of physical source attribution.')
                    if number == physical:
                        page.insert_text((40, 100), '电视型号：75C655。该机刷新率达到144Hz。', fontname='china-s', fontsize=11)
                path, doc = self.parse(buffer.tobytes(), 'pdf'); buffer.close()
                block = next(b for b in doc.blocks if b.page == physical and '144Hz' in b.text)
                row = self.row('75C655', '刷新率', 'refresh_rate', '144Hz', block.text, block.order, physical)
                records = self.with_rows(path, doc, [row])
                actual = [r for r in records if r.param_key == 'refresh_rate']
                self.assertEqual([(r.model_normalized, r.value_num, r.page) for r in actual], [('75C655',144,physical)])
                wrong = dict(row, page=physical-1)
                self.assertEqual(self.with_rows(path, doc, [wrong]), [])
                chunks = chunk_document_by_page(doc, min_chars=1)
                self.assertTrue(all(c.page == physical for c in chunks if '144Hz' in c.text))

    def test_long_body_tail_is_sent_to_cloud_without_truncating_retrievable_text(self):
        markers = ['BEGIN_ONLY_17', 'MIDDLE_ONLY_43', 'TAIL_ONLY_97']
        content = '电视型号85C655的刷新率为144Hz。' + markers[0] + '安装操作甲。'*1800 + markers[1] + '维护说明乙。'*1800 + markers[2]
        path, doc = self.parse(content)
        seen = []
        def cloud(_system, user, *_args, **_kwargs):
            seen.extend(section['text'] for section in json.loads(user)['sections'])
            return '{"records":[]}'
        with patch.object(llm, 'chat', side_effect=cloud):
            uploads.extract_upload(doc, path, use_llm=True)
        self.assertGreater(len(seen), 1)
        for marker in markers:self.assertTrue(any(marker in text for text in seen), 'Cloud extraction lost a long-block tail')
        self.assert_preserved(path, doc, markers)

    def test_failed_cloud_extraction_keeps_original_chunks_and_a_visible_warning(self):
        path, doc = self.parse('电视型号85C655，刷新率达到144Hz。未配置的检修说明TAIL_KEEP_35。')
        with patch.object(llm, 'chat', side_effect=RuntimeError('isolated service failure')):
            records = uploads.extract_upload(doc, path, use_llm=True)
        self.assertEqual(records, [])
        self.assertTrue(any('失败' in w for w in doc.meta['upload']['warnings']))
        self.assert_preserved(path, doc, ['TAIL_KEEP_35', '144Hz'])

    def test_content_limit_rejects_instead_of_publishing_a_silent_prefix(self):
        content = '电视型号85C655。刷新率144Hz。' + '保留原文。'*40
        path = uploads.UPLOAD_ROOT / 'oversize.txt'; path.write_text(content)
        with self.assertRaisesRegex(ValueError, '拆分'):
            uploads.parse_upload(path, path.name, 'tv', limits=replace(uploads.DEFAULT_LIMITS, max_chars=50))
        self.assertEqual(path.read_text(), content)

    def test_cloud_batch_limit_is_explicit_and_original_remains_unchanged(self):
        path, doc = self.parse('电视型号85C655刷新率144Hz。' + '安装说明。'*120)
        limits = replace(uploads.DEFAULT_LIMITS, llm_batch_chars=300, max_llm_batches=1)
        with self.assertRaisesRegex(ValueError, '拆分'):
            uploads.extract_upload(doc, path, use_llm=True, limits=limits)
        self.assert_preserved(path, doc, ['安装说明。'])

    def test_html_visible_preface_before_h1_is_preserved_for_uploaded_documents(self):
        content = '<html><body><main><p>型号85C655的唯一安装前提PREFACE_KEEP_91。</p><h1>后续使用说明</h1><p>刷新率为144Hz。</p></main></body></html>'
        path, doc = self.parse(content, 'html')
        self.assert_preserved(path, doc, ['PREFACE_KEEP_91', '85C655', '144Hz'])

    def test_html_human_visible_short_numeric_content_is_not_treated_as_site_navigation(self):
        content = '<html><body><main><h1>电视型号85C655检修记录</h1><p>校验码如下</p><p>753109</p><p>限值说明：刷新率144Hz。</p></main></body></html>'
        path, doc = self.parse(content, 'html')
        self.assert_preserved(path, doc, ['753109', '144Hz'])

    def test_ambiguous_and_unknown_table_content_is_searchable_when_not_extracted(self):
        rows = [['参数', '85C655'], ['刷新率', '未知，待核对'], ['未配置检修字段', 'DIAGNOSTIC_KEEP_81']]
        path, doc = self.table(rows, 'docx')
        self.assertEqual(self.records(path, doc), [])
        self.assert_preserved(path, doc, ['未知，待核对', 'DIAGNOSTIC_KEEP_81'])

    def test_plain_repeated_digits_are_quantities_not_duplicate_text(self):
        rows = [['型号', '85C655'], ['屏幕尺寸', '55'], ['音响功率', '66'], ['额定消耗功率', '2200']]
        for suffix in ('csv', 'docx', 'html'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix)
                records = self.records(path, doc)
                self.assertEqual(self.values(records, 'screen_size'), {'85C655':55})
                self.assertEqual(self.values(records, 'speaker_power'), {'85C655':66})
                self.assertEqual(self.values(records, 'rated_power'), {'85C655':2200})

    def test_refrigerator_climate_list_remains_one_complete_text_value(self):
        rows = [['型号', 'BCD-205TF1'], ['气候类型', 'SN, N, ST, T'], ['总容积', '205L']]
        for suffix in ('csv', 'docx', 'html'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix, category='refrigerator')
                records = self.records(path, doc)
                self.assertEqual(self.values(records, 'climate_type'), {'BCD205TF1':'SN, N, ST, T'})
                self.assert_preserved(path, doc, ['SN, N, ST, T'])

    def test_native_header_over_40_characters_does_not_hide_a_large_raster_body(self):
        import pymupdf
        from types import SimpleNamespace
        # Make a real raster page body using a temporary PDF render; no image
        # model, download or external font is needed. OCR itself is injected.
        with pymupdf.open() as artwork:
            page = artwork.new_page(width=400, height=500)
            for y in range(20, 481, 40):page.draw_line((10,y), (390,y))
            for x in (10,200,390):page.draw_line((x,20), (x,480))
            page.insert_text((20,65), 'RASTER_ONLY_BODY_33')
            raster = page.get_pixmap().tobytes('png')
        native = 'Native model header 75C655 plus installation requirements, with more than forty readable characters.'
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((40,50), native, fontsize=9)
            page.insert_image(pymupdf.Rect(40,100,540,725), stream=raster)
            payload = pdf.tobytes()
        calls = []
        engine = SimpleNamespace(run=lambda image: calls.append(image.shape) or [('RASTER_ONLY_BODY_33', .99)])
        with patch.object(uploads, '_existing_ocr', return_value=engine):
            path, doc = self.parse(payload, 'pdf')
        self.assertTrue(calls, 'Native text length wrongly prevented large-image OCR')
        self.assertEqual(doc.meta['upload']['ocr_pages'], 1)
        self.assert_preserved(path, doc, ['75C655', 'RASTER_ONLY_BODY_33'])
        self.assertIn(native, doc.meta['_upload_evidence_pages']['1'])

    def test_legacy_eer_label_does_not_become_an_apf_value(self):
        path, doc = self.parse('空调型号：KFR-35GW/YP7Ca+B1\n能效比(EER)：3.21\n额定制冷量：3500W', category='air_conditioner')
        records = self.records(path, doc)
        self.assertEqual(self.values(records, 'apf'), {}, 'EER is a different metric from APF')
        self.assertEqual(self.values(records, 'eer'), {'KFR35GWYP7CAB1':3.21})
        self.assert_preserved(path, doc, ['EER', '3.21'])

    def test_multiplication_does_not_bypass_numeric_unit_compatibility(self):
        path, doc = self.table([['型号','85C655'], ['音响功率','2*10V(±15%)'], ['分辨率','4K']])
        self.assertEqual(self.values(self.records(path, doc), 'speaker_power'), {})
        self.assert_preserved(path, doc, ['2*10V(±15%)'])

    def test_range_does_not_bypass_numeric_unit_compatibility(self):
        path, doc = self.table([['型号','85C655'], ['音响功率','10-20V'], ['分辨率','4K']])
        self.assertEqual(self.values(self.records(path, doc), 'speaker_power'), {})
        self.assert_preserved(path, doc, ['10-20V'])

    def test_signed_numeric_input_keeps_sign_instead_of_silently_becoming_positive(self):
        # Isolated parser fixture, not a claim that this power specification is
        # physically valid. Domain validation is distinct from losing a sign.
        path, doc = self.table([['型号','85C655'], ['音响功率','-65W'], ['分辨率','4K']])
        records = [r for r in self.records(path, doc) if r.param_key == 'speaker_power']
        self.assertEqual([(r.value_raw,r.value_num) for r in records], [('-65W',-65)])

    def test_repeated_column_headers_with_different_models_cannot_share_values(self):
        rows = [['参数','65C655','75C655'], ['刷新率','120Hz','144Hz'],
                ['参数','85C655','98C655'], ['刷新率','60Hz','100Hz']]
        for suffix in ('csv','docx','html'):
            with self.subTest(format=suffix):
                path, doc = self.table(rows, suffix)
                self.assertEqual(self.records(path, doc), [])
                self.assertTrue(any('表头' in warning for warning in doc.meta['upload'].get('warnings', [])))
                self.assert_preserved(path, doc, ['65C655','75C655','85C655','98C655','120Hz','144Hz','60Hz','100Hz'])


class ExtractionCacheFingerprintTests(unittest.TestCase):
    """Dependency changes invalidate extraction, deployment paths/budgets do not."""

    def setUp(self):
        from tclkb.serve.uploads import _extraction_fingerprint
        self.fingerprint = _extraction_fingerprint
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-fingerprint-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rules = {
            'src/tclkb/ingest/pdf_parser.py': b'PARSER_REVISION = 1\n',
            'src/tclkb/ingest/nested/header_rules.py': b'HEADER_POLICY = 1\n',
            'src/tclkb/extract/line_table.py': b'TABLE_POLICY = 1\n',
            'src/tclkb/normalize/values.py': b'UNIT_POLICY = 1\n',
            'src/tclkb/config/schemas.py': b'SCHEMA_REVISION = 1\n',
            'src/tclkb/serve/llm.py': b'PROMPT_REVISION = 1\n',
            'src/tclkb/retrieve/chunker.py': b'CHUNK_POLICY = 1\n',
        }
        self.make_project(self.root / 'first')

    def make_project(self, root):
        for relative, content in self.rules.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def test_each_parser_association_schema_and_chunk_rule_changes_cache_identity(self):
        root = self.root / 'first'
        before = self.fingerprint(root)
        for relative, content in self.rules.items():
            with self.subTest(dependency=relative):
                path = root / relative
                path.write_bytes(content + b'# A meaningful deployment rule revision\n')
                self.assertNotEqual(self.fingerprint(root), before,
                                    'Changed underlying rules could reuse stale wrong extracted values')
                path.write_bytes(content)
                self.assertEqual(self.fingerprint(root), before)

    def test_identical_rules_in_another_checkout_have_the_same_cache_identity(self):
        other = self.root / 'unrelated' / 'deployment-directory'
        self.make_project(other)
        self.assertEqual(self.fingerprint(self.root / 'first'), self.fingerprint(other),
                         'Absolute deployment path needlessly invalidated a reusable extraction')

    def test_embedding_budget_and_usage_changes_do_not_reextract_documents(self):
        root = self.root / 'first'
        budget = root / 'config/embedding_models.json'
        usage = root / 'data/index/embedding_usage.sqlite'
        budget.parent.mkdir(parents=True); usage.parent.mkdir(parents=True)
        budget.write_text('{"token_budget":1000000}')
        usage.write_bytes(b'isolated test usage record: 100')
        before = self.fingerprint(root)
        budget.write_text('{"token_budget":2000000}')
        usage.write_bytes(b'isolated test usage record: 900')
        self.assertEqual(self.fingerprint(root), before,
                         'Embedding quota edits must not discard verified parameter extraction')


if __name__ == '__main__':
    unittest.main(verbosity=2)
