#!/usr/bin/env python3
"""P5 交易写路径回归（独立于只读工具层）。

覆盖 docs/23 §5.5 与 docs/24 R5/R11 的验收点：
  ① 迁移幂等：连续跑两次不报错；
  ② 订单状态约束：expired 可写，canceled（单 l）被拒；
  ③ 购物车增删改查、超库存拒绝；
  ④ 下单→支付全链路；下单只预留、支付才实扣；
  ⑤ 并发下单 10 次（可用 3）→ 恰好成功 3 单，不超卖；
  ⑥ 支付幂等、幂等键防连点（同参数 5 次只出 1 单）；
  ⑦ 超时订单惰性清理，reserved 回补；
  ⑧ 取消订单释放预留，可再次下单；已支付不能取消；
  ⑨ 跨身份不能读取/支付/取消别人的订单；
  ⑩ HTTP 契约与 409/404 映射；
  ⑪ 写路径不经过工具层（schemas 仍为 4 个，调用前后行数不变）。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase5_write.py

脚本会临时改写一个 SKU 的库存做并发测试，结束时恢复原值，
并删除自己创建的购物车与订单（按随机前缀隔离）。
"""

from __future__ import annotations

import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import guide, order_write, store, toolkit  # noqa: E402
from tclkb.storage import pg  # noqa: E402

sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
from migrate_p5 import migrate  # noqa: E402


def db_one(sql: str, args=()):
    """执行一行查询并返回结果。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


def db_all(sql: str, args=()):
    """执行查询并返回全部行。"""
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def inventory_state(sku_id: int) -> tuple[int, int]:
    """返回 (quantity, reserved)，用于断言预留/实扣口径。"""
    row = db_one("SELECT quantity, reserved FROM shop_inventory WHERE sku_id=%s", (sku_id,))
    return int(row[0]), int(row[1])


class ShopPhase5WriteChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()
        cls.prefix = f"p5test-{uuid.uuid4().hex[:8]}"
        cls.users: list[str] = [cls.prefix]
        cls.cleanup_tokens: list[str] = []
        cls.cleanup_order_ids: list[int] = []
        # 并发测试要独占一个 SKU，先挑一个可改的并记录原值。
        row = db_one("""
            SELECT sku_id FROM shop_inventory
             WHERE quantity >= 5 ORDER BY sku_id LIMIT 1
        """)
        cls.sku_id = row[0]
        cls.original_inventory = inventory_state(cls.sku_id)

    @classmethod
    def tearDownClass(cls) -> None:
        """恢复被改动的库存，删除本脚本创建的购物车与订单。"""
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE shop_inventory SET quantity=%s, reserved=%s WHERE sku_id=%s",
                        (*cls.original_inventory, cls.sku_id))
            cur.execute("DELETE FROM shop_order WHERE user_id = ANY(%s)", (cls.users,))
            if cls.cleanup_order_ids:
                cur.execute("DELETE FROM shop_order WHERE id = ANY(%s)",
                            (cls.cleanup_order_ids,))
            cur.execute("DELETE FROM shop_cart WHERE user_id = ANY(%s)", (cls.users,))
            if cls.cleanup_tokens:
                cur.execute("DELETE FROM shop_cart WHERE token = ANY(%s)",
                            (cls.cleanup_tokens,))

    def new_user(self, suffix: str = "") -> str:
        """生成隔离的测试身份；所有写入都落在这个身份下，便于统一清理。"""
        user_id = f"{self.prefix}-{suffix}" if suffix else self.prefix
        if user_id not in self.users:
            self.users.append(user_id)
        return user_id

    def make_order(self, user_id: str, sku_id: int | None = None,
                   quantity: int = 1, address: dict | None = None) -> dict:
        """加购并下单，返回订单详情；令牌登记到清理列表。"""
        sku_id = sku_id or self.sku_id
        cart = order_write.add_item(user_id, None, sku_id, quantity)
        self.cleanup_tokens.append(cart["cart_token"])
        order = order_write.create_order(user_id, cart["cart_token"],
                                         address or {"city": "上海", "detail": "测试路 1 号"})
        self.cleanup_order_ids.append(order["id"])
        return order

    # ---------- ① 迁移 ----------
    def test_01_migration_is_idempotent(self):
        first = migrate()
        second = migrate()
        self.assertEqual(second["added_columns"], [])
        row = db_one("""
            SELECT pg_get_constraintdef(oid)
              FROM pg_constraint
             WHERE conrelid='shop_order'::regclass AND conname=%s
        """, (first["status_constraint"],))
        self.assertIn("expired", row[0])
        self.assertIsNotNone(db_one("""
            SELECT 1 FROM information_schema.columns
             WHERE table_name='shop_inventory' AND column_name='reserved'
        """))

    # ---------- ② 状态约束 ----------
    def test_02_status_constraint(self):
        # expired 可以写入（P5 超时状态），测完回滚不影响数据。
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO shop_order (order_no, user_id, status, total_amount, address)
                VALUES (%s, %s, 'expired', 0, '{}'::jsonb)
            """, (f"STATUS-{uuid.uuid4().hex[:10]}", self.prefix))
            # 单 l 的 canceled 必须被 CHECK 拒绝。
            with self.assertRaises(Exception):
                cur.execute("""
                    INSERT INTO shop_order (order_no, user_id, status, total_amount, address)
                    VALUES (%s, %s, 'canceled', 0, '{}'::jsonb)
                """, (f"STATUS-{uuid.uuid4().hex[:10]}", self.prefix))
            conn.rollback()

    # ---------- ③ 购物车 ----------
    def test_03_cart_crud_and_stock_guard(self):
        user_id = self.new_user("cart")
        empty = order_write.get_cart(user_id)
        self.assertIsNone(empty["cart_token"])
        self.assertEqual(empty["items"], [])

        added = order_write.add_item(user_id, None, self.sku_id, 2)
        token = added["cart_token"]
        self.cleanup_tokens.append(token)
        self.assertEqual(added["items"][0]["quantity"], 2)
        self.assertEqual(added["total_quantity"], 2)

        # 同 SKU 累加，而不是新增一行。
        added = order_write.add_item(user_id, token, self.sku_id, 1)
        self.assertEqual(len(added["items"]), 1)
        self.assertEqual(added["items"][0]["quantity"], 3)

        item_id = added["items"][0]["id"]
        updated = order_write.update_item(user_id, token, item_id, 1)
        self.assertEqual(updated["items"][0]["quantity"], 1)
        removed = order_write.remove_item(user_id, token, item_id)
        self.assertEqual(removed["items"], [])

        # 超过可用库存直接拒绝，避免把注定失败的条目留在车里。
        # 选一个库存小于 99 的 SKU：数量上限就是 99，否则测不出超限。
        low = db_one("""
            SELECT sku_id, quantity - reserved AS available
              FROM shop_inventory
             WHERE quantity - reserved BETWEEN 1 AND 50
             ORDER BY sku_id LIMIT 1
        """)
        self.assertIsNotNone(low)
        with self.assertRaises(order_write.StockError):
            order_write.add_item(user_id, token, low[0], low[1] + 1)

    # ---------- ④ 下单与支付 ----------
    def test_04_order_reserves_then_pay_consumes(self):
        user_id = self.new_user("flow")
        quantity, reserved = inventory_state(self.sku_id)
        available_before = quantity - reserved

        cart = order_write.add_item(user_id, None, self.sku_id, 2)
        self.cleanup_tokens.append(cart["cart_token"])
        order = order_write.create_order(user_id, cart["cart_token"],
                                         {"city": "上海", "detail": "测试路 2 号"})
        self.cleanup_order_ids.append(order["id"])
        self.assertEqual(order["status"], "created")
        self.assertEqual(order["status_text"], "待付款")
        self.assertTrue(order["expire_at"])
        self.assertEqual(len(order["items"]), 1)

        after_create = inventory_state(self.sku_id)
        self.assertEqual(after_create[0], quantity, "下单不应改 quantity")
        self.assertEqual(after_create[1], reserved + 2, "下单应增加 reserved")
        self.assertEqual(store.available_stock(self.sku_id), available_before - 2)

        paid = order_write.pay_order(user_id, order["id"])
        self.assertEqual(paid["status"], "paid")
        self.assertTrue(paid["paid_at"])
        after_pay = inventory_state(self.sku_id)
        self.assertEqual(after_pay[0], quantity - 2, "支付应实扣 quantity")
        self.assertEqual(after_pay[1], reserved, "支付后 reserved 回落")

        # 支付幂等：重复调用返回同一状态，不再扣库存。
        again = order_write.pay_order(user_id, order["id"])
        self.assertEqual(again["status"], "paid")
        self.assertEqual(inventory_state(self.sku_id), after_pay)

        # 已支付订单不能取消。
        with self.assertRaises(order_write.OrderStateError):
            order_write.cancel_order(user_id, order["id"])

    # ---------- ⑤ 并发 ----------
    def test_05_concurrent_orders_do_not_oversell(self):
        user_id = self.new_user("concurrent")
        quantity, reserved = inventory_state(self.sku_id)
        try:
            with pg.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE shop_inventory SET quantity=3, reserved=0 WHERE sku_id=%s",
                            (self.sku_id,))
            tokens = []
            for _ in range(10):
                cart = order_write.add_item(user_id, None, self.sku_id, 1)
                tokens.append(cart["cart_token"])
            self.cleanup_tokens.extend(tokens)

            def place(token: str) -> bool:
                """下一单；成功返回 True，库存不足返回 False。"""
                try:
                    order = order_write.create_order(
                        user_id, token, {"city": "上海", "detail": "并发"})
                    self.cleanup_order_ids.append(order["id"])
                    return True
                except order_write.StockError:
                    return False

            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(place, tokens))
            self.assertEqual(sum(results), 3, f"应恰好 3 单成功：{results}")

            quantity_now, reserved_now = inventory_state(self.sku_id)
            self.assertEqual(quantity_now, 3)
            self.assertEqual(reserved_now, 3)
            self.assertGreaterEqual(quantity_now - reserved_now, 0)
        finally:
            with pg.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE shop_inventory SET quantity=%s, reserved=%s WHERE sku_id=%s",
                            (quantity, reserved, self.sku_id))

    # ---------- ⑥ 幂等 ----------
    def test_06_order_idempotency(self):
        user_id = self.new_user("idem")
        cart = order_write.add_item(user_id, None, self.sku_id, 1)
        token = cart["cart_token"]
        self.cleanup_tokens.append(token)
        address = {"city": "上海", "detail": "幂等路 1 号"}
        first = order_write.create_order(user_id, token, address)
        self.cleanup_order_ids.append(first["id"])
        for _ in range(4):
            same = order_write.create_order(user_id, token, address)
            self.assertEqual(same["id"], first["id"])
        count = db_one("SELECT count(*) FROM shop_order WHERE user_id=%s", (user_id,))[0]
        self.assertEqual(count, 1)

    # ---------- ⑦ 超时 ----------
    def test_07_expired_order_releases_reserved(self):
        user_id = self.new_user("expire")
        order = self.make_order(user_id, quantity=1)
        quantity, reserved = inventory_state(self.sku_id)
        self.assertGreater(reserved, 0)
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE shop_order SET expire_at = now() - interval '1 minute' WHERE id=%s",
                        (order["id"],))
        report = order_write.expire_orders()
        self.assertIn(order["id"], report["order_ids"])
        found = order_write.get_order(user_id, order["id"])
        self.assertEqual(found["status"], "expired")
        self.assertEqual(inventory_state(self.sku_id), (quantity, reserved - 1))
        with self.assertRaises(order_write.OrderStateError):
            order_write.pay_order(user_id, order["id"])

    # ---------- ⑧ 取消 ----------
    def test_08_cancel_releases_and_can_reorder(self):
        user_id = self.new_user("cancel")
        order = self.make_order(user_id, quantity=1)
        quantity, reserved = inventory_state(self.sku_id)
        cancelled = order_write.cancel_order(user_id, order["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(inventory_state(self.sku_id), (quantity, reserved - 1))
        # 幂等取消。
        self.assertEqual(order_write.cancel_order(user_id, order["id"])["status"], "cancelled")
        # 库存已回补，可以重新下单。
        again = self.make_order(user_id, quantity=1)
        self.assertEqual(again["status"], "created")
        order_write.cancel_order(user_id, again["id"])

    # ---------- ⑨ 归属 ----------
    def test_09_order_ownership(self):
        owner = self.new_user("owner")
        other = self.new_user("other")
        order = self.make_order(owner)
        self.assertIsNone(order_write.get_order(other, order["id"]))
        with self.assertRaises(LookupError):
            order_write.pay_order(other, order["id"])
        with self.assertRaises(LookupError):
            order_write.cancel_order(other, order["id"])

    # ---------- ⑩ HTTP ----------
    def test_10_http_contract(self):
        from fastapi.testclient import TestClient
        from tclkb.serve.app import create_app

        client = TestClient(create_app())
        headers = {"X-Demo-User": "demo-user"}
        added = client.post("/api/shop/cart/items", headers=headers,
                            json={"sku_id": self.sku_id, "quantity": 1})
        self.assertEqual(added.status_code, 201)
        body = added.json()
        token = body["cart_token"]
        self.assertTrue(token)
        self.cleanup_tokens.append(token)

        item_id = body["items"][0]["id"]
        # 购物车令牌走请求头；前端由 api.js 统一附带。
        cart_headers = {**headers, "X-Cart-Token": token}
        patched = client.patch(f"/api/shop/cart/items/{item_id}", headers=cart_headers,
                               json={"quantity": 2})
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["items"][0]["quantity"], 2)

        created = client.post("/api/shop/orders", headers=headers,
                              json={"cart_token": token,
                                    "address": {"city": "上海", "detail": "HTTP 测试"}})
        self.assertEqual(created.status_code, 201)
        order = created.json()
        self.cleanup_order_ids.append(order["id"])
        self.assertEqual(order["status"], "created")

        listed = client.get("/api/shop/orders", headers=headers).json()
        self.assertTrue(any(item["id"] == order["id"] for item in listed["orders"]))

        # 其他身份看不到这笔订单。
        self.assertEqual(client.get(f"/api/shop/orders/{order['id']}",
                                    headers={"X-Demo-User": "demo-guest"}).status_code, 404)
        self.assertEqual(client.post(f"/api/shop/orders/{order['id']}/pay",
                                     headers={"X-Demo-User": "demo-guest"}).status_code, 404)

        paid = client.post(f"/api/shop/orders/{order['id']}/pay", headers=headers)
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.json()["status"], "paid")

        # 缺货 SKU 加购：409，而不是 500。找一个可用库存为 0 的 SKU。
        out_row = db_one("""
            SELECT sku_id FROM shop_inventory
             WHERE quantity - reserved <= 0 ORDER BY sku_id LIMIT 1
        """)
        self.assertIsNotNone(out_row, "演示库应至少有一个缺货 SKU")
        too_many = client.post("/api/shop/cart/items", headers=headers,
                               json={"sku_id": out_row[0], "quantity": 1})
        self.assertEqual(too_many.status_code, 409)

        # 空购物车下单：409。
        empty = client.post("/api/shop/orders", headers=headers,
                            json={"cart_token": "not-exists"})
        self.assertEqual(empty.status_code, 409)

    # ---------- ⑪ 只读边界 ----------
    def test_11_write_path_isolated_from_toolkit(self):
        self.assertEqual(len(toolkit.schemas()), 4)
        before = (db_one("SELECT count(*) FROM shop_order")[0],
                  db_one("SELECT count(*) FROM shop_cart")[0])
        guide.guide("75寸电视", limit=2)
        toolkit.run_tool("search_products", {"category_id": "tv"})
        after = (db_one("SELECT count(*) FROM shop_order")[0],
                 db_one("SELECT count(*) FROM shop_cart")[0])
        self.assertEqual(before, after)

    # ---------- ⑫ 演示订单种子 ----------
    def test_12_demo_orders_seeded_idempotently(self):
        """演示身份必须有历史订单，且种子重复执行不新增行。

        为什么单列一条：助手问「我的订单」时查的是同一张表。演示身份没有订单，
        用户看到的就是「查不到」——看起来像功能坏了，其实是数据断层。
        """
        from tclkb.shop import demo_orders

        first = demo_orders.ensure_orders()
        second = demo_orders.ensure_orders()
        self.assertEqual(second["inserted"], 0, "重复执行又插入了新订单")
        self.assertEqual(second["missing"], 0, "演示订单所需的 SKU/地址缺失")
        self.assertEqual(second["skipped"], len(demo_orders.DEMO_ORDERS),
                         "第二次执行应该全部命中已存在订单")

        demo = order_write.list_orders("demo-user")
        statuses = {order["status"] for order in demo["orders"]}
        self.assertIn("completed", statuses, "demo-user 缺少已完成订单")
        self.assertIn("shipped", statuses, "demo-user 缺少在途订单，物流演示走不通")
        for order in demo["orders"]:
            self.assertTrue(order["is_mock"], "演示订单必须标 is_mock")
            self.assertTrue(order["items"], "订单没有明细，详情页会空白")
        # 首次运行时 first 可能全是 skipped（种子早已写过），不做 inserted 断言。


if __name__ == "__main__":
    unittest.main(verbosity=2)
