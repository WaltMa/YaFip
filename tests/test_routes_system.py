"""系统/配置路由行为测试（此前仅有 403 拦截测试，业务路径零覆盖）。"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from yafip.api.responses import install_error_handlers
from yafip.server import create_app


def _client(tmp_path):
    # Host 白名单只允许本机回环，因此显式指定 base_url
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1")


def _iso(days_ago: int) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")


def test_config_get_put_both_shapes_and_audit(tmp_path):
    """GET/PUT /api/config 的两种 payload 形态 + 审计写入 + 空值拒绝。"""
    with _client(tmp_path) as client:
        got = client.get("/api/config").json()
        assert got["code"] == 0
        assert got["data"]["staging.retention_days"] == "30"

        resp = client.put("/api/config", json={"values": {"staging.retention_days": "7"}})
        assert resp.status_code == 200
        assert resp.json()["data"]["staging.retention_days"] == "7"
        assert client.get("/api/config").json()["data"]["staging.retention_days"] == "7"

        # 无 values 包装的平铺形态同样接受（生产双形态解析分支）
        resp = client.put("/api/config", json={"sse.heartbeat_sec": "2"})
        assert resp.status_code == 200
        assert client.get("/api/config").json()["data"]["sse.heartbeat_sec"] == "2"

        bad = client.put("/api/config", json={"values": {}})
        assert bad.status_code == 400
        assert bad.json()["code"] == 1001

        audits = client.app.state.ctx.db.query(
            "SELECT action, detail FROM audit_log WHERE action='config.update'"
        )
        assert len(audits) == 2
        assert any("staging.retention_days" in (row["detail"] or "") for row in audits)


def test_health_reports_runtime_state(tmp_path):
    """健康端点须返回版本/DB/任务/白名单/SSE 订阅数等真实运行态。"""
    with _client(tmp_path) as client:
        resp = client.get("/api/system/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["version"]
        assert data["db_ok"] is True
        assert data["db_bytes"] > 0
        assert data["stopping"] is False
        assert data["sse_subscribers"] == 0
        assert data["active_tasks"] == 0
        assert set(data["tasks"]) >= {"PENDING", "RUNNING", "SUCCESS", "FAILED", "KILLED"}
        assert "threshold_wan" in data["whitelist"]


def test_audit_lists_writes_with_paging(tmp_path):
    """审计列表的分页结构与倒序写入。"""
    with _client(tmp_path) as client:
        for value in ("3", "4", "5"):
            client.put("/api/config", json={"values": {"staging.retention_days": value}})
        resp = client.get("/api/system/audit", params={"page_number": 1, "page_size": 2})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total"] == 3
        assert data["page"] == 1
        assert data["page_size"] == 2
        assert len(data["items"]) == 2
        assert all(item["action"] == "config.update" for item in data["items"])
        assert data["items"][0]["id"] > data["items"][1]["id"], "审计应按 id 倒序"


def test_logs_tail_is_bounded(tmp_path):
    """日志端点按 lines 参数裁剪尾部，缺失文件返回空列表。"""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "yafip.log").write_text(
        "".join(f"line-{index}\n" for index in range(5)), encoding="utf-8"
    )
    with _client(tmp_path) as client:
        data = client.get("/api/system/logs", params={"lines": 2}).json()["data"]
        assert data["items"] == ["line-3", "line-4"]
        assert data["path"].endswith("yafip.log")

        all_items = client.get("/api/system/logs").json()["data"]["items"]
        assert len(all_items) == 5  # 默认 200 行

    with _client(tmp_path / "empty") as client:
        data = client.get("/api/system/logs").json()["data"]
        assert data["items"] == []


def test_vacuum_writes_audit(tmp_path):
    """VACUUM 端点返回前后文件大小并记审计。"""
    with _client(tmp_path) as client:
        resp = client.post("/api/system/vacuum")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["before"] >= 0 and data["after"] >= 0
        assert (
            client.app.state.ctx.db.scalar(
                "SELECT COUNT(*) FROM audit_log WHERE action='system.vacuum'"
            )
            == 1
        )


def test_stop_service_requests_graceful_stop(tmp_path):
    """停止端点触发平滑停止并记审计（不测 os._exit 的 force 路径）。"""
    with _client(tmp_path) as client:
        resp = client.post("/api/system/stop", params={"force": "false"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["stopping"] is True
        assert data["accepted"] is True
        assert data["force"] is False
        assert data["running_tasks"] == 0
        assert client.app.state.graceful.stopping is True
        assert (
            client.app.state.ctx.db.scalar(
                "SELECT COUNT(*) FROM audit_log WHERE action='system.stop'"
            )
            == 1
        )


def test_cleanup_deletes_only_expired_terminal_tasks(tmp_path):
    """清理端点编排：只删过期终态任务及其日志、过期已处置质量问题。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        ctx.config.set_many({"task.retention_days": "1", "staging.retention_days": "30"})
        db = ctx.db

        def insert_task(task_id, status, days_ago):
            db.execute(
                "INSERT INTO task(id, task_type, executor, market, source, lock_key, "
                "params, handler, status, progress, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id, "demo", "fake.demo", "CN_A", "manual",
                    f"demo:{task_id}", "{}", "demo", status, 0, _iso(days_ago),
                ),
            )

        insert_task("old-success", "SUCCESS", 10)
        insert_task("recent-success", "SUCCESS", 0)
        insert_task("old-running", "RUNNING", 10)
        db.execute(
            "INSERT INTO task_log(task_id, ts, level, message) VALUES(?, ?, 'INFO', 'x')",
            ("old-success", _iso(10)),
        )
        db.execute(
            "INSERT INTO task_log(task_id, ts, level, message) VALUES(?, ?, 'INFO', 'x')",
            ("recent-success", _iso(0)),
        )
        db.execute(
            "INSERT INTO data_quality_issue(check_type, market, symbol, trade_date, "
            "detail, detected_at, resolved, resolved_at) VALUES(?,?,?,?,?,?,?,?)",
            ("adj_missing", "CN_A", "600519.SH", "2025-01-01", "x", _iso(10), 1, _iso(9)),
        )

        resp = client.post("/api/system/cleanup")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["deleted"] == 1
        assert data["deleted_tasks"] == 1
        assert data["deleted_quality"] == 1
        assert data["deleted_staging"] == 0
        assert data["cutoff"]

        remaining = {row["id"] for row in db.query("SELECT id FROM task")}
        assert remaining == {"recent-success", "old-running"}
        assert db.scalar("SELECT COUNT(*) FROM task_log WHERE task_id='old-success'") == 0
        assert db.scalar("SELECT COUNT(*) FROM task_log WHERE task_id='recent-success'") == 1
        assert db.scalar("SELECT COUNT(*) FROM data_quality_issue") == 0
        assert (
            db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='system.cleanup'") == 1
        )


def test_unhandled_error_returns_json_500():
    """未捕获异常经兜底处理器返回结构化 500（此前零覆盖）。"""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom():
        raise RuntimeError("测试异常")

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/boom")
        assert resp.status_code == 500
        body = resp.json()
        assert body["code"] == 9999
        assert body["data"] is None
        assert "RuntimeError" in body["message"]


def test_vacuum_conflicts_with_active_task(tmp_path):
    """vacuum 与运行中任务互抢写锁：活跃任务存在时 409 拒绝。"""
    with _client(tmp_path) as client:
        # 直接落一个 RUNNING 任务行模拟活跃任务（不经 TaskCenter 启动线程）
        ctx = client.app.state.ctx
        ctx.db.execute(
            "INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, "
            "status, progress, created_at) VALUES('t-running', 'bars.incremental', 'tushare.bars.incremental', "
            "'CN_A', 'manual', 'bars.incremental:CN_A', '{}', 'tasks.bars_incremental', 'RUNNING', 0, ?)",
            (_iso(0),),
        )
        resp = client.post("/api/system/vacuum")
        assert resp.status_code == 409
        assert "运行中/排队任务" in resp.json()["message"]


def test_cleanup_purges_expired_audit_log(tmp_path):
    """audit_log 随 /system/cleanup 按同一保留期清理（否则只增不减）。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        ctx.db.execute(
            "INSERT INTO audit_log(ts, actor, action, target, detail) VALUES(?, 'ui', 'old.action', 'x', 'y')",
            (_iso(400),),
        )
        ctx.db.execute(
            "INSERT INTO audit_log(ts, actor, action, target, detail) VALUES(?, 'ui', 'new.action', 'x', 'y')",
            (_iso(1),),
        )
        resp = client.post("/api/system/cleanup")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["deleted_audit"] >= 1
        remaining = {
            str(r["action"])
            for r in ctx.db.query("SELECT action FROM audit_log")
        }
        assert "old.action" not in remaining
        assert "new.action" in remaining
