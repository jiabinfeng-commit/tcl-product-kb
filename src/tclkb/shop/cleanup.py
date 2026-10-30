"""会话清理：超过保留期的 conv_session 连同消息一起删除。

设计要点
--------
- **只删会话**：知识库 10 张表与其余商业表一律不碰；
- **级联删除**：conv_message 的外键是 ON DELETE CASCADE，删主表即可；
- **幂等**：重复执行只是再次匹配更少的行，不会报错；
- **两级触发**：服务启动时跑一次 + 每日 03:00 跑一次（轻量线程，
  不引入 APScheduler / cron）；
- **可演练**：dry_run 只统计不删除，便于上线前确认影响面。
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta

from ..storage import pg

# 会话保留天数。30 天覆盖任何一次演示周期；改保留期只需要改这个默认值
# 或设置环境变量 CONV_RETENTION_DAYS。
DEFAULT_RETENTION_DAYS = 30
# 每日清理时刻（本地时区整点）。演示环境不需要更细的调度粒度。
CLEANUP_HOUR = 3

# 调度线程的停止信号。start/stop 可以重复调用：start 前会 clear，
# stop 只负责置位，不 join，避免服务关闭被一个睡眠中的线程拖住。
_stop_event = threading.Event()
_thread: threading.Thread | None = None


def retention_days() -> int:
    """读取保留天数；非法或非正数回落到默认值，避免误删全部会话。"""
    raw = os.getenv("CONV_RETENTION_DAYS", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return value if value > 0 else DEFAULT_RETENTION_DAYS


def cleanup_sessions(days: int | None = None, dry_run: bool = False) -> dict:
    """删除 updated_at 早于保留期的会话。

    返回 ``{"deleted": n, "session_ids": [...], "retention_days": d, "dry_run": bool}``。
    dry_run 时 ``deleted`` 是"将被删除"的数量，不产生任何写入。

    只对 conv_session 执行 DELETE；conv_message 由数据库外键级联清理。
    这里不手工删消息，避免两段删除之间出现半完成状态。
    """
    keep_days = retention_days() if days is None else days
    if keep_days <= 0:
        raise ValueError("保留天数必须大于 0")

    with pg.connect() as conn, conn.cursor() as cur:
        if dry_run:
            cur.execute(
                """
                SELECT count(*) FROM conv_session
                 WHERE updated_at < now() - make_interval(days => %s)
                """,
                (keep_days,),
            )
            count = cur.fetchone()[0]
            return {"deleted": count, "session_ids": [], "retention_days": keep_days,
                    "dry_run": True}

        # RETURNING 让调用方能看到具体删了哪些会话，排查"会话突然没了"时有用。
        cur.execute(
            """
            DELETE FROM conv_session
             WHERE updated_at < now() - make_interval(days => %s)
            RETURNING id
            """,
            (keep_days,),
        )
        ids = [row[0] for row in cur.fetchall()]
    return {"deleted": len(ids), "session_ids": ids, "retention_days": keep_days,
            "dry_run": False}


def _next_run_delay() -> float:
    """距离下一个 03:00 的秒数；已经过点则安排到明天。"""
    now = datetime.now()
    target = now.replace(hour=CLEANUP_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def _loop() -> None:
    """后台调度循环：睡到下一个清理时刻，执行一次，再计算下一次。"""
    while not _stop_event.is_set():
        if _stop_event.wait(_next_run_delay()):
            return
        try:
            cleanup_sessions()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能拖垮服务
            print(f"[warn] 会话清理失败：{type(exc).__name__}: {exc}")


def start_scheduler() -> None:
    """启动每日清理线程；重复调用不会创建第二个线程。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="conv-cleanup", daemon=True)
    _thread.start()


def stop_scheduler() -> None:
    """通知调度线程退出。线程是 daemon，不 join 也不会阻塞进程退出。"""
    _stop_event.set()
