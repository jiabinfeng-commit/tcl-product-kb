"""Zero-network budget regressions. Load stage by default; --formal uses project code."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))

from tclkb.retrieve.budget import BudgetExceeded, BudgetLedger, estimate_tokens
from tclkb.retrieve.embedding import CloudEmbedding


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'usage.sqlite'
        self.ledger = BudgetLedger(self.path)
        self.env = patch.dict(os.environ, {'DUMMY_EMBEDDING_API_KEY': 'dummy-not-a-key'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.load_env = patch('tclkb.storage.pg.load_env')
        self.load_env.start()
        self.addCleanup(self.load_env.stop)
        self.no_sleep = patch('tclkb.retrieve.embedding.time.sleep')
        self.no_sleep.start()
        self.addCleanup(self.no_sleep.stop)
        # Any unstubbed encode is an immediate failure, never a real HTTP request.
        self.no_network = patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('No network'))
        self.no_network.start()
        self.addCleanup(self.no_network.stop)

    def embedder(self, **changes):
        config = dict(provider='cloud', name='test-model', base_url='https://example.invalid/v1',
                      dimensions=2, batch_size=20, timeout=1,
                      api_key_env='DUMMY_EMBEDDING_API_KEY', token_budget=10000,
                      budget_scope=None, budget_ledger=str(self.path))
        config.update(changes)
        return CloudEmbedding(SimpleNamespace(**config))

    @staticmethod
    def response(usage=None, *, data=None):
        raw = {'data': data if data is not None else [{'index': 0, 'embedding': [3., 4.]}]}
        if usage is not None:
            raw['usage'] = usage
        return io.BytesIO(json.dumps(raw).encode())

    @staticmethod
    def http_error(code):
        return urllib.error.HTTPError('https://example.invalid', code, 'dummy', {}, io.BytesIO())

    def test_conservative_estimate_is_utf8_not_character_count(self):
        self.assertEqual(estimate_tokens(['中', 'abc']), 38)
        self.assertEqual(estimate_tokens([]), 0)
        with self.assertRaises(ValueError): estimate_tokens([123])

    def test_reserve_settle_release_idempotence_and_restart(self):
        request_id = self.ledger.reserve('s', 100, 40)
        self.assertEqual(BudgetLedger(self.path).usage('s', 100)['reserved'], 40)
        self.ledger.settle(request_id, 12)
        self.ledger.settle(request_id, 12)
        self.ledger.release(request_id)
        status = self.ledger.usage('s', 100)
        self.assertEqual((status['used'], status['reserved'], status['remaining']), (12, 0, 88))
        with self.assertRaises(ValueError): self.ledger.settle(request_id, 11)

    def test_released_request_cannot_be_settled(self):
        request_id = self.ledger.reserve('s', 20, 10)
        self.ledger.release(request_id)
        self.ledger.release(request_id)
        with self.assertRaises(ValueError): self.ledger.settle(request_id, 1)
        self.assertEqual(self.ledger.usage('s', 20)['remaining'], 20)

    def test_concurrent_independent_connections_cannot_overspend(self):
        # Separate ledger instances exercise SQLite's cross-instance lock.
        self.ledger.usage('race', 10)
        def reserve(_):
            try:
                return BudgetLedger(self.path).reserve('race', 10, 1)
            except BudgetExceeded:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(30)))
        self.assertEqual(sum(result is not None for result in results), 10)
        self.assertEqual(self.ledger.usage('race', 10)['reserved'], 10)

    def test_budget_exhaustion_persists_and_resume_does_not_reset(self):
        self.ledger.reserve('s', 20, 15)
        with self.assertRaises(BudgetExceeded): self.ledger.reserve('s', 20, 10)
        fresh = BudgetLedger(self.path)
        self.assertTrue(fresh.usage('s', 100)['paused'])
        with self.assertRaises(BudgetExceeded): fresh.reserve('s', 100, 1)
        fresh.resume('s')
        self.assertEqual(fresh.usage('s', 100)['reserved'], 15)
        fresh.reserve('s', 100, 1)

    def test_limit_none_tracks_usage_without_reset(self):
        request_id = self.ledger.reserve('s', None, 30)
        self.ledger.settle(request_id, 40)
        status = self.ledger.usage('s', None)
        self.assertEqual(status['used'], 40)
        self.assertIsNone(status['remaining'])
        with self.assertRaises(BudgetExceeded): self.ledger.reserve('s', 39, 1)

    def test_rejects_invalid_counters_and_scope(self):
        for value in (-1, True, 2.5, 2**63):
            with self.assertRaises(ValueError): self.ledger.reserve('s', 100, value)
        with self.assertRaises(ValueError): self.ledger.reserve('', 100, 1)
        with self.assertRaises(ValueError): self.ledger.pause('s', 'raw provider error')

    def test_scope_is_model_specific_dimension_independent_and_budget_independent(self):
        first = self.embedder()
        changed = self.embedder(token_budget=20000)
        dimension = self.embedder(dimensions=4)
        self.assertEqual(first.metadata(), changed.metadata())
        self.assertEqual(first.fingerprint(), changed.fingerprint())
        self.assertEqual(first.budget_scope, changed.budget_scope)
        self.assertEqual(first.budget_scope, dimension.budget_scope)
        self.assertNotEqual(first.fingerprint(), dimension.fingerprint())
        self.assertNotEqual(first.budget_scope, self.embedder(name='another-model').budget_scope)
        self.assertEqual(first.budget_scope, self.embedder(budget_scope='  ').budget_scope)
        self.assertEqual(self.embedder(budget_scope='shared').budget_scope, 'shared')

    def test_success_settles_actual_and_preserves_normalized_vectors(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', return_value=self.response({'total_tokens': 3})) as request:
            vector = embedding.encode(['测试'])[0]
        self.assertAlmostEqual(float(vector[0]), .6, places=6)
        self.assertAlmostEqual(float(vector[1]), .8, places=6)
        self.assertEqual(request.call_count, 1)
        self.assertEqual((embedding.budget_status()['used_tokens'], embedding.budget_status()['reserved_tokens']), (3, 0))
        self.assertFalse(embedding.budget_status()['is_account_balance'])

    def test_missing_and_prompt_usage_fallback(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', side_effect=[self.response(), self.response({'prompt_tokens': 2})]):
            embedding.encode(['中'])
            embedding.encode(['A'])
        self.assertEqual(embedding.budget_usage()['used'], 19 + 2)

    def test_actual_usage_can_exceed_reservation_and_blocks_next_request(self):
        embedding = self.embedder(token_budget=20)
        with patch('urllib.request.OpenerDirector.open', return_value=self.response({'total_tokens': 25})) as request:
            embedding.encode(['a'])
            with self.assertRaises(BudgetExceeded): embedding.encode(['a'])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(embedding.budget_usage()['used'], 25)
        self.assertEqual(embedding.budget_usage()['remaining'], 0)

    def test_empty_input_and_missing_key_make_no_reservation(self):
        embedding = self.embedder()
        self.assertEqual(embedding.encode([]).shape, (0, 2))
        with patch.dict(os.environ, {'DUMMY_EMBEDDING_API_KEY': ''}):
            with self.assertRaises(RuntimeError): embedding.encode(['a'])
        self.assertFalse(self.path.exists())

    def test_timeout_retries_each_keep_a_durable_reservation(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', side_effect=TimeoutError('dummy-secret')) as request:
            with self.assertRaisesRegex(RuntimeError, '连接失败或超时') as error:
                embedding.encode(['abc'])
        self.assertNotIn('dummy-secret', str(error.exception))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(embedding.budget_usage()['reserved'], 3 * 19)
        self.assertEqual(embedding.budget_usage()['used'], 0)

    def test_retry_cannot_send_after_budget_is_exhausted(self):
        embedding = self.embedder(token_budget=38)
        with patch('urllib.request.OpenerDirector.open', side_effect=TimeoutError()) as request:
            with self.assertRaises(BudgetExceeded): embedding.encode(['abc'])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(embedding.budget_usage()['reserved'], 38)

    def test_429_is_persistently_paused_without_retries(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', side_effect=self.http_error(429)) as request:
            with self.assertRaises(BudgetExceeded): embedding.encode(['a'])
            with self.assertRaises(BudgetExceeded): self.embedder().encode(['b'])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(embedding.budget_status()['reason'], 'http_429')
        self.assertEqual(embedding.budget_usage()['reserved'], 17)
        embedding.resume_budget()
        self.assertFalse(embedding.budget_usage()['paused'])
        self.assertEqual(embedding.budget_usage()['reserved'], 17)

    def test_explicit_400_is_released_but_403_also_pauses(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', side_effect=self.http_error(400)):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 400'): embedding.encode(['a'])
        self.assertEqual(embedding.budget_usage()['reserved'], 0)
        self.assertFalse(embedding.budget_usage()['paused'])
        with patch('urllib.request.OpenerDirector.open', side_effect=self.http_error(403)):
            with self.assertRaises(BudgetExceeded): embedding.encode(['a'])
        self.assertEqual(embedding.budget_usage()['reserved'], 0)
        self.assertTrue(embedding.budget_usage()['paused'])

    def test_uncertain_500_then_success_preserves_first_attempt(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', side_effect=[self.http_error(500), self.response({'total_tokens': 2})]):
            embedding.encode(['a'])
        self.assertEqual((embedding.budget_usage()['reserved'], embedding.budget_usage()['used']), (17, 2))

    def test_paid_invalid_vectors_and_invalid_json_are_still_counted(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', return_value=self.response({'total_tokens': 3}, data=[{'index': 0}])):
            with self.assertRaises(ValueError): embedding.encode(['a'])
        with patch('urllib.request.OpenerDirector.open', return_value=io.BytesIO(b'{invalid json')):
            with self.assertRaisesRegex(ValueError, '非法JSON'): embedding.encode(['a'])
        self.assertEqual((embedding.budget_usage()['used'], embedding.budget_usage()['reserved']), (20, 0))

    def test_query_cache_does_not_double_count(self):
        embedding = self.embedder()
        with patch('urllib.request.OpenerDirector.open', return_value=self.response({'total_tokens': 2})) as request:
            embedding.query('abc')
            embedding.query('abc')
        self.assertEqual(request.call_count, 1)
        self.assertEqual(embedding.budget_usage()['used'], 2)

    def test_ledger_failure_stops_http_with_safe_fallback_error(self):
        embedding = self.embedder()
        with patch.object(embedding.ledger, 'reserve', side_effect=OSError('dummy-sensitive-path')):
            with self.assertRaisesRegex(RuntimeError, '本次云调用已停止') as error:
                embedding.encode(['a'])
        self.assertNotIn('dummy-sensitive-path', str(error.exception))


if __name__ == '__main__':
    unittest.main(verbosity=2)
