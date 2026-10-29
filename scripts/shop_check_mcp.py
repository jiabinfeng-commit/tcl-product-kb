#!/usr/bin/env python3
"""P3-B3 · MCP Server 回归：用真实 stdio 客户端跑一遍四个只读工具。

覆盖：
  ① 握手与工具清单：server.name、四个工具名、关键 schema（slots 枚举、必填入参）；
  ② search_products：返回候选，且与进程内 toolkit.run_tool 结果逐字节一致；
  ③ get_product：能取到参数事实与页码出处；
  ④ compare_products：同品类对比可以出差异项；跨品类给出结构化拒绝；
  ⑤ search_docs：故障类问题返回原文、文档名与页码；
  ⑥ 非法入参：工具报错而不是静默返回空结果；
  ⑦ 只读：调用前后数据库行数不变。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_mcp.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from mcp import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

from tclkb.shop import toolkit  # noqa: E402
from tclkb.storage import pg  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))


def payload(result) -> dict:
    """MCP 2.x 目前只在声明了 output schema 时填 structuredContent，否则读文本。"""
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return json.loads(result.content[0].text)


def db_rows(sql: str, args=None) -> list[tuple]:
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args or ())
        return cur.fetchall()


SERVER_PARAMS = StdioServerParameters(
    command=sys.executable,
    args=[str(PROJECT_ROOT / "scripts" / "shop_mcp_server.py")],
    env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")},
    cwd=PROJECT_ROOT,
)


async def run_checks() -> None:
    counts_before = db_rows("""
        SELECT (SELECT count(*) FROM products), (SELECT count(*) FROM shop_sku),
               (SELECT count(*) FROM product_parameters)
    """)[0]

    async with stdio_client(SERVER_PARAMS) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            check("server 名称", init.server_info.name == "tcl-shop",
                  init.server_info.name)

            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            check("工具清单",
                  set(tools) == {"search_products", "get_product",
                                 "compare_products", "search_docs"},
                  ", ".join(sorted(tools)))

            search_schema = tools["search_products"].input_schema
            slot_kinds = (search_schema.get("$defs", {}).get("SlotIn", {})
                          .get("properties", {}).get("kind", {}).get("enum", []))
            check("search_products schema",
                  "category_id" in search_schema.get("required", [])
                  and {"screen_size_in", "volume_l", "wash_kg"} <= set(slot_kinds),
                  ",".join(slot_kinds))
            check("compare_products schema",
                  tools["compare_products"].input_schema.get("required") == ["product_ids"])

            # ② 搜索：两条路径必须同源同结果
            args = {"category_id": "refrigerator",
                    "slots": [{"kind": "volume_l", "value": 300}],
                    "limit": 2}
            result = await session.call_tool("search_products", args)
            check("search_products 未报错", not result.is_error)
            found = payload(result)
            direct = json.loads(json.dumps(toolkit.run_tool("search_products", args),
                                           ensure_ascii=False, default=str))
            check("search_products 与进程内一致", found == direct,
                  f"matched={found.get('matched')}")
            candidates = found.get("candidates", [])
            check("search_products 有候选", bool(candidates),
                  f"matched={found.get('matched')} 品类在售={found.get('total_in_category')}")

            # ③ 单品详情带出处
            if candidates:
                product_id = candidates[0]["product_id"]
                detail = payload(await session.call_tool("get_product",
                                                         {"product_id": product_id}))
                facts = (detail.get("product") or {}).get("parameters") or []
                with_source = [f for f in facts if f.get("doc_title")]
                check("get_product 找到", detail.get("found") is True, str(product_id))
                check("get_product 参数带出处", bool(with_source),
                      f"{len(with_source)}/{len(facts)}")
            else:
                check("get_product 找到", False, "无候选可查")
                check("get_product 参数带出处", False, "无候选可查")

            # ④ 对比：同品类出差异，跨品类结构化拒绝
            tv_ids = [row[0] for row in db_rows("""
                SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
                 WHERE p.category_id = 'tv' GROUP BY p.id ORDER BY p.id LIMIT 2
            """)]
            compared = payload(await session.call_tool("compare_products",
                                                       {"product_ids": tv_ids}))
            check("compare_products 同品类", compared.get("found") is True
                  and len(compared.get("products", [])) == 2, str(tv_ids))
            check("compare_products 有差异项", bool(compared.get("diff_keys")),
                  ",".join(compared.get("diff_keys", [])[:4]))

            fridge_id = db_rows("""
                SELECT p.id FROM products p JOIN shop_sku s ON s.product_id = p.id
                 WHERE p.category_id = 'refrigerator' LIMIT 1
            """)[0][0]
            cross = await session.call_tool("compare_products",
                                           {"product_ids": [tv_ids[0], fridge_id]})
            cross_body = payload(cross) if not cross.is_error else {
                "reason": cross.content[0].text[:80]}
            check("compare_products 跨品类拒绝",
                  (not cross.is_error and cross_body.get("reason") == "cross_category")
                  or (cross.is_error and "品类" in cross_body.get("reason", "")),
                  str(cross_body)[:100])

            # ⑤ 资料检索
            docs = payload(await session.call_tool("search_docs",
                                                   {"query": "空调故障代码 E5"}))
            sources = docs.get("sources") or []
            check("search_docs 有原文", bool(sources), str(len(sources)))
            check("search_docs 带页码/文档",
                  bool(sources) and all(s.get("doc_title") for s in sources)
                  and any(s.get("page") for s in sources),
                  sources[0].get("doc_title", "") if sources else "")

            # ⑥ 非法入参必须报错，且错误原因要让模型读得懂
            bad = await session.call_tool("search_products", {"category_id": "sofa"})
            bad_text = bad.content[0].text if bad.content else ""
            check("非法品类报错", bad.is_error, bad_text[:80])
            # schema 能拦住的（品类枚举）由 SDK 报 Input should be…；
            # schema 拦不住的（如对比数量）由 _run 转成可读的 ToolError。
            check("非法品类错误可读",
                  "category_id" in bad_text
                  and ("Input should be" in bad_text or "参数不合法" in bad_text),
                  bad_text[:120])
            bad_ids = await session.call_tool("compare_products", {"product_ids": [tv_ids[0]]})
            bad_ids_text = bad_ids.content[0].text if bad_ids.content else ""
            check("单个型号对比报错", bad_ids.is_error
                  and "product_ids" in bad_ids_text, bad_ids_text[:120])

    counts_after = db_rows("""
        SELECT (SELECT count(*) FROM products), (SELECT count(*) FROM shop_sku),
               (SELECT count(*) FROM product_parameters)
    """)[0]
    check("只读：调用前后行数不变", counts_before == counts_after,
          f"{counts_before} → {counts_after}")


def main() -> int:
    asyncio.run(run_checks())
    for name, ok, detail in CHECKS:
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" — {detail}" if detail else ""))
    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
