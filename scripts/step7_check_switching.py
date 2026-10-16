#!/usr/bin/env python3
"""Zero-network integration checks for uploads, partial retrieval and settings."""
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
if not (ROOT/'src/tclkb').is_dir():
    ROOT=Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0,str(ROOT/'src'))
import tempfile
import unittest
from unittest.mock import Mock, patch, MagicMock
import numpy as np
from fastapi.testclient import TestClient
from tclkb.retrieve.bm25 import BM25Index
from tclkb.retrieve.chunker import Chunk
from tclkb.retrieve.hybrid import HybridIndex
from tclkb.serve import pipeline, embedding
from tclkb.serve.uploads import UploadManager

class SwitchingIntegration(unittest.TestCase):
    def setUp(self):
        self.no_network=patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('Real network forbidden'))
        self.no_network.start();self.addCleanup(self.no_network.stop)
        self.no_db=patch('tclkb.storage.pg.connect',side_effect=AssertionError('Real DB forbidden'))
        self.no_db.start();self.addCleanup(self.no_db.stop)

    def test_unprepared_chunks_remain_searchable_despite_semantic_gate(self):
        bm=BM25Index();bm.build([Chunk('冰箱冷冻室温度调整方法',page=3),Chunk('电视网络连接操作说明',page=11)])
        service=Mock();service.query.return_value=np.array([0.,1.],dtype=np.float32)
        index=HybridIndex(bm,np.array([[1.,0.]],dtype=np.float32),embedding=service,
                          vector_chunk_indices=[0],min_similarity=.5,min_query_similarity=.6)
        details=index.search_details('电视网络连接',5)
        self.assertTrue(details)
        found=next(h for h in details if h['chunk'].page==11)
        self.assertIsNone(found['cosine'])
        self.assertEqual(found['mode'],'bm25_unprepared')
        self.assertEqual(index.stats()['semantic_coverage'],{'embedded':1,'total':2})

    def test_partial_mapping_rejects_duplicate_outside_and_misaligned_rows(self):
        bm=BM25Index();bm.build([Chunk('one'),Chunk('two')])
        for rows in ([0,0],[2,1],[-1,1],[0]):
            with self.assertRaises(ValueError):
                HybridIndex(bm,np.ones((2,2),dtype=np.float32),vector_chunk_indices=rows)

    def test_failed_query_keeps_keyword_evidence_and_page(self):
        bm=BM25Index();bm.build([Chunk('电视网络连接操作说明',page=11)])
        service=Mock();service.query.side_effect=RuntimeError('quota unavailable')
        index=HybridIndex(bm,np.array([[1.,0.]],dtype=np.float32),embedding=service)
        hits=index.search_details('电视网络连接',5)
        self.assertTrue(hits);self.assertEqual(hits[0]['chunk'].page,11)
        self.assertEqual(hits[0]['mode'],'bm25_fallback')
        self.assertIsNone(index.vectors)
        index.search_details('电视网络连接',5)
        service.query.assert_called_once()

    def test_upload_completes_and_publishes_text_with_no_vectors(self):
        from tclkb.ingest import uploads as ingestion
        from tclkb.ingest.uif import ParsedDoc
        from tclkb.retrieve.live import manifest
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary).resolve()
            manager=UploadManager(root)
            incoming=root/'new.txt';incoming.write_text('导入资料离线验收：网络设置保留第十一页出处。')
            job,_=manager.enqueue(incoming,'manual.txt')
            chunk=Chunk('网络设置保留第十一页出处',page=11,doc_title='manual')
            bm=BM25Index();bm.build([Chunk('原有资料保持可检索')])
            base=HybridIndex(bm)
            with (patch.object(pipeline,'get_pipeline',return_value={'base_index':base}),
                  patch.object(pipeline,'refresh_live_index') as refresh,
                  patch.object(ingestion,'parse_upload',return_value=ParsedDoc(title='manual')),
                  patch.object(ingestion,'extract_upload',return_value=[]),
                  patch.object(ingestion,'persist_upload',return_value={'document_id':432,'products':0,'parameters':0,'chunks':[chunk]}),
                  patch('tclkb.storage.pg.connect',return_value=MagicMock()),
                  patch('tclkb.retrieve.embedding.CloudEmbedding.encode',side_effect=AssertionError('No paid embedding during upload'))):
                manager._run(job['id'])
            completed=manager.get(job['id'])
            self.assertEqual(completed['status'],'completed')
            self.assertEqual(completed['result']['chunks'],1)
            entry=manifest(root/'index/uploads')['documents']['432']
            self.assertEqual(entry['kind'],'text_only')
            self.assertFalse((root/'index/uploads'/entry['directory']/'vectors.npy').exists())
            refresh.assert_called_once()
            self.assertTrue(any('预算' in text for text in completed['warnings']))

    def test_sql_query_does_not_load_or_call_any_embedding_model(self):
        expected=pipeline.Answer('BCD-205TF1 的总容积是多少','param_query',text='205L')
        with (patch.object(pipeline,'get_pipeline',side_effect=AssertionError('SQL must be independent')),
              patch.object(pipeline,'_answer_param',return_value=expected) as param):
            self.assertIs(pipeline.ask(expected.question),expected)
            param.assert_called_once()

    def test_settings_select_add_budget_never_start_prepare(self):
        from tclkb.serve.app import create_app
        store=Mock();store.state.return_value={'status':'idle','profiles':[]}
        client=TestClient(create_app())
        with patch.object(embedding,'get_model_store',return_value=store):
            for method,path,body in [('post','/api/embedding/select',{'profile_id':'p-example'}),
                                    ('post','/api/embedding/profiles',{'name':'cloud-test','dimensions':512,'token_budget':500}),
                                    ('put','/api/embedding/profiles/p-example/budget',{'token_budget':0})]:
                self.assertEqual(getattr(client,method)(path,json=body).status_code,200)
            store.prepare.assert_not_called();store.resume.assert_not_called()
            self.assertEqual(client.post('/api/embedding/prepare',json={}).status_code,200)
            store.resume.assert_called_once_with()
            self.assertEqual(client.post('/api/embedding/pause',json={}).status_code,200)
            store.pause.assert_called_once_with()

    def test_busy_prepare_is_explicit_conflict(self):
        from tclkb.serve.app import create_app
        from tclkb.retrieve.model_store import BuildBusyError
        store=Mock();store.resume.side_effect=BuildBusyError('internal fixture')
        client=TestClient(create_app())
        with patch.object(embedding,'get_model_store',return_value=store):
            response=client.post('/api/embedding/prepare',json={})
        self.assertEqual(response.status_code,409)
        self.assertNotIn('internal fixture',response.text)

    def test_settings_reject_invalid_and_secret_fields(self):
        from tclkb.serve.app import create_app
        store=Mock();client=TestClient(create_app())
        with patch.object(embedding,'get_model_store',return_value=store):
            for body in ({'name':'bad\nmodel','token_budget':1},
                         {'name':'test','dimensions':0,'token_budget':1},
                         {'name':'test','token_budget':-1},
                         {'name':'test','token_budget':True},
                         {'name':'test','token_budget':1,'api_key':'forbidden'}):
                self.assertEqual(client.post('/api/embedding/profiles',json=body).status_code,422)
            store.add_profile.assert_not_called()

if __name__=='__main__':unittest.main(verbosity=2)
