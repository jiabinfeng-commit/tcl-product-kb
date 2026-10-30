#!/usr/bin/env python3
"""P3-C+ 会话清理回归。

覆盖：
  ① dry-run 只统计不删除；
  ② 40 天前的会话连同消息被删除；
  ③ 重复执行幂等；
  ④ 保留期参数非法时拒绝执行。

跑法：
    /Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3 scripts/shop_check_phase3cplus.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from tclkb.shop import cleanup, session  # noqa: E402
from tclkb.storage import pg  # noqa: E402


def db_one(sql: str, args=()):
    with pg.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


class ShopPhase3CPlusChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        pg.load_env()

    def _make_old_session(self) -> str:
        """创建一个会话并把它改成 40 天前，模拟过期数据。"""
        created = session.create_session(user_id="cleanup-test")
        session_id = created["session_id"]
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE conv_session SET updated_at = now() - interval '40 days' WHERE id = %s",
                (session_id,),
            )
        return session_id

    def test_01_dry_run_reports_without_deleting(self):
        session_id = self._make_old_session()
        report = cleanup.cleanup_sessions(days=30, dry_run=True)
        self.assertTrue(report["dry_run"])
        self.assertGreaterEqual(report["deleted"], 1)
        self.assertEqual(report["session_ids"], [])
        self.assertIsNotNone(db_one("SELECT id FROM conv_session WHERE id=%s", (session_id,)))

    def test_02_old_session_and_messages_deleted(self):
        session_id = self._make_old_session()
        before = db_one("SELECT count(*) FROM conv_message WHERE session_id=%s", (session_id,))[0]
        self.assertGreater(before, 0, "新建会话应有欢迎语")
        report = cleanup.cleanup_sessions(days=30)
        self.assertIn(session_id, report["session_ids"])
        self.assertIsNone(db_one("SELECT id FROM conv_session WHERE id=%s", (session_id,)))
        self.assertEqual(
            db_one("SELECT count(*) FROM conv_message WHERE session_id=%s", (session_id,))[0], 0)

    def test_03_cleanup_is_idempotent(self):
        session_id = self._make_old_session()
        first = cleanup.cleanup_sessions(days=30)
        self.assertIn(session_id, first["session_ids"])
        second = cleanup.cleanup_sessions(days=30)
        self.assertNotIn(session_id, second["session_ids"])

    def test_04_reject_non_positive_retention(self):
        with self.assertRaises(ValueError):
            cleanup.cleanup_sessions(days=0)
        with self.assertRaises(ValueError):
            cleanup.cleanup_sessions(days=-1)

    def test_05_recent_session_untouched(self):
        created = session.create_session(user_id="cleanup-test")
        session_id = created["session_id"]
        cleanup.cleanup_sessions(days=30)
        self.assertIsNotNone(db_one("SELECT id FROM conv_session WHERE id=%s", (session_id,)))
        # 收尾，避免测试污染
        with pg.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM conv_session WHERE id=%s", (session_id,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
