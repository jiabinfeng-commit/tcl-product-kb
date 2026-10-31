"""只读产品与资料目录，复用参数库和检索索引的真实来源。"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from ..config.loader import get_registry
from ..storage import pg

ROOT = Path(__file__).resolve().parents[3]
MANUALS_ROOT = (ROOT / "data/raw/manuals").resolve()
UPLOADS_ROOT = (ROOT / "data/raw/uploads").resolve()


def safe_web_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"https", "http"} and parsed.hostname and not parsed.username:
            return value
    except ValueError:
        pass
    return None


def local_manual(value: str | None) -> Path | None:
    if not value:
        return None
    path = (ROOT / value).resolve()
    if ((path.is_relative_to(MANUALS_ROOT) and path.suffix.lower() == ".pdf") or
            (path.is_relative_to(UPLOADS_ROOT) and path.suffix.lower() in
             {".pdf", ".docx", ".txt", ".md", ".html", ".csv"})):
        return path
    return None


def _key(path: str | None, url: str | None) -> str:
    local = local_manual(path)
    return "path:" + str(local) if local else "url:" + (url or "")


def _opaque_id(key: str) -> str:
    return "k-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def _library(index, conn) -> list[dict]:
    """同一原始文件只展示一次，数据库 ID 优先；路径仅用于服务端查找。"""
    entries: dict[str, dict] = {}
    if index is not None:
        unique = {(c.source_path, c.source_url): c for c in index.chunks
                  if c.source_path or c.source_url}
        for c in unique.values():
            key = _key(c.source_path, c.source_url)
            entries[key] = {
                "id": _opaque_id(key), "title": c.doc_title or "产品资料",
                "category_id": c.category_id or "", "doc_type": c.doc_type or "other",
                "source_url": safe_web_url(c.source_url), "_path": local_manual(c.source_path),
                "_key": key,
            }
    with conn.cursor() as cur:
        cur.execute("SELECT id,title,category_id,doc_type,source_path,source_url,meta FROM documents ORDER BY id")
        for doc_id, title, category, kind, path, url, meta in cur.fetchall():
            upload_meta = (meta or {}).get("upload", {})
            canonical = upload_meta.get("canonical_source_path")
            key = _key(canonical or path, url)
            # 无路径/URL 的独立记录不能都合并成同一个空键。
            if key == "url:":
                key = f"database:{doc_id}"
            entries[key] = {
                "id": doc_id, "title": title or "产品资料", "category_id": category or "",
                "doc_type": kind, "source_url": safe_web_url(url),
                "_path": local_manual(path), "_key": key,
                "_filename": upload_meta.get("original_name"),
            }
    names = {c.id: c.display_name or c.name for c in get_registry().all()}
    for doc in entries.values():
        doc["category_name"] = names.get(doc["category_id"], "其他资料")
        path = doc["_path"]
        doc["file_type"] = path.suffix.lower().lstrip(".") if path else ""
        doc["open_url"] = (f"/api/documents/{doc['id']}/file" if path and path.is_file()
                           else doc["source_url"])
    return sorted(entries.values(), key=lambda d: (d["category_name"], d["title"], str(d["id"])))


def _public_document(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def _with_page(url: str | None, page) -> str | None:
    if url and isinstance(page, int) and page > 0:
        return url.split("#", 1)[0] + f"#page={page}"
    return url


def _parameters(conn, product_ids: list[int], library: list[dict]) -> dict[int, list[dict]]:
    out = {pid: [] for pid in product_ids}
    if not product_ids:
        return out
    documents = {d["id"]: d for d in library}
    with conn.cursor() as cur:
        cur.execute("""
            SELECT pp.product_id,pp.parameter_key,pd.name,pd.unit,
                   pp.value_text,pp.value_num,pp.value_raw,pp.source_page,
                   pp.source_doc_id,pp.source_excerpt
            FROM product_parameters pp
            LEFT JOIN parameters pd ON pd.category_id=pp.category_id AND pd.key=pp.parameter_key
            WHERE pp.product_id=ANY(%s)
            ORDER BY pd.id NULLS LAST,pp.parameter_key
        """, (product_ids,))
        for pid, key, name, unit, text, number, raw, page, doc_id, excerpt in cur.fetchall():
            value = text if text is not None and text != "" else (
                f"{number:g}{unit or ''}" if number is not None else (raw or "暂未收录"))
            doc = documents.get(doc_id, {})
            out[pid].append({
                "key": key, "name": name or key, "value": value, "unit": unit or "",
                "page": page, "doc_title": doc.get("title"), "source_doc_id": doc_id,
                "source_url": doc.get("source_url"),
                "open_url": _with_page(doc.get("open_url"), page),
                "excerpt": (excerpt or "")[:1000],
            })
    return out


def _product_dict(row, parameters: list[dict]) -> dict:
    pid, model, normalized, cat_id, cat_name, count = row
    return {"id": pid, "model": model, "model_normalized": normalized,
            "category_id": cat_id, "category_name": cat_name,
            "param_count": count, "parameters": parameters}


def _inventory(conn, library: list[dict], index) -> tuple[list[dict], dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT category_id,count(*) FROM products GROUP BY category_id")
        product_counts = dict(cur.fetchall())
        cur.execute("SELECT count(*) FROM product_parameters")
        param_count = cur.fetchone()[0]
    document_counts = Counter(d["category_id"] for d in library)
    categories = [{"id": c.id, "name": c.display_name or c.name,
                   "product_count": product_counts.get(c.id, 0),
                   "document_count": document_counts.get(c.id, 0)}
                  for c in get_registry().all()]
    stats = {"products": sum(product_counts.values()), "parameters": param_count,
             "documents": len(library), "chunks": len(index.chunks) if index else 0,
             "categories": len(categories)}
    return categories, stats


def catalog(index, category: str = "", q: str = "", limit: int = 12, offset: int = 0) -> dict:
    clauses, args = ["TRUE"], []
    if category:
        clauses.append("p.category_id=%s")
        args.append(category)
    if q.strip():
        literal = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        normalized = re.sub(r"[^A-Za-z0-9]", "", q).upper()
        if normalized:
            clauses.append("(p.model ILIKE %s OR p.model_normalized ILIKE %s)")
            args.extend([f"%{literal}%", f"%{normalized}%"])
        else:
            clauses.append("p.model ILIKE %s")
            args.append(f"%{literal}%")
    where = " AND ".join(clauses)
    with pg.connect() as conn:
        library = _library(index, conn)
        categories, stats = _inventory(conn, library, index)
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM products p WHERE {where}", args)
            total = cur.fetchone()[0]
            cur.execute(f"""
                SELECT p.id,p.model,p.model_normalized,p.category_id,c.display_name,count(pp.id)
                FROM products p JOIN categories c ON c.id=p.category_id
                LEFT JOIN product_parameters pp ON pp.product_id=p.id
                WHERE {where}
                GROUP BY p.id,c.display_name
                ORDER BY c.display_name,p.model_normalized LIMIT %s OFFSET %s
            """, [*args, limit, offset])
            rows = cur.fetchall()
        params = _parameters(conn, [r[0] for r in rows], library)
    return {"categories": categories, "products": [_product_dict(r, params[r[0]]) for r in rows],
            "total": total, "stats": stats}


def products_by_ids(product_ids: list[int]) -> dict[int, dict]:
    """批量读取多个商品的知识库信息（型号 + 参数 + 出处）。

    为什么需要批量版：导购一次要核对几十个候选，逐个调用 ``product()`` 会
    每个商品都重扫一遍 documents 全表（扩容到 300+ 商品后单次推荐要 3 秒），
    这里只加载一次文档库、一次参数查询。

    参数：
        product_ids  商品 id 列表；重复 id 会自动去重，空列表返回空字典
    返回：
        {product_id: product_dict}；不存在的 id 不会出现在结果里
    """
    ids = list(dict.fromkeys(product_ids))
    if not ids:
        return {}
    with pg.connect() as conn:
        library = _library(None, conn)
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id,p.model,p.model_normalized,p.category_id,c.display_name,count(pp.id)
                FROM products p JOIN categories c ON c.id=p.category_id
                LEFT JOIN product_parameters pp ON pp.product_id=p.id
                WHERE p.id=ANY(%s)
                GROUP BY p.id,c.display_name
            """, (ids,))
            rows = cur.fetchall()
        params = _parameters(conn, [r[0] for r in rows], library)
    return {r[0]: _product_dict(r, params[r[0]]) for r in rows}


def product(index, product_id: int) -> dict | None:
    with pg.connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id,p.model,p.model_normalized,p.category_id,c.display_name,count(pp.id)
                FROM products p JOIN categories c ON c.id=p.category_id
                LEFT JOIN product_parameters pp ON pp.product_id=p.id
                WHERE p.id=%s GROUP BY p.id,c.display_name
            """, (product_id,))
            row = cur.fetchone()
        if not row:
            return None
        parameters = _parameters(conn, [product_id], _library(index, conn))[product_id]
    return _product_dict(row, parameters)


def documents(index, category: str = "", q: str = "", limit: int = 12, offset: int = 0) -> dict:
    with pg.connect() as conn:
        library = _library(index, conn)
    query = q.strip().casefold()
    normalized = re.sub(r"[^A-Za-z0-9]", "", query)
    matches = [d for d in library if (not category or d["category_id"] == category)
               and (not query or query in d["title"].casefold() or (
                   normalized and normalized in re.sub(r"[^a-z0-9]", "", d["title"].casefold())))]
    return {"documents": [_public_document(d) for d in matches[offset:offset + limit]],
            "total": len(matches)}


def document_file_info(index, document_id: str) -> tuple[Path, str] | None:
    if not (document_id.isdecimal() or re.fullmatch(r"k-[a-f0-9]{20}", document_id)):
        return None
    with pg.connect() as conn:
        library = _library(index, conn)
    for d in library:
        if str(d["id"]) == document_id or _opaque_id(d["_key"]) == document_id:
            path = d["_path"]
            if path and path.is_file():
                from .uploads import clean_filename
                return path, clean_filename(d.get("_filename") or path.name)
            return None
    return None


def document_path(index, document_id: str) -> Path | None:
    info = document_file_info(index, document_id)
    return info[0] if info else None


def source_links(index, sources: list[dict]) -> None:
    """把答案出处映射到登记过的资料，保留原始页码。"""
    if not sources:
        return
    with pg.connect() as conn:
        library = _library(index, conn)
    by_id = {d["id"]: d for d in library}
    by_key = {d["_key"]: d for d in library}
    for source in sources:
        doc = by_id.get(source.get("document_id")) or by_key.get(
            _key(source.get("source_path"), source.get("source_url")))
        url = doc.get("open_url") if doc else safe_web_url(source.get("source_url"))
        source["open_url"] = _with_page(url, source.get("page"))


def stats(index) -> dict:
    with pg.connect() as conn:
        _, result = _inventory(conn, _library(index, conn), index)
    return result
