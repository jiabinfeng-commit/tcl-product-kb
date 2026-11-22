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


# LangGraph 自建的三张检查点表。顺序是「先子表后主表」：三者之间没有外键，
# 但按依赖方向删，万一以后加了约束也不会被顺序绊住。
CHECKPOINT_TABLES: tuple[str, ...] = (
    "checkpoint_writes", "checkpoint_blobs", "checkpoints",
)


def cleanup_checkpoints(dry_run: bool = False) -> dict:
    """删除没有对应 ``conv_session`` 的 LangGraph 检查点。

    为什么按「孤儿」而不是按时间删：
        检查点是断点恢复与确认闸门的真相来源，只要会话还活着就不该删；
        会话一旦被 ``cleanup_sessions`` 按保留期删掉，它的 thread_id 就永远
        不会再被恢复，此时清理才是安全的。保留期因此由会话清理统一决定，
        不需要第二套时间口径。

    参数：
        dry_run  只统计不删除。

    返回：
        {"available": bool, "dry_run": bool, "deleted": {表名: 行数}}
        available=False 表示检查点表还没建（未启用 postgres checkpointer），
        属于正常情况，不当作错误。
    """
    report: dict = {"available": True, "dry_run": dry_run, "deleted": {}}
    try:
        with pg.connect() as conn, conn.cursor() as cur:
            # 大表删除可能拖慢同进程的导购/售后查询，先设语句超时。
            cur.execute("SET LOCAL statement_timeout = '10s'")
            for table in CHECKPOINT_TABLES:
                if dry_run:
                    cur.execute(
                        f"SELECT count(*) FROM {table} WHERE thread_id NOT IN "
                        "(SELECT COALESCE(agent_thread_id, id) FROM conv_session)"
                    )
                    report["deleted"][table] = int(cur.fetchone()[0])
                    continue
                cur.execute(
                    f"DELETE FROM {table} WHERE thread_id NOT IN "
                    "(SELECT COALESCE(agent_thread_id, id) FROM conv_session)"
                )
                report["deleted"][table] = int(cur.rowcount)
    except Exception as exc:  # noqa: BLE001 - 表不存在或库不可用时不应阻塞清理任务
        # UndefinedTable 说明还没启用 postgres checkpointer，属于预期情况；
        # 其余异常（权限、超时）只告警，下一轮调度会重试。
        report["available"] = False
        report["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return report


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
        # 会话删完后，检查点才可能出现孤儿；两步顺序不能反。
        try:
            cleanup_checkpoints()
        except Exception as exc:  # noqa: BLE001 - 同上
            print(f"[warn] 检查点清理失败：{type(exc).__name__}: {exc}")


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
