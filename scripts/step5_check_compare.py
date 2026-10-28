#!/usr/bin/env python3
"""Independent comparison regressions. Real route/ask, fake SELECT-only DB.

No server, actual DB, model request, embeddings or index initialization.
"""
from __future__ import annotations
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from tclkb.serve import pipeline
from tclkb.serve.router import route
from tclkb.normalize.model import resolve


PRODUCTS = [
    {'id': 101, 'category_id':'refrigerator', 'model':'BCD-185WF2',
     'model_normalized':'BCD185WF2', 'series':'', 'size_hint':''},
    {'id': 102, 'category_id':'refrigerator', 'model':'BCD-205TF1',
     'model_normalized':'BCD205TF1', 'series':'', 'size_hint':''},
]


def parameter(product, key, raw, *, text=None, num=None, name=None, page=11,
              document_id=201, excerpt=None, unit='',
              source_path='data/raw/manuals/manual.pdf', doc_type='manual'):
    return {'product_id':product['id'], 'model':product['model_normalized'],
            'model_raw':product['model'], 'category_id':product['category_id'],
            'param_key':key, 'value_text':text, 'value_num':num, 'value_raw':raw,
            'page':page, 'value_source':'manual', 'confidence':.95,
            'document_id':document_id, 'doc_title':product['model']+'说明书',
            'source_url':'https://source.invalid/manual.pdf',
            'text':excerpt if excerpt is not None else f'{product["model"]} {name or key} {raw}',
            'param_name':name or key, 'unit':unit,
            'source_path':source_path,'doc_type':doc_type}


ROWS = [parameter(PRODUCTS[0], 'total_volume', '185L', text='185L', num=185,
                  name='总容积', unit='L'),
        parameter(PRODUCTS[1], 'total_volume', '205L', text='205L', num=205,
                  name='总容积', document_id=202, page=12, unit='L')]


class SelectOnlyDB:
    """Fake transport preserves real SQL construction and mapping code."""
    def __init__(self, products=PRODUCTS, rows=ROWS):
        self.products = deepcopy(products)
        self.rows = deepcopy(rows)
        self.calls = []
        self.pending = []

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return self

    def execute(self, sql, args):
        if not sql.lstrip().upper().startswith('SELECT'):
            raise AssertionError('Comparison must be SELECT-only')
        self.calls.append((sql, deepcopy(args)))
        if 'JOIN product_parameters' in sql:
            chosen = [row for row in self.rows if row['product_id'] in args[0]]
            if len(args)>1:
                chosen = [row for row in chosen if row['param_key'] in args[1]]
            fields=('model','model_raw','category_id','param_key','value_text',
                    'value_num','value_raw','page','value_source','confidence',
                    'document_id','doc_title','source_url','text','param_name','unit',
                    'source_path','doc_type')
            self.pending = [tuple(row[field] for field in fields) for row in chosen]
        else:
            chosen = [product for product in self.products
                      if product['model_normalized'] in args[0]]
            if len(args)>1:
                chosen = [product for product in chosen if product['category_id']==args[1]]
            self.pending = [tuple(product.get(field) for field in
                ('id','category_id','model','model_normalized','series','size_hint'))
                for product in chosen]

    def fetchall(self): return self.pending


class CompareChecks(unittest.TestCase):
    def setUp(self):
        guards = [
            patch.object(pipeline, 'get_pipeline', side_effect=AssertionError('Index initialization forbidden')),
            patch('tclkb.serve.llm.chat', side_effect=AssertionError('LLM forbidden')),
            patch('tclkb.retrieve.embedding.CloudEmbedding.encode', side_effect=AssertionError('Embedding forbidden')),
            patch('tclkb.retrieve.embedding.CloudEmbedding.query', side_effect=AssertionError('Query embedding forbidden')),
            patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('HTTP forbidden')),
            patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real PG forbidden')),
            patch('tclkb.storage.pg.load_env'),
        ]
        for guard in guards:
            guard.start()
            self.addCleanup(guard.stop)

    @contextmanager
    def database(self, products=PRODUCTS, rows=ROWS):
        database = SelectOnlyDB(products, rows)
        with patch('tclkb.storage.pg.connect', return_value=database):
            yield database

    def test_known_two_products_actual_route_ask_and_complete_provenance(self):
        question='对比BCD-185WF2和BCD-205TF1'
        self.assertEqual(route(question).intent, 'compare')
        with self.database() as db:
            answer = pipeline.ask(question)
        self.assertEqual(answer.intent, 'compare')
        self.assertFalse(answer.refused)
        self.assertIn('| 参数 | BCD-185WF2 | BCD-205TF1 |', answer.text)
        self.assertIn('| 总容积 | 185L（第 11 页） [1] | 205L（第 12 页） [2] |', answer.text)
        self.assertEqual(len(answer.sources), 2)
        self.assertEqual({(source['model'],source['param_key'],source['page'],source['document_id'])
                          for source in answer.sources},
                         {('BCD185WF2','total_volume',11,201), ('BCD205TF1','total_volume',12,202)})
        self.assertTrue(all(source['doc_title'] and source['text'] for source in answer.sources))
        # Each visible citation ordinal indexes the matching immutable source,
        # including column ownership, not merely an equal aggregate count.
        self.assertEqual((answer.sources[0]['model'],answer.sources[0]['document_id']),('BCD185WF2',201))
        self.assertEqual((answer.sources[1]['model'],answer.sources[1]['document_id']),('BCD205TF1',202))
        self.assertEqual(len(db.calls),2)

    def test_one_sided_parameter_stays_unknown_with_no_negative_claim(self):
        rows = [*ROWS, parameter(PRODUCTS[0], 'noise_level', '39dB',text='39dB',
                                num=39,name='噪音',unit='dB')]
        with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertFalse(answer.refused)
        self.assertIn('共同收录参数',answer.text)
        self.assertIn('单方收录或缺失参数',answer.text)
        self.assertIn('| 噪音 | 39dB（第 11 页） [3] | 资料未收录 |',answer.text)
        self.assertEqual((answer.sources[2]['model'],answer.sources[2]['param_key']),
                         ('BCD185WF2','noise_level'))
        self.assertNotIn('不支持',answer.text)
        self.assertEqual(len(answer.sources),3)

    def test_explicit_field_filter_and_implicit_two_product_comparison(self):
        rows=[*ROWS,parameter(PRODUCTS[0],'noise_level','39dB',text='39dB',name='噪音')]
        question='BCD-185WF2和BCD-205TF1总容积是多少'
        planned=route(question)
        self.assertEqual((planned.intent,planned.param_keys),('compare',['total_volume']))
        with self.database(rows=rows) as db: answer=pipeline.ask(question)
        self.assertNotIn('噪音',answer.text)
        self.assertEqual({source['param_key'] for source in answer.sources},{'total_volume'})
        self.assertEqual(db.calls[-1][1],[[101,102],['total_volume']])

    def test_unknown_model_refuses_without_partial_comparison(self):
        with self.database() as db:
            answer=pipeline.ask('对比BCD-185WF2和BCD-999XYZ')
        self.assertTrue(answer.refused)
        self.assertIn('BCD999XYZ',answer.text)
        self.assertNotIn('185L',answer.text)
        self.assertEqual(answer.sources,[])
        self.assertEqual(len(db.calls),1)

    def test_short_unknown_series_never_substitutes_existing_sizes(self):
        sized=[{'id':301,'category_id':'tv','model':'55C11','model_normalized':'55C11',
                'series':'C11','size_hint':'55'},
               {'id':302,'category_id':'tv','model':'65C12','model_normalized':'65C12',
                'series':'C12','size_hint':'65'}]
        with self.database(products=sized,rows=[]) as db:
            answer=pipeline.ask('对比C11和C12')
        self.assertTrue(answer.refused)
        self.assertEqual(answer.sources,[])
        self.assertEqual(db.calls[0][1],[['C11','C12']])
        self.assertNotIn('series =',db.calls[0][0])
        self.assertNotIn('LIKE',db.calls[0][0].upper())

    def test_cross_category_homonym_refuses_instead_of_picking_yaml_order(self):
        products=[{'id':301,'category_id':'tv','model':'55T7E','model_normalized':'55T7E'},
                  {'id':302,'category_id':'monitor','model':'55T7E','model_normalized':'55T7E'},
                  {'id':303,'category_id':'tv','model':'65T7E','model_normalized':'65T7E'}]
        planned=route('对比55T7E和65T7E')
        self.assertEqual(planned.intent,'compare')
        self.assertEqual(planned.category_id,'')
        with self.database(products=products,rows=[]) as db:
            answer=pipeline.ask('对比55T7E和65T7E')
        self.assertTrue(answer.refused)
        self.assertEqual(answer.sources,[])
        self.assertEqual(len(db.calls),1)

    def test_zero_and_false_original_values_are_not_treated_as_missing(self):
        rows=[parameter(PRODUCTS[0],'noise_level',0,text='',num=0,name='测试零值'),
              parameter(PRODUCTS[1],'noise_level',False,text=False,name='测试零值')]
        with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertFalse(answer.refused)
        self.assertIn('| 测试零值 | 0（第 11 页） [1] | False（第 11 页） [2] |',answer.text)
        self.assertNotIn('资料未收录',answer.text)
        self.assertEqual(len(answer.sources),2)

    def test_record_without_source_is_hidden_and_not_in_sources(self):
        rows=[ROWS[0],parameter(PRODUCTS[1],'total_volume','SECRET_UNSOURCED_205L',
                               text='SECRET_UNSOURCED_205L',document_id=None,name='总容积')]
        with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertNotIn('SECRET_UNSOURCED',answer.text)
        self.assertIn('资料未收录',answer.text)
        self.assertEqual(len(answer.sources),1)
        self.assertTrue(any('出处' in warning for warning in answer.warnings))
        rows=[parameter(PRODUCTS[0],'total_volume','185L',document_id=None),
              parameter(PRODUCTS[1],'total_volume','205L',excerpt='')]
        with self.database(rows=rows): missing=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertTrue(missing.refused)
        self.assertEqual(missing.sources,[])
        self.assertNotIn('185L',missing.text)
        self.assertNotIn('205L',missing.text)

    def test_missing_all_parameters_refuses(self):
        with self.database(rows=[]): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertTrue(answer.refused)
        self.assertEqual(answer.sources,[])

    def test_pdf_source_without_valid_page_is_not_a_displayable_fact(self):
        for page in (None,0,-1,False,'11'):
            with self.subTest(page=page):
                rows=[ROWS[0],parameter(PRODUCTS[1],'total_volume','UNLOCATED_PDF_205L',
                    text='UNLOCATED_PDF_205L',name='总容积',page=page)]
                with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
                self.assertNotIn('UNLOCATED_PDF',answer.text)
                self.assertIn('资料未收录',answer.text)
                self.assertEqual(len(answer.sources),1)
                self.assertEqual(answer.sources[0]['model'],'BCD185WF2')

    def test_text_source_without_page_is_valid_without_inventing_page_one(self):
        rows=[parameter(PRODUCTS[0],'total_volume','185L',text='185L',name='总容积',
                        page=None,source_path='data/raw/uploads/manual.txt',doc_type='other'),
              parameter(PRODUCTS[1],'total_volume','205L',text='205L',name='总容积',
                        page=None,source_path='data/raw/uploads/manual.txt',doc_type='other')]
        with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertFalse(answer.refused)
        self.assertIn('| 总容积 | 185L [1] | 205L [2] |',answer.text)
        self.assertNotIn('第 1 页',answer.text)
        self.assertTrue(all(source['page'] is None for source in answer.sources))

    def test_http_compare_adds_source_urls_without_loading_pipeline_or_starting_worker(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app

        def add_links(index,sources):
            self.assertIsNone(index)
            for source in sources:
                source['open_url']=f'/api/documents/db:{source["document_id"]}/file#page={source["page"]}'

        # Do not enter TestClient as a context manager: no lifespan/startup,
        # background import worker, warmup, filesystem state or real service.
        with (self.database() as db,
              patch.object(pipeline,'get_pipeline',side_effect=AssertionError('SQL API must never load retrieval')) as get_index,
              patch('tclkb.serve.uploads.get_manager',side_effect=AssertionError('No startup/worker')) as worker,
              patch('tclkb.serve.catalog.source_links',side_effect=add_links) as links):
            client=TestClient(create_app())
            try:
                response=client.post('/api/ask',json={'question':'对比BCD-185WF2和BCD-205TF1'})
            finally:
                client.close()
        self.assertEqual(response.status_code,200,response.text)
        body=response.json()
        self.assertEqual(body['intent'],'compare')
        self.assertFalse(body['refused'])
        self.assertEqual(len(db.calls),2)
        links.assert_called_once()
        get_index.assert_not_called()
        worker.assert_not_called()
        self.assertEqual([source['open_url'] for source in body['sources']],
                         ['/api/documents/db:201/file#page=11','/api/documents/db:202/file#page=12'])
        self.assertIn('185L（第 11 页） [1]',body['text'])
        self.assertIn('205L（第 12 页） [2]',body['text'])

    def test_duplicate_product_identity_in_same_category_is_not_arbitrarily_selected(self):
        products=[*PRODUCTS,dict(PRODUCTS[0],id=999)]
        with self.database(products=products) as db:
            answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        self.assertTrue(answer.refused)
        self.assertEqual(answer.sources,[])
        self.assertEqual(len(db.calls),1)

    def test_comparison_sql_uses_bound_arrays_never_value_interpolation(self):
        models=resolve('BCD-185WF2 BCD-205TF1',default_category='refrigerator')
        malicious="total_volume') OR TRUE --"
        with self.database() as db:
            products=pipeline._compare_products(models,'refrigerator')
            rows,_sql=pipeline._query_compare_rows(products,[malicious])
        self.assertEqual(rows,[])
        self.assertEqual(db.calls[0][1],[['BCD185WF2','BCD205TF1'],'refrigerator'])
        self.assertEqual(db.calls[1][1],[[101,102],[malicious]])
        for sql,args in db.calls:
            self.assertTrue(sql.lstrip().startswith('SELECT'))
            self.assertIn('ANY(%s)',sql)
            self.assertNotIn(malicious,sql)
            self.assertNotIn('BCD185WF2',sql)

    def test_markdown_table_escapes_pipes_and_real_line_breaks(self):
        value='A|B'+chr(13)+chr(10)+'C'+chr(10)+'D'
        name='尺寸|说明'+chr(10)+'第二行'
        rows=[parameter(PRODUCTS[0],'dimensions',value,text=value,name=name),
              parameter(PRODUCTS[1],'dimensions','E|F',text='E|F',name=name)]
        with self.database(rows=rows): answer=pipeline.ask('对比BCD-185WF2和BCD-205TF1')
        # A safe space or <br> is acceptable; the input must not create extra
        # Markdown rows/cells and no visible source token may disappear.
        safe=answer.text.replace('<br>',' ')
        slash=chr(92)
        self.assertIn('尺寸'+slash+'|说明 第二行',safe)
        self.assertIn('A'+slash+'|B C D',safe)
        self.assertIn('E'+slash+'|F',safe)
        self.assertNotIn(slash*2+'|',safe,'Two backslashes leave the following pipe unescaped')
        self.assertNotIn(chr(13),answer.text)
        table_lines=[line for line in answer.text.splitlines() if line.startswith('|')]
        self.assertEqual(len(table_lines),3)
        self.assertEqual(sum(1 for char_index,char in enumerate(table_lines[-1])
                             if char=='|' and (char_index==0 or table_lines[-1][char_index-1]!=slash)),4)


if __name__=='__main__':
    unittest.main(verbosity=2)
