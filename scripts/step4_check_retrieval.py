#!/usr/bin/env python3
"""Retrieval regressions: genuine cloud vectors, identity boundaries, stale cache."""
from __future__ import annotations
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"src"))
from tclkb.retrieve.bm25 import BM25Index
from tclkb.retrieve.chunker import Chunk
from tclkb.retrieve.embedding import CloudEmbedding
from tclkb.retrieve.hybrid import (HybridIndex, METADATA_PATH, VECTOR_PATH,
                                  identifiers_match, has_exact_code, fault_codes)
from tclkb.serve.router import route


class RetrievalChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bm25=BM25Index.load(ROOT/"data/index/bm25.json")
        from types import SimpleNamespace
        from tclkb.config.loader import load_settings
        meta=json.loads(METADATA_PATH.read_text())
        cfg=load_settings().models.embedding.model_copy(update={"name":meta["model_id"],
             "base_url":meta["base_url"], "dimensions":meta["dimension"]})
        cls.index=HybridIndex.load(cls.bm25, embedding=CloudEmbedding(cfg))
        if cls.index.vectors is None:
            raise RuntimeError(cls.index.unavailable_reason)

    def _mock_embedder(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return CloudEmbedding(budget_ledger=Path(temporary.name) / "usage.sqlite")

    def test_fault_ascii_boundaries_and_chinese_adjacency(self):
        self.assertTrue(has_exact_code("故障E5表示配置异常", "E5"))
        for text in ["E50故障", "XE5", "E5A", "E51故障", "E5.1表示测试",
                     "KFR-35GW/E5 使用说明"]:
            self.assertFalse(has_exact_code(text,"E5"),text)

    def test_parallel_codes_share_query_and_corpus_semantics(self):
        self.assertEqual(fault_codes("空调故障E5/E6怎么办"),["E5","E6"])
        self.assertTrue(has_exact_code("故障E5/E6，请查说明书", "E5"))
        self.assertTrue(has_exact_code("故障E5/E6，请查说明书", "E6"))
        self.assertEqual(fault_codes("KFR-35GW/E5 出现故障"),[])

    def test_explicit_fault_category_does_not_become_tv(self):
        for question in ["空调显示 E5 是什么意思","空调故障E5/E6怎么办",
                         "空调报E5是什么问题","空调报 E5 怎么办"]:
            result=route(question)
            self.assertEqual((result.intent,result.category_id),("doc_qa","air_conditioner"))
            self.assertFalse(any(m.normalized in {"E5","E6","E5E6"} for m in result.models))

    def test_short_tv_model_is_not_a_fault_code(self):
        from tclkb.retrieve.hybrid import query_identifiers
        self.assertEqual(fault_codes("C11显示效果怎么样"),[])
        result=route("C11显示效果怎么样")
        self.assertIn("C11",[m.normalized for m in result.models])
        models,codes=query_identifiers("C11显示E5是什么意思")
        self.assertIn("C11",models)
        self.assertEqual(codes,["E5"])
        result=route("C11显示E5是什么意思")
        self.assertIn("C11",[m.normalized for m in result.models])

    def test_fault_code_word_orders_and_negative_model_context(self):
        # Shared query/corpus boundaries still apply when the code comes first.
        for question, expected in [
            ("E0故障码是什么问题", ["E0"]),
            ("E5是什么故障", ["E5"]),
            ("空调显示E5是什么意思", ["E5"]),
            ("故障代码为：E0", ["E0"]),
            ("C11的故障", []),
            ("C11显示效果怎么样", []),
            ("E5.1是什么故障", []),
            ("KFR-35GW/E5是什么故障", []),
        ]:
            with self.subTest(question=question):
                self.assertEqual(fault_codes(question), expected)

    def test_complete_model_identity_and_size(self):
        self.assertTrue(identifiers_match(Chunk("",doc_title="55T7E"),["55T7E"],[]))
        for title in ["85T7E","155T7E","55T7EPRO"]:
            self.assertFalse(identifiers_match(Chunk("",doc_title=title),["55T7E"],[]))
        self.assertFalse(identifiers_match(Chunk("",doc_title="55C11"),["C11"],[]))

    def test_multi_model_tv_title_and_ac_slash_parentheses(self):
        self.assertTrue(identifiers_match(Chunk("",doc_title=
            "L46V7600A-3D/L55V7600A-3D/L42H6600A-3D"),["L55V7600A3D"],[]))
        self.assertTrue(identifiers_match(Chunk("",doc_title=
            "KFRd-72GW/D-FH11Bp(B3)(WIFI)"),["KFRD72GWDFH11BPB3WIFI"],[]))

    def test_real_e5_e6_sources_are_exact_and_category_safe(self):
        for code in ["E5","E6"]:
            hits=self.index.search("空调显示 "+code+" 是什么意思",5,
                                   {"category_id":"air_conditioner"})
            self.assertTrue(hits,code)
            for chunk,score in hits:
                self.assertEqual(chunk.category_id,"air_conditioner")
                self.assertTrue(has_exact_code(chunk.text,code))
                self.assertTrue(chunk.source_url)
                self.assertIsNotNone(chunk.page)

    def test_unknown_code_has_no_borrowed_evidence(self):
        self.assertEqual(self.index.search("空调显示 E9999 是什么意思",5,
                                          {"category_id":"air_conditioner"}),[])

    def test_empty_query_and_category_filter(self):
        self.assertEqual(self.index.search("  "),[])
        hits=self.index.search("电视怎么连接网络",5,{"category_id":"tv"})
        self.assertTrue(hits)
        self.assertTrue(all(c.category_id=="tv" for c,_ in hits))

    def test_real_vector_dimensions_and_normalization(self):
        import numpy as np
        self.assertEqual(self.index.vectors.shape,(len(self.bm25.chunks),1024))
        self.assertTrue(np.isfinite(self.index.vectors).all())
        self.assertTrue(np.allclose(np.linalg.norm(self.index.vectors,axis=1),1,atol=1e-4))
        self.assertEqual(self.index.stats()["vector_count"],len(self.bm25.chunks))

    def test_stale_or_corrupt_metadata_degrades_explicitly(self):
        original=json.loads(METADATA_PATH.read_text())
        for key,value in [("schema_version",999),("corpus_sha256","stale"),
                          ("vectors_sha256","corrupt")]:
            meta={**original,key:value}
            with tempfile.TemporaryDirectory() as directory:
                path=Path(directory)/"meta.json"
                path.write_text(json.dumps(meta))
                degraded=HybridIndex.load(self.bm25,VECTOR_PATH,path,embedding=self.index.embedding)
                self.assertIsNone(degraded.vectors)
                self.assertTrue(degraded.unavailable_reason)
                self.assertEqual(degraded.stats()["retrieval_mode"],"bm25_fallback")

    def test_model_provider_is_cloud_only(self):
        from types import SimpleNamespace
        with self.assertRaises(ValueError):
            CloudEmbedding(SimpleNamespace(provider="disabled"))
        cfg=CloudEmbedding()
        self.assertEqual(cfg.model_id,"qwen3.7-text-embedding-flash")
        self.assertEqual(cfg.dimension,1024)
        self.assertEqual(cfg.metadata()["provider"],"cloud")
        self.assertNotIn("model_path",cfg.metadata())

    def test_cloud_response_order_normalization_and_protocol(self):
        import io
        import numpy as np
        cfg=self._mock_embedder()
        raw={"data":[{"index":1,"embedding":[0.,2.]+[0.]*(cfg.dimension-2)},
                     {"index":0,"embedding":[3.,0.]+[0.]*(cfg.dimension-2)}]}
        with patch("tclkb.storage.pg.load_env"),patch.dict("os.environ",{cfg.api_key_env:"test-key"}):
            with patch("urllib.request.OpenerDirector.open",return_value=io.BytesIO(json.dumps(raw).encode())) as call:
                result=cfg.encode(["第一条","第二条"])
        self.assertTrue(np.array_equal(result[:,:2],np.eye(2)))
        request=call.call_args.args[0]
        body=json.loads(request.data)
        self.assertEqual(body["model"],"qwen3.7-text-embedding-flash")
        self.assertEqual(body["dimensions"],1024)
        self.assertEqual(body["encoding_format"],"float")
        self.assertTrue(request.full_url.endswith("/embeddings"))

    def test_cloud_rejects_malformed_responses(self):
        import io
        cfg=self._mock_embedder()
        for raw in [None,{"data":None},{"data":[{"index":0}]},
                    {"data":[]},{"data":[{"index":0,"embedding":[1.,2.]}]},
                    {"data":[{"index":0,"embedding":[1e30]*cfg.dimension}]},
                    {"data":[{"index":0,"embedding":[0.]*cfg.dimension}]}]:
            with patch("tclkb.storage.pg.load_env"),patch.dict("os.environ",{cfg.api_key_env:"test-key"}):
                with patch("urllib.request.OpenerDirector.open",return_value=io.BytesIO(json.dumps(raw).encode())):
                    with self.assertRaises(ValueError):cfg.encode(["问题"])


    def test_redirects_never_forward_credentials(self):
        import io
        import urllib.request
        import urllib.response
        from email.message import Message
        from tclkb.retrieve.embedding import NoRedirect
        cfg=self._mock_embedder()
        for target in ["https://unrelated.invalid/embeddings","http://unrelated.invalid/embeddings"]:
            seen=[]
            class DummyHTTPS(urllib.request.HTTPSHandler):
                def https_open(self,request):
                    seen.append(request)
                    headers=Message();headers["Location"]=target
                    response=urllib.response.addinfourl(io.BytesIO(b""),headers,request.full_url,302)
                    response.msg="Found"
                    return response
            class DummyHTTP(urllib.request.HTTPHandler):
                def http_open(self,request):
                    raise AssertionError("HTTP downgrade must never be attempted")
            opener=urllib.request.build_opener(NoRedirect(),DummyHTTPS(),DummyHTTP())
            with patch("tclkb.storage.pg.load_env"),patch.dict("os.environ",{cfg.api_key_env:"dummy-secret"}):
                with patch("urllib.request.build_opener",return_value=opener):
                    with self.assertRaisesRegex(RuntimeError,"HTTP 302"):
                        cfg.encode(["仅测试重定向，不实际联网"])
            self.assertEqual(len(seen),1)
            self.assertEqual(seen[0].full_url,cfg.base_url+"/embeddings")
            self.assertEqual(seen[0].get_header("Authorization"),"Bearer dummy-secret")

    def test_param_branch_works_without_retrieval_index(self):
        from tclkb.serve import pipeline
        state=dict(pipeline._PIPELINE)
        try:
            pipeline._PIPELINE.clear()
            pipeline._PIPELINE.update({"index":None,"llm":None})
            expected=pipeline.Answer("BCD-205TF1 的总容积是多少","param_query",text="205L")
            with patch.object(pipeline,"_answer_param",return_value=expected) as param:
                self.assertIs(pipeline.ask(expected.question),expected)
                param.assert_called_once()
        finally:
            pipeline._PIPELINE.clear();pipeline._PIPELINE.update(state)

    def test_no_evidence_refuses_before_generation(self):
        from tclkb.serve import pipeline
        result=route("空调显示 E9999 是什么意思")
        with patch.object(pipeline.llm_mod,"chat",side_effect=AssertionError("LLM must not run")):
            answer=pipeline._answer_qa(result,result.reason+" 空调显示 E9999 是什么意思",
                                       self.index,None)
        self.assertTrue(answer.refused)
        self.assertEqual(answer.sources,[])
        self.assertNotIn("不支持",answer.text)


if __name__=="__main__":
    unittest.main(verbosity=2)
