from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import make_db, seed_calendar

from yafip.api import routes_dataquery
from yafip.api.responses import install_error_handlers
from yafip.config import ConfigService
from yafip.data.market import MARKET_CN_A
from yafip.data.repository import Repository


def make_client(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    seed_calendar(db, MARKET_CN_A)

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(routes_dataquery.router)
    app.state.ctx = SimpleNamespace(repo=repo, config=config, whitelist=SimpleNamespace(state=lambda m: set()))
    return TestClient(app), db, repo


def test_instruments_api(tmp_path):
    client, db, repo = make_client(tmp_path)
    repo.upsert_instrument(
        MARKET_CN_A,
        [
            {"symbol": "600519.SH", "name": "贵州茅台", "asset_type": "STOCK", "status": "L"},
            {"symbol": "513100.SH", "name": "纳指ETF", "asset_type": "ETF", "status": "L"},
        ],
        source="tushare",
    )
    payload = client.get("/api/data/instruments", params={"market": "CN_A"}).json()["data"]
    assert payload["total"] == 2

    filtered = client.get("/api/data/instruments", params={"asset_type": "ETF"}).json()["data"]
    assert filtered["total"] == 1
    assert filtered["items"][0]["symbol"] == "513100.SH"


def test_daily_api_requires_symbol(tmp_path):
    client, _, _ = make_client(tmp_path)
    missing = client.get("/api/data/daily")
    assert missing.status_code == 400
    assert missing.json()["code"] == 4001


def test_daily_api_normalizes_compact_date(tmp_path):
    client, _, _ = make_client(tmp_path)
    payload = client.get(
        "/api/data/daily",
        params={"market": "CN_A", "symbol": "600519.SH", "end": "20240102"},
    ).json()["data"]
    assert payload["end"] == "2024-01-02"
    assert payload["start"] == "2023-01-02"


def test_progress_watermark_view(tmp_path):
    client, db, repo = make_client(tmp_path)
    repo.set_sync_state(MARKET_CN_A, "2026-11-13", status="ok")
    payload = client.get("/api/data/progress", params={"market": "CN_A"}).json()["data"]
    assert payload["watermark"] == "2026-11-13"
    assert payload["whitelist_size"] == 0
    assert "latest_bar_date" in payload


def test_daily_response_reports_total_and_truncation(tmp_path):
    """/api/data/daily 附带 total/has_more：长区间静默截断不再无提示。"""
    client, db, repo = make_client(tmp_path)
    for day in ("2025-01-02", "2025-01-03", "2025-01-06"):
        db.execute(
            "INSERT INTO bar_daily(market, symbol, trade_date, open, high, low, close, pre_close, "
            "vol, amount, currency, vol_unit, amount_unit, source) "
            "VALUES('CN_A', '600519.SH', ?, 10.0, 11.0, 9.0, 10.5, 10.0, 1000.0, 10000.0, 'CNY', '手', '千元', 'fake')",
            (day,),
        )
    resp = client.get(
        "/api/data/daily",
        params={"symbol": "600519.SH", "start": "2025-01-01", "end": "2025-01-31", "limit": 2},
    )
    data = resp.json()["data"]
    assert data["total"] == 3
    assert data["has_more"] is True
    assert len(data["items"]) == 2

    resp = client.get(
        "/api/data/daily",
        params={"symbol": "600519.SH", "start": "2025-01-01", "end": "2025-01-31", "limit": 10},
    )
    data = resp.json()["data"]
    assert data["total"] == 3
    assert data["has_more"] is False


def test_daily_api_reports_price_digits_by_asset_type(tmp_path):
    """/api/data/daily 随带 asset_type / price_digits：ETF 价格按 3 位小数显示，返回的数值不舍入。"""
    client, db, repo = make_client(tmp_path)
    repo.upsert_instrument(
        MARKET_CN_A,
        [
            {"symbol": "600519.SH", "name": "贵州茅台", "asset_type": "STOCK"},
            {"symbol": "513100.SH", "name": "纳指ETF", "asset_type": "ETF"},
        ],
        source="tushare",
    )
    repo.upsert_bars(
        MARKET_CN_A,
        pd.DataFrame(
            [
                {"symbol": "513100.SH", "trade_date": "2026-12-24", "open": 1.234, "high": 1.251, "low": 1.23,
                 "close": 1.246, "pre_close": 1.234, "vol": 1000.0, "amount": 124.0},
                {"symbol": "600519.SH", "trade_date": "2026-12-24", "open": 1500.0, "high": 1520.0, "low": 1490.0,
                 "close": 1512.34, "pre_close": 1498.0, "vol": 1000.0, "amount": 151234.0},
            ]
        ),
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )

    etf = client.get("/api/data/daily", params={"market": "CN_A", "symbol": "513100.SH"}).json()["data"]
    assert (etf["asset_type"], etf["price_digits"]) == ("ETF", 3)
    assert etf["items"][0]["close"] == 1.246 and etf["items"][0]["open"] == 1.234  # 不舍入

    stock = client.get("/api/data/daily", params={"market": "CN_A", "symbol": "600519.SH"}).json()["data"]
    assert (stock["asset_type"], stock["price_digits"]) == ("STOCK", 2)

    unknown = client.get("/api/data/daily", params={"market": "CN_A", "symbol": "000001.SZ"}).json()["data"]
    assert (unknown["asset_type"], unknown["price_digits"]) == (None, 2)
