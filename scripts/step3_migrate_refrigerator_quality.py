"""修正经原文审计的 12 条历史冰箱参数，默认只预演。

仅允许操作 tcl_product；核对登记 PDF 哈希、物理单元格、参数字典和数据库旧值。
写入前完整备份所有参数行，加锁更新并逐行逐字段核对，重复运行不再修改。
固定清单仅用于已审计的历史数据；新上传文档继续使用通用归一化逻辑。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.storage import pg
from tclkb.normalize.values import normalize_value
from tclkb.config.loader import get_registry

FIXTURE = PROJECT / 'tests/fixtures/refrigerator_quality_migration.json'
ALLOWED = {'value_raw', 'value_text', 'value_num', 'source_bbox', 'source_excerpt', 'value_source'}


def digest(rows):
    # PostgreSQL 的 JSON 可能写成 38，Python 则写成 38.0；统一等值数字的序列化，
    # 使批准计划与提交后的完整行摘要可按同一口径比较。
    def canonical(value):
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value
    return hashlib.sha256(json.dumps(canonical(rows), ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def compact(text):
    return re.sub(r'\s+', '', text or '')


def validate_source(item, registered_path):
    import pymupdf
    source = item['source']
    path = (PROJECT / registered_path).resolve()
    if path != (PROJECT / source['path']).resolve() or not path.is_relative_to(PROJECT / 'data'):
        raise RuntimeError('Registered source path changed')
    if hashlib.sha256(path.read_bytes()).hexdigest() != source['sha256']:
        raise RuntimeError('Source PDF hash changed')
    with pymupdf.open(path) as pdf:
        page = pdf[source['page'] - 1]
        for field, box in [('model_header_text', 'model_header_bbox'), ('label', 'label_bbox'), ('native_text', 'cell_bbox')]:
            # 字体包围盒可能跨格不足 0.1 点，直接裁框会捎带相邻行；
            # 要求文字中心落在已核验单元格内，不能只在整页找到同名子串。
            rect = pymupdf.Rect(source[box])
            words = [word for word in page.get_text('words')
                     if rect.x0 <= (word[0]+word[2])/2 < rect.x1
                     and rect.y0 <= (word[1]+word[3])/2 < rect.y1]
            # 括号和拉丁字母可能属于不同字体片段，但实际位于同一可见基线；
            # 按几何基线和横坐标恢复阅读顺序，不能依赖 PDF 内部绘制顺序。
            lines = []
            for word in sorted(words, key=lambda w: (w[1]+w[3])/2):
                cy = (word[1]+word[3])/2
                if not lines or cy - lines[-1][0] > 2:
                    lines.append((cy, []))
                lines[-1][1].append(word)
            text = ''.join(word[4] for _, line in lines for word in sorted(line, key=lambda w: w[0]))
            if compact(text) != compact(source[field]):
                raise RuntimeError(f'Physical PDF {field} changed: {item["model"]}/{item["parameter_key"]}: {text!r}')
    if set(item['after']) - ALLOWED:
        raise RuntimeError('Unexpected migration field')
    after = item['after']
    if source['value_kind'] == 'graphic':
        if (after['value_raw'] is not None or after['value_num'] is not None
                or after.get('value_source') != 'manual' or '人工核验' not in after['source_excerpt']):
            raise RuntimeError('Graphic transcription must be explicitly manual and nonnumeric')
    else:
        pdef = get_registry().get('refrigerator').get_parameter(item['parameter_key'])
        value = normalize_value(after['value_raw'], pdef)
        if (compact(after['value_raw']) != compact(source['native_text'])
                or value.value_text != after['value_text'] or value.value_num != after['value_num']):
            raise RuntimeError('Repair disagrees with source or current normalization')


def select_change(item, row):
    if any(row.get(key) != item['before'][key] for key in ('source_doc_id', 'source_page')):
        raise RuntimeError('Source identity changed')
    if all(row.get(key) == value for key, value in item['after'].items()):
        return None
    if any(row.get(key) != value for key, value in item['before'].items()):
        raise RuntimeError(f'Old value guard failed: {item["model"]}/{item["parameter_key"]}')
    return {**row, **item['after']}


def migrate(apply=False):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    if pg.pg_info().database != 'tcl_product':
        raise RuntimeError('Migration is limited to tcl_product')
    fixture = json.loads(FIXTURE.read_text())
    if len(fixture['items']) != 12:
        raise RuntimeError('Expected exactly the audited 12 cells')
    directory = None
    with pg.connect() as conn, conn.cursor() as cur:
        if apply:
            cur.execute("SET LOCAL lock_timeout='5s'")
            cur.execute('LOCK TABLE product_parameters IN SHARE ROW EXCLUSIVE MODE')
            cur.execute('LOCK TABLE products, documents, parameters IN SHARE MODE')
        else:
            conn.read_only = True
        cur.execute('SELECT current_database()')
        if cur.fetchone()[0] != 'tcl_product':
            raise RuntimeError('Connected to unexpected database')
        cur.execute('SELECT row_to_json(pp) FROM product_parameters pp ORDER BY id')
        before = [row[0] for row in cur.fetchall()]
        changes = []
        expected = {row['id']: row for row in before}
        for item in fixture['items']:
            cur.execute('''SELECT row_to_json(pp), d.source_path, pd.value_type, pd.unit, pd.normalized_unit
                FROM product_parameters pp JOIN products p ON p.id=pp.product_id
                JOIN documents d ON d.id=pp.source_doc_id
                JOIN parameters pd ON pd.category_id=pp.category_id AND pd.key=pp.parameter_key
                WHERE pp.category_id='refrigerator' AND p.model_normalized=%s AND pp.parameter_key=%s''',
                (item['model'], item['parameter_key']))
            rows = cur.fetchall()
            if len(rows) != 1:
                raise RuntimeError('Expected one unambiguous product parameter')
            row, path, kind, unit, normalized = rows[0]
            if {'value_type': kind, 'unit': unit, 'normalized_unit': normalized} != item['definition']:
                raise RuntimeError('Dictionary unit or type changed')
            validate_source(item, path)
            after = select_change(item, row)
            if after is not None:
                changes.append({'id': row['id'], 'model': item['model'], 'key': item['parameter_key'],
                                'before': row, 'patch': item['after']})
                expected[row['id']] = after
        result = {'apply': apply, 'changes': changes, 'changed_rows': len(changes), 'total_rows': len(before),
                  'before_sha256': digest(before), 'expected_after_sha256': digest(list(expected.values())),
                  'unaffected_rows': len(before)-len(changes)}
        if apply and changes:
            # 只使用已被 Git 忽略的目录，完整数据库备份不得进入待提交文件。
            directory = PROJECT / 'data/index/backups' / ('refrigerator-quality-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
            directory.mkdir(parents=True, mode=0o700)
            (directory / 'before.json').write_text(json.dumps(before, ensure_ascii=False, indent=2))
            (directory / 'plan.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
            for change in changes:
                patch = change['patch']
                assignments = sql.SQL(', ').join(sql.SQL('{}=%s').format(sql.Identifier(key)) for key in patch)
                values = [Jsonb(value) if key == 'source_bbox' else value for key, value in patch.items()]
                cur.execute(sql.SQL('UPDATE product_parameters SET {} WHERE id=%s AND to_jsonb(product_parameters)=%s').format(assignments),
                            [*values, change['id'], Jsonb(change['before'])])
                if cur.rowcount != 1:
                    raise RuntimeError('Full-row update guard failed; transaction rolled back')
            cur.execute('SELECT row_to_json(pp) FROM product_parameters pp ORDER BY id')
            after = [row[0] for row in cur.fetchall()]
            if after != list(expected.values()):
                raise RuntimeError('Unapproved field/row changed; transaction rolled back')
            result.update(backup=str(directory.relative_to(PROJECT)), only_approved_fields_changed=True,
                          after_sha256=digest(after))
    result['committed'] = bool(apply and changes)
    if directory:
        (directory / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    print(json.dumps(migrate(parser.parse_args().apply), ensure_ascii=False, indent=2))
