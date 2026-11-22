"""Persistent cloud embedding profiles, serial resumable builds and safe readers.

Constructing, selecting and reading never call a cloud service. Only an explicit
prepare/resume starts one serial background worker. Paid responses are cached
before publication; corpus and model fingerprints prevent cross-model reuse.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import numpy as np

from ..config.loader import load_settings
from ..retrieve.bm25 import BM25Index
from ..retrieve.chunker import Chunk
from ..retrieve.embedding import CloudEmbedding, file_sha256, is_private_endpoint
from ..retrieve.tokens import estimate_tokens
from ..retrieve.hybrid import HybridIndex, PREPROCESSING, SCHEMA_VERSION, corpus_checksum, passage_text

ROOT = Path(__file__).resolve().parents[3]


class BuildBusyError(RuntimeError):
    """The selected model changed, or another build has not stopped yet."""


class _BuildStopped(Exception):
    """构建被主动停下（手动暂停或切换了模型），已完成的向量仍然有效。"""


def _atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        import os
        os.fsync(stream.fileno())
    temp.replace(path)


class ModelStore:
    def __init__(self, data_dir: Path = ROOT / 'data', *, embedding_factory=None, config=None,
                 bootstrap=True):
        self.data_dir = Path(data_dir).resolve()
        self.root = self.data_dir / 'index/model_store'
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / 'profiles.sqlite'
        self.marker = self.root / 'state.json'
        self.cache_path = self.data_dir / 'index/cloud_embedding_cache.sqlite'
        # 向量落盘后端：npy（默认，历史行为）| milvus（Milvus Lite 单文件库）。
        # 用环境变量切换而不是配置字段，避免动 schemas.py 的严格校验；
        # 读取路径与 npy 完全一致（整代取回 ndarray 后 numpy 打分），所以检索语义不变。
        self.vector_backend = (os.environ.get('TCLKB_VECTOR_BACKEND') or 'npy').strip().lower()
        if self.vector_backend not in {'npy', 'milvus'}:
            raise ValueError("TCLKB_VECTOR_BACKEND 只能是 npy 或 milvus")
        self.milvus_uri = Path(os.environ.get('TCLKB_MILVUS_URI')
                               or (self.data_dir / 'index/milvus.db')).expanduser()
        self._factory = embedding_factory or CloudEmbedding
        self._thread = None
        self._thread_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._index_cache = {}
        self._corpus_cache = {}
        self._estimate_cache = {}
        self._current_build = None
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS profiles(
                    id TEXT PRIMARY KEY,name TEXT NOT NULL,dimensions INTEGER NOT NULL,
                    base_url TEXT NOT NULL,api_key_env TEXT NOT NULL,
                    batch_size INTEGER NOT NULL,timeout REAL NOT NULL,status TEXT NOT NULL DEFAULT 'idle',
                    embedded INTEGER NOT NULL DEFAULT 0,total INTEGER NOT NULL DEFAULT 0,
                    generation TEXT,corpus_sha256 TEXT,error TEXT NOT NULL DEFAULT '',updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS selection(singleton INTEGER PRIMARY KEY CHECK(singleton=1),profile_id TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 0);
            ''')
            if 'revision' not in {row[1] for row in db.execute('PRAGMA table_info(selection)')}:
                db.execute('ALTER TABLE selection ADD COLUMN revision INTEGER NOT NULL DEFAULT 0')
        cfg = config or load_settings().models.embedding
        default = self.add_profile(name=cfg.name, dimensions=cfg.dimensions,
                                   base_url=cfg.base_url, api_key_env=cfg.api_key_env,
                                   batch_size=cfg.batch_size, timeout=cfg.timeout)
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO selection(singleton,profile_id) VALUES(1,?)', (default['id'],))
        self._recover_interrupted()
        if bootstrap:
            self._bootstrap_legacy()
        self._touch()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _touch(self):
        _atomic_json(self.marker, {'version': uuid.uuid4().hex, 'updated_at': time.time()})

    def version(self):
        def stamp(path):
            return path.stat().st_mtime_ns if path.exists() else 0
        # 档案库要连 -wal 一起看：WAL 模式下新写入先落在旁路文件里，
        # 只看主库会漏掉构建过程中持续变化的进度。
        return (stamp(self.marker), stamp(self.data_dir / 'index/uploads/manifest.json'),
                stamp(self.db_path), stamp(Path(str(self.db_path) + '-wal')))

    def _selected_id(self):
        return self._selection()[0]

    def _selection(self):
        with self._db() as db:
            row = db.execute('SELECT profile_id,revision FROM selection WHERE singleton=1').fetchone()
        return row[0], row[1]

    def _recover_interrupted(self):
        with (self.root / 'build.lock').open('a') as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                with self._db() as db:
                    db.execute("UPDATE profiles SET status='paused',error=? WHERE status IN ('building','queued')",
                               ('上次准备已中断，已保存进度；请手动继续',))
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _profile(self, profile_id):
        with self._db() as db:
            row = db.execute('SELECT * FROM profiles WHERE id=?', (profile_id,)).fetchone()
        if row is None:
            raise KeyError(profile_id)
        return dict(row)

    def _config(self, profile):
        # provider 必须由地址推出来，不能写死 'cloud'：
        # 表里没有 provider 列，而 loopback / 容器内网地址按定义就是自建服务。
        # 写死会让本地档案被当成云端，从而强制要求 HTTPS 和密钥。
        provider = 'local' if is_private_endpoint(profile['base_url']) else 'cloud'
        return SimpleNamespace(provider=provider, name=profile['name'], dimensions=profile['dimensions'],
                               base_url=profile['base_url'], api_key_env=profile['api_key_env'],
                               batch_size=profile['batch_size'], timeout=profile['timeout'])

    def _embedder(self, profile):
        return self._factory(self._config(profile))

    def add_profile(self, name, dimensions=1024, base_url=None, api_key_env='DASHSCOPE_API_KEY',
                    batch_size=20, timeout=60):
        base_url = (base_url or load_settings().models.embedding.base_url).rstrip('/')
        url = urlsplit(base_url)
        local = is_private_endpoint(base_url)
        allowed_schemes = ('http', 'https') if local else ('https',)
        if (url.scheme not in allowed_schemes or not url.hostname or url.username or url.password
                or url.query or url.fragment or len(base_url) > 500):
            raise ValueError('模型地址必须是 HTTPS（仅本机/容器内网可为 HTTP），且不得带凭据或查询参数')
        if not isinstance(name, str) or not name.strip() or len(name) > 200 or re.search(r'[\r\n\x00]', name):
            raise ValueError('模型名称无效')
        # 本地服务不校验凭据，允许留空；云端必须给出合法的环境变量名。
        if api_key_env and not re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', api_key_env):
            raise ValueError('凭据环境变量名称无效')
        if not local and not api_key_env:
            raise ValueError('云端模型必须指定凭据环境变量名称')
        if (isinstance(dimensions, bool) or not isinstance(dimensions, int) or not 1 <= dimensions <= 8192
                or not isinstance(batch_size, int) or not 1 <= batch_size <= 100
                or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 300):
            raise ValueError('模型维度、批大小或超时无效')
        identity = {'name': name.strip(), 'dimensions': dimensions, 'base_url': base_url}
        profile_id = 'p-' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:20]
        with self._db() as db:
            # Re-registering an existing model must not reset its build state.
            db.execute('''INSERT OR IGNORE INTO profiles
                          (id,name,dimensions,base_url,api_key_env,batch_size,timeout,updated_at)
                          VALUES(?,?,?,?,?,?,?,?)''',
                       (profile_id, name.strip(), dimensions, base_url, api_key_env,
                        batch_size, timeout, time.time()))
        self._touch()
        return self._public(self._profile(profile_id))

    create_profile = add_profile

    def _public(self, profile):
        result = {key: profile[key] for key in ('id', 'name', 'dimensions', 'base_url', 'api_key_env',
                  'batch_size', 'timeout', 'status', 'error', 'updated_at')}
        result['coverage'] = {'embedded': profile['embedded'], 'total': profile['total']}
        result['progress'] = round(100 * profile['embedded'] / profile['total'], 1) if profile['total'] else 0
        result['ready'] = profile['status'] == 'ready'
        return result

    def list_profiles(self):
        with self._db() as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM profiles ORDER BY updated_at,id')]
        return [self._public(row) for row in rows]

    def state(self):
        chosen = self._selected_id()
        full = self._corpus()
        index = self.get_index(bm25=full)
        profiles = self.list_profiles()
        selected = next(p for p in profiles if p['id'] == chosen)
        active = chosen if index.vectors is not None else None
        profile = self._profile(chosen)
        embedder = self._embedder(profile)
        cache_stamp = self.cache_path.stat().st_mtime_ns if self.cache_path.exists() else 0
        estimate_key = (chosen, corpus_checksum(full.chunks), cache_stamp)
        estimate = self._estimate_cache.get(estimate_key)
        if estimate is None:
            unique, found = self._cached([passage_text(c) for c in full.chunks], embedder)
            pending = [text for key, text in unique.items() if key not in found]
            cost = estimate_tokens(pending)
            estimate = {'pending_unique_texts': len(pending), 'uncached_texts': len(pending),
                'cached_texts': len(found), 'tokens': cost,
                'estimated_tokens': cost,
                'method': 'UTF-8 bytes plus 16 per unique uncached text; 仅供参考，不做限流'}
            self._estimate_cache = {estimate_key: estimate}
        return {'chosen_profile_id': chosen, 'selected_profile_id': chosen, 'active_profile_id': active,
                'selected': selected, 'profiles': profiles, 'building_profile_id': self._current_build,
                'status': selected['status'], 'progress': {'done': selected['coverage']['embedded'], 'total': len(full.chunks)},
                'coverage': selected['coverage'], 'estimate': estimate,
                'error': selected['error'], 'warning': index.unavailable_reason,
                'version': self.version()}

    def select(self, profile_id):
        self._profile(profile_id)
        with self._thread_lock:
            if self._current_build and self._current_build != profile_id:
                self._stop_event.set()
            with self._db() as db:
                db.execute('UPDATE selection SET profile_id=?,revision=revision+1 WHERE singleton=1 AND profile_id<>?',
                           (profile_id, profile_id))
            self._index_cache.clear()
            self._touch()
        return self.state()

    def _corpus(self, bm25=None, chunks=None):
        default = bm25 is None and chunks is None
        if default:
            files = [self.data_dir / 'index/bm25.json', self.data_dir / 'index/uploads/manifest.json']
            cache_key = tuple((path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else (0, 0) for path in files)
            cached_corpus = self._corpus_cache.get(cache_key)
            if cached_corpus is not None:
                return cached_corpus
        if chunks is not None:
            values = list(chunks)
        else:
            source = bm25 or BM25Index.load(self.data_dir / 'index/bm25.json')
            values = list(source.chunks)
            seen = {json.dumps(c.to_dict(), sort_keys=True, ensure_ascii=False) for c in values}
            manifest = self.data_dir / 'index/uploads/manifest.json'
            if manifest.exists():
                entries = json.loads(manifest.read_text())['documents']
                store = manifest.parent.resolve()
                for key in sorted(entries, key=int):
                    directory = (store / entries[key]['directory']).resolve()
                    if not directory.is_relative_to(store):
                        raise ValueError('上传切片目录无效')
                    for row in json.loads((directory / 'chunks.json').read_text()):
                        chunk = Chunk(**row)
                        identity = json.dumps(chunk.to_dict(), sort_keys=True, ensure_ascii=False)
                        if identity not in seen:
                            values.append(chunk)
                            seen.add(identity)
        if bm25 is not None and len(bm25.chunks) == len(values) and corpus_checksum(bm25.chunks) == corpus_checksum(values):
            return bm25
        result = BM25Index()
        result.build(values)
        if default:
            self._corpus_cache = {cache_key: result}
        return result

    @contextmanager
    def _cache_db(self):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.cache_path, timeout=30)
        db.execute('CREATE TABLE IF NOT EXISTS embeddings(config_hash TEXT,text_hash TEXT,vector BLOB,'
                   'PRIMARY KEY(config_hash,text_hash))')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _cached(self, texts, embedder):
        by_hash = {hashlib.sha256(text.encode()).hexdigest(): text for text in texts}
        found = {}
        with self._cache_db() as db:
            for key, value in db.execute('SELECT text_hash,vector FROM embeddings WHERE config_hash=?',
                                         (embedder.fingerprint(),)):
                if key not in by_hash:
                    continue
                try:
                    vector = np.frombuffer(value, dtype=np.float32).copy()
                except (TypeError, ValueError):
                    continue
                if (vector.shape == (embedder.dimension,) and np.isfinite(vector).all()
                        and np.isclose(np.linalg.norm(vector), 1, atol=1e-4)):
                    found[key] = vector
        return by_hash, found

    def _set(self, profile_id, **fields):
        fields['updated_at'] = time.time()
        allowed = {'status', 'embedded', 'total', 'generation', 'corpus_sha256', 'error', 'updated_at'}
        if set(fields) - allowed:
            raise ValueError('无效的模型状态字段')
        with self._db() as db:
            db.execute('UPDATE profiles SET ' + ','.join(key + '=?' for key in fields) + ' WHERE id=?',
                       [*fields.values(), profile_id])
        self._touch()

    def _publish(self, profile, chunks, embedder, found, status):
        hashes = [hashlib.sha256(passage_text(c).encode()).hexdigest() for c in chunks]
        rows = [i for i, key in enumerate(hashes) if key in found]
        if not rows:
            self._set(profile['id'], status=status, embedded=0, total=len(chunks), error='')
            return
        vectors = np.stack([found[hashes[i]] for i in rows]).astype(np.float32)
        current = self._profile(profile['id'])
        if self.vector_backend == 'milvus' and status != 'ready':
            # 构建中途不落 Milvus：否则每 100 条就要整代重写一遍（累计 O(n²) 写入）。
            # 期间旧代继续服务，ready 时一次性发布，检索侧不会看到半成品。
            self._set(profile['id'], status=status, embedded=len(rows), total=len(chunks),
                      corpus_sha256=corpus_checksum(chunks), error='')
            return
        if current['generation']:
            try:
                old_vectors, old_rows, _ = self._read_generation(current['generation'], chunks, embedder)
                if old_rows == rows and np.array_equal(old_vectors, vectors):
                    changes = {'status': status, 'embedded': len(rows), 'total': len(chunks),
                               'corpus_sha256': corpus_checksum(chunks), 'error': ''}
                    if any(current[key] != value for key, value in changes.items()):
                        self._set(profile['id'], **changes)
                    return
            except (OSError, ValueError, KeyError, TypeError):
                pass
        directory = self.root / 'generations' / profile['id'] / uuid.uuid4().hex
        directory.mkdir(parents=True)
        rows_sha = None
        if self.vector_backend == 'milvus':
            from . import milvus_index

            collection = f"chunks_{uuid.uuid4().hex}"
            milvus_index.write_collection(self.milvus_uri, collection, rows,
                                          vectors, embedder.dimension)
            _atomic_json(directory / 'rows.json', rows)
            _atomic_json(directory / 'chunks.json', [c.to_dict() for c in chunks])
            rows_sha = file_sha256(directory / 'rows.json')
            meta = {**embedder.metadata(), 'embedding_config_sha256': embedder.fingerprint(),
                    'schema_version': SCHEMA_VERSION, 'preprocessing': PREPROCESSING,
                    'corpus_sha256': corpus_checksum(chunks), 'chunks': len(chunks),
                    'embedded': len(rows), 'backend': 'milvus', 'collection': collection,
                    'vectors_sha256': milvus_index.vectors_digest(vectors),
                    'rows_sha256': rows_sha}
        else:
            with (directory / 'vectors.npy').open('wb') as stream:
                np.save(stream, vectors, allow_pickle=False)
                stream.flush()
                os.fsync(stream.fileno())
            _atomic_json(directory / 'rows.json', rows)
            _atomic_json(directory / 'chunks.json', [c.to_dict() for c in chunks])
            meta = {**embedder.metadata(), 'embedding_config_sha256': embedder.fingerprint(),
                    'schema_version': SCHEMA_VERSION, 'preprocessing': PREPROCESSING,
                    'corpus_sha256': corpus_checksum(chunks), 'chunks': len(chunks), 'embedded': len(rows),
                    'vectors_sha256': file_sha256(directory / 'vectors.npy'),
                    'rows_sha256': file_sha256(directory / 'rows.json')}
        _atomic_json(directory / 'meta.json', meta)
        # Read/validate everything before a transaction advances the pointer.
        self._read_generation(directory.relative_to(self.root).as_posix(), chunks, embedder)
        self._set(profile['id'], status=status, embedded=len(rows), total=len(chunks),
                  generation=directory.relative_to(self.root).as_posix(),
                  corpus_sha256=meta['corpus_sha256'], error='')
        if self.vector_backend == 'milvus':
            self._prune_collections(keep=meta['collection'],
                                    previous=self._collection_of(current['generation']))

    def _collection_of(self, relative):
        """从代际目录的 meta.json 里取出 collection 名；非 milvus 代返回 None。"""
        if not relative:
            return None
        try:
            meta = json.loads((self.root / relative / 'meta.json').read_text())
        except (OSError, ValueError):
            return None
        return meta.get('collection') if meta.get('backend') == 'milvus' else None

    def _prune_collections(self, keep, previous=None):
        """只保留当前代与上一代：留一代用于回滚，其余删除避免无限增长。"""
        from . import milvus_index

        try:
            names = milvus_index.list_collections(self.milvus_uri)
        except Exception:  # noqa: BLE001 - 清理失败不影响正确性，只占磁盘
            return
        for name in names:
            if not name.startswith('chunks_') or name in {keep, previous}:
                continue
            try:
                milvus_index.drop_collection(self.milvus_uri, name)
            except Exception:  # noqa: BLE001
                pass

    def _read_generation(self, relative, chunks, embedder):
        directory = (self.root / relative).resolve()
        if not directory.is_relative_to(self.root.resolve()):
            raise ValueError('模型代际路径无效')
        meta = json.loads((directory / 'meta.json').read_text())
        if (meta.get('schema_version') != SCHEMA_VERSION or meta.get('preprocessing') != PREPROCESSING
                or any(meta.get(key) != value for key, value in embedder.metadata().items())
                or meta['embedding_config_sha256'] != embedder.fingerprint()
                or meta['corpus_sha256'] != corpus_checksum(chunks)):
            raise ValueError('模型或语料版本已经变化')
        rows = json.loads((directory / 'rows.json').read_text())
        if (not isinstance(rows, list) or not all(type(i) is int and 0 <= i < len(chunks) for i in rows)
                or len(set(rows)) != len(rows)):
            raise ValueError('向量切片映射无效')
        if file_sha256(directory / 'rows.json') != meta['rows_sha256']:
            raise ValueError('模型索引校验失败')
        if meta.get('backend') == 'milvus':
            from . import milvus_index

            vectors = milvus_index.read_collection(self.milvus_uri, meta['collection'],
                                                   rows, embedder.dimension)
            if milvus_index.vectors_digest(vectors) != meta['vectors_sha256']:
                raise ValueError('模型索引校验失败')
        else:
            if file_sha256(directory / 'vectors.npy') != meta['vectors_sha256']:
                raise ValueError('模型索引校验失败')
            vectors = np.load(directory / 'vectors.npy', allow_pickle=False, mmap_mode='r')
        if (vectors.shape != (len(rows), embedder.dimension) or vectors.dtype != np.float32
                or not np.isfinite(vectors).all() or not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-4)):
            raise ValueError('模型索引维度或数值无效')
        return vectors, rows, meta

    def get_index(self, bm25=None, *, chunks=None):
        full = self._corpus(bm25, chunks)
        profile = self._profile(self._selected_id())
        embedder = self._embedder(profile)
        checksum = corpus_checksum(full.chunks)
        generation_stamp = ()
        if profile['generation']:
            directory = self.root / profile['generation']
            generation_stamp = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else (0, 0)
                                     for p in (directory / 'vectors.npy', directory / 'rows.json', directory / 'meta.json'))
            if self.vector_backend == 'milvus':
                # milvus 后端的向量在 db 文件里，向量变化不体现在代际目录上，必须一起纳入缓存键。
                generation_stamp += ((self.milvus_uri.stat().st_mtime_ns,
                                      self.milvus_uri.stat().st_size) if self.milvus_uri.exists() else (0, 0),)
        key = (profile['id'], profile['generation'], checksum, generation_stamp)
        cached_index = self._index_cache.get(key)
        if cached_index is not None:
            return cached_index
        vectors = rows = None
        meta = {**embedder.metadata(), 'embedding_config_sha256': embedder.fingerprint()}
        warning = '所选模型尚未准备完整语义索引，当前使用全库关键词检索'
        if profile['generation']:
            try:
                vectors, rows, meta = self._read_generation(profile['generation'], full.chunks, embedder)
            except (OSError, ValueError, KeyError, TypeError):
                warning = '资料或索引版本已变化，当前使用全库关键词检索；可手动继续准备语义索引'
        if vectors is None:
            # New uploads can reuse all already-paid passages with a fresh row
            # mapping, even before a manual build publishes another generation.
            _, found = self._cached([passage_text(c) for c in full.chunks], embedder)
            hashes = [hashlib.sha256(passage_text(c).encode()).hexdigest() for c in full.chunks]
            rows = [i for i, value in enumerate(hashes) if value in found]
            if rows:
                vectors = np.stack([found[hashes[i]] for i in rows]).astype(np.float32)
                meta = {**meta, 'corpus_sha256': checksum, 'chunks': len(full.chunks), 'embedded': len(rows)}
        count = len(rows) if vectors is not None else 0
        if profile['total'] != len(full.chunks) or profile['embedded'] != count:
            status = profile['status'] if profile['status'] in {'building', 'paused'} else ('ready' if count == len(full.chunks) else 'partial' if count else 'idle')
            self._set(profile['id'], total=len(full.chunks), embedded=count, status=status)
        warning = '' if count == len(full.chunks) and count else ('部分资料已具备语义检索，其余资料仍可按关键词查找' if count else warning)
        index = HybridIndex(full, vectors, meta, embedding=embedder,
                            vector_chunk_indices=rows if vectors is not None else None,
                            unavailable_reason=warning)
        self._index_cache = {key: index}
        return index

    load_index = get_index

    def prepare(self, profile_id=None, *, bm25=None, chunks=None):
        selection = self._selection()
        profile_id = profile_id or selection[0]
        self._profile(profile_id)
        if profile_id != selection[0]:
            raise BuildBusyError('所选模型已变化，请对当前模型重新准备')
        full = self._corpus(bm25, chunks)
        with self._thread_lock:
            # Loading the corpus can be slow. A selection made during that
            # work revokes this request before it starts any paid operation.
            if self._selection() != selection:
                raise BuildBusyError('所选模型已变化，请对当前模型重新准备')
            if self._thread and self._thread.is_alive():
                if self._current_build != profile_id:
                    raise BuildBusyError('上一项准备正在暂停，请稍后继续当前模型')
            else:
                # Acquire synchronously: the HTTP caller must receive a real
                # conflict when another process owns the worker, not success
                # followed by a silently paused background task.
                lock = (self.root / 'build.lock').open('a')
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock.close()
                    raise BuildBusyError('上一项准备正在暂停，请稍后继续当前模型') from None
                handed_off = False
                try:
                    if self._selection() != selection:
                        raise BuildBusyError('所选模型已变化，请对当前模型重新准备')
                    profile = self._profile(profile_id)
                    embedder = self._embedder(profile)
                    ready = False
                    if profile['generation']:
                        try:
                            _, rows, _ = self._read_generation(profile['generation'], full.chunks, embedder)
                            ready = len(rows) == len(full.chunks)
                        except (OSError, ValueError, KeyError, TypeError):
                            pass
                    if ready:
                        if profile['status'] != 'ready' or profile['error']:
                            self._set(profile_id, status='ready', error='')
                    else:
                        self._stop_event.clear()
                        self._current_build = profile_id
                        self._set(profile_id, status='queued', total=len(full.chunks), error='')
                        self._thread = threading.Thread(target=self._build,
                            args=(profile, full.chunks, lock, selection), daemon=True)
                        self._thread.start()
                        handed_off = True
                finally:
                    if not handed_off:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                        lock.close()
        return self.state()

    def resume(self, profile_id=None, **kwargs):
        """保留给 HTTP 层的入口名。prepare 本身就只补缺失向量，两者行为一致。"""
        return self.prepare(profile_id, **kwargs)

    def _build(self, profile, chunks, lock, selection):
        with lock:
            found = {}
            embedder = None
            try:
                if not chunks:
                    raise ValueError('知识库暂无可准备的资料')
                embedder = self._embedder(profile)
                texts = [passage_text(c) for c in chunks]
                unique, found = self._cached(texts, embedder)
                pending = [key for key in unique if key not in found]
                self._set(profile['id'], status='building', total=len(chunks), error='')
                checkpoint = len(found)
                if found:
                    self._publish(profile, chunks, embedder, found, 'building')
                start = 0
                while start < len(pending):
                    if self._stop_event.is_set() or self._selection() != selection:
                        raise _BuildStopped()
                    group = pending[start:start + embedder.batch_size]
                    values = embedder.encode([unique[key] for key in group])
                    if (values.shape != (len(group), embedder.dimension) or not np.isfinite(values).all()
                            or not np.allclose(np.linalg.norm(values, axis=1), 1, atol=1e-4)):
                        raise ValueError('向量返回格式异常')
                    with self._cache_db() as db:
                        db.executemany('INSERT OR REPLACE INTO embeddings VALUES(?,?,?)',
                            [(embedder.fingerprint(), key, vector.astype(np.float32).tobytes()) for key, vector in zip(group, values)])
                        db.commit()
                    found.update(zip(group, values))
                    if start == 0 or len(found) - checkpoint >= 100:
                        self._publish(profile, chunks, embedder, found, 'building')
                        checkpoint = len(found)
                    start += len(group)
                self._publish(profile, chunks, embedder, found, 'ready')
            except Exception as exc:
                # 只有「自己停的」才是 paused：这种状态下已落盘的部分向量能直接续用。
                # 其它异常一律 failed，因为没有任何证据表明重试会成功。
                stopped = isinstance(exc, _BuildStopped)
                status = 'paused' if stopped else 'failed'
                if found and embedder is not None:
                    try:
                        self._publish(profile, chunks, embedder, found, status)
                    except Exception:
                        pass  # A failed publication leaves its previous pointer intact.
                self._set(profile['id'], status=status, error=(
                    '已手动暂停，已完成的向量已保存；继续即可只补剩余部分' if stopped
                    else '语义索引暂未准备完成，原文与关键词检索仍可使用'))
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                self._current_build = None
                self._index_cache.clear()

    def wait(self, timeout=10):
        thread = self._thread
        if thread:
            thread.join(timeout)
        return self.state()

    def pause(self, profile_id=None):
        profile_id = profile_id or self._selected_id()
        if self._current_build != profile_id:
            # 没有正在跑的构建时，pause 必须是空操作：
            # 否则会把一个已经 ready 的档案改成 paused，前端就会显示成「没准备好」。
            return self.state()
        self._stop_event.set()
        self._set(profile_id, status='paused', error='已手动暂停，已完成的向量已保存；继续即可只补剩余部分')
        return self.state()

    def stop(self, wait=False):
        self._stop_event.set()
        if self._current_build:
            self.pause(self._current_build)
        if wait and self._thread:
            self._thread.join(10)
        if self.vector_backend == 'milvus':
            # milvus-lite 独占 db 文件：进程内不释放，另一个进程（脚本/调试）就打不开。
            from . import milvus_index

            milvus_index.close_all()

    def _bootstrap_legacy(self):
        """Import valid paid legacy rows without requiring any legacy live vector."""
        index_dir = self.data_dir / 'index'
        meta_path = index_dir / 'cloud_vectors.meta.json'
        if not meta_path.exists() or not (index_dir / 'bm25.json').exists():
            return
        try:
            meta = json.loads(meta_path.read_text())
            if meta.get('schema_version') != SCHEMA_VERSION or meta.get('preprocessing') != PREPROCESSING:
                return
            legacy = self.add_profile(meta['model_id'], meta['dimension'], meta['base_url'])
            profile = self._profile(legacy['id'])
            if profile['generation']:
                return
            embedder = self._embedder(profile)
            if (embedder.fingerprint() != meta['embedding_config_sha256']
                    or any(meta.get(key) != value for key, value in embedder.metadata().items())):
                return
            base = BM25Index.load(index_dir / 'bm25.json')
            if corpus_checksum(base.chunks) != meta['corpus_sha256']:
                return
            full = self._corpus(base)
            found = {}

            def import_rows(directory, chunks, checksum, dimension):
                if file_sha256(directory / 'vectors.npy') != checksum:
                    return
                values = np.load(directory / 'vectors.npy', allow_pickle=False, mmap_mode='r')
                if (values.shape != (len(chunks), dimension) or values.dtype != np.float32
                        or not np.isfinite(values).all() or not np.allclose(np.linalg.norm(values, axis=1), 1, atol=1e-4)):
                    return
                found.update((hashlib.sha256(passage_text(c).encode()).hexdigest(), np.asarray(v).copy())
                             for c, v in zip(chunks, values))

            # Legacy base names differ from the per-document generation names.
            vector_path = index_dir / 'cloud_vectors.npy'
            if file_sha256(vector_path) != meta['vectors_sha256']:
                return
            values = np.load(vector_path, allow_pickle=False, mmap_mode='r')
            if (values.shape != (len(base.chunks), embedder.dimension) or values.dtype != np.float32
                    or not np.isfinite(values).all()):
                return
            if not np.allclose(np.linalg.norm(values, axis=1), 1, atol=1e-4):
                return
            found.update((hashlib.sha256(passage_text(c).encode()).hexdigest(), np.asarray(v).copy())
                         for c, v in zip(base.chunks, values))
            manifest = index_dir / 'uploads/manifest.json'
            if manifest.exists():
                store = manifest.parent.resolve()
                for entry in json.loads(manifest.read_text())['documents'].values():
                    directory = (store / entry['directory']).resolve()
                    if not directory.is_relative_to(store) or not (directory / 'meta.json').exists():
                        continue
                    delta = json.loads((directory / 'meta.json').read_text())
                    if delta.get('fingerprint') != embedder.fingerprint():
                        continue
                    chunks = [Chunk(**row) for row in json.loads((directory / 'chunks.json').read_text())]
                    if corpus_checksum(chunks) == delta.get('corpus_sha256'):
                        import_rows(directory, chunks, delta['vectors_sha256'], delta['dimension'])
            with self._cache_db() as db:
                db.executemany('INSERT OR IGNORE INTO embeddings VALUES(?,?,?)',
                               [(embedder.fingerprint(), key, value.astype(np.float32).tobytes()) for key, value in found.items()])
                db.commit()
            status = 'ready' if all(hashlib.sha256(passage_text(c).encode()).hexdigest() in found for c in full.chunks) else 'partial'
            self._publish(profile, full.chunks, embedder, found, status)
        except (OSError, ValueError, KeyError, TypeError):
            # Text corpus remains available; a damaged optional old index never
            # triggers implicit paid repair or blocks startup.
            return


_STORES = {}
_STORES_LOCK = threading.Lock()


def get_model_store(data_dir: Path = ROOT / 'data') -> ModelStore:
    """Process-local shared manager; cross-process builds use the durable lock."""
    key = str(Path(data_dir).resolve())
    with _STORES_LOCK:
        if key not in _STORES:
            _STORES[key] = ModelStore(Path(key))
        return _STORES[key]
