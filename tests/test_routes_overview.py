"""首页聚合视图行为测试（此前无 Python 测试，前端冒烟只验渲染）。"""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from yafip.core.task_center import TaskSpec
from yafip.data.market import MARKET_CN_A
from yafip.server import create_app


def _client(tmp_path):
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1")


def test_overview_aggregates_repo_tasks_datasource_and_watermark(tmp_path):
    """概览端点须聚合四类数据，且不得把 token 回显给前端。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        ctx.repo.upsert_member(
            MARKET_CN_A, "600519.SH", as_of_date="2025-01-03", computed_at="2025-01-03T10:00:00"
        )
        ctx.repo.set_sync_state(MARKET_CN_A, "2025-01-03")
        ctx.repo.save_datasource("tushare", token="secret-token", enabled=True)
        ctx.repo.set_datasource_test("tushare", True, "连接成功")

        ctx.tasks.register("quick", lambda ctx_, params: {"ok": True})
        task_id = ctx.tasks.submit(
            TaskSpec(
                task_type="demo", executor="fake.demo", market=MARKET_CN_A,
                source="manual", params={"k": "v"}, handler="quick", lock_key="demo:CN_A",
            )
        )
        deadline = time.time() + 5
        while time.time() < deadline and ctx.tasks.get(task_id)["status"] != "SUCCESS":
            time.sleep(0.02)
        assert ctx.tasks.get(task_id)["status"] == "SUCCESS"

        resp = client.get("/api/overview")
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]

        # Repository.overview_stats() 合并
        assert data["instruments"] == 0
        assert data["bar_rows"] == 0
        assert data["bar_dates"] == 0
        assert data["adj_rows"] == 0
        assert data["quality_open"] == 0
        assert data["db_bytes"] > 0
        assert data["whitelist"]["members"] == 1
        assert data["whitelist"]["as_of_date"] == "2025-01-03"

        # 任务状态计数 + 最近 8 条
        assert data["tasks"]["SUCCESS"] >= 1
        assert data["tasks"]["PENDING"] == 0
        assert len(data["recent_tasks"]) >= 1
        # overview 直接取 tasks.list() 的原始记录（params 为 JSON 字符串），
        # 与 /api/tasks 的解码契约不同；这里只断言聚合结果本身
        assert data["recent_tasks"][0]["id"] == task_id
        assert data["recent_tasks"][0]["status"] == "SUCCESS"

        # 数据源状态（有 token 但绝不回显 token 本身）
        datasource = data["datasource"]
        assert datasource["name"] == "tushare"
        assert datasource["has_token"] is True
        assert datasource["enabled"] is True
        assert datasource["last_test_ok"] == 1
        assert datasource["last_test_msg"] == "连接成功"
        assert "secret-token" not in resp.text

        # 水位
        assert data["watermark"] == "2025-01-03"


def test_overview_recent_tasks_carry_chinese_type_label(tmp_path):
    """概览最近任务行附 task_type_label（与 /api/tasks 同源）；行本身仍是原始记录（params 不解码）。"""
    with _client(tmp_path) as client:
        ctx = client.app.state.ctx
        ctx.tasks.register("quick", lambda ctx_, params: {"ok": True})

        def submit(task_type):
            return ctx.tasks.submit(
                TaskSpec(
                    task_type=task_type, executor=f"fake.{task_type}", market=MARKET_CN_A,
                    source="manual", params={"k": "v"}, handler="quick", lock_key=f"{task_type}:CN_A",
                )
            )

        scan_id = submit("quality.scan")  # 辅助任务：不在注册中心，也有中文名
        legacy_id = submit("legacy.type")  # 未知/已下线类型：回退显示代码
        deadline = time.time() + 5
        while time.time() < deadline and any(
            ctx.tasks.get(task_id)["status"] != "SUCCESS" for task_id in (scan_id, legacy_id)
        ):
            time.sleep(0.02)

        recent = {row["id"]: row for row in client.get("/api/overview").json()["data"]["recent_tasks"]}
        assert recent[scan_id]["task_type_label"] == "质量扫描"
        assert recent[legacy_id]["task_type_label"] == "legacy.type"
        assert isinstance(recent[scan_id]["params"], str)


def test_overview_on_empty_database(tmp_path):
    """空库概览仍返回完整字段，token/水位为空。"""
    with _client(tmp_path) as client:
        resp = client.get("/api/overview")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["datasource"]["has_token"] is False
        assert data["datasource"]["enabled"] is False
        assert data["datasource"]["last_test_at"] is None
        assert data["watermark"] is None
        assert data["recent_tasks"] == []
        assert data["tasks"]["PENDING"] == 0
