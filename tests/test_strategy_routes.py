"""研究域 API（/api/strategy/*）：概览、运行、漏斗、池快照、导出、命中队列、规则清单与错误码映射。"""
from __future__ import annotations

import csv
import io
import json
import time
from contextlib import contextmanager
from datetime import date

from fastapi.testclient import TestClient
from conftest import (
    SCREEN_AS_OF,
    SCREEN_STOCK_A,
    SCREEN_STOCK_G,
    SCREEN_STOCKS,
    seed_screen_data,
)

from yafip.server import create_app
from yafip.strategy.metrics import METRIC_SPECS

BASE = "/api/strategy"


@contextmanager
def client_for(tmp_path, stocks=None):
    """完整装配（create_app，lifespan 内建 ctx）+ 原始层夹具；用法：`with client_for(tmp_path) as client:`。"""
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        seed_screen_data(client.app.state.ctx.db, SCREEN_STOCKS if stocks is None else stocks)
        yield client


def wait_done(client, task_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = client.get(f"/api/tasks/{task_id}").json()["data"]
        if record["status"] in ("SUCCESS", "FAILED", "KILLED"):
            return record
        time.sleep(0.02)
    raise AssertionError("任务未在限时内结束")


def run_screen(client, body=None) -> dict:
    resp = client.post(f"{BASE}/run", json=body or {})
    assert resp.status_code == 202, resp.text
    record = wait_done(client, resp.json()["data"]["task_id"])
    assert record["status"] == "SUCCESS", record["error"]
    return record


def data_of(client, path: str, **params) -> dict:
    resp = client.get(f"{BASE}{path}", params=params or None)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 0 and body["message"] == "ok"
    return body["data"]


# ---------------------------------------------------------------------------
# 概览与规则
# ---------------------------------------------------------------------------
def test_summary_before_any_run(tmp_path):
    with client_for(tmp_path) as client:
        data = data_of(client, "/summary")
        assert data["latest_run_id"] is None and data["pool_size"] == 0 and data["funnel"] == []
        assert data["unresolved_hits"] == 0 and data["runs"] == 0 and data["rule_versions"] == []
        assert data["default_as_of"] == SCREEN_AS_OF and data["positions"] == 0
        assert "人工运行级" in data["alert_mode"]
        assert data["diagnostics"] == {
            "threshold_wan": 2_000_000.0, "large_cap_total": 6, "large_cap_in_whitelist": 1,
            "large_cap_without_bars": 1, "metric_as_of": SCREEN_AS_OF, "bar_as_of": SCREEN_AS_OF,
        }


def test_rules_are_read_only_and_exposed_with_metadata(tmp_path):
    with client_for(tmp_path) as client:
        data = data_of(client, "/rules")
        assert data["seeded"] is False and data["version"] == 1 and len(data["items"]) == 17
        law = next(item for item in data["items"] if item["rule_id"] == "R-LAW-01")
        assert law["layer"] == "L1" and law["severity"] == "VETO" and law["on_missing"] == "SKIP"
        assert "立案调查" in law["enum_values"] and law["note"]
        run_screen(client)
        seeded = data_of(client, "/rules", version=1)
        assert seeded["seeded"] is True and seeded["versions"] == [1]
        bad = client.get(f"{BASE}/rules", params={"version": 3})
        assert bad.status_code == 400 and bad.json()["code"] == 8002


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------
def test_run_endpoint_submits_audits_and_feeds_every_read_endpoint(tmp_path):
    with client_for(tmp_path) as client:
        record = run_screen(client, {"as_of_date": SCREEN_AS_OF})
        run_id = record["id"]
        assert record["task_type"] == "strategy.screen" and record["task_type_label"] == "选股策略筛选"
        assert record["source"] == "manual"
        result = record["result"]
        assert result["pool_size"] == 2 and result["persisted"] is True
        assert [step["n"] for step in result["funnel"]] == [7, 5, 2, 2, 2]
        audit = client.app.state.ctx.db.query("SELECT action, target FROM audit_log WHERE action LIKE 'strategy.%'")
        assert {row["action"] for row in audit} == {"strategy.screen.submit", "strategy.screen"}

        summary = data_of(client, "/summary")
        assert summary["latest_run_id"] == run_id and summary["as_of_date"] == SCREEN_AS_OF
        assert summary["pool_size"] == 2 and summary["rules"] == 17 and summary["runs"] == 1
        assert summary["unresolved_hits"] == 18 and summary["last_success_at"]

        runs = data_of(client, "/runs")["items"]
        assert [item["run_id"] for item in runs] == [run_id]
        assert runs[0]["funnel"][-1] == {"layer": "L4", "n": 2} and runs[0]["pool_size"] == 2

        detail = data_of(client, f"/runs/{run_id}")
        assert detail["task"]["status"] == "SUCCESS" and detail["task"]["result"]["pool_size"] == 2
        assert detail["task"]["error"] is None

        funnel = data_of(client, "/funnel")
        assert funnel == {"run_id": run_id, "rule_version": 1, "as_of_date": SCREEN_AS_OF,
                          "funnel": [{"layer": layer, "n": n} for layer, n in zip(("L0", "L1", "L2", "L3", "L4"), (7, 5, 2, 2, 2))]}
        assert data_of(client, "/funnel", run_id=run_id) == funnel


def test_run_endpoint_rejects_invalid_params_without_queueing(tmp_path):
    with client_for(tmp_path) as client:
        for body, code in (
            ({"as_of_date": "2025-13-01"}, 8001),
            ({"as_of_date": "2025-01-07"}, 8001),
            ({"rule_version": 5}, 8002),
            ({"symbols": ["bad"]}, 8001),
        ):
            resp = client.post(f"{BASE}/run", json=body)
            assert resp.status_code == 400 and resp.json()["code"] == code, body
            assert resp.json()["data"] is None and resp.json()["message"]
        tasks = client.get("/api/tasks").json()["data"]
        assert tasks["total"] == 0


def test_debug_run_is_not_listed_as_a_run(tmp_path):
    with client_for(tmp_path) as client:
        record = run_screen(client, {"symbols": ["000001.SZ", SCREEN_STOCK_A]})
        assert record["result"]["persisted"] is False and record["result"]["pool_size"] == 1
        assert record["result"]["sample"]
        assert data_of(client, "/runs")["items"] == []
        resp = client.get(f"{BASE}/summary")
        assert resp.json()["data"]["latest_run_id"] is None


def test_cross_site_write_is_rejected(tmp_path):
    with client_for(tmp_path) as client:
        resp = client.post(f"{BASE}/run", json={}, headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403
        assert client.get("/api/tasks").json()["data"]["total"] == 0


# ---------------------------------------------------------------------------
# 池快照
# ---------------------------------------------------------------------------
def test_pool_endpoint_pages_layers_and_marks_whitelist(tmp_path):
    with client_for(tmp_path) as client:
        record = run_screen(client)
        run_id = record["id"]
        l4 = data_of(client, "/pool")
        assert l4["run_id"] == run_id and l4["layer"] == "L4" and l4["total"] == 2
        assert [(item["symbol"], item["name"], item["in_whitelist"], item["score"]) for item in l4["items"]] == [
            (SCREEN_STOCK_A, "贵州茅台", 1, 0.0), (SCREEN_STOCK_G, "中国平安", 0, 0.0),
        ]
        assert "字段缺失" in l4["items"][0]["reason"]
        l0 = data_of(client, "/pool", layer="L0", page_size=3)
        assert l0["total"] == 7 and [item["symbol"] for item in l0["items"]] == ["000001.SZ", "000002.SZ", "301999.SZ"]
        assert l0["page"] == 1 and l0["page_size"] == 3
        third = data_of(client, "/pool", layer="L0", page_number=3, page_size=3)
        assert [item["symbol"] for item in third["items"]] == [SCREEN_STOCK_G] and third["total"] == 7
        for params, code in (({"layer": "L9"}, 8001), ({"run_id": "no-such-run"}, 8001)):
            resp = client.get(f"{BASE}/pool", params=params)
            assert resp.status_code == (404 if "run_id" in params else 400) and resp.json()["code"] == code


def test_pool_excluded_lists_removed_symbols_with_reasons(tmp_path):
    with client_for(tmp_path) as client:
        record = run_screen(client)
        l1 = data_of(client, "/pool/excluded", layer="L1")
        assert l1["run_id"] == record["id"] and l1["as_of_date"] == SCREEN_AS_OF and l1["layer"] == "L1"
        listed_years = (date(2025, 1, 6) - date(2023, 6, 1)).days / 365.25
        assert {item["symbol"]: item["reasons"] for item in l1["items"]} == {
            "000001.SZ": "R-ST-01：is_st=1 == 1",
            "301999.SZ": f"R-LIST-01：list_years={listed_years:.4f} < 5",
        }
        assert {item["name"] for item in l1["items"]} == {"*ST平安", "新股"}
        l2 = data_of(client, "/pool/excluded", layer="L2")
        assert sorted((item["symbol"], item["reasons"]) for item in l2["items"]) == [
            ("000002.SZ", "R-SIZE-01：total_mv=1,000 < 2,000,000"),
            ("600000.SH", "R-LIQ-01：avg_amount_20d=1,009.5 < 300,000"),
            ("600036.SH", "R-LIQ-01：字段缺失：avg_amount_20d（无日 K 数据）"),
        ]
        # L0 是全集；L3/L4 本期没有否决任何标的
        assert data_of(client, "/pool/excluded", layer="L0")["items"] == []
        assert data_of(client, "/pool/excluded", layer="L3")["items"] == []
        assert data_of(client, "/pool/excluded", layer="L4")["items"] == []
        assert client.get(f"{BASE}/pool/excluded", params={"layer": "X"}).status_code == 400


def test_pool_export_streams_csv_with_run_metadata(tmp_path):
    with client_for(tmp_path) as client:
        record = run_screen(client)
        resp = client.get(f"{BASE}/pool/export")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert "yafip_strategy_pool.csv" in resp.headers["content-disposition"]
        assert resp.text.startswith("\ufeff"), "带 BOM，Excel 才能直接识别中文"
        rows = list(csv.reader(io.StringIO(resp.text.lstrip("\ufeff"))))
        assert rows[0] == ["run_id", "rule_version", "as_of_date", "layer", "market", "symbol", "name", "score", "reason", "in_whitelist"]
        assert [[row[5], row[6], row[9]] for row in rows[1:]] == [[SCREEN_STOCK_A, "贵州茅台", "1"], [SCREEN_STOCK_G, "中国平安", "0"]]
        assert {row[0] for row in rows[1:]} == {record["id"]} and {row[3] for row in rows[1:]} == {"L4"}
        whole_universe = client.get(f"{BASE}/pool/export", params={"layer": "L0"})
        assert len(list(csv.reader(io.StringIO(whole_universe.text.lstrip("\ufeff"))))) == 1 + 7, "表头 + L0 全部 7 只"
        assert client.get(f"{BASE}/pool/export", params={"run_id": "nope"}).status_code == 404
        assert client.get(f"{BASE}/pool/export", params={"layer": "bad"}).status_code == 400


# ---------------------------------------------------------------------------
# 命中队列
# ---------------------------------------------------------------------------
def test_hits_endpoint_filters_and_pages(tmp_path):
    with client_for(tmp_path) as client:
        run_screen(client)
        everything = data_of(client, "/hits", page_size=100)
        assert everything["total"] == 23
        assert {item["scope"] for item in everything["items"]} == {"universe"}
        first = everything["items"][0]
        assert set(first) >= {"id", "rule_id", "rule_version", "layer", "rule_note", "scope", "market", "symbol",
                              "name", "as_of_date", "outcome", "evidence_ref", "detail", "run_id", "detected_at", "resolved"}
        assert first["as_of_date"] == SCREEN_AS_OF and first["layer"] in ("L1", "L2", "L3")

        veto = data_of(client, "/hits", outcome="VETO", page_size=100)
        assert veto["total"] == 5 and {item["rule_id"] for item in veto["items"]} == {
            "R-ST-01", "R-LIST-01", "R-SIZE-01", "R-LIQ-01",
        }
        review = data_of(client, "/hits", outcome="REVIEW", resolved=0, page_size=100)
        assert review["total"] == 18 and {item["symbol"] for item in review["items"]} == {SCREEN_STOCK_A, SCREEN_STOCK_G}
        assert data_of(client, "/hits", resolved=1)["total"] == 0
        pledged = data_of(client, "/hits", rule_id="R-GOV-02", page_size=100)
        assert pledged["total"] == 2 and all(item["detail"] == "字段缺失：pledge_ratio" for item in pledged["items"])
        one = data_of(client, "/hits", symbols=f"{SCREEN_STOCK_A}", page_size=100)
        assert one["total"] == 9 and {item["symbol"] for item in one["items"]} == {SCREEN_STOCK_A}
        portfolio = data_of(client, "/hits", scope="portfolio")
        assert portfolio["total"] == 0 and portfolio["items"] == []

        paged = data_of(client, "/hits", page_size=10)
        assert paged["total"] == 23 and len(paged["items"]) == 10 and paged["page"] == 1 and paged["page_size"] == 10
        last = data_of(client, "/hits", page_number=3, page_size=10)
        assert len(last["items"]) == 3
        # 不指定筛选日 = 最近一次运行的筛选日；显式指定其它日期则为空
        assert data_of(client, "/hits", as_of_date="2025-01-02")["total"] == 0
        for params, status, code in (
            ({"outcome": "BLOCK"}, 400, 8001), ({"scope": "world"}, 400, 8001),
            ({"as_of_date": "20250106"}, 400, 8001),
        ):
            resp = client.get(f"{BASE}/hits", params=params)
            assert resp.status_code == status and resp.json()["code"] == code, params


def test_hits_before_any_run_are_empty_not_an_error(tmp_path):
    with client_for(tmp_path) as client:
        assert data_of(client, "/hits") == {"items": [], "total": 0, "page": 1, "page_size": 50}
        resp = client.get(f"{BASE}/runs/missing")
        assert resp.status_code == 404 and resp.json()["code"] == 8001


def test_cleanup_prunes_old_snapshots_but_keeps_latest_run(tmp_path):
    with client_for(tmp_path) as client:
        run_screen(client)
        db = client.app.state.ctx.db
        db.execute("UPDATE strategy_pool_snapshot SET created_at='2020-01-01T00:00:00'")
        record = run_screen(client)
        resp = client.post("/api/system/cleanup").json()["data"]
        assert resp["deleted_strategy_snapshots"] == 18
        summary = client.get(f"{BASE}/summary").json()["data"]
        assert summary["latest_run_id"] == record["id"] and summary["runs"] == 1


# ---------------------------------------------------------------------------
# 旁路指标接入
# ---------------------------------------------------------------------------
METRIC_ROW = {
    "market": "CN_A", "symbol": SCREEN_STOCK_A, "metric_key": "roe_5y_mean", "value": 0.2, "as_of_date": SCREEN_AS_OF,
}


def test_metrics_ingest_accepts_rows_or_a_file_and_rejects_everything_else(tmp_path):
    with client_for(tmp_path) as client:
        db = client.app.state.ctx.db
        # 请求体二选一
        resp = client.post(f"{BASE}/metrics/ingest", json={})
        assert (resp.status_code, resp.json()["code"]) == (400, 8001)
        # 整批成败：第 2 行的指标键不存在 → 8003 带行号，一行都不写
        resp = client.post(f"{BASE}/metrics/ingest", json={"rows": [METRIC_ROW, {**METRIC_ROW, "metric_key": "nope"}]})
        body = resp.json()
        assert (resp.status_code, body["code"], body["data"]) == (400, 8003, None)
        assert "第 2 行" in body["message"] and "nope" in body["message"]
        assert db.scalar("SELECT COUNT(*) FROM strategy_metric") == 0

        resp = client.post(f"{BASE}/metrics/ingest", json={"rows": [METRIC_ROW]})
        assert resp.status_code == 200
        assert resp.json()["data"] == {
            "target": "JSON", "received": 1, "rows": 1, "duplicates": 0, "inserted": 1, "updated": 0,
        }

        # 指定文件：只接受接入目录里的
        service = client.app.state.ctx.strategy
        service.ingest_dir.mkdir(parents=True)
        (service.ingest_dir / "roe.json").write_text(
            json.dumps([{**METRIC_ROW, "symbol": SCREEN_STOCK_G}]), encoding="utf-8"
        )
        resp = client.post(f"{BASE}/metrics/ingest", json={"path": "roe.json"})
        assert resp.status_code == 200 and resp.json()["data"]["target"] == "roe.json"
        assert (service.ingest_dir / "roe.json.done").is_file(), "经接口接入的文件同样留下已处理标记"
        for path in ("../yafip.db", "C:/Windows/win.ini", ""):
            resp = client.post(f"{BASE}/metrics/ingest", json={"path": path})
            assert (resp.status_code, resp.json()["code"]) == (400, 8001), path
        assert db.scalar("SELECT COUNT(*) FROM strategy_metric") == 2


def test_ingest_endpoint_runs_the_scan_task_and_reports_coverage(tmp_path):
    with client_for(tmp_path) as client:
        service = client.app.state.ctx.strategy
        coverage = data_of(client, "/metrics/coverage")
        assert (coverage["metric_rows"], coverage["pending_files"], coverage["ingest_dir_exists"]) == (0, 0, False)
        bypass_keys = [key for key, spec in METRIC_SPECS.items() if not spec.internal]
        assert [item["metric_key"] for item in coverage["items"]] == bypass_keys, "覆盖诊断列出全部旁路指标（内置指标不在此列）"

        service.ingest_dir.mkdir(parents=True)
        (service.ingest_dir / "roe.json").write_text(json.dumps([METRIC_ROW]), encoding="utf-8")
        assert data_of(client, "/metrics/coverage")["pending_files"] == 1
        resp = client.post(f"{BASE}/ingest")
        assert resp.status_code == 202, resp.text
        record = wait_done(client, resp.json()["data"]["task_id"])
        assert record["status"] == "SUCCESS" and record["task_type_label"] == "旁路指标接入", record["error"]
        assert record["result"]["rows"] == 1 and record["result"]["items"][0]["file"] == "roe.json"
        coverage = data_of(client, "/metrics/coverage")
        assert (coverage["metric_rows"], coverage["pending_files"], coverage["ingest_dir_exists"]) == (1, 0, True)
        assert coverage["items"][0]["label"], "覆盖诊断带指标中文名，界面直接展示"

        # 接口不接受跨站写请求（与其它写接口一致）
        resp = client.post(f"{BASE}/ingest", headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403
        resp = client.post(f"{BASE}/metrics/ingest", json={"rows": [METRIC_ROW]}, headers={"Origin": "http://evil.example"})
        assert resp.status_code == 403
        assert client.app.state.ctx.db.scalar("SELECT COUNT(*) FROM strategy_metric") == 1


def test_pool_endpoint_limits_the_listing_to_top_n(tmp_path):
    with client_for(tmp_path) as client:
        run_screen(client)
        pool = data_of(client, "/pool", layer="L0", top_n=1)
        assert (pool["top_n"], pool["total"], len(pool["items"])) == (True, 7, 7), "不足 N 名时就是全部"
        client.app.state.ctx.config.set_many({"strategy.pool_top_n": "2"})
        pool = data_of(client, "/pool", layer="L0", top_n="true")
        assert (pool["total"], [item["symbol"] for item in pool["items"]]) == (2, ["000001.SZ", "000002.SZ"])
        assert data_of(client, "/pool", layer="L0")["total"] == 7, "不带 top_n 时是完整的层"
        assert client.get(f"{BASE}/summary").json()["data"]["pool_top_n"] == 2


# ---------------------------------------------------------------------------
# 人工处置（I-28）：持仓 / 决策 / 命中复核
# ---------------------------------------------------------------------------
def reviewable_hit(client):
    """跑一次筛选，取贵州茅台的一条待复核命中。"""
    record = run_screen(client)
    (hit,) = data_of(client, "/hits", rule_id="R-QUAL-01", symbols=SCREEN_STOCK_A)["items"]
    return record, hit


def test_position_endpoints_validate_and_round_trip(tmp_path):
    with client_for(tmp_path) as client:
        resp = client.put(f"{BASE}/positions/600519", json={"weight": 0.1})
        assert (resp.status_code, resp.json()["code"]) == (400, 8001), "标的不带交易所后缀"
        resp = client.put(f"{BASE}/positions/999999.SH", json={"weight": 0.1})
        assert (resp.status_code, resp.json()["code"]) == (404, 8001), "元数据里没有的标的"
        resp = client.put(f"{BASE}/positions/600519.sh", json={"weight": 0.12, "layer": "watch"})
        assert resp.status_code == 200
        stored = resp.json()["data"]
        assert (stored["symbol"], stored["weight"], stored["layer"]) == (SCREEN_STOCK_A, 0.12, "watch")
        assert data_of(client, "/positions") == {"market": "CN_A", "items": [{**stored, "name": "贵州茅台"}]}
        resp = client.delete(f"{BASE}/positions/{SCREEN_STOCK_A}")
        assert resp.status_code == 200 and resp.json()["data"] == {"symbol": SCREEN_STOCK_A}
        assert data_of(client, "/positions")["items"] == []
        resp = client.delete(f"{BASE}/positions/{SCREEN_STOCK_A}")
        assert (resp.status_code, resp.json()["code"]) == (404, 8001), "没有这只持仓"
        for method, body in (("put", {"weight": 0.1}), ("delete", None)):
            kwargs = {"json": body} if body is not None else {}
            resp = getattr(client, method)(f"{BASE}/positions/{SCREEN_STOCK_A}", headers={"Origin": "http://evil.example"}, **kwargs)
            assert resp.status_code == 403, method


def test_decision_and_review_endpoints_close_the_loop(tmp_path):
    with client_for(tmp_path) as client:
        record, hit = reviewable_hit(client)
        resp = client.post(f"{BASE}/decisions", json={
            "symbol": SCREEN_STOCK_A, "scope": "candidate", "human_decision": "buy",
        })
        assert (resp.status_code, resp.json()["code"]) == (400, 8001), "决策不是六态之一"
        resp = client.post(f"{BASE}/decisions", json={
            "symbol": SCREEN_STOCK_A, "scope": "candidate", "human_decision": "hold",
            "hit_ids": [hit["id"]], "checklist_ver": "checklist-v1",
        })
        assert resp.status_code == 201
        decision = resp.json()["data"]
        assert (decision["decision_label"], decision["hit_ids"], decision["name"]) == ("继续持有", [hit["id"]], "贵州茅台")
        listed = data_of(client, "/decisions")
        assert (listed["total"], listed["items"]) == (1, [decision])
        assert data_of(client, "/decisions", scope="portfolio")["total"] == 0
        stats = data_of(client, "/decisions/stats")
        assert (stats["total"], stats["note"]) == (1, "仅统计人工填报的决策，不代表实际成交")
        assert (stats["months"][0]["total"], stats["months"][0]["linked"]) == (1, 1)
        # 关联的命中已复核：待复核队列里不再有它
        assert data_of(client, "/hits", rule_id="R-QUAL-01", resolved=0, symbols=SCREEN_STOCK_A) == {
            "items": [], "total": 0, "page": 1, "page_size": 50,
        }
        assert data_of(client, "/hits", rule_id="R-QUAL-01", resolved=0)["total"] == 1, "中国平安的同一条命中不受影响"
        context = data_of(client, f"/review/{SCREEN_STOCK_A}")
        assert (context["symbol"], context["in_pool"], context["latest_run_id"], context["position"]) == (
            SCREEN_STOCK_A, True, record["id"], None,
        )
        assert [item["rule_id"] for item in context["open_hits"]] == [
            "R-DIV-01", "R-GOV-01", "R-GOV-02", "R-GOV-03", "R-QUA-01", "R-QUAL-02", "R-QUAL-03", "R-QUAL-04",
        ]
        # 单条复核是幂等的
        other = data_of(client, "/hits", rule_id="R-GOV-02", symbols=SCREEN_STOCK_A)["items"][0]
        resp = client.post(f"{BASE}/hits/{other['id']}/resolve")
        assert resp.status_code == 200 and resp.json()["data"]["changed"] is True
        assert client.post(f"{BASE}/hits/{other['id']}/resolve").json()["data"]["changed"] is False
        assert client.post(f"{BASE}/hits/999999/resolve").status_code == 404
        # 批量复核必须按规则
        resp = client.post(f"{BASE}/hits/resolve", json={})
        assert (resp.status_code, resp.json()["code"]) == (400, 8001)
        assert client.post(f"{BASE}/hits/resolve", json={"rule_id": "R-GOV-03"}).json()["data"]["resolved"] == 2
        assert client.post(f"{BASE}/hits/resolve", json={"rule_id": "R-GOV-03"}).json()["data"]["resolved"] == 0
        # 汇总：决策 1 条；待复核只剩中国平安未处理的
        summary = client.get(f"{BASE}/summary").json()["data"]
        assert summary["decisions"] == 1
        # 共 18 条待复核（9 条规则 x 2 只）：贵州茅台 3 条（决策关联 1、单条 1、批量 1）、中国平安 1 条（批量）已复核
        assert summary["unresolved_hits"] == 14
        # 跨站写请求一律拦截
        for path, body in (
            (f"{BASE}/decisions", {"symbol": SCREEN_STOCK_A, "scope": "candidate", "human_decision": "hold"}),
            (f"{BASE}/hits/resolve", {"rule_id": "R-GOV-03"}),
            (f"{BASE}/hits/{other['id']}/resolve", None),
        ):
            kwargs = {"json": body} if body is not None else {}
            assert client.post(path, headers={"Origin": "http://evil.example"}, **kwargs).status_code == 403, path
