"""任务路由行为测试（此前 9 个端点零功能测试，仅 DELETE 403 被覆盖）。"""
from __future__ import annotations

import json
import threading
import time

from fastapi.testclient import TestClient

from yafip.core.task_center import TaskSpec
from yafip.server import create_app


def _client(tmp_path):
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1")


def _wait_status(tasks, task_id, statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = tasks.get(task_id)
        if record["status"] in statuses:
            return record
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未进入 {statuses}：{tasks.get(task_id)['status']}")


def _submit(tasks, name, handler, task_type="demo", lock_key="demo:x"):
    tasks.register(name, handler)
    return tasks.submit(
        TaskSpec(
            task_type=task_type,
            executor=f"fake.{task_type}",
            market="CN_A",
            source="manual",
            params={"start": "2025-01-01"},
            handler=name,
            lock_key=lock_key,
        )
    )


def test_get_task_decodes_json_fields(tmp_path):
    """GET /api/tasks/{id} 把 params/result 从 JSON 字符串解码为对象。"""
    with _client(tmp_path) as client:
        tasks = client.app.state.ctx.tasks
        task_id = _submit(tasks, "quick", lambda ctx, params: {"ok": True})
        _wait_status(tasks, task_id, {"SUCCESS"})

        resp = client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["id"] == task_id
        assert data["params"] == {"start": "2025-01-01"}
        assert data["result"] == {"ok": True}
        assert data["status"] == "SUCCESS"

        missing = client.get("/api/tasks/not-exist")
        assert missing.status_code == 404
        assert missing.json()["code"] == 2001


def test_list_tasks_filters_and_paging(tmp_path):
    """列表端点的过滤参数与分页结构，params 同样解码。"""
    with _client(tmp_path) as client:
        tasks = client.app.state.ctx.tasks
        first = _submit(tasks, "quick", lambda ctx, params: {}, task_type="alpha", lock_key="alpha:CN_A")
        _submit(tasks, "quick", lambda ctx, params: {}, task_type="beta", lock_key="beta:CN_A")
        _wait_status(tasks, first, {"SUCCESS"})

        resp = client.get(
            "/api/tasks",
            params={"task_type": "alpha", "status": "SUCCESS", "page_number": 1, "page_size": 1},
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total"] == 1
        assert data["page"] == 1
        assert data["page_size"] == 1
        assert len(data["items"]) == 1
        assert data["items"][0]["task_type"] == "alpha"
        assert isinstance(data["items"][0]["params"], dict)

        none = client.get("/api/tasks", params={"task_type": "not-exist"})
        assert none.json()["data"]["total"] == 0


def test_task_rows_carry_chinese_type_label_and_keyword_matches_label(tmp_path):
    """列表/详情行带 task_type_label（与「任务提交」下拉同源），关键词可按中文名命中。"""
    with _client(tmp_path) as client:
        tasks = client.app.state.ctx.tasks
        # lock_key=(task_type, market) 互斥，三类任务并行跑
        range_id = _submit(tasks, "quick", lambda ctx, params: {}, task_type="bars.range", lock_key="bars.range:CN_A")
        # 辅助任务不在注册中心，同样要有中文名
        scan_id = _submit(tasks, "quick2", lambda ctx, params: {}, task_type="quality.scan", lock_key="quality.scan:CN_A")
        # 未知/已下线类型：回退显示代码
        legacy_id = _submit(tasks, "quick3", lambda ctx, params: {}, task_type="legacy.type", lock_key="legacy:CN_A")
        for task_id in (range_id, scan_id, legacy_id):
            _wait_status(tasks, task_id, {"SUCCESS"})

        rows = {row["id"]: row for row in client.get("/api/tasks").json()["data"]["items"]}
        assert rows[range_id]["task_type"] == "bars.range"
        assert rows[range_id]["task_type_label"] == "日K指定区间同步"
        assert rows[scan_id]["task_type_label"] == "质量扫描"
        assert rows[legacy_id]["task_type_label"] == "legacy.type"

        detail = client.get(f"/api/tasks/{range_id}").json()["data"]
        assert detail["task_type"] == "bars.range"
        assert detail["task_type_label"] == "日K指定区间同步"

        def hit_ids(keyword):
            items = client.get("/api/tasks", params={"keyword": keyword}).json()["data"]["items"]
            return sorted(item["id"] for item in items)

        # 中文名（含首尾空白）命中对应类型；按类型代码模糊匹配的行为不变；无命中仍为空
        assert hit_ids("区间") == [range_id]
        assert hit_ids("  区间 ") == [range_id]
        assert hit_ids("质量扫描") == [scan_id]
        assert hit_ids("bars.r") == [range_id]
        assert hit_ids("不存在的关键词") == []
        assert len(hit_ids("")) == 3


def test_kill_pending_task_returns_killed_status(tmp_path):
    """排队任务被杀后立即是 KILLED，接口应回真实状态而非硬编码 STOPPING。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        db = ctx.db
        db.execute(
            "INSERT INTO task(id, task_type, executor, market, source, lock_key, "
            "params, handler, status, progress, created_at) "
            "VALUES('pend-kill','demo','fake.demo','CN_A','manual','demo:pend-kill',"
            "'{}','missing','PENDING',0,'2026-01-01T00:00:00')"
        )
        resp = client.post("/api/tasks/pend-kill/kill")
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "KILLED"
        assert ctx.tasks.get("pend-kill")["status"] == "KILLED"


def test_kill_retry_delete_and_logs(tmp_path):
    """kill → 终态 → retry → delete 全链路，含审计与日志端点。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        release = threading.Event()
        entered = threading.Event()

        def hold(ctx_, params):
            entered.set()
            while True:
                ctx_.checkpoint()  # 必须先检查取消令牌，再决定是否结束
                if release.is_set():
                    return {}
                time.sleep(0.02)

        task_id = _submit(ctx.tasks, "hold", hold, lock_key="hold:CN_A")
        assert entered.wait(5), "任务应真正开始执行"

        resp = client.post(f"/api/tasks/{task_id}/kill")
        assert resp.status_code == 200
        assert resp.json()["data"] == {"task_id": task_id, "status": "STOPPING"}
        assert (
            ctx.db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='task.kill'") == 1
        )

        logs = client.get(f"/api/tasks/{task_id}/logs").json()["data"]["items"]
        assert any("取消" in (item.get("message") or "") for item in logs)

        # 取消令牌生效后才放行，确保验证的是 KILLED 而非 handler 自然结束的 SUCCESS
        _wait_status(ctx.tasks, task_id, {"KILLED"})
        release.set()

        retry = client.post(f"/api/tasks/{task_id}/retry")
        assert retry.status_code == 202
        new_id = retry.json()["data"]["task_id"]
        assert new_id != task_id
        assert retry.json()["data"]["retry_of"] == task_id
        _wait_status(ctx.tasks, new_id, {"SUCCESS"})
        assert (
            ctx.db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='task.retry'") == 1
        )

        deleted = client.delete(f"/api/tasks/{new_id}")
        assert deleted.status_code == 200
        assert deleted.json()["data"] == {"deleted": new_id}
        assert client.get(f"/api/tasks/{new_id}").status_code == 404
        assert (
            ctx.db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='task.delete'") == 1
        )

        # 非终态任务不可删除（TaskNotRetryable → 409/2004）
        release2 = threading.Event()
        entered2 = threading.Event()

        def hold2(ctx_, params):
            entered2.set()
            while not release2.is_set():
                time.sleep(0.02)
            return {}

        running = _submit(ctx.tasks, "hold2", hold2, task_type="beta", lock_key="beta:CN_A")
        assert entered2.wait(5), "第二个任务应真正处于 RUNNING"
        assert ctx.tasks.get(running)["status"] == "RUNNING"
        conflict = client.delete(f"/api/tasks/{running}")
        assert conflict.status_code == 409
        assert conflict.json()["code"] == 2004
        release2.set()
        _wait_status(ctx.tasks, running, {"SUCCESS"})


def test_sse_stream_headers_and_connected_event(tmp_path):
    """两路 SSE 的响应头与首帧 connected 事件（此前完全未测）。"""
    with _client(tmp_path) as client:
        for url, expected_task_id in (
            ("/api/tasks/stream", None),
            ("/api/tasks/sse-task-1/stream", "sse-task-1"),
        ):
            with client.stream("GET", url) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.headers["cache-control"] == "no-cache"
                assert response.headers["connection"] == "keep-alive"
                assert response.headers["x-accel-buffering"] == "no"
                first = next(response.iter_text())
                assert 'data: {"type": "connected"' in first
                assert f'"task_id": {json.dumps(expected_task_id)}' in first


def test_get_task_includes_staging_batches(tmp_path):
    """任务详情响应附带 staging 批次登记（消费方：详情页 Staging 批次卡片）。"""
    with _client(tmp_path) as client:
        tasks = client.app.state.ctx.tasks
        task_id = _submit(tasks, "quick", lambda ctx, params: {"ok": True})
        _wait_status(tasks, task_id, {"SUCCESS"})
        resp = client.get(f"/api/tasks/{task_id}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["staging_batches"] == []

        # 写一个 staging 批次登记，详情应返回该行
        ctx = client.app.state.ctx
        ctx.db.execute(
            "INSERT INTO staging_batch(batch_id, task_id, market, dataset, file_path, rows, "
            "status, created_at) VALUES('b-x', ?, 'CN_A', 'bars', 'p', 3, 'applied', '2025-01-01T00:00:00')",
            (task_id,),
        )
        resp = client.get(f"/api/tasks/{task_id}")
        batches = resp.json()["data"]["staging_batches"]
        assert len(batches) == 1
        assert batches[0]["batch_id"] == "b-x"
        assert batches[0]["status"] == "applied"
