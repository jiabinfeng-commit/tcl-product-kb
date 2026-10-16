"""Offline contract checks for staged ModelStore. Temporary data; no network/PG."""
from __future__ import annotations
import hashlib
import io
import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import numpy as np

candidate_root = Path(__file__).resolve().parents[1]
PROJECT = candidate_root if (candidate_root / 'src/tclkb').is_dir() else Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0, str(PROJECT / 'src'))
if '--formal' in sys.argv or not Path(__file__).with_name('model_store.py').exists():
    if '--formal' in sys.argv:
        sys.argv.remove('--formal')
    from tclkb.retrieve import model_store as module
else:
    MODULE = 'tclkb.retrieve.model_store_staged'
    spec = importlib.util.spec_from_file_location(MODULE, Path(__file__).with_name('model_store.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE] = module
    spec.loader.exec_module(module)
ModelStore = module.ModelStore
BuildBusyError = module.BuildBusyError
from tclkb.retrieve.bm25 import BM25Index
from tclkb.retrieve.chunker import Chunk
from tclkb.retrieve.hybrid import PREPROCESSING, SCHEMA_VERSION, corpus_checksum, passage_text
from tclkb.retrieve.embedding import file_sha256
from tclkb.retrieve.budget import estimate_tokens


class BudgetExceeded(ValueError):
    pass


class FakeFactory:
    def __init__(self):
        self.services = {}
        self.active = 0
        self.maximum_active = 0
        self.block = None
        self.entered = threading.Event()

    def __call__(self, config, **kwargs):
        return FakeCloud(config, self)

    def calls(self, model=None):
        return sum(len(v['calls']) for k, v in self.services.items() if model is None or k == model)


class FakeCloud:
    def __init__(self, cfg, factory):
        self.cfg, self.factory = cfg, factory
        self.model_id, self.dimension, self.batch_size = cfg.name, cfg.dimensions, cfg.batch_size
        self.service = factory.services.setdefault(cfg.name, {'calls': [], 'used': 0, 'paused': False})
        self.token_budget = cfg.token_budget

    def metadata(self):
        return {'provider': 'cloud', 'model_id': self.model_id, 'base_url': self.cfg.base_url,
                'dimension': self.dimension, 'normalization': 'l2', 'query_preprocessing': 'plain_query_v1'}

    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.metadata(), sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def budget_status(self):
        return {'used': self.service['used'], 'remaining': max(0, self.cfg.token_budget - self.service['used']),
                'limit': self.cfg.token_budget, 'paused': self.service['paused']}

    def resume_budget(self):
        self.service['paused'] = False

    def pause_budget(self, reason):
        self.service['paused'] = True

    def vector(self, text):
        values = np.frombuffer(hashlib.sha256((self.model_id + text).encode()).digest(), dtype=np.uint8)[:self.dimension].astype(np.float32) + 1
        return values / np.linalg.norm(values)

    def encode(self, texts):
        cost = estimate_tokens(texts)
        if self.service['paused'] or self.service['used'] + cost > self.cfg.token_budget:
            self.service['paused'] = True
            raise BudgetExceeded('fixture provider quota, do not expose sensitive_diagnostic')
        self.service['calls'].append(list(texts))
        self.service['used'] += cost
        self.factory.active += 1
        self.factory.maximum_active = max(self.factory.maximum_active, self.factory.active)
        try:
            self.factory.entered.set()
            if self.factory.block:
                self.factory.block.wait(3)
            return np.stack([self.vector(text) for text in texts])
        finally:
            self.factory.active -= 1

    def query(self, text):
        return self.encode([text])[0]


class ModelStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tclkb-model-store-')
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name).resolve() / 'data'
        self.index_dir = self.data / 'index'
        self.index_dir.mkdir(parents=True)
        self.factory = FakeFactory()
        self.cfg = SimpleNamespace(provider='cloud', name='qwen3.7-text-embedding-flash', dimensions=3,
            base_url='https://example.invalid/v1', api_key_env='MOCK_API_KEY', token_budget=10000,
            batch_size=1, timeout=10)
        self.old_cfg = SimpleNamespace(**{**vars(self.cfg), 'name': 'qwen3.7-text-embedding'})
        self.base = BM25Index()
        self.base.build([Chunk(text='真实测试隔离甲段，空调过滤器清理说明。', doc_title='doc-one', source_path='isolated-a.pdf', page=1),
                         Chunk(text='真实测试隔离乙段，电视网络连接说明。', doc_title='doc-two', source_path='isolated-b.pdf', page=2),
                         Chunk(text='真实测试隔离丙段，洗衣机排水维护说明。', doc_title='doc-three', source_path='isolated-c.pdf', page=3)])
        self.base.save(self.index_dir / 'bm25.json')
        self.upload = Chunk(text='原已上传说明书独立页，确保重启仍可溯源。', doc_title='doc-four', source_path='isolated-upload.pdf', page=11)
        self._legacy_files()
        self.addCleanup(mock.patch.stopall)
        mock.patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('Real network forbidden')).start()
        mock.patch('tclkb.storage.pg.connect', side_effect=AssertionError('Real PG forbidden')).start()
        self.store = self.make_store()
        self.addCleanup(lambda: self.store.stop(wait=True))
        self.flash = self.store.state()['chosen_profile_id']
        self.old = next(p['id'] for p in self.store.list_profiles() if p['name'] == self.old_cfg.name)

    def make_store(self):
        return ModelStore(self.data, embedding_factory=self.factory, config=self.cfg)

    def _legacy_files(self):
        embedder = self.factory(self.old_cfg)
        vectors = np.stack([embedder.vector(passage_text(c)) for c in self.base.chunks])
        np.save(self.index_dir / 'cloud_vectors.npy', vectors, allow_pickle=False)
        meta = {**embedder.metadata(), 'embedding_config_sha256': embedder.fingerprint(),
                'schema_version': SCHEMA_VERSION, 'preprocessing': PREPROCESSING,
                'corpus_sha256': corpus_checksum(self.base.chunks), 'vectors_sha256': file_sha256(self.index_dir / 'cloud_vectors.npy')}
        (self.index_dir / 'cloud_vectors.meta.json').write_text(json.dumps(meta))
        directory = self.index_dir / 'uploads/old-delta'
        directory.mkdir(parents=True)
        (directory / 'chunks.json').write_text(json.dumps([self.upload.to_dict()]))
        np.save(directory / 'vectors.npy', np.stack([embedder.vector(passage_text(self.upload))]), allow_pickle=False)
        delta = {'fingerprint': embedder.fingerprint(), 'dimension': 3,
                 'corpus_sha256': corpus_checksum([self.upload]), 'vectors_sha256': file_sha256(directory / 'vectors.npy')}
        (directory / 'meta.json').write_text(json.dumps(delta))
        (directory.parent / 'manifest.json').write_text(json.dumps({'schema': 1, 'documents': {'29': {'directory': directory.name}}}))
        self.original_bytes = {p.relative_to(self.index_dir).as_posix(): p.read_bytes()
                               for p in [self.index_dir / 'bm25.json', self.index_dir / 'cloud_vectors.npy',
                                         self.index_dir / 'cloud_vectors.meta.json', directory / 'meta.json', directory / 'vectors.npy']}

    def test_startup_and_selection_are_cloud_free_and_legacy_is_immediately_reusable(self):
        self.assertEqual(self.factory.calls(), 0)
        fallback = self.store.get_index()
        self.assertIsNone(fallback.vectors)
        self.assertEqual(len(fallback.chunks), 4)
        self.assertTrue(fallback.unavailable_reason)
        self.store.select(self.old)
        old = self.store.get_index()
        self.assertEqual(old.vectors.shape, (4, 3))
        self.assertEqual(old.metadata['model_id'], self.old_cfg.name)
        self.assertEqual(old.chunks[-1].page, 11)
        self.store.select(self.flash)
        self.assertIsNone(self.store.get_index().vectors)
        self.store.select(self.old)
        self.assertEqual(self.store.get_index().vectors.shape, (4, 3))
        self.assertEqual(self.factory.calls(), 0)

    def test_serial_build_is_durable_and_switching_back_does_not_rebill(self):
        self.store.prepare()
        state = self.store.wait()
        self.assertEqual(state['selected']['status'], 'ready')
        self.assertEqual(state['selected']['coverage'], {'embedded': 4, 'total': 4})
        self.assertEqual(self.factory.maximum_active, 1)
        self.assertEqual(self.factory.calls(self.cfg.name), 4)
        recreated = self.make_store()
        self.addCleanup(recreated.stop)
        self.assertEqual(recreated.get_index().vectors.shape, (4, 3))
        recreated.select(self.old)
        recreated.select(self.flash)
        recreated.prepare()
        recreated.wait()
        self.assertEqual(self.factory.calls(self.cfg.name), 4)
        for name, raw in self.original_bytes.items():
            self.assertEqual((self.index_dir / name).read_bytes(), raw)

    def test_budget_pause_saves_partial_vectors_and_manual_resume_only_builds_missing(self):
        self.store.update_budget(self.flash, estimate_tokens([passage_text(self.base.chunks[0])]))
        self.store.prepare()
        paused = self.store.wait()
        self.assertEqual(paused['selected']['status'], 'paused')
        self.assertEqual(paused['selected']['coverage'], {'embedded': 1, 'total': 4})
        self.assertIsNone(paused['active_profile_id'])
        self.assertIsNone(self.store.get_index().vectors)
        self.assertNotIn('sensitive_diagnostic', json.dumps(paused))
        calls = self.factory.calls()
        restarted = self.make_store()
        self.addCleanup(restarted.stop)
        self.assertEqual(self.factory.calls(), calls)
        self.assertEqual(restarted.state()['selected']['status'], 'paused')
        restarted.update_budget(self.flash, 10000)
        self.assertTrue(restarted.state()['selected']['usage']['paused'], 'Raising a limit silently resumed cloud spending')
        restarted.resume()
        ready = restarted.wait()
        self.assertEqual(ready['selected']['status'], 'ready')
        self.assertEqual(self.factory.calls(self.cfg.name), 4)

    def test_new_text_only_upload_enters_full_bm25_and_only_missing_passage_is_embedded(self):
        self.store.select(self.old)
        self.store.get_index()
        new = Chunk(text='全新隔离的上传证据，独有的电视操作步骤。', doc_title='doc-five', source_path='new-only.txt')
        directory = self.index_dir / 'uploads/text-only'
        directory.mkdir()
        (directory / 'chunks.json').write_text(json.dumps([new.to_dict()]))
        path = directory.parent / 'manifest.json'
        data = json.loads(path.read_text())
        data['documents']['30'] = {'directory': 'text-only', 'kind': 'text_only'}
        path.write_text(json.dumps(data))
        index = self.store.get_index()
        self.assertEqual(len(index.chunks), 5)
        self.assertEqual(index.vectors.shape[0], 4)
        self.assertEqual(index.vector_chunk_indices.tolist(), [0, 1, 2, 3])
        self.assertTrue(any('独有的电视操作步骤' in c.text for c, _ in index.bm25.search('独有的电视操作步骤', top_k=5)))
        self.store.prepare()
        state = self.store.wait()
        self.assertEqual(state['selected']['coverage'], {'embedded': 5, 'total': 5})
        self.assertEqual(self.factory.calls(self.old_cfg.name), 1)

    def test_profiles_are_identity_stable_and_dimension_change_cannot_reset_same_model_usage(self):
        self.store.prepare(); self.store.wait()
        same = self.store.add_profile(self.cfg.name, 3, self.cfg.base_url, 'MOCK_API_KEY', token_budget=999999)
        self.assertEqual(same['id'], self.flash)
        self.assertEqual(same['token_budget'], 10000)
        different = self.store.add_profile(self.cfg.name, 4, self.cfg.base_url, 'MOCK_API_KEY')
        self.assertNotEqual(different['id'], self.flash)
        self.assertEqual(different['usage']['used'], self.factory.services[self.cfg.name]['used'])
        self.store.select(different['id'])
        self.assertIsNone(self.store.get_index().vectors)
        self.assertEqual(self.factory.calls(self.cfg.name), 4)

    def test_corrupt_generation_cannot_poison_reader_and_no_paid_repair_occurs(self):
        self.store.select(self.old)
        row = self.store._profile(self.old)
        generation = self.store.root / row['generation']
        (generation / 'vectors.npy').write_bytes(b'corrupt')
        with sqlite3.connect(self.store.cache_path) as db:
            db.execute('DELETE FROM embeddings')
        db.close()
        self.store._index_cache.clear()
        index = self.store.get_index()
        self.assertIsNone(index.vectors)
        self.assertTrue(index.bm25.search('空调过滤器', top_k=5))
        self.assertIsNone(self.store.state()['active_profile_id'])
        self.assertEqual(self.factory.calls(), 0)

    def test_interrupted_build_is_paused_on_restart_without_network(self):
        self.store._set(self.flash, status='building')
        restarted = self.make_store()
        self.addCleanup(restarted.stop)
        self.assertEqual(restarted.state()['selected']['status'], 'paused')
        self.assertEqual(self.factory.calls(), 0)

    def test_invalid_profile_rejected_without_secrets_or_mutation(self):
        before = len(self.store.list_profiles())
        for endpoint in ('http://example.invalid', 'https://name:secret@example.invalid', 'https://example.invalid/?key=secret'):
            with self.assertRaises(ValueError):
                self.store.add_profile('some-model', 3, endpoint)
        with self.assertRaises(ValueError):
            self.store.add_profile('some-model', 0, self.cfg.base_url)
        self.assertEqual(len(self.store.list_profiles()), before)
        self.assertNotIn('secret', json.dumps(self.store.state()))

    def test_estimate_does_not_block_affordable_partial_batch_and_shrinks_batch(self):
        first_cost = estimate_tokens([passage_text(self.base.chunks[0])])
        profile = self.store.add_profile('new-model-batch-20', 3, self.cfg.base_url, 'MOCK_API_KEY',
                                         token_budget=first_cost, batch_size=20)
        self.store.select(profile['id'])
        before = self.store.state()
        self.assertFalse(before['estimate']['within_budget'])
        self.assertGreater(before['estimate']['tokens'], first_cost)
        self.store.prepare()
        state = self.store.wait()
        calls = self.factory.services['new-model-batch-20']['calls']
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 1, 'An affordable one-text prefix was blocked by the configured batch of twenty')
        self.assertEqual(state['coverage'], {'embedded': 1, 'total': 4})
        self.assertEqual(state['status'], 'paused')
        self.assertEqual(state['progress'], {'done': 1, 'total': 4})

    def test_budget_reduction_during_build_applies_before_next_request_and_all_dimensions(self):
        other = self.store.add_profile(self.cfg.name, 4, self.cfg.base_url, 'MOCK_API_KEY')
        self.factory.block = threading.Event()
        self.store.prepare()
        self.assertTrue(self.factory.entered.wait(2))
        first_cost = self.factory.services[self.cfg.name]['used']
        self.store.update_budget(other['id'], first_cost)
        self.factory.block.set()
        state = self.store.wait()
        self.assertEqual(self.factory.calls(self.cfg.name), 1)
        self.assertEqual(state['status'], 'paused')
        self.assertTrue(all(p['token_budget'] == first_cost for p in state['profiles'] if p['name'] == self.cfg.name))

    def test_manual_pause_is_durable_stops_query_and_does_not_resume_after_restart(self):
        self.factory.block = threading.Event()
        self.store.prepare()
        self.assertTrue(self.factory.entered.wait(2))
        self.store.pause()
        self.factory.block.set()
        self.store.wait()
        self.assertEqual(self.factory.calls(self.cfg.name), 1)
        restarted = self.make_store()
        self.addCleanup(restarted.stop)
        self.assertTrue(restarted.state()['usage']['paused'])
        self.assertIsNone(restarted.get_index().vectors)
        restarted.update_budget(self.flash, 999999)
        self.assertTrue(restarted.state()['usage']['paused'])
        self.assertEqual(self.factory.calls(self.cfg.name), 1)

    def test_two_managers_never_send_concurrent_build_requests(self):
        self.factory.block = threading.Event()
        self.store.prepare()
        self.assertTrue(self.factory.entered.wait(2))
        second = self.make_store()
        self.addCleanup(second.stop)
        new = second.add_profile('second-cloud-model', 3, self.cfg.base_url, 'MOCK_API_KEY')
        second.select(new['id'])
        with self.assertRaises(BuildBusyError):
            second.prepare(new['id'])
        self.assertEqual(self.factory.calls('second-cloud-model'), 0)
        self.factory.block.set()
        self.store.wait()
        self.assertEqual(self.factory.maximum_active, 1)

    def test_selection_during_corpus_read_revokes_old_prepare_before_cloud(self):
        new = self.store.add_profile('other-cloud-model', 3, self.cfg.base_url, 'MOCK_API_KEY')
        entered, release = threading.Event(), threading.Event()
        original = self.store._corpus
        errors = []
        def delayed(*args, **kwargs):
            if threading.current_thread().name == 'delayed-prepare':
                entered.set()
                self.assertTrue(release.wait(3))
            return original(*args, **kwargs)
        def prepare():
            try:
                self.store.prepare()
            except Exception as exc:
                errors.append(exc)
        with mock.patch.object(self.store, '_corpus', side_effect=delayed):
            thread = threading.Thread(target=prepare, name='delayed-prepare')
            thread.start()
            self.assertTrue(entered.wait(2))
            self.store.select(new['id'])
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], BuildBusyError)
        self.assertEqual(self.factory.calls(), 0, 'Revoked old-model prepare made a paid request')
        self.assertEqual(self.store.state()['chosen_profile_id'], new['id'])

    def test_switch_while_old_request_is_inflight_reports_busy_for_new_prepare(self):
        new = self.store.add_profile('other-cloud-model', 3, self.cfg.base_url, 'MOCK_API_KEY')
        self.factory.block = threading.Event()
        self.store.prepare()
        self.assertTrue(self.factory.entered.wait(2))
        self.store.select(new['id'])
        with self.assertRaises(BuildBusyError):
            self.store.prepare()
        self.factory.block.set()
        self.store.wait()
        self.assertEqual(self.factory.calls(self.cfg.name), 1)
        self.assertEqual(self.factory.calls('other-cloud-model'), 0)
        self.store.prepare()
        self.assertEqual(self.store.wait()['status'], 'ready')
        self.assertEqual(sum(map(len, self.factory.services['other-cloud-model']['calls'])), 4)

    def test_ready_prepare_is_noop_and_identical_publication_reuses_generation(self):
        self.store.prepare(); self.store.wait()
        directory = self.store.root / 'generations' / self.flash
        before = {p.name for p in directory.iterdir()}
        generation = self.store._profile(self.flash)['generation']
        for _ in range(3):
            with mock.patch.object(module.threading, 'Thread', side_effect=AssertionError('No-op must not start worker')):
                self.assertEqual(self.store.prepare()['status'], 'ready')
        self.assertEqual(before, {p.name for p in directory.iterdir()})
        profile = self.store._profile(self.flash)
        embedder = self.store._embedder(profile)
        full = self.store._corpus()
        _, found = self.store._cached([passage_text(c) for c in full.chunks], embedder)
        self.store._publish(profile, full.chunks, embedder, found, 'ready')
        self.assertEqual(self.store._profile(self.flash)['generation'], generation)
        self.assertEqual(before, {p.name for p in directory.iterdir()})
        self.assertEqual(self.factory.calls(self.cfg.name), 4)
        self.assertEqual(self.store.state()['estimate']['cached_texts'], 4)
        self.assertEqual(self.store.state()['estimate']['uncached_texts'], 0)

    def test_incompatible_legacy_preprocessing_is_never_imported_as_paid_cache(self):
        fresh = self.data.parent / 'incompatible-data'
        fresh_index = fresh / 'index'
        fresh_index.mkdir(parents=True)
        for name in ('bm25.json', 'cloud_vectors.npy', 'cloud_vectors.meta.json'):
            (fresh_index / name).write_bytes((self.index_dir / name).read_bytes())
        meta_path = fresh_index / 'cloud_vectors.meta.json'
        meta = json.loads(meta_path.read_text())
        meta['preprocessing'] = 'incompatible_old_preprocessing'
        meta_path.write_text(json.dumps(meta))
        store = ModelStore(fresh, embedding_factory=self.factory, config=self.cfg)
        self.addCleanup(store.stop)
        self.assertFalse(any(p['coverage']['embedded'] for p in store.list_profiles()))
        self.assertIsNone(store.get_index().vectors)
        self.assertEqual(self.factory.calls(), 0)

    def test_real_budget_ledger_contract_with_mocked_cloud_keeps_partial_and_resumes(self):
        from tclkb.retrieve.embedding import CloudEmbedding
        store = ModelStore(self.data, embedding_factory=CloudEmbedding, config=self.cfg)
        self.addCleanup(store.stop)
        store.update_budget(self.flash, 1000)
        calls = []

        def response(request, **kwargs):
            payload = json.loads(request.data)
            calls.append(payload)
            return io.BytesIO(json.dumps({'data': [
                {'index': i, 'embedding': [1., 0., 0.]} for i, _ in enumerate(payload['input'])],
                'usage': {'total_tokens': 1000}}).encode())

        with mock.patch('tclkb.storage.pg.load_env'), mock.patch.dict('os.environ', {'MOCK_API_KEY': 'offline-test-only'}), \
                mock.patch('urllib.request.OpenerDirector.open', side_effect=response):
            store.prepare(); paused = store.wait()
            self.assertEqual(len(calls), 1)
            self.assertEqual(paused['status'], 'paused')
            self.assertEqual(paused['coverage']['embedded'], 1)
            self.assertEqual(paused['usage']['used_tokens'], 1000)
            before = store.version()
            store.update_budget(self.flash, 5000)
            self.assertTrue(store.state()['usage']['paused'])
            store.resume(); ready = store.wait()
            self.assertEqual(len(calls), 4)
            self.assertEqual(ready['status'], 'ready')
            self.assertEqual(ready['usage']['used_tokens'], 4000)
            self.assertNotEqual(before, store.version())
            self.assertEqual(store.get_index().vectors.shape, (4, 3))


if __name__ == '__main__':
    unittest.main(verbosity=2)
