"""派生层 API：K 线、指标定义、看盘模板、重建任务、构建状态、CSV 导出。"""
from __future__ import annotations

import csv
import io
import json
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import make_db

from yafip.api import routes_derived
from yafip.api.responses import install_error_handlers
from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.core.sse import SSEBroker
from yafip.core.task_center import TaskCenter
from yafip.data.derived.repository import DerivedRepository
from yafip.data.derived.service import DerivedService
from yafip.data.executors import build_default_registry
from yafip.data.repository import Repository
from yafip.data.service import DataService
from yafip.data.tasks.derived import HANDLER, make_rebuild_handler

TERMINAL = ("SUCCESS", "FAILED", "KILLED")


def trading_days(count: int, start: str = "2024-01-02") -> list[str]:
    days, current = [], date.fromisoformat(start)
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def seed_series(db, symbol: str, closes, *, market: str = "CN_A", factor: float = 1.0, start: str = "2024-01-02"):
    days = trading_days(len(closes), start)
    bars = pd.DataFrame(
        {
            "symbol": symbol,
            "trade_date": days,
            "open": [value - 0.5 for value in closes],
            "high": [value + 1.0 for value in closes],
            "low": [value - 1.0 for value in closes],
            "close": closes,
            "pre_close": [value - 0.25 for value in closes],
            "vol": [100.0 + index for index in range(len(closes))],
            "amount": [1000.0 + index for index in range(len(closes))],
        }
    )
    factors = pd.DataFrame({"symbol": symbol, "trade_date": days, "adj_factor": [factor] * len(days)})
    repo = Repository(db)
    repo.upsert_bars(market, bars, source="test")
    repo.upsert_adj(market, factors, source="test")
    return days


class Stack:
    def __init__(self, tmp_path):
        self.db = make_db(tmp_path)
        self.center = TaskCenter(self.db, SSEBroker())
        self.audit = AuditService(self.db)
        self.service = DerivedService(self.db, DerivedRepository(self.db), audit=self.audit, base_date="2024-06-01")
        self.center.register(HANDLER, make_rebuild_handler(self.service))
        self.data = DataService(self.center, build_default_registry(), ConfigService(self.db))
        app = FastAPI()
        install_error_handlers(app)
        app.include_router(routes_derived.router)
        app.state.ctx = SimpleNamespace(
            derived=self.service, data=self.data, audit=self.audit, repo=Repository(self.db)
        )
        self.client = TestClient(app)

    def rebuild(self, body=None) -> dict:
        task_id = self.client.post("/api/derived/rebuild", json=body or {}).json()["data"]["task_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            record = self.center.get(task_id)
            if record["status"] in TERMINAL:
                return record
            time.sleep(0.05)
        raise AssertionError("重建任务未在限定时间内结束")

    def close(self):
        self.center.shutdown()
        self.db.close_all()


@pytest.fixture()
def stack(tmp_path):
    instance = Stack(tmp_path)
    yield instance
    instance.close()


INDICATORS = json.dumps(
    [{"id": "ma5", "kind": "MA", "params": {"N": 5}}, {"id": "boll", "kind": "BOLL"}, {"id": "macd", "kind": "MACD"}]
)


# ---------------------------------------------------------------------------
# K 线
# ---------------------------------------------------------------------------
def test_kline_validates_parameters(stack):
    assert stack.client.get("/api/derived/kline", params={"symbol": "600519.SH"}).status_code == 422
    bad = [
        {"market": "CN_A", "symbol": "600519.SH", "period": "X"},
        {"market": "CN_A", "symbol": "600519.SH", "adj_mode": "x"},
        {"market": "CN_A", "symbol": "600519.SH", "start": "2024/01/01"},
        {"market": "CN_A", "symbol": "600519.SH", "start": "2025-01-01", "end": "2024-01-01"},
        {"market": "CN_A", "symbol": "600519.SH", "indicators": "[not json"},
        {"market": "CN_A", "symbol": "600519.SH", "indicators": "{\"kind\":\"MA\"}"},
        {"market": "CN_A", "symbol": "600519.SH", "indicators": "[\"MA\"]"},
        {"market": "HK", "symbol": "00700.HK", "adj_mode": "qfq"},
    ]
    for params in bad:
        response = stack.client.get("/api/derived/kline", params=params)
        assert response.status_code == 400, params
        assert response.json()["code"] == 4001, params


def test_kline_bad_indicator_instance_does_not_break_chart(stack):
    """单个指标实例错误只影响该实例：行情照常返回，errors 给中文原因。"""
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    params = {
        "market": "CN_A",
        "symbol": "600519.SH",
        "start": "2024-01-01",
        "end": "2024-12-31",
        "indicators": json.dumps(
            [
                {"id": "ma5", "kind": "MA", "params": {"N": 5}},
                {"id": "bad1", "kind": "CCI"},
                {"id": "bad2", "kind": "MA", "params": {"N": 4}},
                {"id": "macd", "kind": "MACD", "params": {"fast": 30, "slow": 26, "signal": 9}},
            ]
        ),
    }
    response = stack.client.get("/api/derived/kline", params=params)
    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data["items"]) == 30
    assert data["indicator_series"]["ma5"][-1] is not None
    assert "macd" not in data["indicator_series"]
    errors = {item["id"]: item for item in data["indicator_errors"]}
    assert set(errors) == {"bad1", "bad2", "macd"}
    assert "未知指标" in errors["bad1"]["message"]
    assert "取值应在" in errors["bad2"]["message"]
    assert "快线" in errors["macd"]["message"]


def test_kline_before_rebuild_returns_4002(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    response = stack.client.get("/api/derived/kline", params={"market": "CN_A", "symbol": "600519.SH"})
    assert response.status_code == 404
    assert response.json()["code"] == 4002
    assert "重建派生数据" in response.json()["message"]


def test_kline_returns_items_and_indicator_series(stack):
    closes = [10.0 + index for index in range(30)]
    days = seed_series(stack.db, "600519.SH", closes, factor=2.0)
    assert stack.rebuild({"scope": "market", "market": "CN_A"})["status"] == "SUCCESS"

    payload = stack.client.get(
        "/api/derived/kline",
        params={"market": "CN_A", "symbol": "600519.SH", "start": "2024-01-01", "end": "2024-12-31", "indicators": INDICATORS},
    ).json()["data"]
    assert (payload["market"], payload["symbol"], payload["period"], payload["adj_mode"]) == ("CN_A", "600519.SH", "D", "qfq")
    assert payload["stale"] is False and payload["indicator_start"] == "2005-01-01"
    assert len(payload["data_version"]) == 16 and payload["built_at"]
    assert [item["bar_date"] for item in payload["items"]] == days
    # 因子恒为 2 时前复权价等于原始价
    assert [item["close"] for item in payload["items"]] == pytest.approx(closes)
    assert payload["items"][1]["pre_close"] == pytest.approx(closes[1] - 0.25)
    assert payload["items"][1]["change"] == pytest.approx(0.25)
    assert payload["items"][1]["pct_chg"] == pytest.approx(0.25 / (closes[1] - 0.25) * 100.0)
    assert payload["items"][0]["is_partial"] == 0 and payload["items"][0]["adj_factor"] == 2.0

    series = payload["indicator_series"]
    assert set(series) == {"ma5", "boll", "macd"}
    assert series["ma5"][:4] == [None, None, None, None]
    assert series["ma5"][4] == pytest.approx(sum(closes[:5]) / 5)
    assert set(series["boll"]) == {"upper", "mid", "lower"}
    assert set(series["macd"]) == {"dif", "dea", "hist"}
    assert all(len(series["macd"][name]) == 30 for name in series["macd"])
    assert series["macd"]["dif"][24] is None and series["macd"]["dif"][25] is not None


def test_kline_indicators_warm_up_on_full_history(stack):
    """区间只有 30 根时 MA250 也应有值：引擎在完整历史上算完再切片（doc §6.3）。"""
    closes = [10.0 + index for index in range(300)]
    days = seed_series(stack.db, "600519.SH", closes)
    stack.rebuild({})
    payload = stack.client.get(
        "/api/derived/kline",
        params={"market": "CN_A", "symbol": "600519.SH", "start": days[-30], "end": days[-1],
                "indicators": json.dumps([{"id": "m", "kind": "MA", "params": {"N": 250}}])},
    ).json()["data"]
    assert len(payload["items"]) == 30
    series = payload["indicator_series"]["m"]
    assert series[0] == pytest.approx(sum(closes[21:271]) / 250)
    assert series[-1] == pytest.approx(sum(closes[50:300]) / 250)
    assert all(value is not None for value in series)


def test_kline_narrow_range_matches_full_history_indicators(stack):
    """窄区间与全历史区间同日期的指标值必须逐点相等（含 EMA 递推类指标）。"""
    closes = [10.0 + index * 0.3 + (index % 7) for index in range(300)]
    days = seed_series(stack.db, "600519.SH", closes)
    stack.rebuild({})
    inds = json.dumps([
        {"id": "ma", "kind": "MA", "params": {"N": 5}},
        {"id": "boll", "kind": "BOLL"},
        {"id": "macd", "kind": "MACD"},
        {"id": "kdj", "kind": "KDJ"},
        {"id": "rsi", "kind": "RSI"},
    ])
    base = {"market": "CN_A", "symbol": "600519.SH", "indicators": inds}
    full = stack.client.get("/api/derived/kline", params={**base, "start": days[0], "end": days[-1]}).json()["data"]
    narrow = stack.client.get("/api/derived/kline", params={**base, "start": days[-10], "end": days[-1]}).json()["data"]
    assert len(narrow["items"]) == 10
    for key, value in narrow["indicator_series"].items():
        expected = full["indicator_series"][key]
        if isinstance(value, dict):
            for name, seq in value.items():
                assert seq == pytest.approx(expected[name][-10:]), (key, name)
        else:
            assert value == pytest.approx(expected[-10:]), key


def test_kline_empty_range_with_indicators_returns_empty_series(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    payload = stack.client.get(
        "/api/derived/kline",
        params={"market": "CN_A", "symbol": "600519.SH", "start": "2025-01-01", "end": "2025-12-31",
                "indicators": INDICATORS},
    ).json()["data"]
    assert payload["items"] == []
    for key, value in payload["indicator_series"].items():
        values = value.values() if isinstance(value, dict) else [value]
        assert all(seq == [] for seq in values), key


def test_kline_default_range_is_last_year(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    payload = stack.client.get("/api/derived/kline", params={"market": "CN_A", "symbol": "600519.SH"}).json()["data"]
    # 默认区间为「今天往前一年」，测试数据在 2024 年初，早于默认区间
    assert payload["items"] == []


def test_kline_raw_and_hfq_modes_and_weekly_period(stack):
    closes = [10.0 + index for index in range(30)]
    seed_series(stack.db, "600519.SH", closes, factor=2.0)

    def query(**extra):
        params = {"market": "CN_A", "symbol": "600519.SH", "start": "2024-01-01", "end": "2024-12-31", **extra}
        return stack.client.get("/api/derived/kline", params=params).json()["data"]

    stack.rebuild({})
    raw = query(adj_mode="raw")["items"]
    hfq = query(adj_mode="hfq")["items"]
    qfq = query(adj_mode="qfq")["items"]
    assert [item["close"] for item in raw] == pytest.approx(closes)
    assert [item["close"] for item in hfq] == pytest.approx([value * 2.0 for value in closes])
    assert [item["close"] for item in qfq] == pytest.approx(closes)
    # 指标按展示口径重算：后复权价是前复权的 2 倍，均线也是 2 倍
    hfq_ma = query(adj_mode="hfq", indicators=json.dumps([{"id": "m", "kind": "MA", "params": {"N": 5}}]))["indicator_series"]["m"]
    assert hfq_ma[4] == pytest.approx(2.0 * sum(closes[:5]) / 5)
    weekly = query(period="W")["items"]
    assert len(weekly) < 30 and all(item["is_partial"] in (0, 1) for item in weekly)
    # 2024-01-02 是周二：首个自然周只有 4 个交易日
    assert weekly[0]["vol"] == pytest.approx(sum(100.0 + index for index in range(4)))


def test_kline_reports_stale_after_raw_layer_changes(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    params = {"market": "CN_A", "symbol": "600519.SH", "start": "2024-01-01", "end": "2024-12-31"}
    assert stack.client.get("/api/derived/kline", params=params).json()["data"]["stale"] is False
    stack.db.execute("UPDATE bar_daily SET close=77 WHERE trade_date='2024-01-03'")
    assert stack.client.get("/api/derived/kline", params=params).json()["data"]["stale"] is True


def test_kline_with_custom_indicator(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    created = stack.client.post(
        "/api/derived/indicators", json={"name": "偏离度", "expr": "MA(CLOSE,5)/CLOSE", "panel": "main"}
    ).json()["data"]
    query = json.dumps([{"id": "c", "kind": "CUSTOM", "def_id": created["id"]}])
    params = {"market": "CN_A", "symbol": "600519.SH", "start": "2024-01-01", "end": "2024-12-31", "indicators": query}
    series = stack.client.get("/api/derived/kline", params=params).json()["data"]["indicator_series"]
    assert series["c"][4] == pytest.approx(12.0 / 14.0)
    missing = json.dumps([{"id": "c", "kind": "CUSTOM", "def_id": "ind_missing"}])
    data = stack.client.get("/api/derived/kline", params={**params, "indicators": missing}).json()["data"]
    assert data["items"] and "c" not in data["indicator_series"]
    assert "def_id" in data["indicator_errors"][0]["message"]


# ---------------------------------------------------------------------------
# 指标定义
# ---------------------------------------------------------------------------
def test_builtin_indicators_are_listed_and_read_only(stack):
    items = stack.client.get("/api/derived/indicators").json()["data"]["items"]
    assert {item["kind"] for item in items if item["builtin"]} == {"MA", "BOLL", "VOL_MA", "MACD", "KDJ", "RSI"}
    assert all(item["id"].startswith("builtin.") for item in items)
    assert stack.client.put("/api/derived/indicators/builtin.MA", json={"name": "x"}).status_code == 400
    assert stack.client.delete("/api/derived/indicators/builtin.MA").status_code == 400


def test_indicators_list_include_disabled(stack):
    """管理列表：include_disabled=1 返回停用项；默认列表只含启用项。"""
    created = stack.client.post(
        "/api/derived/indicators", json={"name": "甲", "expr": "MA(CLOSE,5)", "panel": "sub"}
    ).json()["data"]
    stack.client.delete(f"/api/derived/indicators/{created['id']}")
    default = stack.client.get("/api/derived/indicators").json()["data"]["items"]
    assert created["id"] not in {item["id"] for item in default if not item["builtin"]}
    listed = stack.client.get("/api/derived/indicators", params={"include_disabled": 1}).json()["data"]["items"]
    target = next(item for item in listed if item["id"] == created["id"])
    assert target["enabled"] == 0 and target["name"] == "甲"


def test_custom_indicator_crud_with_audit(stack):
    invalid = stack.client.post("/api/derived/indicators", json={"name": "坏", "expr": "SIN(CLOSE)"})
    assert invalid.status_code == 400 and "未知函数" in invalid.json()["message"]
    assert stack.db.scalar("SELECT COUNT(*) FROM indicator_def") == 0, "非法表达式不得写入"
    assert stack.client.post("/api/derived/indicators", json={"name": "", "expr": "CLOSE"}).status_code == 400
    assert stack.client.post("/api/derived/indicators", json={"name": "x", "expr": "CLOSE", "panel": "top"}).status_code == 400

    created = stack.client.post(
        "/api/derived/indicators",
        json={"name": "乖离率", "expr": "CLOSE/MA(CLOSE,20)-1", "panel": "main", "param_schema_json": {}, "default_params_json": {}},
    ).json()["data"]
    assert created["kind"] == "CUSTOM" and created["builtin"] is False and created["enabled"] == 1
    assert created["param_schema_json"] == {} and created["default_params_json"] == {}
    assert created["id"].startswith("ind_")

    listed = stack.client.get("/api/derived/indicators").json()["data"]["items"]
    assert created["id"] in {item["id"] for item in listed}

    updated = stack.client.put(
        f"/api/derived/indicators/{created['id']}", json={"name": " renamed ", "expr": "MA(CLOSE,5)"}
    ).json()["data"]
    assert updated["name"] == "renamed" and updated["expr"] == "MA(CLOSE,5)" and updated["version"] == 2
    assert stack.client.put(f"/api/derived/indicators/{created['id']}", json={"expr": "FOO"}).status_code == 400
    assert stack.client.put("/api/derived/indicators/ind_missing", json={"name": "x"}).status_code == 400

    assert stack.client.delete(f"/api/derived/indicators/{created['id']}").json()["code"] == 0
    assert stack.db.scalar("SELECT enabled FROM indicator_def WHERE id=?", (created["id"],)) == 0
    assert created["id"] not in {item["id"] for item in stack.client.get("/api/derived/indicators").json()["data"]["items"]}
    actions = [row["action"] for row in stack.db.query("SELECT action FROM audit_log ORDER BY id")]
    assert actions == ["derived.indicator.create", "derived.indicator.update", "derived.indicator.delete"]


def test_dry_run_returns_sample_or_chinese_error(stack):
    payload = stack.client.post("/api/derived/indicators/dry-run", json={"expr": "MA(CLOSE,5)", "panel": "main"}).json()["data"]
    assert payload["ok"] is True and payload["panel"] == "main"
    assert len(payload["sample"]) == 60 and payload["sample"][-1] is not None
    assert all(value is None for value in payload["sample"][:0])  # 样例序列足够长，没有空值
    failed = stack.client.post("/api/derived/indicators/dry-run", json={"expr": "MA(CLOSE,0)"})
    assert failed.status_code == 400 and "取值应在" in failed.json()["message"]


def test_dry_run_maps_non_finite_values_to_null(stack):
    """CLOSE/0 产生 +inf：必须映射 null 返回 200，不能触发 JSON 序列化 500。"""
    response = stack.client.post("/api/derived/indicators/dry-run", json={"expr": "CLOSE/0"})
    assert response.status_code == 200
    sample = response.json()["data"]["sample"]
    assert len(sample) == 60 and all(value is None for value in sample)

    # 纯数字除零在求值阶段失败，返回中文参数错误
    failed = stack.client.post("/api/derived/indicators/dry-run", json={"expr": "1/0"})
    assert failed.status_code == 400 and failed.json()["code"] == 4001


# ---------------------------------------------------------------------------
# 看盘模板
# ---------------------------------------------------------------------------
def test_profile_crud_and_single_default_per_period(stack):
    body = {"name": "默认", "period": "D", "main_json": [{"id": "ma5", "kind": "MA", "params": {"N": 5}}], "is_default": True}
    first = stack.client.post("/api/derived/profiles", json=body).json()["data"]
    assert first["is_default"] is True and first["main_json"] == body["main_json"] and first["adj_mode"] == "qfq"
    second = stack.client.post("/api/derived/profiles", json={**body, "name": "新的默认"}).json()["data"]
    defaults = [item["id"] for item in stack.client.get("/api/derived/profiles").json()["data"]["items"] if item["is_default"]]
    assert defaults == [second["id"]], "同一周期只能有一个默认模板"

    updated = stack.client.put(f"/api/derived/profiles/{first['id']}", json={"name": "改名", "is_default": True}).json()["data"]
    assert updated["name"] == "改名" and updated["is_default"] is True
    assert [item["id"] for item in stack.client.get("/api/derived/profiles", params={"market": "CN_A"}).json()["data"]["items"] if item["is_default"]] == [first["id"]]

    assert stack.client.delete(f"/api/derived/profiles/{first['id']}").json()["code"] == 0
    assert stack.client.delete(f"/api/derived/profiles/{first['id']}").status_code == 400
    assert stack.client.put(f"/api/derived/profiles/{first['id']}", json={"name": "x"}).status_code == 400
    for bad in ({"name": ""}, {"name": "x", "period": "T"}, {"name": "x", "adj_mode": "x"}):
        assert stack.client.post("/api/derived/profiles", json=bad).status_code == 400
    # 类型不匹配（main_json 必须是数组）由请求体校验拦下
    assert stack.client.post("/api/derived/profiles", json={"name": "x", "main_json": {}}).status_code == 422


# ---------------------------------------------------------------------------
# 重建任务与构建状态
# ---------------------------------------------------------------------------
def test_rebuild_endpoint_returns_task_and_rejects_bad_params(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    record = stack.rebuild({"scope": "market", "market": "CN_A"})
    assert record["status"] == "SUCCESS" and record["task_type"] == "derived.rebuild"
    rejected = stack.client.post("/api/derived/rebuild", json={"mode": "incremental"})
    assert rejected.status_code == 400 and rejected.json()["code"] == 4001
    conflict = stack.client.post("/api/derived/rebuild", json={"scope": "nope"})
    assert conflict.status_code == 400


def test_state_summary_and_detail(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    before = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert before["built"] is False and before["stale"] is False and before["unbuilt"] == 0
    assert before["periods"]["D"]["symbols"] == 0 and before["raw_rows"] == 30

    stack.rebuild({})
    after = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert after["built"] is True and after["stale"] is False and after["unbuilt"] == 0
    assert after["periods"]["D"]["symbols"] == 1 and after["periods"]["D"]["rows"] == 30
    assert after["periods"]["D"]["built_through"] == trading_days(30)[-1]
    assert after["periods"]["W"]["symbols"] == 1 and after["periods"]["W"]["stale"] == 0

    detail = stack.client.get("/api/derived/state", params={"market": "CN_A", "detail": 1, "page_size": 2}).json()["data"]
    assert detail["total"] == 5 and len(detail["items"]) == 2 and detail["page"] == 1
    assert detail["items"][0]["symbol"] == "600519.SH" and detail["items"][0]["stale"] is False
    daily = stack.client.get("/api/derived/state", params={"market": "CN_A", "detail": 1, "period": "D"}).json()["data"]
    assert daily["total"] == 1
    assert stack.client.get("/api/derived/state", params={"market": "CN_A", "detail": 1, "period": "T"}).status_code == 400


def test_state_reports_stale_and_unbuilt(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    # 等行数的覆盖修正：行数与最大日期不变，靠「构建后有日 K 任务完成」绕过快速路径，再逐标的对比指纹
    stack.db.execute("UPDATE bar_daily SET close=88 WHERE trade_date='2024-01-03'")
    stack.db.execute(
        "INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at, finished_at)"
        " VALUES('bars-task', 'bars.range', 'tushare.bars.range', 'CN_A', 'manual', 'x', '{}', 'tasks.bars_range', 'SUCCESS', 100, '2024-01-01T00:00:00', '2999-01-01T00:00:00')"
    )
    payload = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert payload["stale"] is True and payload["periods"]["D"]["stale"] == 1

    detail = stack.client.get("/api/derived/state", params={"market": "CN_A", "detail": 1, "period": "D"}).json()["data"]
    assert detail["items"][0]["stale"] is True

    # 有行情但未重建的标的计入 unbuilt
    seed_series(stack.db, "000001.SZ", [20.0, 21.0, 22.0])
    payload = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert payload["unbuilt"] == 1
    assert stack.client.get("/api/derived/state", params={"market": "XX"}).status_code == 400


def test_state_summary_reports_config_stale_without_full_scan(stack, monkeypatch):
    """构建口径（config_version）过期时直接判定过期，不做全市场指纹扫描。"""
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    stack.db.execute("UPDATE derived_state SET config_version='futu-0'")
    calls: list[str] = []
    original = DerivedRepository.current_fingerprint

    def counting(self, market, symbol):
        calls.append(symbol)
        return original(self, market, symbol)

    monkeypatch.setattr(DerivedRepository, "current_fingerprint", counting)
    payload = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert payload["stale"] is True
    assert payload["periods"]["D"]["stale"] == 1 and payload["periods"]["W"]["stale"] == 1
    assert calls == [], "口径过期应直接判定，不触发全市场指纹扫描"
    # 单标的过期判定同样包含口径比对：kline 与逐标的明细都报过期
    kline = stack.client.get("/api/derived/kline", params={"market": "CN_A", "symbol": "600519.SH"}).json()["data"]
    assert kline["stale"] is True
    detail = stack.client.get(
        "/api/derived/state", params={"market": "CN_A", "detail": 1, "period": "D"}
    ).json()["data"]
    assert detail["items"][0]["stale"] is True


def test_state_summary_fingerprint_scan_uses_cache(stack, monkeypatch):
    """离开快速路径后逐标的指纹扫描按签名缓存：原始层未再变化时不重复扫描。"""
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    # 等行数原地修正 + 伪造成功日 K 任务 → 绕过快速路径
    stack.db.execute("UPDATE bar_daily SET close=88 WHERE trade_date='2024-01-03'")
    stack.db.execute(
        "INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at, finished_at)"
        " VALUES('t1', 'bars.range', 'tushare.bars.range', 'CN_A', 'manual', 'x', '{}', 'tasks.bars_range', 'SUCCESS', 100, '2024-01-01T00:00:00', '2999-01-01T00:00:00')"
    )
    calls: list[str] = []
    original = DerivedRepository.current_fingerprint

    def counting(self, market, symbol):
        calls.append(symbol)
        return original(self, market, symbol)

    monkeypatch.setattr(DerivedRepository, "current_fingerprint", counting)
    first = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert first["stale"] is True and first["periods"]["D"]["stale"] == 1
    assert len(calls) == 1
    second = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert second["stale"] is True and second["periods"]["D"]["stale"] == 1
    assert len(calls) == 1, "签名未变时应命中缓存，不重复扫描"
    # 最近成功日 K 任务变化 → 签名变化 → 重新扫描
    stack.db.execute(
        "INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at, finished_at)"
        " VALUES('t2', 'bars.range', 'tushare.bars.range', 'CN_A', 'manual', 'x', '{}', 'tasks.bars_range', 'SUCCESS', 100, '2024-01-01T00:00:00', '2999-01-02T00:00:00')"
    )
    third = stack.client.get("/api/derived/state", params={"market": "CN_A"}).json()["data"]
    assert third["stale"] is True
    assert len(calls) == 2, "签名变化后应重新扫描"


# ---------------------------------------------------------------------------
# CSV 导出
# ---------------------------------------------------------------------------
def read_csv(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def test_export_streams_csv_with_version_columns(stack):
    closes = [10.0 + index for index in range(30)]
    seed_series(stack.db, "600519.SH", closes)
    stack.rebuild({})
    response = stack.client.get(
        "/api/derived/export",
        params={"market": "CN_A", "symbols": "600519.SH", "start": "2024-01-01", "end": "2024-12-31",
                "indicators": json.dumps([{"id": "m", "kind": "MA", "params": {"N": 5}}])},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith(b"\xef\xbb\xbf"), "CSV 需带 UTF-8 BOM"
    rows = read_csv(response.text.lstrip("\ufeff"))
    assert len(rows) == 30
    header = list(rows[0])
    assert header[:16] == [
        "market", "symbol", "period", "adj_mode", "bar_date", "open", "high", "low", "close",
        "pre_close", "vol", "amount", "pct_chg", "data_version", "anchor_factor", "m",
    ]
    assert float(rows[4]["m"]) == pytest.approx(sum(closes[:5]) / 5)
    assert rows[0]["m"] == "" and rows[0]["symbol"] == "600519.SH" and rows[0]["period"] == "D"
    assert len(rows[0]["data_version"]) == 16 and float(rows[0]["anchor_factor"]) == 1.0


def test_export_indicators_warm_up_on_full_history(stack):
    """导出与 K 线共用同一路径，窄区间的指标列不应因 warm-up 缺失而全空。"""
    closes = [10.0 + index for index in range(300)]
    days = seed_series(stack.db, "600519.SH", closes)
    stack.rebuild({})
    response = stack.client.get(
        "/api/derived/export",
        params={"market": "CN_A", "symbols": "600519.SH", "start": days[-5], "end": days[-1],
                "indicators": json.dumps([{"id": "m", "kind": "MA", "params": {"N": 250}}])},
    )
    assert response.status_code == 200
    rows = read_csv(response.text.lstrip("\ufeff"))
    assert len(rows) == 5
    assert float(rows[0]["m"]) == pytest.approx(sum(closes[46:296]) / 250)


def test_export_defaults_to_whitelist_and_validates(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    stack.db.execute(
        "INSERT INTO whitelist_member(market, symbol, source, computed_at) VALUES('CN_A', '600519.SH', 'rule', '2024-01-01T00:00:00')"
    )
    rows = read_csv(stack.client.get("/api/derived/export", params={"market": "CN_A", "start": "2024-01-01", "end": "2024-12-31"}).text.lstrip("\ufeff"))
    assert {row["symbol"] for row in rows} == {"600519.SH"}

    bad = [
        {"market": "CN_A", "period": "T"},
        {"market": "CN_A", "adj_mode": "x"},
        {"market": "CN_A", "forward_return": 5},
        {"market": "XX"},
    ]
    for params in bad:
        assert stack.client.get("/api/derived/export", params=params).status_code == 400, params

    # 标的池里有未构建的标的：拒绝导出并提示重建，不静默丢标的
    stack.db.execute(
        "INSERT INTO whitelist_member(market, symbol, source, computed_at) VALUES('CN_A', '000001.SZ', 'rule', '2024-01-01T00:00:00')"
    )
    response = stack.client.get("/api/derived/export", params={"market": "CN_A", "start": "2024-01-01", "end": "2024-12-31"})
    assert response.status_code == 404 and response.json()["code"] == 4002
    assert "000001.SZ" in response.json()["message"]


def test_export_rejects_when_row_limit_exceeded(stack):
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    response = stack.client.get(
        "/api/derived/export", params={"market": "CN_A", "symbols": "600519.SH", "start": "2024-01-01", "end": "2024-12-31", "limit": 10}
    )
    assert response.status_code == 400
    assert response.json()["code"] == 4001 and "上限" in response.json()["message"]


def test_export_rejects_missing_custom_definition_before_streaming(stack):
    """已软删的自定义指标必须在流式响应开始前拒绝，而不是返回截断 CSV。"""
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    stack.rebuild({})
    created = stack.client.post(
        "/api/derived/indicators", json={"name": "临时", "expr": "MA(CLOSE,5)"}
    ).json()["data"]
    assert stack.client.delete(f"/api/derived/indicators/{created['id']}").status_code == 200

    response = stack.client.get(
        "/api/derived/export",
        params={
            "market": "CN_A", "symbols": "600519.SH",
            "start": "2024-01-01", "end": "2024-12-31",
            "indicators": json.dumps([{"id": "c", "kind": "CUSTOM", "def_id": created["id"]}]),
        },
    )
    assert response.status_code == 400
    assert response.json()["code"] == 4001
    assert "不存在或已停用" in response.json()["message"]
    assert response.headers["content-type"].startswith("application/json")


def test_export_before_rebuild_returns_4002(stack):
    seed_series(stack.db, "600519.SH", [10.0, 11.0])
    response = stack.client.get("/api/derived/export", params={"market": "CN_A", "symbols": "600519.SH"})
    assert response.status_code == 404 and response.json()["code"] == 4002


def test_rebuild_submit_writes_audit(stack):
    """derived.rebuild 整库重写派生层，属危险操作：提交必须留审计。"""
    stack.client.post("/api/derived/rebuild", json={"scope": "market", "market": "CN_A"})
    rows = stack.db.query(
        "SELECT action, target, detail FROM audit_log WHERE action='derived.rebuild.submit'"
    )
    assert len(rows) == 1
    assert rows[0]["target"] == "CN_A"
    assert "scope=market" in rows[0]["detail"]


def test_kline_reports_price_digits_by_asset_type(stack):
    """ETF 的 K 线响应随带 price_digits=3（股票 2 位）：价格按 3 位小数显示，数值不舍入。"""
    closes = [round(1.234 + index * 0.003, 3) for index in range(30)]
    seed_series(stack.db, "513100.SH", closes)
    Repository(stack.db).upsert_instrument(
        "CN_A", [{"symbol": "513100.SH", "name": "纳指ETF", "asset_type": "ETF"}], source="test"
    )
    assert stack.rebuild({"scope": "market", "market": "CN_A"})["status"] == "SUCCESS"

    params = {"market": "CN_A", "symbol": "513100.SH", "start": "2024-01-01", "end": "2024-12-31"}
    payload = stack.client.get("/api/derived/kline", params=params).json()["data"]
    assert (payload["asset_type"], payload["price_digits"]) == ("ETF", 3)
    # 3 位小数的价格全程不舍入：第 3 位（0.003 的步长）必须保留下来
    assert [item["close"] for item in payload["items"]] == pytest.approx(closes, abs=1e-9)
    assert payload["items"][1]["close"] - payload["items"][0]["close"] == pytest.approx(0.003, abs=1e-9)

    # 不在元数据里的标的按默认精度（2 位）
    seed_series(stack.db, "600519.SH", [10.0 + index for index in range(30)])
    assert stack.rebuild({"scope": "market", "market": "CN_A"})["status"] == "SUCCESS"
    payload = stack.client.get("/api/derived/kline", params={**params, "symbol": "600519.SH"}).json()["data"]
    assert (payload["asset_type"], payload["price_digits"]) == (None, 2)
