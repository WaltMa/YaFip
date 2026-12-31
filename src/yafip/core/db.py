"""SQLite 连接与事务工具。

约束：
- 每个线程持有独立连接，连接对象绝不跨线程共享；
- 自动提交模式（isolation_level=None），事务用 BEGIN IMMEDIATE 显式开启；
- WAL + busy_timeout=30000，允许任务线程与 API 线程并发读写；
- 连接只由 close_all() 统一关闭；关闭前确认没有线程正在使用它（见 using / close_all）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# 版本守卫：低于该版本的旧库（含业务表）直接拒绝启动（不迁移旧库）
MIN_SCHEMA_VERSION = 10

# close_all() 等待「其它线程正在使用的连接」用完的最长时间
CLOSE_WAIT_SEC = 5.0


def now_iso() -> str:
    """本地时区的秒级时间戳，统一存储格式。"""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


class SchemaVersionError(RuntimeError):
    """旧库版本过低：旧库一律归档重建，不迁移。"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        # 在用连接登记：id(连接) → 连接。close_all() 一次性整体收走，之后各线程取到的是新连接
        self._conns: dict[int, sqlite3.Connection] = {}
        self._lock = threading.Lock()
        self._init_lock = threading.Lock()
        # id(连接) → 正在它上面执行的操作数；关闭连接前据此判断有没有线程还在用
        self._using: dict[int, int] = {}

    # -- 连接 ---------------------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        """取当前线程的连接（线程本地、按需创建）。

        只把它交给 connection()：直接在返回值上执行语句不受关闭保护（见 connection()）。
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        conn = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            isolation_level=None,  # 自动提交，事务显式控制
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        self._local.conn = conn
        with self._lock:
            self._conns[id(conn)] = conn
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """取当前线程的连接，并在代码块内保持「使用中」标记。

        close_all() 只关闭没有线程正在使用的连接：跨线程关闭一条正在执行语句的 SQLite
        连接是未定义行为（对方线程下一次访问就是访问冲突，进程直接崩溃）。本类的查询 /
        事务方法都经过这里；要在连接上直接开只读快照等，同样必须写
        `with db.connection() as conn:`，不要拿 connect() 的返回值直接用。
        """
        while True:
            local = self._local
            conn = self.connect()
            key = id(conn)
            with self._lock:
                # 「确认连接可用」与「打使用标记」在同一把锁内完成：close_all() 要么已经把这条
                # 连走（线程本地存储同时被替换，下面重取），要么之后一定看得到这个标记。
                # connect() 被替换成返回包装对象时（如测试注入 COMMIT 失败），返回值不在登记表里，
                # 但线程本地存储没有变——那不是被收走，照常使用。
                if key in self._conns or self._local is local:
                    self._using[key] = self._using.get(key, 0) + 1
                    break
            # 取到连接之后、打标记之前，连接被 close_all() 收走：重新取（会得到新连接）
        try:
            yield conn
        finally:
            with self._lock:
                left = self._using[key] - 1
                if left > 0:
                    self._using[key] = left
                else:
                    self._using.pop(key, None)

    def close_all(self) -> None:
        """关闭全部连接。

        其它线程正在使用的连接先等它用完（最多 CLOSE_WAIT_SEC 秒）；超时仍在使用的连接
        保留不关——宁可等进程退出时释放，也不在别的线程脚下拆连接。
        """
        with self._lock:
            conns, self._conns = self._conns, {}
            self._local = threading.local()
        deadline = time.monotonic() + CLOSE_WAIT_SEC
        for key, conn in conns.items():
            while True:
                with self._lock:
                    # 「是否在用」的判断与关闭在同一把锁内，与 connection() 打标记互斥：
                    # 判定为空闲的连接不可能在关闭之前被别的线程开始使用
                    if not self._using.get(key):
                        try:
                            conn.close()
                        except Exception:
                            pass
                        break
                if time.monotonic() >= deadline:
                    break  # 仍在使用：保留
                time.sleep(0.01)

    # -- schema -------------------------------------------------------------
    def init_schema(self) -> bool:
        """建库/升级 schema；返回 whitelist_member 是否为本次首次创建。

        流程：读当前 user_version → 旧库（< MIN_SCHEMA_VERSION 且有业务表）
        直接报错提示归档 → 执行 schema.sql（全量权威 DDL，幂等）→
        应用 (current, 目标版本] 区间迁移（脚手架）。
        """
        with self._init_lock, self.connection() as conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            has_tables = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone() is not None
            if current < MIN_SCHEMA_VERSION and has_tables:
                raise SchemaVersionError(
                    f"检测到旧版数据库（user_version={current} < {MIN_SCHEMA_VERSION}）："
                    "旧库一律归档重建，不迁移。请把 data/yafip.db"
                    "（含 -wal/-shm）移到 data/archive/ 后重启，系统将创建全新数据库。"
                )
            first_run = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='whitelist_member'"
                ).fetchone()
                is None
            )
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            from yafip.data.migrations import apply_migrations  # 延迟导入避免循环依赖

            apply_migrations(self, current)
            return first_run

    # -- 查询 ---------------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return list(conn.execute(sql, tuple(params)).fetchall())

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.connection() as conn:
            return conn.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = self.query_one(sql, params)
        if row is None:
            return default
        value = row[0]
        return default if value is None else value

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self.connection() as conn:
            return conn.execute(sql, tuple(params)).rowcount

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        with self.connection() as conn:
            return conn.executemany(sql, rows).rowcount

    # -- 事务 ---------------------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as conn:
            if conn.in_transaction:
                # 嵌套调用复用外层事务，避免 SQLite 的 "cannot start a transaction within a transaction"
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                try:
                    conn.execute("COMMIT")
                except sqlite3.Error:
                    # COMMIT 失败（磁盘满 / IO 错误）时事务仍处于打开状态：
                    # 必须尽力回滚，否则同线程后续写全部汇入这个幽灵事务，
                    # 下一次 tx() 还会因 in_transaction=True 被误当嵌套事务复用。
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise

    # -- 维护 ---------------------------------------------------------------
    def file_size(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return total

    def vacuum(self) -> None:
        with self.connection() as conn:
            conn.execute("VACUUM")

    def integrity_check(self) -> str:
        return str(self.scalar("PRAGMA integrity_check", default="unknown"))
