"""Actual parse→rules→cloud-cells→validation→chunks, with cloud output injected.

No rule/table extractor is mocked. Fixtures deliberately place the model column
away from column zero, beyond the current rules' ownership convention.
"""
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

PROJECT = Path(__file__).resolve().parents[1]
if not (PROJECT/'src/tclkb').is_dir():
    PROJECT = Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0, str(PROJECT/'src'))
from tclkb.ingest import uploads
from tclkb.retrieve.chunker import chunk_document_by_page
from tclkb.serve import llm


class UploadTableIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-table-integration-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(patch.stopall)
        patch.object(uploads, 'ROOT', self.root).start()
        patch.object(uploads, 'UPLOAD_ROOT', self.root).start()
        patch('socket.socket.connect', side_effect=AssertionError('No network')).start()
        patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('No HTTP')).start()
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('No database')).start()
        patch.object(llm, 'chat', side_effect=AssertionError('Inject every cloud response')).start()
        patch.object(llm.LLMConfig, 'from_settings', return_value=llm.LLMConfig()).start()
        self.serial = 0

    def parse(self, body, suffix='csv'):
        self.serial += 1
        path = self.root/f'isolated-{self.serial}.{suffix}'
        path.write_bytes(body.encode('utf-8') if isinstance(body,str) else body)
        before = path.read_bytes()
        doc = uploads.parse_upload(path,path.name,'tv')
        self.assertEqual(path.read_bytes(),before)
        return path,doc,before

    def table(self, rows, suffix='csv'):
        if suffix == 'csv':
            buffer=io.StringIO();csv.writer(buffer).writerows(rows)
            return self.parse(buffer.getvalue(), suffix)
        if suffix == 'html':
            return self.parse(self.html(rows),suffix)
        xml='<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl>'
        xml+=''.join('<w:tr>'+''.join('<w:tc><w:p><w:r><w:t>'+escape(text)+'</w:t></w:r></w:p></w:tc>'
                      for text in row)+'</w:tr>' for row in rows)+'</w:tbl></w:body></w:document>'
        buffer=io.BytesIO()
        with zipfile.ZipFile(buffer,'w') as archive:archive.writestr('word/document.xml',xml)
        return self.parse(buffer.getvalue(),'docx')

    def html(self,rows):
        return '<table>'+''.join('<tr>'+''.join('<td>'+escape(text)+'</td>' for text in row)+'</tr>' for row in rows)+'</table>'

    def shifted(self, key='刷新率', first='120Hz', second='144Hz', extra=False):
        rows=[['编号',key,'型号'],['一',first,'65C655'],['二',second,'85C655']]
        if extra:
            rows[0].append('单位');rows[1].append(extra);rows[2].append(extra)
        return rows

    def assert_preserved(self,path,doc,before,*markers):
        self.assertEqual(path.read_bytes(),before,'Extraction modified the immutable original')
        self.assertEqual(hashlib.sha256(before).hexdigest(),doc.meta['upload']['file_sha256'])
        text='\n'.join(chunk.text for chunk in chunk_document_by_page(doc,min_chars=1))
        self.assertTrue(text)
        for marker in markers:
            self.assertIn(marker,doc.plain_text);self.assertIn(marker,text)

    def call(self,path,doc,entries=None,*,failure=None,limits=uploads.DEFAULT_LIMITS):
        requests=[]
        def cloud(_system,user,*_args,**_kwargs):
            payload=json.loads(user);requests.append(payload)
            if failure:raise failure
            section=payload['sections'][0]
            if section.get('kind')=='table':
                records=entries(section) if callable(entries) else (entries or [])
                return json.dumps({'records':records})
            return '{"records":[]}'
        with patch.object(llm,'chat',side_effect=cloud):
            result=uploads.extract_upload(doc,path,use_llm=True,limits=limits)
        return result,requests

    def good(self,section,*,model='65C655',row=1,key='refresh_rate',**changes):
        entry=dict(table_id=section['table_id'],model_raw=model,parameter_key=key,
                   model_cell=[row,2],parameter_cell=[0,1],value_cell=[row,1],orientation='model_in_row')
        entry.update(changes);return entry

    def test_fallback_recovers_real_missed_shifted_model_layout_across_formats(self):
        for suffix in ('csv','docx','html'):
            with self.subTest(format=suffix):
                path,doc,before=self.table(self.shifted(),suffix)
                self.assertEqual(uploads.extract_upload(doc,path,use_llm=False),[])
                records,requests=self.call(path,doc,lambda section:[self.good(section),self.good(section,model='85C655',row=2)])
                self.assertEqual({r.model_normalized:r.value_num for r in records},{'65C655':120,'85C655':144})
                self.assertTrue(all(r.table_source=='upload_cloud_table' for r in records))
                self.assertEqual(len(requests),1)
                self.assertEqual(doc.meta['upload']['llm_table_batches'],1)
                self.assert_preserved(path,doc,before,'65C655','85C655','144Hz')

    def test_wrong_coordinates_cannot_borrow_another_models_real_value(self):
        path,doc,before=self.table(self.shifted())
        records,_requests=self.call(path,doc,lambda section:[self.good(section,value_cell=[2,1])])
        self.assertEqual(records,[])
        self.assertTrue(any('核验' in warning for warning in doc.meta['upload']['warnings']))
        self.assert_preserved(path,doc,before,'120Hz','144Hz')

    def test_cross_table_and_unknown_parameter_candidates_are_rejected(self):
        path,doc,before=self.table(self.shifted())
        records,_requests=self.call(path,doc,lambda section:[self.good(section,table_id='other-table'),
                self.good(section,key='unconfigured_cloud_field')])
        self.assertEqual(records,[])
        self.assert_preserved(path,doc,before,'65C655','144Hz')

    def test_wrong_unit_in_original_value_is_not_reinterpreted_after_cloud_binding(self):
        path,doc,before=self.table(self.shifted('音响功率','65 V','75 V'))
        records,_requests=self.call(path,doc,lambda section:[self.good(section,key='speaker_power')])
        self.assertEqual(records,[])
        self.assert_preserved(path,doc,before,'65 V','75 V')

    def test_separate_unit_column_is_verified_in_the_cloud_fallback(self):
        for unit,expected in [('V',[]),('W',[65])]:
            with self.subTest(unit=unit):
                path,doc,before=self.table(self.shifted('音响功率','65','75',unit))
                records,_requests=self.call(path,doc,lambda section:[self.good(section,key='speaker_power')])
                self.assertEqual([r.value_num for r in records],expected)
                self.assert_preserved(path,doc,before,unit,'65C655')

    def test_existing_rules_cannot_bypass_explicit_source_unit_conflicts(self):
        path,doc,before=self.table([['参数','单位','65C655','85C655'],['音响功率','V','65','75']])
        for use_cloud in (False,True):
            with self.subTest(use_cloud=use_cloud):
                if use_cloud:records,_requests=self.call(path,doc)
                else:records=uploads.extract_upload(doc,path,use_llm=False)
                self.assertEqual(records,[],'Legacy rule values bypassed the explicit source-unit guard')
        self.assert_preserved(path,doc,before,'音响功率','V','65')

    def test_cloud_failure_keeps_all_original_text_and_visible_warning(self):
        path,doc,before=self.table(self.shifted())
        records,requests=self.call(path,doc,failure=RuntimeError('isolated failure'))
        self.assertEqual(records,[]);self.assertEqual(len(requests),1)
        self.assertTrue(any('表格抽取失败' in warning for warning in doc.meta['upload']['warnings']))
        self.assert_preserved(path,doc,before,'65C655','85C655','120Hz','144Hz')

    def test_unknown_field_text_is_searchable_without_an_invented_parameter(self):
        rows=self.shifted();rows[0].append('未配置检修说明')
        rows[1].append('UNKNOWN_TEXT_KEEP_73');rows[2].append('检查原文')
        path,doc,before=self.table(rows)
        records,requests=self.call(path,doc,lambda section:[self.good(section,key='unknown_field')])
        self.assertEqual(records,[])
        self.assertTrue(any(cell['text']=='UNKNOWN_TEXT_KEEP_73' for cell in requests[0]['sections'][0]['cells']))
        self.assert_preserved(path,doc,before,'UNKNOWN_TEXT_KEEP_73')

    def test_total_24_batch_limit_is_shared_by_tables_and_prose(self):
        body='<html><body>'+''.join(self.html(self.shifted()) for _ in range(25))
        body+='<p>电视型号65C655的刷新率为120Hz。PROSE_AFTER_CAP_KEEP_29。</p></body></html>'
        path,doc,before=self.parse(body,'html')
        records,requests=self.call(path,doc)
        self.assertEqual(records,[]);self.assertEqual(len(requests),24)
        self.assertEqual(doc.meta['upload']['llm_batches'],24)
        self.assertTrue(all(request['sections'][0].get('kind')=='table' for request in requests))
        self.assertTrue(any('24批上限' in warning for warning in doc.meta['upload']['warnings']))
        self.assert_preserved(path,doc,before,'PROSE_AFTER_CAP_KEEP_29','144Hz')

    def test_oversize_table_is_explicitly_skipped_without_truncating_original(self):
        rows=self.shifted();rows[0].append('未配置原文');rows[1].append('OVERSIZE_KEEP_31'+'检修内容。'*7000);rows[2].append('END_KEEP_87')
        path,doc,before=self.table(rows)
        records,requests=self.call(path,doc)
        self.assertEqual(records,[]);self.assertEqual(requests,[])
        self.assertTrue(any('表格超过云端单批范围' in warning for warning in doc.meta['upload']['warnings']))
        self.assert_preserved(path,doc,before,'OVERSIZE_KEEP_31','END_KEEP_87')


if __name__=='__main__':unittest.main(verbosity=2)
