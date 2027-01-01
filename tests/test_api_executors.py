from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import make_db

from yafip.api import routes_executors, routes_fetch
from yafip.api.responses import install_error_handlers
from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.core.sse import SSEBroker
from yafip.core.task_center import TaskCenter
from yafip.data.executors import TASK_TYPE_LABELS, TASK_TYPES, build_default_registry
from yafip.data.service import DataService

_ROOT = Path(__file__).resolve().parents[1]


def make_client(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    registry = build_default_registry()
    center = TaskCenter(db, SSEBroker())
    # 任务 handler 由  Task 3 提供；此处注册桩以打通提交链路
    for name in (
        "tasks.meta_sync_all", "tasks.meta_sync_symbols", "tasks.whitelist_update",
        "tasks.bars_incremental", "tasks.bars_range", "data.quality",
    ):
        center.register(name, lambda ctx, params: {"ok": True})
    data = DataService(center, registry, config)

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(routes_executors.router)
    app.include_router(routes_fetch.router)
    app.state.ctx = SimpleNamespace(
        data=data, executors=registry, audit=AuditService(db),
    )
    return TestClient(app), center, db


def test_list_executors_for_cn_a(tmp_path):
    client, _, _ = make_client(tmp_path)
    payload = client.get("/api/executors", params={"market": "CN_A"}).json()["data"]
    names = [item["name"] for item in payload["items"]]
    assert names == [
        "tushare.bars.incremental",
        "tushare.bars.range",
        "tushare.meta.sync_all",
        "tushare.meta.sync_symbols",
        "tushare.whitelist.update",
    ]
    for item in payload["items"]:
        assert item["implemented"] is True
        assert "params_schema" in item
        assert item["task_type_label"]
    range_item = next(i for i in payload["items"] if i["task_type"] == "bars.range")
    assert set(range_item["params_schema"]) == {"start", "end", "symbols"}


def test_task_type_labels_cover_registry_and_auxiliary_tasks():
    """中文名表是任务类型展示的唯一来源：注册中心的 5 类与各辅助任务都必须有中文名。"""
    assert set(TASK_TYPE_LABELS) == set(TASK_TYPES) | {
        "quality.scan", "derived.rebuild", "strategy.screen", "strategy.ingest",
    }
    assert all(re.search(r"[\u4e00-\u9fff]", label) for label in TASK_TYPE_LABELS.values())


def test_task_page_filter_options_match_backend_labels():
    """任务列表页「任务类型」筛选的 value/label 必须与后端中文名表逐项一致。

    此前后端与任务列表页各写一份中文名，漂移过两个名称（指定标的元数据 / 日K区间同步），
    与「任务提交」下拉显示的不一致。
    """
    source = (_ROOT / "web" / "pages" / "tasks.js").read_text(encoding="utf-8")
    block = source.split("const TASK_TYPE_OPTIONS = [", 1)[1].split("];", 1)[0]
    options = dict(
        re.findall(r'\{\s*value:\s*"([^"]+)",\s*label:\s*"([^"]+)"\s*\}', block)
    )
    assert options == TASK_TYPE_LABELS


def test_list_executors_hk_returns_akshare(tmp_path):
    client, _, _ = make_client(tmp_path)
    payload = client.get("/api/executors", params={"market": "HK"}).json()["data"]
    names = [item["name"] for item in payload["items"]]
    assert names == [
        "akshare.bars.incremental",
        "akshare.bars.range",
        "akshare.meta.sync_all",
    ]


def test_post_tasks_valid_submission(tmp_path):
    client, center, db = make_client(tmp_path)
    resp = client.post(
        "/api/tasks",
        json={
            "task_type": "bars.range",
            "executor": "tushare.bars.range",
            "market": "CN_A",
            "params": {"start": "2025-01-01", "end": "2025-01-31"},
        },
    )
    assert resp.status_code == 202
    task_id = resp.json()["data"]["task_id"]
    record = center.get(task_id)
    assert record["task_type"] == "bars.range"
    assert record["executor"] == "tushare.bars.range"
    assert record["market"] == "CN_A"
    params = json.loads(record["params"])
    assert params["start"] == "2025-01-01"
    assert params["end"] == "2025-01-31"
    # DataService.submit 按约定注入执行器边界字段
    assert params["task_type"] == "bars.range"
    assert params["executor"] == "tushare.bars.range"
    assert params["market"] == "CN_A"
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='executor.submit'") == 1


def test_post_tasks_rejects_invalid(tmp_path):
    client, center, _ = make_client(tmp_path)
    # 串类型
    resp = client.post(
        "/api/tasks",
        json={"task_type": "bars.incremental", "executor": "tushare.bars.range", "market": "CN_A", "params": {}},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == 3001
    # 缺必填参数
    resp = client.post(
        "/api/tasks",
        json={"task_type": "bars.range", "executor": "tushare.bars.range", "market": "CN_A", "params": {}},
    )
    assert resp.status_code == 400
    # 非法 symbol
    resp = client.post(
        "/api/tasks",
        json={
            "task_type": "meta.sync_symbols",
            "executor": "tushare.meta.sync_symbols",
            "market": "CN_A",
            "params": {"symbols": ["bad"]},
        },
    )
    assert resp.status_code == 400
    # 均不创建任务记录
    items, total = center.list()
    assert items == [] and total == 0


def test_quality_scan_route_still_works(tmp_path):
    client, center, _ = make_client(tmp_path)
    resp = client.post(
        "/api/data/quality-scan",
        json={"market": "CN_A", "start": "2025-01-01", "end": "2025-12-31"},
    )
    assert resp.status_code == 202
    task_id = resp.json()["data"]["task_id"]
    record = center.get(task_id)
    assert record["task_type"] == "quality.scan"
    assert record["executor"] == "tushare.quality.scan"
    assert record["market"] == "CN_A"


def test_quality_scan_route_rejects_unpadded_date(tmp_path):
    client, center, _ = make_client(tmp_path)
    resp = client.post(
        "/api/data/quality-scan",
        json={"market": "CN_A", "start": "2024-1-2"},
    )
    assert resp.status_code == 400
    items, total = center.list()
    assert items == [] and total == 0
