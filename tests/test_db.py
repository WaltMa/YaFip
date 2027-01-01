"""core/db.py 的连接生命周期：close_all() 不得关闭其它线程正在使用的连接。

修复前的缺陷：任务线程还在收尾（写完成日志 / 发事件 / 跑成功回调）时，主线程 shutdown() 一返回
就 close_all()，把该线程正在执行语句的连接关掉。SQLite 句柄被释放后对方线程继续访问就是
访问冲突，整个进程崩溃（不是抛异常）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

import yafip
from conftest import make_db

from yafip.core import db as db_module


def start(target) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def hold_a_connection(db, seen: dict) -> tuple[threading.Event, threading.Event, threading.Thread]:
    """起一个线程：取一条连接并停住，直到被放行；放行后在同一条连接上再执行一次查询。"""
    entered = threading.Event()
    release = threading.Event()

    def worker():
        with db.connection() as conn:
            seen["conn"] = conn
            entered.set()
            release.wait(5)
            seen["value"] = conn.execute("SELECT 1").fetchone()[0]

    thread = start(worker)
    assert entered.wait(5), "工作线程未进入连接使用区间"
    return entered, release, thread


def test_close_all_waits_for_a_connection_in_use_on_another_thread(tmp_path):
    db = make_db(tmp_path)
    db.scalar("SELECT 1")  # 主线程自己的连接：没有线程在用，应被正常关闭
    seen: dict = {}
    _, release, worker = hold_a_connection(db, seen)
    closed = threading.Event()

    def closer():
        db.close_all()
        closed.set()

    start(closer)
    time.sleep(0.3)
    assert not closed.is_set(), "连接仍在使用，close_all 应等待而不是关闭它"

    release.set()
    worker.join(5)
    assert closed.wait(5), "使用结束后 close_all 应返回"
    assert seen["value"] == 1, "使用中的连接必须一直可用"
    with pytest.raises(sqlite3.ProgrammingError):
        seen["conn"].execute("SELECT 1")  # 使用结束后才被关闭
    assert db.scalar("SELECT 1") == 1  # 之后各线程取到的是新连接
    db.close_all()


def test_close_all_gives_up_after_the_wait_limit_and_leaves_that_connection_open(tmp_path, monkeypatch):
    """等待有上限：卡住的使用方不能拖住关闭流程；超时后那条连接保留不关，使用方照常结束。"""
    monkeypatch.setattr(db_module, "CLOSE_WAIT_SEC", 0.2)
    db = make_db(tmp_path)
    seen: dict = {}
    _, release, worker = hold_a_connection(db, seen)
    closed = threading.Event()

    def closer():
        db.close_all()
        closed.set()

    start(closer)
    assert closed.wait(5), "超过等待上限后 close_all 应返回"
    release.set()
    worker.join(5)
    assert seen["value"] == 1, "超时保留的连接仍应可用"
    seen["conn"].execute("SELECT 1")  # 仍未关闭
    seen["conn"].close()


def test_queries_survive_concurrent_close_all(tmp_path):
    """一个线程持续读写，另一个线程反复 close_all()：不能崩、不能报「连接已关闭」。"""
    db = make_db(tmp_path)
    stop = threading.Event()
    errors: list[BaseException] = []

    def worker():
        try:
            while not stop.is_set():
                with db.tx() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO app_config(key, value, updated_at) VALUES('probe', '1', '2026-01-01')"
                    )
                    conn.execute("DELETE FROM app_config WHERE key='probe'")
                db.query("SELECT key FROM app_config")
                db.query_one("SELECT 1")
                db.execute("DELETE FROM app_config WHERE key='probe'")
                db.executemany("DELETE FROM app_config WHERE key=?", [("probe",), ("probe",)])
        except BaseException as exc:  # noqa: BLE001 - 任何异常都算失败，稍后统一断言
            errors.append(exc)

    thread = start(worker)
    try:
        for _ in range(30):
            db.close_all()
            time.sleep(0.002)
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive() and errors == [], f"连接在使用中被关闭：{errors}"
    db.close_all()


def test_a_replaced_connect_returning_a_wrapper_is_accepted_without_retrying(tmp_path):
    """connect() 允许被替换成返回包装对象（如 test_write_queue 注入「COMMIT 失败」）。

    包装对象不在连接登记表里，守卫必须照常放行——不能当成「被 close_all() 收走」而重试不止。
    放在子线程里跑并限时：一旦退化成死循环，用例是失败而不是挂住整个测试进程。
    """
    db = make_db(tmp_path)
    original = db.connect

    class Wrapper:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    db.connect = lambda: Wrapper(original())  # type: ignore[method-assign]
    outcome: dict = {}

    def exercise():
        try:
            with db.connection() as conn:
                outcome["direct"] = conn.execute("SELECT 1").fetchone()[0]
            outcome["scalar"] = db.scalar("SELECT 2", default=None)
            with db.tx() as conn:
                conn.execute("INSERT INTO app_config(key, value, updated_at) VALUES('probe', '1', '2026-01-01')")
            outcome["row"] = db.scalar("SELECT value FROM app_config WHERE key='probe'")
        except BaseException as exc:  # noqa: BLE001 - 任何异常都算失败
            outcome["error"] = repr(exc)

    worker = start(exercise)
    worker.join(10)
    db.connect = original  # type: ignore[method-assign]
    assert not worker.is_alive(), "守卫对包装连接重试不止（死循环）"
    assert outcome == {"direct": 1, "scalar": 2, "row": "1"}, outcome
    db.close_all()


def test_tx_rolls_back_and_connection_stays_usable_after_close_all(tmp_path):
    """close_all 之后同一线程继续用：拿到的是新连接，事务语义不变。"""
    db = make_db(tmp_path)
    with db.tx():
        db.execute("INSERT INTO app_config(key, value, updated_at) VALUES('probe', '1', '2026-01-01')")
    db.close_all()
    with pytest.raises(RuntimeError, match="故意失败"):
        with db.tx() as conn:
            conn.execute("UPDATE app_config SET value='2' WHERE key='probe'")
            raise RuntimeError("故意失败")
    assert db.scalar("SELECT value FROM app_config WHERE key='probe'") == "1", "失败的事务应回滚"
    db.close_all()


def test_raw_connections_are_only_taken_inside_the_db_module():
    """I-14：`db.connect()` 的返回值不受关闭保护，业务代码取连接一律走查询方法或 `db.connection()`。"""
    package = Path(yafip.__file__).resolve().parent
    offenders = [
        f"{path.relative_to(package).as_posix()}:{lineno}"
        for path in sorted(package.rglob("*.py"))
        if path.name != "db.py"
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if ".connect()" in line
    ]
    assert offenders == [], "业务代码不应直接使用 db.connect()，请写 `with db.connection() as conn:`：" + "、".join(offenders)
