#!/usr/bin/env python3
"""Independent upload regressions; default runs offline in temporary directories.

No production DB writes, network requests or cloud calls occur in unit mode.
The explicit --real-e2e mode only accepts an existing genuine manual PDF.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import numpy as np

_CANDIDATE_ROOT = Path(__file__).resolve().parents[1]
PROJECT = (_CANDIDATE_ROOT if (_CANDIDATE_ROOT / 'src/tclkb').is_dir()
           else Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb'))
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.retrieve import live
from tclkb.retrieve.bm25 import BM25Index
from tclkb.retrieve.chunker import Chunk
from tclkb.retrieve.hybrid import HybridIndex
from tclkb.retrieve.hybrid import passage_text
from tclkb.serve import pipeline
from tclkb.serve.uploads import UploadManager


class FakeCloud:
    """A deterministic injected service, with calls and failures observable."""
    dimension = 3
    batch_size = 1

    def __init__(self):
        self.calls = []
        self.fail_on_call = None

    def fingerprint(self):
        return 'offline-test-cloud-v1'

    def encode(self, texts):
        self.calls.append(list(texts))
        if self.fail_on_call == len(self.calls):
            raise RuntimeError('simulated cloud outage')
        rows = []
        for text in texts:
            raw = hashlib.sha256(text.encode()).digest()
            vector = np.asarray([raw[0] + 1, raw[1] + 1, raw[2] + 1], dtype=np.float32)
            rows.append(vector / np.linalg.norm(vector))
        return np.stack(rows)

    def query(self, text):
        return self.encode([text])[0]


def sample_chunk(text, model='KFR-51LW/JV2Ea+B2', page=32):
    # Synthetic isolation fixtures never leave a temporary directory or enter PG.
    return Chunk(text=text, doc_title=model, category_id='air_conditioner',
                 doc_type='manual', source_path='temporary-offline-fixture.pdf', page=page)


class LivePublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-upload-acceptance-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = self.root / 'live'
        self.cache = self.root / 'cache.sqlite'
        self.cloud = FakeCloud()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(live, 'CloudEmbedding', return_value=self.cloud).start()
        # A forbidden real DB/network attempt fails loudly; no permissive stubs.
        mock.patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real DB access forbidden in unit mode')).start()
        mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Network forbidden in unit mode')).start()
        chunks = [sample_chunk('旧基线空调说明书，保留所有原始安装操作和维护内容。')]
        bm25 = BM25Index()
        bm25.build(chunks)
        self.base = HybridIndex(bm25, self.cloud.encode(['base']),
                                {'embedding_config_sha256': self.cloud.fingerprint()}, embedding=self.cloud)
        self.cloud.calls.clear()
        self.original_texts = [c.to_dict() for c in self.base.chunks]
        self.original_vectors = self.base.vectors.copy()

    def publish(self, chunks, doc_id):
        return live.publish_document(self.base, chunks, doc_id, store=self.store, cache_path=self.cache)

    def assert_base_preserved(self):
        self.assertEqual([c.to_dict() for c in self.base.chunks], self.original_texts)
        np.testing.assert_array_equal(self.base.vectors, self.original_vectors)

    def test_publish_is_queryable_and_restart_preserves_sources(self):
        chunk = sample_chunk('新增洗衣机排水清理：独有滤网检修步骤，先断电再打开过滤器。')
        active = self.publish([chunk], 101)
        hits = active.bm25.search('独有滤网检修步骤', top_k=3)
        self.assertTrue(any(c.source_path == chunk.source_path and c.page == 32 and c.text == chunk.text
                            for c, _ in hits))
        restored = live.load_live(self.base, self.store)
        self.assertEqual([c.to_dict() for c in active.chunks], [c.to_dict() for c in restored.chunks])
        np.testing.assert_array_equal(active.vectors, restored.vectors)
        self.assertFalse(restored.vectors.flags.writeable)
        self.assert_base_preserved()

    def test_same_document_republication_does_not_charge_or_duplicate(self):
        chunks = [sample_chunk('一次上传的真实服务行为测试文本。')]
        first = self.publish(chunks, 102)
        calls = len(self.cloud.calls)
        manifest_before = (self.store / 'manifest.json').read_bytes()
        second = self.publish(chunks, 102)
        self.assertEqual(len(self.cloud.calls), calls)
        self.assertEqual(len(first.chunks), len(second.chunks))
        self.assertEqual((self.store / 'manifest.json').read_bytes(), manifest_before)
        self.assert_base_preserved()

    def test_duplicate_passages_share_paid_cache_across_documents_and_restarts(self):
        chunks = [sample_chunk('可复用的相同原文片段，来源元数据单独保存。')]
        self.publish(chunks, 103)
        initial_calls = len(self.cloud.calls)
        restored_base = HybridIndex(self.base.bm25, self.base.vectors,
                                    dict(self.base.metadata), embedding=self.cloud)
        active = live.publish_document(restored_base, chunks, 104, store=self.store, cache_path=self.cache)
        self.assertEqual(len(self.cloud.calls), initial_calls)
        self.assertEqual(len(active.chunks), len(self.base.chunks) + 2)
        with sqlite3.connect(self.cache) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM embeddings').fetchone()[0], 1)

    def test_cloud_failure_keeps_manifest_and_retry_reuses_completed_batch(self):
        self.publish([sample_chunk('已有成功发布资料，失败重试不能破坏它。')], 105)
        before = (self.store / 'manifest.json').read_bytes()
        chunks = [sample_chunk('新增甲段，第一次已付费且应缓存。'), sample_chunk('新增乙段，模拟服务临时失败。')]
        self.cloud.fail_on_call = len(self.cloud.calls) + 2
        with self.assertRaisesRegex(RuntimeError, 'simulated cloud outage'):
            self.publish(chunks, 106)
        self.assertEqual((self.store / 'manifest.json').read_bytes(), before)
        count_before_retry = len(self.cloud.calls)
        self.cloud.fail_on_call = None
        active = self.publish(chunks, 106)
        self.assertEqual(len(self.cloud.calls) - count_before_retry, 1, 'Previously completed batch was billed again')
        self.assertEqual(len(active.chunks), len(self.base.chunks) + 3)
        self.assert_base_preserved()

    def test_corrected_document_generation_replaces_old_chunks_and_survives_restart(self):
        original = sample_chunk('旧切片版本缺少原文的最后一段，修复后应安全替换。')
        first = self.publish([original], 107)
        first_entry = live.manifest(self.store)['documents']['107']
        changed = [sample_chunk('重新解析原文件后的完整甲段。'), sample_chunk('重新解析原文件后的完整乙段。')]
        result = self.publish(changed, 107)
        new_entry = live.manifest(self.store)['documents']['107']
        self.assertNotEqual(first_entry['directory'], new_entry['directory'])
        self.assertEqual(len(result.chunks), len(self.base.chunks) + 2, 'An obsolete generation was appended instead of replaced')
        self.assertNotIn(original.text, [c.text for c in result.chunks])
        self.assertEqual([c.text for c in result.chunks[-2:]], [c.text for c in changed])
        self.assertIn(original.text, [c.text for c in first.chunks], 'The previous active object was mutated')
        restarted = live.load_live(self.base, self.store)
        self.assertEqual([c.to_dict() for c in restarted.chunks], [c.to_dict() for c in result.chunks])
        self.assert_base_preserved()

    def test_corrected_physical_page_republishes_metadata_without_rebilling_same_passage(self):
        text = 'L32A71C原文所在物理第十一页，页码修正不应重复计费相同正文。'
        self.publish([sample_chunk(text, page=10)], 113)
        calls = len(self.cloud.calls)
        old_entry = live.manifest(self.store)['documents']['113']
        corrected = self.publish([sample_chunk(text, page=11)], 113)
        self.assertEqual(len(self.cloud.calls), calls)
        self.assertNotEqual(live.manifest(self.store)['documents']['113']['directory'], old_entry['directory'])
        self.assertEqual(corrected.chunks[-1].page, 11)
        self.assertEqual(live.load_live(self.base, self.store).chunks[-1].page, 11)

    def test_failed_replacement_preserves_old_generation_and_resumes_paid_batches(self):
        original = sample_chunk('已有成功原文，更新临时失败时还要能查询和追溯。')
        self.publish([original], 114)
        before = (self.store / 'manifest.json').read_bytes()
        changed = [sample_chunk('修复后的第一段，第一次成功响应已缓存。'), sample_chunk('修复后的第二段，首次调用临时失败。')]
        self.cloud.fail_on_call = len(self.cloud.calls) + 2
        with self.assertRaisesRegex(RuntimeError, 'simulated cloud outage'):
            self.publish(changed, 114)
        self.assertEqual((self.store / 'manifest.json').read_bytes(), before)
        restarted = live.load_live(self.base, self.store)
        self.assertIn(original.text, [c.text for c in restarted.chunks])
        self.assertNotIn(changed[0].text, [c.text for c in restarted.chunks])
        calls = len(self.cloud.calls)
        self.cloud.fail_on_call = None
        active = self.publish(changed, 114)
        self.assertEqual(len(self.cloud.calls) - calls, 1)
        self.assertNotIn(original.text, [c.text for c in active.chunks])
        self.assertEqual([c.text for c in active.chunks[-2:]], [c.text for c in changed])
        self.assert_base_preserved()

    def test_different_models_retain_distinct_evidence(self):
        left = sample_chunk('KFR-51LW/JV2Ea+B2 的 APF 为4.30，取自各自原文。', 'KFR-51LW/JV2Ea+B2', 32)
        right = sample_chunk('KFR-72LW/KF21+B1 的 APF 为4.52，取自各自原文。', 'KFR-72LW/KF21+B1', 32)
        self.publish([left], 108)
        active = self.publish([right], 109)
        for question, expected, forbidden in [('KFR-51LW/JV2Ea+B2的APF', left, right),
                                                ('KFR-72LW/KF21+B1的APF', right, left)]:
            hits = active.search_details(question, top_k=5)
            self.assertTrue(hits)
            self.assertTrue(any(h['chunk'].text == expected.text for h in hits))
            self.assertFalse(any(h['chunk'].text == forbidden.text for h in hits))

    def test_model_configuration_mismatch_rejects_before_cloud_charge(self):
        self.base.metadata['embedding_config_sha256'] = 'different-model-generation'
        with self.assertRaises(ValueError):
            self.publish([sample_chunk('不允许拼到其他模型索引的片段。')], 110)
        self.assertEqual(self.cloud.calls, [])
        self.assertFalse((self.store / 'manifest.json').exists())
        self.assert_base_preserved()

    def test_external_manifest_directory_is_rejected(self):
        self.store.mkdir()
        (self.store / 'manifest.json').write_text(json.dumps({'schema': 1, 'documents': {'111': {'directory': '../external'}}}))
        with self.assertRaisesRegex(ValueError, '路径'):
            live.load_live(self.base, self.store)
        self.assertEqual(self.cloud.calls, [])

    def test_corrupt_vector_artifact_is_rejected_on_restart(self):
        self.publish([sample_chunk('用于验证校验和而非盲信本地缓存的数据。')], 112)
        entry = live.manifest(self.store)['documents']['112']
        path = self.store / entry['directory'] / 'vectors.npy'
        path.write_bytes(path.read_bytes() + b'corrupt')
        with self.assertRaisesRegex(ValueError, '校验'):
            live.load_live(self.base, self.store)
        self.assert_base_preserved()


class PhysicalPageSourceTests(unittest.TestCase):
    def test_adjacent_pdf_pages_cannot_share_a_source_chunk_or_overlap(self):
        from tclkb.ingest.uif import Block, BlockKind, ParsedDoc
        from tclkb.retrieve.chunker import chunk_document_by_page
        previous = '第十页末尾只讲环保材料和回收注意事项。' * 4
        actual = 'L32A71C不支持数字DTMB，也不支持DTV；这段功能限制位于物理第十一页。' * 3
        doc = ParsedDoc(title='temporary-source-pages', source_path='temporary-only.pdf', category_id='tv',
                        blocks=[Block(BlockKind.PARAGRAPH, previous, page=10),
                                Block(BlockKind.PARAGRAPH, actual, page=11)])
        chunks = chunk_document_by_page(doc, target=10000, min_chars=1, overlap=60)
        self.assertEqual([c.page for c in chunks], [10, 11])
        self.assertEqual(chunks[0].text, previous)
        self.assertEqual(chunks[1].text, actual, 'Cross-page overlap falsely cites page eleven for page ten text')
        self.assertEqual([c.order for c in chunks], list(range(len(chunks))))

    def test_overlap_remains_inside_same_page_and_html_behavior_is_preserved(self):
        from tclkb.ingest.uif import Block, BlockKind, ParsedDoc
        from tclkb.retrieve.chunker import chunk_document, chunk_document_by_page
        first = '页面前段的安装步骤说明，需要让同页后段能保留上下文联系。' * 2
        second = '页面后段的实际操作细则，在同一页内部允许有重叠。' * 2
        doc = ParsedDoc(title='temporary-local-overlap',
                        blocks=[Block(BlockKind.PARAGRAPH, first, page=11),
                                Block(BlockKind.PARAGRAPH, second, page=11)])
        chunks = chunk_document_by_page(doc, target=40, min_chars=1, overlap=20)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[1].text.startswith(first[-20:]), 'The source fix disabled useful same-page overlap')
        self.assertTrue(all(c.page == 11 for c in chunks))
        for block in doc.blocks:
            block.page = None
        self.assertEqual([c.to_dict() for c in chunk_document_by_page(doc, target=40, min_chars=1, overlap=20)],
                         [c.to_dict() for c in chunk_document(doc, target=40, min_chars=1, overlap=20)])


class DurableUploadJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-upload-jobs-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.manager = UploadManager(data_dir=self.root / 'data', autostart=False)
        self.addCleanup(self.manager.stop)
        self.addCleanup(mock.patch.stopall)
        mock.patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real DB access forbidden in unit mode')).start()
        mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Network forbidden in unit mode')).start()
        self.counter = 0

    def enqueue(self, raw=b'offline fixture content', filename='fixture.txt', category=''):
        self.counter += 1
        path = self.root / f'incoming-{self.counter}'
        path.write_bytes(raw)
        return self.manager.enqueue(path, filename, category)

    def wait_terminal(self, manager, job_id):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            job = manager.get(job_id)
            if job['status'] in {'completed', 'failed'}:
                return job
            time.sleep(0.01)
        self.fail('Temporary upload worker did not finish')

    def test_duplicate_bytes_across_names_preserve_one_job_and_original(self):
        first, duplicate = self.enqueue(filename='original.txt')
        again, duplicate_again = self.enqueue(filename='renamed.md')
        self.assertFalse(duplicate)
        self.assertTrue(duplicate_again)
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(len(self.manager.list()), 1)
        self.assertEqual(len(list(self.manager.originals.iterdir())), 1)
        self.assertEqual(self.manager._row(first['id'])['filename'], 'original.txt')

    def test_same_name_different_content_never_overwrites_original(self):
        first, _ = self.enqueue(b'first immutable original', 'same.txt')
        second, duplicate = self.enqueue(b'second immutable original', 'same.txt')
        self.assertFalse(duplicate)
        self.assertNotEqual(first['id'], second['id'])
        paths = [Path(self.manager._row(item['id'])['source_path']) for item in (first, second)]
        self.assertNotEqual(*paths)
        self.assertEqual(paths[0].read_bytes(), b'first immutable original')
        self.assertEqual(paths[1].read_bytes(), b'second immutable original')

    def test_filename_traversal_is_display_text_and_storage_stays_inside_uploads(self):
        job, _ = self.enqueue(filename='../../secret\\nested\\manual.txt')
        row = self.manager._row(job['id'])
        self.assertEqual(job['filename'], 'manual.txt')
        self.assertTrue(Path(row['source_path']).resolve().is_relative_to(self.manager.originals.resolve()))
        self.assertNotIn('source_path', job)
        self.assertNotIn('checksum', job)

    def test_empty_wrong_extension_invalid_category_are_rejected_before_job_creation(self):
        for raw, name, category in [(b'', 'empty.pdf', ''), (b'anything', 'payload.exe', ''),
                                    (b'anything', 'manual.txt', "' OR 1=1 --")]:
            with self.subTest(name=name, category=category):
                with self.assertRaises(ValueError):
                    self.enqueue(raw, name, category)
        self.assertEqual(self.manager.list(), [])

    def test_queued_and_interrupted_jobs_survive_restart_with_one_worker(self):
        jobs = [self.enqueue(f'offline content {i}'.encode())[0] for i in range(3)]
        with sqlite3.connect(self.manager.db_path) as db:
            db.execute("UPDATE jobs SET status='processing',stage='embedding' WHERE id=?", (jobs[0]['id'],))
        restored = UploadManager(data_dir=self.manager.data_dir, autostart=False)
        self.addCleanup(restored.stop)
        self.assertEqual(len(restored.list()), 3)
        active = 0
        maximum = 0
        handled = []
        lock = threading.Lock()

        def fake_process(manager, job_id, row):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.015)
            with lock:
                active -= 1
                handled.append(job_id)
            manager._update(job_id, 'completed', 100, status='completed', result={'chunks': 1})

        with mock.patch.object(UploadManager, '_process', fake_process):
            restored.start()
            for job in jobs:
                self.assertEqual(self.wait_terminal(restored, job['id'])['status'], 'completed')
        self.assertEqual(maximum, 1)
        self.assertEqual(set(handled), {j['id'] for j in jobs})
        self.assertEqual(len(handled), 3)

    def test_failure_is_safe_durable_and_retry_does_not_create_another_job(self):
        job, _ = self.enqueue()
        attempts = []

        def fake_process(manager, job_id, row):
            attempts.append(job_id)
            if len(attempts) == 1:
                raise RuntimeError('simulated private provider body must not be exposed')
            manager._update(job_id, 'completed', 100, status='completed', result={'chunks': 1})

        with mock.patch.object(UploadManager, '_process', fake_process):
            self.manager.start()
            failed = self.wait_terminal(self.manager, job['id'])
            self.assertEqual(failed['status'], 'failed')
            self.assertNotIn('private provider', failed['error'])
            self.assertTrue(Path(self.manager._row(job['id'])['source_path']).is_file())
            self.manager.retry(job['id'])
            self.assertEqual(self.wait_terminal(self.manager, job['id'])['status'], 'completed')
            self.manager.retry(job['id'])
        self.assertEqual(attempts, [job['id'], job['id']])
        self.assertEqual(len(self.manager.list()), 1)

    def test_retry_during_old_future_cleanup_is_not_left_queued_forever(self):
        job, _ = self.enqueue()
        processing = threading.Event()
        allow_failure = threading.Event()
        cleaning_up = threading.Event()
        allow_cleanup = threading.Event()
        attempts = []
        old_forget = UploadManager._forget

        def fake_process(manager, job_id, row):
            attempts.append(job_id)
            if len(attempts) == 1:
                processing.set()
                allow_failure.wait(2)
                raise RuntimeError('simulated first attempt failure')
            manager._update(job_id, 'completed', 100, status='completed')

        def controlled_cleanup(manager, job_id):
            if len(attempts) == 1:
                cleaning_up.set()
                allow_cleanup.wait(2)
            old_forget(manager, job_id)

        try:
            with mock.patch.object(UploadManager, '_process', fake_process), \
                    mock.patch.object(UploadManager, '_forget', controlled_cleanup):
                self.manager.start()
                self.assertTrue(processing.wait(2))
                allow_failure.set()
                self.assertTrue(cleaning_up.wait(2))
                self.assertEqual(self.manager.get(job['id'])['status'], 'failed')
                self.manager.retry(job['id'])
                allow_cleanup.set()
                self.assertEqual(self.wait_terminal(self.manager, job['id'])['status'], 'completed')
        finally:
            allow_failure.set()
            allow_cleanup.set()

    def _stub_ingestion_import(self):
        module = types.ModuleType('tclkb.ingest.uploads')
        module.parse_upload = mock.Mock(side_effect=AssertionError('Boundary failure should precede parsing'))
        module.extract_upload = mock.Mock(side_effect=AssertionError('Boundary failure should precede extraction'))
        module.persist_upload = mock.Mock(side_effect=AssertionError('Boundary failure should precede persistence'))
        return mock.patch.dict(sys.modules, {'tclkb.ingest.uploads': module})

    def test_external_original_path_is_rejected_before_parser_or_database(self):
        job, _ = self.enqueue()
        external = self.root / 'outside.txt'
        external.write_bytes(b'outside private original')
        with sqlite3.connect(self.manager.db_path) as db:
            db.execute('UPDATE jobs SET source_path=? WHERE id=?', (str(external), job['id']))
        with self._stub_ingestion_import():
            self.manager._run(job['id'])
        failed = self.manager.get(job['id'])
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('存储位置', failed['error'])
        self.assertEqual(external.read_bytes(), b'outside private original')

    def test_changed_stored_bytes_are_rejected_before_parser_or_database(self):
        job, _ = self.enqueue()
        Path(self.manager._row(job['id'])['source_path']).write_bytes(b'tampered bytes')
        with self._stub_ingestion_import():
            self.manager._run(job['id'])
        failed = self.manager.get(job['id'])
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('校验失败', failed['error'])


class UploadHttpSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-upload-http-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.manager = UploadManager(data_dir=self.root / 'data', autostart=False)
        self.addCleanup(self.manager.stop)
        self.addCleanup(mock.patch.stopall)
        mock.patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real DB access forbidden in unit mode')).start()
        mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Network forbidden in unit mode')).start()
        mock.patch('tclkb.serve.uploads.get_manager', return_value=self.manager).start()
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app
        # Not entering TestClient context deliberately avoids production startup.
        self.client = TestClient(create_app())
        self.addCleanup(self.client.close)

    def test_html_original_is_downloaded_as_attachment_never_active_html(self):
        original = self.root / 'unsafe-original.html'
        body = b'<html><script>window.document.body.dataset.unsafe="executed"</script></html>'
        original.write_bytes(body)
        with mock.patch('tclkb.serve.catalog.document_file_info', return_value=(original, 'original.html')), \
                mock.patch('tclkb.serve.pipeline.get_pipeline', return_value={'index': None}):
            response = self.client.get('/api/documents/123/file')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, body)
        self.assertEqual(response.headers['content-type'], 'application/octet-stream')
        self.assertTrue(response.headers['content-disposition'].startswith('attachment;'))

    def test_disallowed_file_type_does_not_create_a_task(self):
        response = self.client.post('/api/uploads', files={'file': ('program.exe', b'not a document')})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.manager.list(), [])
        self.assertEqual(list(self.manager.originals.iterdir()), [])

    def test_http_file_budget_rejects_without_retaining_partial_upload(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app
        with mock.patch('tclkb.serve.uploads.MAX_FILE_BYTES', 64):
            client = TestClient(create_app())
            try:
                response = client.post('/api/uploads', files={'file': ('oversize.txt', b'x' * 65)})
            finally:
                client.close()
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.manager.list(), [])
        self.assertEqual(list(self.manager.originals.iterdir()), [])

    def test_oversized_declared_body_is_rejected_before_parsing(self):
        from tclkb.serve.uploads import MAX_FILE_BYTES
        response = self.client.post('/api/uploads', content=b'not multipart', headers={
            'Content-Length': str(MAX_FILE_BYTES + 1024 * 1024 + 1),
            'Content-Type': 'application/octet-stream'})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.manager.list(), [])

    def test_unknown_job_lookup_and_retry_are_404(self):
        self.assertEqual(self.client.get('/api/uploads/missing-job').status_code, 404)
        self.assertEqual(self.client.post('/api/uploads/missing-job/retry').status_code, 404)


class UploadParsingEvidenceTests(unittest.TestCase):
    def setUp(self):
        from tclkb.ingest import uploads
        self.module = uploads
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-upload-parser-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(uploads, 'ROOT', self.root).start()
        mock.patch.object(uploads, 'UPLOAD_ROOT', self.root / 'originals').start()
        uploads.UPLOAD_ROOT.mkdir()
        mock.patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real DB forbidden')).start()
        mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Network forbidden')).start()

    def parse(self, name, content, category='tv'):
        path = self.module.UPLOAD_ROOT / name
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path, self.module.parse_upload(path, name, category)

    def records(self, path, doc, use_llm=False):
        return self.module.extract_upload(doc, path, use_llm=use_llm)

    def write_docx(self, name, body):
        path = self.module.UPLOAD_ROOT / name
        xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + body + '</w:body></w:document>'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('word/document.xml', xml)
        return path

    def cloud_row(self, doc, *, model='55C11', value='144Hz', order=0, excerpt=None):
        return {'model_raw': model, 'category_id': 'tv', 'parameter_key': 'refresh_rate',
                'parameter_name_raw': '刷新率', 'value_raw': value,
                'excerpt': doc.plain_text if excerpt is None else excerpt, 'block_order': order, 'page': None}

    def test_txt_boolean_false_and_markdown_keep_exact_evidence(self):
        for suffix in ('txt', 'md'):
            with self.subTest(format=suffix):
                path, doc = self.parse('manual.' + suffix, '电视型号：55C11\n刷新率：144Hz\nVRR：不支持')
                records = self.records(path, doc)
                self.assertTrue(any(r.param_key == 'refresh_rate' and r.value_num == 144 for r in records))
                self.assertTrue(any(r.param_key == 'vrr' and r.value_text == 'false' for r in records))
                self.assertTrue(all(r.source_excerpt in doc.plain_text and r.value_raw in r.source_excerpt for r in records))
                self.assertTrue(all(b.page is None for b in doc.blocks))

    def test_csv_keeps_different_screen_sizes_separate(self):
        path, doc = self.parse('models.csv', '型号,刷新率,分辨率\n55C11,144Hz,4K\n85C11,120Hz,4K')
        records = self.records(path, doc)
        self.assertEqual({(r.model_normalized, r.value_num) for r in records if r.param_key == 'refresh_rate'},
                         {('55C11', 144), ('85C11', 120)})

    def test_real_docx_table_structure_is_not_lost(self):
        p = '<w:p><w:r><w:t>电视型号：55C11、85C11</w:t></w:r></w:p>'
        rows = [('型号', '刷新率'), ('55C11', '144Hz'), ('85C11', '120Hz')]
        table = '<w:tbl>' + ''.join('<w:tr>' + ''.join('<w:tc><w:p><w:r><w:t>' + value +
                  '</w:t></w:r></w:p></w:tc>' for value in row) + '</w:tr>' for row in rows) + '</w:tbl>'
        path = self.write_docx('models.docx', p + table)
        doc = self.module.parse_upload(path, 'models.docx', 'tv')
        self.assertEqual(len(doc.tables), 1)
        self.assertEqual(doc.tables[0].header, ['型号', '刷新率'])
        records = self.records(path, doc)
        self.assertEqual({(r.model_normalized, r.value_num) for r in records if r.param_key == 'refresh_rate'},
                         {('55C11', 144), ('85C11', 120)})

    def test_html_scripts_and_styles_do_not_enter_search_text(self):
        path, doc = self.parse('manual.html', '<html><head><title>电视规格</title><script>unsafe_secret_script</script>'
            '<style>unsafe_secret_style</style></head><body><main><p>电视型号：55C11</p><table>'
            '<tr><th>刷新率</th><td>144Hz</td></tr><tr><th>分辨率</th><td>4K</td></tr></table></main></body></html>')
        self.assertNotIn('unsafe_secret_script', doc.plain_text)
        self.assertNotIn('unsafe_secret_style', doc.plain_text)
        self.assertTrue(any(r.param_key == 'refresh_rate' and r.value_num == 144 for r in self.records(path, doc)))
        self.assertIn(b'<script>', path.read_bytes(), 'Immutable original should be retained separately from sanitized text')

    def test_prose_cloud_candidate_requires_literal_original_value(self):
        path, doc = self.parse('prose.txt', '电视型号：55C11。其刷新率达到144Hz，满足日常使用。')
        from tclkb.serve import llm
        with mock.patch.object(llm, 'chat', return_value=json.dumps({'records': [self.cloud_row(doc)]})) as cloud:
            self.assertTrue(any(r.value_num == 144 for r in self.records(path, doc, True)))
            self.assertEqual(cloud.call_count, 1)
        for row in (self.cloud_row(doc, value='999Hz'), self.cloud_row(doc, value='44Hz'), self.cloud_row(doc, order=[])):
            with self.subTest(row=row), mock.patch.object(llm, 'chat', return_value=json.dumps({'records': [row]})):
                self.assertEqual(self.records(path, doc, True), [])

    def test_cloud_cannot_swap_values_between_two_models_in_broad_excerpt(self):
        path, doc = self.parse('two-models.txt', '电视型号：55C11，刷新率144Hz。电视型号：85C11，刷新率120Hz。')
        from tclkb.serve import llm
        swapped = self.cloud_row(doc, model='55C11', value='120Hz')
        with mock.patch.object(llm, 'chat', return_value=json.dumps({'records': [swapped]})):
            self.assertEqual(self.records(path, doc, True), [])

    def test_business_series_and_conflicting_parameters_do_not_create_guessed_values(self):
        cases = [('business.txt', '采购订单：C11\n数量：144\n预计周五交付。', None),
                 ('series.md', '# 电视资料\n\n型号：C11\n刷新率：144Hz', 'tv'),
                 ('conflicts.txt', '电视型号：55C11\n刷新率：144Hz\n刷新率：120Hz', 'tv')]
        for name, content, category in cases:
            with self.subTest(name=name):
                path, doc = self.parse(name, content, category)
                self.assertEqual(self.records(path, doc), [])

    def test_fake_pdf_docx_and_binary_text_are_rejected(self):
        for name, raw in [('fake.pdf', b'this is not a PDF'), ('fake.docx', b'not a ZIP'),
                          ('binary.txt', b'abc\x00binary')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.parse(name, raw)

    def test_docx_zip_expansion_and_xml_entities_are_rejected(self):
        path = self.module.UPLOAD_ROOT / 'bomb.docx'
        with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('word/document.xml', 'a' * 100000)
        with self.assertRaises(ValueError):
            self.module.parse_upload(path, 'bomb.docx')
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('word/document.xml', '<!DOCTYPE doc [<!ENTITY xxe SYSTEM "file:///etc/hosts">]><doc/>')
        with self.assertRaises(ValueError):
            self.module.parse_upload(path, 'bomb.docx')

    def test_pdf_page_and_file_limits_reject_without_cloud_or_ocr(self):
        import pymupdf
        path = self.module.UPLOAD_ROOT / 'native.pdf'
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 72), 'Original manual 55C11 refresh rate 144Hz with sufficient native text content.')
            pdf.save(path)
        doc = self.module.parse_upload(path, 'original.pdf', 'tv')
        self.assertTrue(doc.blocks)
        self.assertTrue(all(b.page == 1 for b in doc.blocks))
        with self.assertRaises(ValueError):
            self.module.parse_upload(path, 'native.pdf', limits=self.module.UploadLimits(max_pdf_pages=0))
        with self.assertRaises(ValueError):
            self.module.parse_upload(path, 'native.pdf', limits=self.module.UploadLimits(max_bytes=1))
        with self.assertRaises(ValueError):
            self.module.parse_upload(self.root / 'outside.txt', 'outside.txt')


class MixedPdfPreservationTests(UploadParsingEvidenceTests):
    """Real mixed native/vector PDF with OCR responses injected, no weights loaded."""
    def setUp(self):
        super().setUp()
        import pymupdf
        self.path = self.module.UPLOAD_ROOT / 'mixed.pdf'
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50, 50), 'TV model 55C11')
            page.draw_rect((40, 80, 200, 200))
            page = pdf.new_page()
            page.insert_text((50, 50), 'Second native page remains fully readable and unchanged.')
            pdf.save(self.path)

    def parse_with_ocr(self, lines):
        engine = types.SimpleNamespace(run=lambda image: lines)
        with mock.patch.object(self.module, '_existing_ocr', return_value=engine):
            return self.module.parse_upload(self.path, 'mixed.pdf', 'tv')

    def test_successful_partial_ocr_keeps_native_model_and_blocks(self):
        doc = self.parse_with_ocr([('Useful OCR body without a model', .99)])
        self.assertIn('55C11', doc.plain_text)
        self.assertIn('Useful OCR body', doc.plain_text)
        self.assertTrue(any('55C11' in b.text and b.meta.get('source') != 'existing_ocr'
                            for b in doc.blocks if b.page == 1))
        self.assertEqual([m.normalized for m in self.module._verified_models(doc, 'tv')], ['55C11'])

    def test_evidence_preserves_native_and_recognized_words(self):
        doc = self.parse_with_ocr([('Useful OCR body', .99)])
        evidence = doc.meta['_upload_evidence_pages']['1']
        self.assertIn('TV model 55C11', evidence)
        self.assertIn('Useful OCR body', evidence)

    def test_duplicate_ocr_line_is_not_appended(self):
        doc = self.parse_with_ocr([('TV model 55C11', .99)])
        self.assertEqual(doc.meta['_upload_evidence_pages']['1'].count('TV model 55C11'), 1)
        self.assertFalse(any(b.meta.get('source') == 'existing_ocr' for b in doc.blocks))

    def test_empty_ocr_warns_without_claiming_native_page_missing(self):
        doc = self.parse_with_ocr([])
        self.assertIn('55C11', doc.plain_text)
        warnings = doc.meta['upload']['warnings']
        self.assertTrue(any('已保留原生文字' in warning for warning in warnings))
        self.assertFalse(any('该页内容尚未进入检索' in warning for warning in warnings))

    def test_other_native_page_is_unchanged(self):
        doc = self.parse_with_ocr([('OCR page one', .99)])
        self.assertEqual(doc.meta['_upload_evidence_pages']['2'].strip(),
                         'Second native page remains fully readable and unchanged.')
        self.assertFalse(any(b.meta.get('source') == 'existing_ocr' for b in doc.blocks if b.page == 2))


class UploadPersistenceContractTests(UploadParsingEvidenceTests):
    """DB results are injected; only the observable storage contract is checked."""
    # Reuse fixture helpers without re-running the inherited parser cases.
    def fixture(self):
        path, doc = self.parse('stored.txt', '电视型号：55C11\n刷新率：144Hz')
        records = self.records(path, doc)
        self.assertEqual(len(records), 1)
        return path, doc, records, hashlib.sha256(path.read_bytes()).hexdigest()

    def db_mock(self, responses, stored=()):
        cursor = mock.MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.side_effect = responses
        cursor.fetchall.return_value = list(stored)
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value = cursor
        return conn, cursor

    def persist(self, doc, records, digest, conn):
        from types import SimpleNamespace
        with mock.patch.object(self.module.pg, 'pg_info', return_value=SimpleNamespace(database='tcl_product')), \
                mock.patch.object(self.module.pg, 'connect', return_value=conn), \
                mock.patch.object(self.module.pg, 'refresh_materialized_views', return_value=[]):
            return self.module.persist_upload(doc, records, digest, 'stored.txt', 'offline-job')

    def test_new_parameter_persists_original_document_page_excerpt_and_chunks(self):
        _, doc, records, digest = self.fixture()
        conn, cursor = self.db_mock([('tcl_product',), None, (101,), (201,), (201,), (301,)])
        result = self.persist(doc, records, digest, conn)
        self.assertEqual((result['products'], result['parameters'], result['status']), (1, 1, 'extracted'))
        writes = [(call.args[0], call.args[1]) for call in cursor.execute.call_args_list if len(call.args) > 1]
        param_write = next(args for sql, args in writes if 'INSERT INTO product_parameters' in sql)
        self.assertEqual(param_write[6], 101)
        self.assertIsNone(param_write[7], 'Non-PDF source must not invent page one')
        self.assertIn('144Hz', param_write[9])
        self.assertTrue(any('INSERT INTO chunks' in sql for sql, _ in writes))

    def test_existing_conflicting_value_and_its_source_are_preserved(self):
        _, doc, records, digest = self.fixture()
        conn, cursor = self.db_mock([('tcl_product',), None, (101,), None, (201,), None,
                                    ('120Hz', 120, '120.0hz', 77)])
        result = self.persist(doc, records, digest, conn)
        self.assertEqual((result['products'], result['parameters']), (0, 0))
        self.assertEqual(len(result['conflicts']), 1)
        conflict = result['conflicts'][0]
        self.assertEqual((conflict['existing_value'], conflict['existing_document_id'], conflict['uploaded_value']),
                         ('120Hz', 77, '144Hz'))
        self.assertEqual(conflict['action'], 'preserved_existing')
        sqls = [call.args[0].lstrip() for call in cursor.execute.call_args_list]
        self.assertFalse(any(sql.startswith(('UPDATE product_parameters', 'DELETE FROM product_parameters')) for sql in sqls))
        metadata = next(json.loads(call.args[1][0]) for call in cursor.execute.call_args_list
                        if call.args[0].startswith('UPDATE documents SET meta'))
        self.assertEqual(metadata['upload']['parameter_conflicts'][0]['existing_document_id'], 77)

    def test_duplicate_or_interrupted_document_does_not_rewrite_parameters(self):
        _, doc, records, digest = self.fixture()
        for status in ('extracted', 'indexed'):
            with self.subTest(status=status):
                conn, cursor = self.db_mock([('tcl_product',), (101, status, 'data/raw/uploads/stored.txt', {})],
                                           [(0, 'prior stored chunk', None, '', {'kinds': ['paragraph']})])
                result = self.persist(doc, records, digest, conn)
                self.assertTrue(result['duplicate'])
                self.assertEqual(result['already_indexed'], status == 'indexed')
                self.assertEqual((result['products'], result['parameters']), (0, 0))
                self.assertFalse(any(call.args[0].lstrip().startswith(('INSERT', 'UPDATE', 'DELETE'))
                                     for call in cursor.execute.call_args_list))
                if status == 'extracted':
                    self.assertEqual(result['chunks'][0].text, 'prior stored chunk')

    def test_other_database_and_changed_original_are_refused_before_write(self):
        _, doc, records, digest = self.fixture()
        from types import SimpleNamespace
        with mock.patch.object(self.module.pg, 'pg_info', return_value=SimpleNamespace(database='rag')):
            with self.assertRaises(ValueError):
                self.module.persist_upload(doc, records, digest, 'stored.txt', 'offline-job')
        with self.assertRaises(ValueError):
            self.module.persist_upload(doc, records, '0' * 64, 'stored.txt', 'offline-job')



class PublicationEdgesTests(unittest.TestCase):
    def test_concurrent_duplicate_upload_returns_the_same_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            managers = [UploadManager(root / "data"), UploadManager(root / "data")]
            unlocked_reads = threading.Barrier(2)
            starting = threading.Barrier(2)

            class ConnectionProxy:
                def __init__(self, connection):
                    self.connection = connection

                def execute(self, sql, parameters=()):
                    cursor = self.connection.execute(sql, parameters)
                    if (sql.startswith("SELECT * FROM jobs WHERE checksum=")
                            and not self.connection.in_transaction):
                        # Force two unlocked read-before-insert operations to
                        # overlap. A real write transaction serializes readers.
                        class UnlockedSelect:
                            def fetchone(self):
                                row = cursor.fetchone()
                                unlocked_reads.wait(timeout=5)
                                return row

                        return UnlockedSelect()
                    return cursor

                def __getattr__(self, name):
                    return getattr(self.connection, name)

            for manager in managers:
                original_db = manager._db

                @contextmanager
                def synchronized_db(original_db=original_db):
                    with original_db() as connection:
                        yield ConnectionProxy(connection)

                manager._db = synchronized_db

            paths = [root / f"incoming-{number}.txt" for number in range(2)]
            for path in paths:
                path.write_text("identical upload content", encoding="utf-8")

            def enqueue(number):
                starting.wait(timeout=5)
                return managers[number].enqueue(paths[number], "same.txt")

            with ThreadPoolExecutor(max_workers=2) as executor:
                outcomes = list(executor.map(enqueue, range(2)))

            self.assertEqual(outcomes[0][0]["id"], outcomes[1][0]["id"])
            self.assertEqual(sorted(duplicate for _, duplicate in outcomes), [False, True])
            self.assertEqual(len(managers[0].list()), 1)
            self.assertEqual(len(list(managers[0].originals.iterdir())), 1)

    def test_malformed_embedding_cache_is_replaced_and_then_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "cache.sqlite"
            chunk = Chunk(text="sample")
            text = passage_text(chunk)
            key = hashlib.sha256(text.encode()).hexdigest()
            with sqlite3.connect(cache_path) as cache:
                cache.execute("CREATE TABLE embeddings(config_hash TEXT,text_hash TEXT,"
                              "vector BLOB,PRIMARY KEY(config_hash,text_hash))")
                cache.execute("INSERT INTO embeddings VALUES(?,?,?)", ("fake", key, b"bad"))

            class FakeEmbedder:
                dimension = 2
                batch_size = 1

                def __init__(self):
                    self.calls = []

                def fingerprint(self):
                    return "fake"

                def encode(self, texts):
                    self.calls.append(texts)
                    return np.array([[1.0, 0.0]], dtype=np.float32)

            embedder = FakeEmbedder()
            first = live.encode_cached([chunk], embedder, cache_path)
            second = live.encode_cached([chunk], embedder, cache_path)
            np.testing.assert_array_equal(first, [[1.0, 0.0]])
            np.testing.assert_array_equal(second, first)
            self.assertEqual(embedder.calls, [[text]])
            with sqlite3.connect(cache_path) as cache:
                blob, = cache.execute("SELECT vector FROM embeddings WHERE config_hash=? "
                                      "AND text_hash=?", ("fake", key)).fetchone()
            self.assertEqual(len(blob), 2 * np.dtype(np.float32).itemsize)

    def test_publication_during_initial_load_is_seen_on_next_request(self):
        # A model/text publication during loading must be noticed next time.
        old_index = SimpleNamespace(bm25=object(), tag="old")
        new_index = SimpleNamespace(bm25=object(), tag="new")
        store = mock.Mock()
        version = [1]
        store.version.side_effect = lambda: version[0]
        def concurrent_load(**kwargs):
            if store.get_index.call_count == 1:
                version[0] = 2
                return old_index
            return new_index
        store.get_index.side_effect = concurrent_load
        with (mock.patch.object(pipeline, "_PIPELINE", {}),
              mock.patch.object(pipeline, "get_model_store", return_value=store),
              mock.patch.object(pipeline.BM25Index, "load", return_value=BM25Index())):
            first = pipeline.get_pipeline(llm_cfg=object())
            self.assertIs(first["index"], old_index)
            self.assertIs(first["bm25"], old_index.bm25)
            second = pipeline.get_pipeline(llm_cfg=object())
            self.assertIs(second["index"], new_index)
            self.assertIs(second["bm25"], new_index.bm25)
            self.assertEqual(second["model_version"], 2)
            self.assertEqual(store.get_index.call_count, 2)


def check_persisted_baseline(path):
    """Verify the saved seven-field artifact in its original raw/num/text order."""
    baseline = json.loads(Path(path).read_text())
    if not isinstance(baseline, list) or not all(isinstance(row, list) and len(row) == 7 for row in baseline):
        raise AssertionError('Persisted baseline must contain seven-field parameter rows')
    from tclkb.storage import pg
    with pg.connect() as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute('SELECT current_database()')
            if cur.fetchone()[0] != 'tcl_product':
                raise AssertionError('Read-only baseline check targeted the wrong database')
            cur.execute('''SELECT p.category_id,p.model_normalized,pp.parameter_key,
                                  pp.value_raw,pp.value_num,pp.value_text,pp.source_page
                           FROM products p JOIN product_parameters pp ON pp.product_id=p.id''')
            current = {tuple(row[:3]): tuple(row[3:]) for row in cur.fetchall()}
    for row in baseline:
        if current.get(tuple(row[:3])) != tuple(row[3:]):
            raise AssertionError('A persisted pre-upload parameter value or page differs')
    return {'pre_upload_baseline_rows_preserved': len(baseline),
            'fields': ['value_raw', 'value_num', 'value_text', 'source_page'],
            'limitation': 'This older artifact has no source document IDs or excerpts; it cannot prove those fields'}


class PersistedBaselineTests(unittest.TestCase):
    def test_raw_and_normalized_text_have_distinct_positions_in_saved_baseline(self):
        # SQLite executes the check's actual SELECT projection against separately
        # named columns; an inverted SQL field order cannot pass this fixture.
        with tempfile.TemporaryDirectory(prefix='tclkb-baseline-order-') as directory:
            fixture = Path(directory) / 'baseline.json'
            fixture.write_text(json.dumps([['tv', '55C11', 'refresh_rate', '144 Hz', 144, '144.0hz', 26]]))
            db = sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            db.execute('CREATE TABLE products(id INTEGER,category_id TEXT,model_normalized TEXT)')
            db.execute('CREATE TABLE product_parameters(product_id INTEGER,parameter_key TEXT,value_raw TEXT,'
                       'value_num REAL,value_text TEXT,source_page INTEGER)')
            db.execute('INSERT INTO products VALUES(1,?,?)', ('tv', '55C11'))
            db.execute('INSERT INTO product_parameters VALUES(1,?,?,?,?,?)',
                       ('refresh_rate', '144 Hz', 144, '144.0hz', 26))
            cursor = mock.MagicMock()
            cursor.__enter__.return_value = cursor
            active = {'cursor': None}

            def execute(sql):
                active['cursor'] = None if sql == 'SELECT current_database()' else db.execute(sql)

            cursor.execute.side_effect = execute
            cursor.fetchone.side_effect = lambda: ('tcl_product',) if active['cursor'] is None else active['cursor'].fetchone()
            cursor.fetchall.side_effect = lambda: active['cursor'].fetchall()
            connection = mock.MagicMock()
            connection.__enter__.return_value = connection
            connection.cursor.return_value = cursor
            with mock.patch('tclkb.storage.pg.connect', return_value=connection), \
                    mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Network forbidden')):
                result = check_persisted_baseline(fixture)
                self.assertTrue(connection.read_only)
                self.assertEqual(result['pre_upload_baseline_rows_preserved'], 1)
                self.assertEqual(result['fields'], ['value_raw', 'value_num', 'value_text', 'source_page'])
                # The same genuine fields swapped in the saved artifact must fail.
                fixture.write_text(json.dumps([['tv', '55C11', 'refresh_rate', '144.0hz', 144, '144 Hz', 26]]))
                with self.assertRaisesRegex(AssertionError, 'differs'):
                    check_persisted_baseline(fixture)


def http(base, path, data=None, content_type=None, headers=None):
    headers = {**({'Content-Type': content_type} if content_type else {}), **(headers or {})}
    request = Request(base.rstrip('/') + path, data=data, headers=headers)
    try:
        response = urlopen(request, timeout=240)
    except HTTPError as exc:
        response = exc
    with response:
        body = response.read()
        return response.status, dict(response.headers), body


def real_e2e(args):
    """Explicit real upload, or resume a supplied job; never upload synthetic specs.

    A bounded wait returns 2 while processing. Re-run with the printed --job-id;
    an incomplete import is never reported as a successful end-to-end result.
    """
    if not args.source_file:
        raise ValueError('--real-e2e requires --source-file pointing to an actual original manual')
    parsed = urlsplit(args.base_url)
    if parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}:
        raise ValueError('Real E2E accepts only the local project service')
    source = Path(args.source_file).resolve()
    if not source.is_relative_to((PROJECT / 'data/raw/manuals').resolve()) or source.suffix.lower() != '.pdf':
        raise ValueError('Real E2E accepts only a registered-project original PDF under data/raw/manuals')
    raw = source.read_bytes()
    if not raw.startswith(b'%PDF') or len(raw) > 25 * 1024 * 1024:
        raise ValueError('Original must be a genuine PDF within the 25 MiB budget')
    if not 0 <= args.wait_seconds <= 120:
        raise ValueError('--wait-seconds must be between zero and 120; resume the same job after a bounded wait')

    def require(value, message):
        if not value:
            raise AssertionError(message)

    def get(path, **query):
        status, _, body = http(args.base_url, path + ('?' + urlencode(query) if query else ''))
        require(status == 200, f'{path}: expected 200, received {status}')
        return json.loads(body)

    def post_file(filename):
        boundary = 'tclkb-acceptance-' + str(time.time_ns())
        prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="category"\r\n\r\n'
                  f'{args.category}\r\n--{boundary}\r\n'
                  f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                  'Content-Type: application/pdf\r\n\r\n').encode()
        status, _, body = http(args.base_url, '/api/uploads',
                               prefix + raw + f'\r\n--{boundary}--\r\n'.encode(),
                               f'multipart/form-data; boundary={boundary}')
        require(status == 202, f'Upload expected 202, received {status}')
        return json.loads(body)

    def ask(question):
        status, _, body = http(args.base_url, '/api/ask',
                               json.dumps({'question': question, 'top_k': 5}).encode(), 'application/json')
        require(status == 200, f'Ask expected 200, received {status}')
        return json.loads(body)

    def products():
        found = []
        offset = 0
        while True:
            page = get('/api/catalog', limit=100, offset=offset)
            found.extend(page['products'])
            if len(found) >= page['total']:
                return found
            require(bool(page['products']), 'Catalog pagination ended before its declared total')
            offset += len(page['products'])

    def parameter_snapshot(items):
        return {(item['id'], param['key']): (param['value'], param['source_doc_id'], param['page'])
                for item in items for param in item['parameters']}

    def file_hash(path):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        return digest.hexdigest()

    report_path = Path(args.report).resolve()
    previous = json.loads(report_path.read_text()) if report_path.is_file() else {}
    report = {'mode': 'real-e2e', 'source_file': source.name,
              'source_sha256': hashlib.sha256(raw).hexdigest(), 'checks': [], 'ok': False}

    def save():
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))

    def check(name, fn):
        try:
            detail = fn()
            report['checks'].append({'name': name, 'ok': True, 'details': detail})
            print(f'PASS {name}: {detail}', flush=True)
        except Exception as exc:
            # No credentials, environment, request headers or full HTTP errors in reports.
            message = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
            report['checks'].append({'name': name, 'ok': False, 'error': message})
            print(f'FAIL {name}: {message}', flush=True)
        save()

    base_paths = [PROJECT / 'data/index' / name
                  for name in ('bm25.json', 'cloud_vectors.npy', 'cloud_vectors.meta.json')]
    baseline_hashes = {path.name: file_hash(path) for path in base_paths}
    before_health = get('/api/health')
    require(before_health.get('ok'), 'Service must be healthy before acceptance')
    before_parameters = parameter_snapshot(products())
    report['before_health'] = before_health
    report['verification_window'] = {
        'started_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'parameter_snapshot_scope': 'Public values, original document IDs and pages observed at this acceptance invocation',
        'baseline_artifact_hash_scope': 'Three files compared from this acceptance invocation through its end',
        'limitation': 'A resumed already-completed job has no pre-upload snapshot in this check; this window alone cannot prove pre-upload preservation',
    }
    if args.job_id:
        job = get('/api/uploads/' + args.job_id)['job']
        report['initial_upload'] = 'Existing job resumed without a first POST'
    else:
        uploaded = post_file(source.name.replace('"', '_'))
        job = uploaded['job']
        report['initial_upload'] = {'duplicate': uploaded['duplicate']}
    require(job['filename'] == source.name, 'Provided job belongs to another filename')
    job_id = job['id']
    report['job_id'] = job_id
    report['verification_window']['job_status_at_start'] = job['status']
    print(f'Following job {job_id}; initial status={job["status"]}; no automatic retries', flush=True)
    deadline = time.monotonic() + args.wait_seconds
    last = None
    last_notice = 0.0
    while job['status'] not in {'completed', 'failed'}:
        state = (job['stage'], job['progress'])
        if state != last or time.monotonic() - last_notice >= 15:
            print(f'Job {job_id}: {job["stage"]} {job["progress"]}%', flush=True)
            last, last_notice = state, time.monotonic()
        if time.monotonic() >= deadline:
            report.update({'pending': True, 'job': job})
            save()
            print(f'PENDING. Resume with --job-id {job_id}; no completion claim. Report: {report_path}', flush=True)
            return 2
        time.sleep(min(1, max(0, deadline - time.monotonic())))
        job = get('/api/uploads/' + job_id)['job']
    report['job'] = job
    if job['status'] != 'completed':
        report.update({'pending': False, 'error': 'Upload job failed; inspect its safe public error before an explicit retry'})
        save()
        print(f'FAIL job {job_id}: {job.get("error")}; no automatic retry', flush=True)
        return 1
    document_id = job.get('document_id')
    require(document_id is not None, 'Completed upload has no original document ID')
    report['pending'] = False

    def live_index():
        stats = get('/api/stats')
        require(stats.get('retrieval_mode') == 'hybrid_rrf', 'Uploaded document is not served by hybrid retrieval')
        require(stats.get('vector_count') == stats.get('chunks'), 'Vector/chunk count differs after upload')
        data = live.manifest(PROJECT / 'data/index/uploads')
        entry = data['documents'].get(str(document_id))
        require(entry is not None, 'Genuine new-file upload has no published live generation')
        directory = (PROJECT / 'data/index/uploads' / entry['directory']).resolve()
        require(directory.is_relative_to((PROJECT / 'data/index/uploads').resolve()), 'Delta path escaped its store')
        chunks = json.loads((directory / 'chunks.json').read_text())
        vectors = np.load(directory / 'vectors.npy', allow_pickle=False, mmap_mode='r')
        require(len(chunks) > 0 and vectors.shape[0] == len(chunks), 'Uploaded chunks lack corresponding vectors')
        require(np.isfinite(vectors).all(), 'Uploaded vectors contain non-finite numbers')
        require(stats['chunks'] > len(BM25Index.load(PROJECT / 'data/index/bm25.json').chunks),
                'Original index did not grow through a live delta')
        report['live_stats'] = stats
        return {'document_id': document_id, 'new_chunks': len(chunks), 'served_chunks': stats['chunks'],
                'vector_shape': list(vectors.shape), 'embedding_model': stats.get('embedding_model')}

    check('new_cloud_vectors_and_live_index', live_index)

    def old_evidence():
        after = parameter_snapshot(products())
        require(all(after.get(key) == value for key, value in before_parameters.items()),
                'An existing parameter value or its original source changed')
        require({path.name: file_hash(path) for path in base_paths} == baseline_hashes,
                'Evaluated baseline BM25/vector artifacts were modified')
        return {'parameters_unchanged_during_acceptance': len(before_parameters),
                'base_artifacts_unchanged_during_acceptance': len(base_paths),
                'pre_upload_preservation_proven_by_this_window': isinstance(report['initial_upload'], dict)
                                                               and report['initial_upload'].get('duplicate') is False}

    check('parameters_and_base_unchanged_during_acceptance_window', old_evidence)

    if args.baseline_params:
        check('persisted_pre_upload_parameter_baseline_preserved', lambda: check_persisted_baseline(args.baseline_params))

    def original_file():
        url = f'/api/documents/{document_id}/file'
        status, headers, body = http(args.base_url, url, headers={'Range': 'bytes=0-31'})
        require(status == 206 and body == raw[:32], 'Original PDF range response differs from uploaded bytes')
        folded_headers = {key.casefold(): value for key, value in headers.items()}
        require(folded_headers.get('content-range') == f'bytes 0-31/{len(raw)}',
                'PDF range has no correct Content-Range')
        status, _, body = http(args.base_url, url)
        require(status == 200 and hashlib.sha256(body).hexdigest() == report['source_sha256'],
                'Registered original download differs from uploaded PDF')
        docs = get('/api/documents', q=source.stem, limit=100)['documents']
        require(any(str(item['id']) == str(document_id) and item.get('open_url') == url for item in docs),
                'Uploaded original is missing from the searchable document library')
        return {'pdf_header': '%PDF', 'range_bytes': 32, 'bytes': len(body), 'sha256': report['source_sha256']}

    check('registered_original_range_hash_and_library', original_file)

    if source.name == 'tv_L32A71C.pdf':
        gold = {'L32A71C': 45, 'L40A71C': 65, 'L42A71C': 70, 'L48A71C': 80, 'L55A71C': 100}

        def parameter_gold():
            checked = []
            for model, power in gold.items():
                items = get('/api/catalog', q=model, category='tv', limit=100)['products']
                item = next((item for item in items if item['model_normalized'] == model), None)
                require(item is not None, f'{model}: uploaded real model is missing')
                param = next((p for p in item['parameters'] if p['key'] == 'rated_power'), None)
                require(param is not None, f'{model}: no rated_power extracted from the real table')
                require(re.fullmatch(rf'{power}(?:\.0+)?\s*[Ww瓦]?', str(param['value']).strip()) is not None,
                        f'{model}: rated_power differs from the independently rendered p26 gold')
                require(param['page'] == 26 and str(param['source_doc_id']) == str(document_id),
                        f'{model}: parameter lost its uploaded original / physical PDF page 26')
                require(param.get('open_url', '').endswith('#page=26') and bool(param.get('excerpt')),
                        f'{model}: parameter original page link or excerpt missing')
                answer = ask(f'{model} 电视的额定消耗功率是多少？')
                require(answer.get('intent') == 'param_query' and not answer.get('refused'),
                        f'{model}: exact parameter query failed to use SQL')
                require(re.search(rf'(?<!\d){power}(?:\.0+)?\s*[Ww瓦]', answer.get('text', '')) is not None,
                        f'{model}: SQL answer has a wrong power value')
                require(any(s.get('model') == model and s.get('param_key') == 'rated_power'
                            and s.get('page') == 26 and str(s.get('document_id')) == str(document_id)
                            for s in answer.get('sources', [])), f'{model}: SQL source belongs to another model or page')
                checked.append({'model': model, 'rated_power_watts': power, 'physical_pdf_page': 26})
            return checked

        check('five_models_table_values_and_sql_sources', parameter_gold)

        if not args.skip_cloud_qa:
            def cloud_qa():
                question = 'L32A71C 电视的本机功能中，对 DTMB 和 DTV 有什么说明？'
                cached = (previous.get('cloud_qa') if previous.get('job_id') == job_id else None)
                answer = cached['answer'] if cached and cached.get('ok') else ask(question)
                # Retain actual evidence even on a failing assertion, so review
                # never needs another paid cloud request to diagnose the failure.
                report['cloud_qa'] = {'ok': False, 'question': question, 'answer': answer,
                                      'reused_from_report': bool(cached)}
                save()
                require(answer.get('intent') == 'doc_qa' and not answer.get('refused'),
                        'The genuine original functionality question did not produce a documented answer')
                require('DTMB' in answer.get('text', '').upper() and 'DTV' in answer.get('text', '').upper(),
                        'Cloud QA omitted the two functionality items in the original p11 evidence')
                require('不支持' in answer.get('text', '') or '不能' in answer.get('text', ''),
                        'Cloud QA contradicted the original L32A71C DTMB/DTV restriction')
                linked = [s for s in answer.get('sources', [])
                          if f'/api/documents/{document_id}/file' in (s.get('open_url') or '')]
                require(any(s.get('page') == 11 and 'L32A71C' in s.get('text', '') for s in linked),
                        'Cloud QA did not retrieve the newly uploaded p11 model-specific passage')
                require(not any('降级' in str(w) or '暂不可用' in str(w) for w in answer.get('warnings', [])),
                        'Cloud QA used a fallback instead of the configured cloud services')
                report['cloud_qa'] = {'ok': True, 'question': question, 'answer': answer, 'reused_from_report': bool(cached)}
                return {'question': question, 'new_document_source_pages': [s.get('page') for s in linked],
                        'reused_previous_cloud_answer': bool(cached)}

            check('new_document_cloud_retrieval_and_grounded_qa', cloud_qa)
    else:
        report['gold_note'] = 'No manually verified parameter gold is registered for this real source; five-model check omitted'

    def duplicate():
        before = get('/api/health')
        # Same genuine bytes under a different name tests SHA identity, not filename identity.
        repeated = post_file('acceptance-copy-' + source.name)
        require(repeated.get('duplicate') is True and repeated['job']['id'] == job_id,
                'Byte-identical original created another job')
        require(repeated['job']['status'] == 'completed', 'Completed duplicate re-entered processing')
        after = get('/api/health')
        for key in ('chunks', 'products', 'product_parameters'):
            require(after.get(key) == before.get(key), f'Duplicate upload changed {key}')
        return {'same_job': job_id, 'counts_unchanged': True}

    if not args.skip_duplicate:
        check('duplicate_original_is_idempotent_without_reembedding', duplicate)
    report['after_health'] = get('/api/health')
    report['ok'] = bool(report['checks']) and all(row['ok'] for row in report['checks'])
    save()
    print(f'{sum(row["ok"] for row in report["checks"])}/{len(report["checks"])} acceptance checks passed. Report: {report_path}', flush=True)
    return 0 if report['ok'] else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--real-e2e', action='store_true')
    ap.add_argument('--source-file')
    ap.add_argument('--category', default='')
    ap.add_argument('--base-url', default='http://127.0.0.1:8765')
    ap.add_argument('--job-id', help='Resume an existing upload with GET only before acceptance; no initial POST')
    ap.add_argument('--wait-seconds', type=int, default=120, help='Bounded job wait, 0..120; exit 2 means still processing')
    ap.add_argument('--report', default=str(PROJECT / 'data/index/uploads/acceptance-report.json'))
    ap.add_argument('--baseline-params', help='Optional read-only DB comparison against an independently saved seven-field parameter JSON baseline')
    ap.add_argument('--skip-cloud-qa', action='store_true', help='Omit the one real cloud QA request if verified separately')
    ap.add_argument('--skip-duplicate', action='store_true', help='Omit the byte-identical second POST')
    args = ap.parse_args()
    if args.real_e2e:
        return real_e2e(args)
    suite = unittest.TestSuite()
    for cls in (LivePublicationTests, PhysicalPageSourceTests, DurableUploadJobTests, UploadHttpSafetyTests,
                UploadParsingEvidenceTests, MixedPdfPreservationTests, UploadPersistenceContractTests,
                PublicationEdgesTests, PersistedBaselineTests):
        names = unittest.defaultTestLoader.getTestCaseNames(cls)
        if cls in (UploadPersistenceContractTests, MixedPdfPreservationTests):
            names = [name for name in names if name in cls.__dict__]
        suite.addTests(cls(name) for name in names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
