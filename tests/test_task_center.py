from __future__ import annotations

import threading
import time

import pytest

from conftest import make_db

from yafip.config import ConfigService
from yafip.core import task_center as tc
from yafip.core.sse import SSEBroker
from yafip.core.task_center import TaskCenter, TaskConflict, TaskSpec


def wait_for(tasks, task_id, statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = tasks.get(task_id)
        if record["status"] in statuses:
            return record
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未进入 {statuses}，当前 {tasks.get(task_id)['status']}")


def make_center(tmp_path):
    db = make_db(tmp_path)
    center = TaskCenter(db, SSEBroker(), max_workers=2)
    return db, center


def spec(handler, task_type="demo", market=None, lock_key=None):
    return TaskSpec(
        task_type=task_type,
        executor=f"fake.{task_type}",
        market=market,
        source="manual",
        params={},
        handler=handler,
        lock_key=lock_key or (task_type if market is None else f"{task_type}:{market}"),
    )


def test_success_and_retry(tmp_path):
    db, center = make_center(tmp_path)
    center.register("ok", lambda ctx, params: {"value": 1})
    task_id = center.submit(spec("ok"))
    record = wait_for(center, task_id, {"SUCCESS"})
    assert record["result"] == '{"value": 1}'
    assert record["task_type"] == "demo"
    assert record["executor"] == "fake.demo"

    new_id = center.retry(task_id)
    assert new_id != task_id
    new_record = wait_for(center, new_id, {"SUCCESS"})
    assert new_record["retry_of"] == task_id


def test_task_conflict(tmp_path):
    db, center = make_center(tmp_path)

    def slow(ctx, params):
        for _ in range(40):
            ctx.checkpoint()
            time.sleep(0.01)
        return {}

    center.register("slow", slow)
    first = center.submit(spec("slow", lock_key="bars:CN_A"))
    with pytest.raises(TaskConflict):
        center.submit(spec("slow", lock_key="bars:CN_A"))
    # 不同 lock_key 可并行
    other = center.submit(spec("slow", lock_key="bars:HK"))
    wait_for(center, other, {"SUCCESS"})
    wait_for(center, first, {"SUCCESS"})


def test_kill_running_task_is_cooperative(tmp_path):
    db, center = make_center(tmp_path)

    def slow(ctx, params):
        for _ in range(200):
            ctx.checkpoint()
            time.sleep(0.01)
        return {}

    center.register("slow", slow)
    task_id = center.submit(spec("slow"))
    wait_for(center, task_id, {"RUNNING"})
    center.kill(task_id)
    record = wait_for(center, task_id, {"KILLED"}, timeout=5.0)
    assert "取消" in (record.get("message") or "")


def test_kill_pending_task(tmp_path):
    """并发上限下的排队任务被杀后不复活：不再依赖无断言的 else 分支。"""
    db = make_db(tmp_path)
    config = ConfigService(db)
    config.set_many({"task.max_concurrency": "1"})
    center = TaskCenter(db, SSEBroker(), config=config)
    release = threading.Event()

    def hold(ctx, params):
        release.wait(10)  # 占住唯一槽位，让后续任务必定进入 PENDING
        return {}

    center.register("hold", hold)
    center.register("quick", lambda ctx, params: {"ok": True})

    running = center.submit(spec("hold", lock_key="demo-running"))
    wait_for(center, running, {"RUNNING"})
    pending = center.submit(spec("quick", task_type="demo2", lock_key="demo2"))
    assert center.get(pending)["status"] == "PENDING", "并发上限未生效，无法验证排队任务被杀"

    center.kill(pending)
    assert center.get(pending)["status"] == "KILLED"

    release.set()
    wait_for(center, running, {"SUCCESS"})
    # 槽位释放后排队泵不能复活已杀任务
    assert center.get(pending)["status"] == "KILLED"
    assert center.active_count() == 0


def test_recover_marks_running_as_failed(tmp_path):
    db, center = make_center(tmp_path)
    db.execute(
        """
        INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at)
        VALUES('abc','demo','fake.demo',NULL,'manual','demo','{}','slow','RUNNING',10,'2026-01-01T00:00:00')
        """
    )
    assert center.recover() == 1
    assert center.get("abc")["status"] == "FAILED"


def test_drain_rejects_new_tasks(tmp_path):
    db, center = make_center(tmp_path)
    center.register("ok", lambda ctx, params: {})
    center.begin_drain()
    with pytest.raises(tc.TaskError):
        center.submit(spec("ok"))


def test_a07_append_log_publishes_sse_log_event(tmp_path):
    """ =A：append_log 随写随推 type=log 的 SSE 事件。"""
    db = make_db(tmp_path)

    class CaptureSSE:
        def __init__(self):
            self.events = []

        def publish(self, event):
            self.events.append(event)

    sse = CaptureSSE()
    center = TaskCenter(db, sse)
    center.append_log("task-x", "INFO", "hello log")
    log_events = [e for e in sse.events if e.get("type") == "log"]
    assert len(log_events) == 1
    assert log_events[0]["task_id"] == "task-x"
    assert log_events[0]["level"] == "INFO"
    assert log_events[0]["message"] == "hello log"
    assert db.scalar("SELECT COUNT(*) FROM task_log WHERE task_id='task-x'") == 1


def test_a08_recover_splits_stopping_and_running(tmp_path):
    """STOPPING → KILLED（用户主动停止），RUNNING → FAILED。"""
    db, center = make_center(tmp_path)
    db.execute(
        """
        INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at)
        VALUES('run1','demo','fake.demo',NULL,'manual','demo','{}','slow','RUNNING',10,'2026-01-01T00:00:00')
        """
    )
    db.execute(
        """
        INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at)
        VALUES('stop1','demo','fake.demo',NULL,'manual','demo','{}','slow','STOPPING',50,'2026-01-01T00:00:00')
        """
    )
    assert center.recover() == 2
    assert center.get("run1")["status"] == "FAILED"
    assert center.get("stop1")["status"] == "KILLED"


def test_active_count_and_kill_all(tmp_path):
    db, center = make_center(tmp_path)

    def slow(ctx, params):
        for _ in range(200):
            ctx.checkpoint()
            time.sleep(0.01)
        return {}

    center.register("slow", slow)
    task_id = center.submit(spec("slow"))
    wait_for(center, task_id, {"RUNNING"})
    assert center.active_count() == 1

    assert center.kill_all() == 1
    wait_for(center, task_id, {"KILLED"}, timeout=5.0)
    assert center.active_count() == 0


def test_success_hook_only_on_real_success(tmp_path):
    """成功回调只在状态守卫 UPDATE 生效时触发：失败/竞态不得清理。"""
    db = make_db(tmp_path)
    calls: list[str] = []
    center = TaskCenter(db, SSEBroker(), max_workers=2,
                        success_hooks=[lambda tid: calls.append(tid)])

    def ok(ctx, params):
        return {}

    def boom(ctx, params):
        raise RuntimeError("fail")

    center.register("ok", ok)
    center.register("boom", boom)
    ok_id = center.submit(spec("ok"))
    wait_for(center, ok_id, {"SUCCESS"})
    assert calls == [ok_id]

    fail_id = center.submit(spec("boom"))
    wait_for(center, fail_id, {"FAILED"})
    assert calls == [ok_id]  # 失败不触发

    # 竞态模拟：任务已被置 KILLED，迟到的 SUCCESS 不应触发回调
    center._finish("ghost", "SUCCESS", result={})
    assert calls == [ok_id]


def test_success_hook_exception_does_not_fail_task(tmp_path):
    """清理回调抛异常时任务仍为 SUCCESS，且记录 WARN。"""
    db = make_db(tmp_path)

    def bad_hook(tid):
        raise RuntimeError("cleanup broken")

    center = TaskCenter(db, SSEBroker(), max_workers=2, success_hooks=[bad_hook])
    center.register("ok", lambda ctx, params: {})
    task_id = center.submit(spec("ok"))
    wait_for(center, task_id, {"SUCCESS"})
    # 成功回调在状态落 SUCCESS 之后才执行：状态已翻转不代表回调已跑完（机器负载高时
    # 立即查日志会读到空），对 WARN 日志做有界等待
    deadline = time.time() + 5.0
    warns = []
    while time.time() < deadline:
        warns = [r for r in db.query(
            "SELECT message FROM task_log WHERE task_id=? AND level='WARN'", (task_id,)
        )]
        if any("cleanup broken" in r["message"] for r in warns):
            break
        time.sleep(0.02)
    assert any("cleanup broken" in r["message"] for r in warns)


def test_shutdown_finalizes_stopping_task(tmp_path):
    """shutdown 的兜底 UPDATE 必须覆盖 STOPPING（kill 后 handler 卡 IO 的场景），
    否则该任务永久停留 STOPPING 占着 lock_key，只能等下次启动 recover 兜底。"""
    db, center = make_center(tmp_path)

    release = threading.Event()

    def slow_handler(ctx, params):
        # 不调用 checkpoint：模拟 handler 卡在网络 IO（收不到取消信号）
        release.wait(5)
        return {"value": 1}

    center.register("slow", slow_handler)
    task_id = center.submit(spec("slow"))
    wait_for(center, task_id, {"RUNNING"})
    center.kill(task_id)
    wait_for(center, task_id, {"STOPPING"})
    # handler 仍卡住（未释放 release）：shutdown 不等待，直接落终态
    center.shutdown()
    release.set()
    record = center.get(task_id)
    assert record["status"] == "FAILED", record["status"]
    # 活跃计数归零：lock_key 不再被占用（shutdown 后线程池已关闭，不再提交新任务验证）
    assert center.active_count() == 0


def test_update_progress_ignores_terminal_task(tmp_path):
    """终态守卫：kill/shutdown 落终态后，迟到的 progress 不得覆盖 stage/message。"""
    db, center = make_center(tmp_path)
    center.register("ok", lambda ctx, params: {"value": 1})
    task_id = center.submit(spec("ok"))
    wait_for(center, task_id, {"SUCCESS"})
    # 模拟 handler 线程在任务成功落库后才调用的迟到进度
    center.update_progress(task_id, 50, "执行中", "迟到的进度")
    record = center.get(task_id)
    assert record["status"] == "SUCCESS"
    assert record["stage"] == "完成"
