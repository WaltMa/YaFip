"""tushare 适配器契约测试：用可控 FakePro 覆盖接口/限频/重试，不连真实 API。"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from conftest import FakeContext, make_db
from yafip.config import ConfigService
from yafip.data.base import (
    ADJ_COLUMNS,
    BASIC_COLUMNS,
    CALENDAR_COLUMNS,
    DAILY_COLUMNS,
    DataSourceError,
    FatalDataSourceError,
    FUND_COLUMNS,
    MV_COLUMNS,
    TokenInvalid,
)
from yafip.data.repository import Repository
from yafip.core.audit import AuditService
from yafip.data import rate_limit as rl_mod
from yafip.data import tushare_source as ts_mod
from yafip.data.fetcher import Fetcher
from yafip.data.rate_limit import RateLimiter
from yafip.data.staging import StagingStore
from yafip.data.tushare_source import TushareSource
from yafip.data.whitelist import WhitelistService


class FakePro:
    def __init__(self, **frames):
        self.frames = frames
        self.calls = []

    def _get(self, name, kwargs):
        self.calls.append((name, kwargs))
        value = self.frames.get(name)
        if callable(value):
            return value(**kwargs)
        return value if value is not None else pd.DataFrame()

    def stock_basic(self, **kwargs):
        return self._get("stock_basic", kwargs)

    def trade_cal(self, **kwargs):
        return self._get("trade_cal", kwargs)

    def daily(self, **kwargs):
        return self._get("daily", kwargs)

    def adj_factor(self, **kwargs):
        return self._get("adj_factor", kwargs)

    def daily_basic(self, **kwargs):
        return self._get("daily_basic", kwargs)

    def fund_basic(self, **kwargs):
        return self._get("fund_basic", kwargs)

    def fund_daily(self, **kwargs):
        return self._get("fund_daily", kwargs)

    def fund_adj(self, **kwargs):
        return self._get("fund_adj", kwargs)


def make_source(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    # 测试中不得触发真实限频等待或退避；需要验证重试/限频的用例自行覆盖
    config.set_many({"fetch.meta_rpm": "600", "fetch.rpm": "600", "fetch.retry_max": "0"})
    repo = Repository(db)
    repo.save_datasource("tushare", token="fake-token", enabled=True)
    return db, config, repo, TushareSource(repo, config)


def install_pro(monkeypatch, pro):
    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=lambda *a, **k: pro))


class FakeClock:
    """sleep 直接推进虚拟时间，避免限频重试测试真实等待 60 秒。"""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def silence_sleep(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(ts_mod, "time", clock)
    monkeypatch.setattr(rl_mod, "time", clock)  # RateLimiter 已提取到共享模块
    return clock


def test_rate_limiter_window_and_set_rate():
    limiter = RateLimiter(2, window_sec=0.05)
    assert limiter.wait_seconds() == 0.0
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is False
    assert 0 < limiter.wait_seconds() <= 0.05

    limiter.set_rate(3, 0.05)
    assert limiter.try_acquire() is True


def test_rate_limiter_acquire_blocks_until_window(monkeypatch):
    clock = silence_sleep(monkeypatch)
    limiter = RateLimiter(1, window_sec=0.02)
    limiter.acquire()
    assert clock.now == 1000.0, "窗口内首次获取应立即返回，不 sleep"
    limiter.acquire()  # 窗口内第二次：必须等到窗口滑过才返回
    assert clock.now > 1000.0, "第二次 acquire 必须实际等待窗口"
    assert limiter.try_acquire() is False, "窗口内额度应已用尽"


def test_pro_requires_enabled_and_token(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    repo.save_datasource("tushare", token="fake-token", enabled=False)
    with pytest.raises(DataSourceError, match="已停用"):
        source._pro()

    repo.save_datasource("tushare", token="  ", enabled=True)
    with pytest.raises(TokenInvalid, match="未配置"):
        source._pro()
    db.close_all()


def test_pro_builds_caches_and_rebuilds_client(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    created = []

    class Client:
        pass

    def pro_api(token, timeout=None):
        created.append((token, timeout))
        return Client()

    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=pro_api))
    repo.save_datasource("tushare", token="t1", api_url="https://gateway.example/")
    client = source._pro()
    assert created == [("t1", 15)]
    assert client._DataApi__http_url == "https://gateway.example"
    assert source._pro() is client  # 命中缓存

    repo.save_datasource("tushare", token="t2", api_url="")
    assert source._pro() is not client  # token 变化：重建
    assert created[-1] == ("t2", 15)
    db.close_all()


def test_pro_falls_back_when_timeout_keyword_unsupported(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    seen = []

    class Client:
        pass

    def pro_api(token, timeout=None):
        seen.append(timeout)
        if timeout is not None:
            raise TypeError("unexpected keyword argument 'timeout'")
        return Client()

    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=pro_api))
    assert source._pro() is not None
    assert seen == [15, None]
    db.close_all()


def test_pro_fails_closed_when_url_cannot_be_set(tmp_path, monkeypatch):
    """私有属性设置失败必须 Fatal，绝不静默回退明文默认地址。"""
    db, config, repo, source = make_source(tmp_path)

    class Slotted:
        __slots__ = ()

    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=lambda *a, **k: Slotted()))
    repo.save_datasource("tushare", token="t1", api_url="https://gateway.example")
    with pytest.raises(FatalDataSourceError):
        source._pro()
    db.close_all()


def test_pro_default_url_is_https(tmp_path, monkeypatch):
    """未配置 api_url 时不得落到库的明文 http 默认地址。"""
    db, config, repo, source = make_source(tmp_path)

    class Client:
        _DataApi__http_url = "http://api.waditu.com/dataapi"  # 模拟库的明文默认

    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=lambda *a, **k: Client()))
    client = source._pro()
    assert client._DataApi__http_url == "https://api.tushare.pro/dataapi"
    db.close_all()


def test_limiter_uses_meta_rpm_and_updates_existing(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.meta_rpm": "2"})
    meta = source._limiter_for("trade_cal")
    assert (meta.limit, meta.window_sec) == (2, 60.0)
    assert source._limiter_for("daily").limit == 600

    config.set_many({"fetch.meta_rpm": "3"})
    assert source._limiter_for("trade_cal").limit == 3
    assert source._limiter_for("trade_cal") is meta
    db.close_all()


def test_call_rejects_none_result(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    with pytest.raises(DataSourceError, match="空结果"):
        source._call(lambda **kw: None, "daily", wait_on_limit=False)
    db.close_all()


def test_call_propagates_fatal_and_converts_hints(tmp_path):
    db, config, repo, source = make_source(tmp_path)

    def fatal(**_kw):
        raise FatalDataSourceError("token invalid")

    with pytest.raises(FatalDataSourceError):
        source._call(fatal, "daily", wait_on_limit=False)

    def denied(**_kw):
        raise RuntimeError("PERMISSION DENIED")

    with pytest.raises(FatalDataSourceError, match="接口不可用"):
        source._call(denied, "daily", wait_on_limit=False)
    db.close_all()


def test_call_retries_transient_error_then_succeeds(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.retry_max": "2"})
    silence_sleep(monkeypatch)
    attempts = []

    def flaky(**_kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("temporary network hiccup")
        return {"ok": True}

    assert source._call(flaky, "daily", wait_on_limit=False) == {"ok": True}
    assert len(attempts) == 2
    db.close_all()


def test_call_exhausts_retries(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.retry_max": "0"})
    silence_sleep(monkeypatch)

    def always_fail(**_kw):
        raise RuntimeError("network down")

    with pytest.raises(DataSourceError, match="已重试 0 次"):
        source._call(always_fail, "daily", wait_on_limit=False)
    db.close_all()


def test_call_rate_limit_negotiates_and_retries(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.retry_max": "1"})
    silence_sleep(monkeypatch)
    attempts = []

    def limited_once(**_kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise Exception("抱歉，您访问接口(daily)频率超限(1次/分钟)")
        return {"ok": True}

    assert source._call(limited_once, "daily", wait_on_limit=True) == {"ok": True}
    assert source._server_rates["daily"] == (1, 60.0)
    db.close_all()


def test_call_rate_limit_retry_cap(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    silence_sleep(monkeypatch)

    def always_limited(**_kw):
        raise Exception("频率超限(1次/分钟)")

    with pytest.raises(DataSourceError, match="频率超限"):
        source._call(always_limited, "daily", wait_on_limit=True)
    db.close_all()


def test_call_rejects_excessive_local_wait(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)

    class SlowLimiter:
        def wait_seconds(self):
            return 200.0

    monkeypatch.setattr(source, "_limiter_for", lambda _name: SlowLimiter())
    with pytest.raises(DataSourceError, match="超过自动等待上限"):
        source._call(lambda **kw: {}, "daily")
    db.close_all()


def test_call_rejects_unreleased_window_when_not_waiting(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)

    class FullLimiter:
        def try_acquire(self):
            return False

        def wait_seconds(self):
            return 12.0

    monkeypatch.setattr(source, "_limiter_for", lambda _name: FullLimiter())
    with pytest.raises(DataSourceError, match="未释放"):
        source._call(lambda **kw: {}, "daily", wait_on_limit=False)
    db.close_all()


def test_rejects_non_cn_a_market(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    with pytest.raises(DataSourceError, match="仅支持 A 股"):
        source.get_daily("HK", "2025-01-02")
    db.close_all()


def test_get_stock_list_normalizes_dates_and_handles_empty(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    frame = pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "symbol": ["000001"],
            "name": ["平安银行"],
            "area": ["深圳"],
            "industry": ["银行"],
            "market": ["主板"],
            "list_date": ["19910403"],
            "delist_date": [None],
        }
    )
    install_pro(monkeypatch, FakePro(stock_basic=frame))
    result = source.get_stock_list("CN_A")
    assert list(result.columns) == BASIC_COLUMNS
    assert result["list_date"].iloc[0] == "1991-04-03"
    assert result["list_status"].iloc[0] == "L"
    assert result["is_north"].iloc[0] == 0

    source._client = None
    install_pro(monkeypatch, FakePro(stock_basic=pd.DataFrame()))
    empty = source.get_stock_list("CN_A")
    assert empty.empty and list(empty.columns) == BASIC_COLUMNS
    db.close_all()


def test_get_calendar_chunks_and_normalizes(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    frame = pd.DataFrame(
        {
            "cal_date": ["20240102", "20240102"],
            "pretrade_date": ["20231229", "20231229"],
            "is_open": [1, 1],
            "exchange": ["SSE", "SSE"],
        }
    )
    pro = FakePro(trade_cal=frame)
    install_pro(monkeypatch, pro)
    result = source.get_calendar("CN_A", "2020-01-01", "2035-12-31")
    assert len(pro.calls) >= 2  # 跨 10 年分段
    assert result["cal_date"].tolist() == ["2024-01-02"]  # 去重
    assert result["pretrade_date"].iloc[0] == "2023-12-29"
    assert list(result.columns) == CALENDAR_COLUMNS

    source._client = None
    install_pro(monkeypatch, FakePro(trade_cal=pd.DataFrame()))
    empty = source.get_calendar("CN_A", "2025-01-01", "2025-01-31")
    assert empty.empty and list(empty.columns) == CALENDAR_COLUMNS
    db.close_all()


@pytest.mark.parametrize(
    "method,interface,frame,columns,date_col",
    [
        ("get_daily", "daily", pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20250102"]}), DAILY_COLUMNS, "trade_date"),
        ("get_adj_factor", "adj_factor", pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20250102"]}), ADJ_COLUMNS, "trade_date"),
        ("get_daily_basic", "daily_basic", pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20250102"]}), MV_COLUMNS, "trade_date"),
    ],
)
def test_daily_interfaces_normalize_and_handle_empty(
    tmp_path, monkeypatch, method, interface, frame, columns, date_col
):
    db, config, repo, source = make_source(tmp_path)
    install_pro(monkeypatch, FakePro(**{interface: frame}))
    result = getattr(source, method)("CN_A", "2025-01-02")
    assert list(result.columns) == columns
    assert result[date_col].iloc[0] == "2025-01-02"

    source._client = None
    install_pro(monkeypatch, FakePro(**{interface: pd.DataFrame()}))
    empty = getattr(source, method)("CN_A", "2025-01-02")
    assert empty.empty and list(empty.columns) == columns
    db.close_all()


def test_connection_reports_token_success_and_failure(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    config = ConfigService(db)
    config.set_many({"fetch.meta_rpm": "600", "fetch.rpm": "600", "fetch.retry_max": "0"})
    repo = Repository(db)
    source = TushareSource(repo, config)
    result = source.test_connection()
    assert result["ok"] is False and result["steps"][0]["name"] == "token"

    repo.save_datasource("tushare", token="fake-token", enabled=True)
    frame = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20240102"], "close": [10.0]})
    install_pro(monkeypatch, FakePro(daily=frame))
    result = source.test_connection()
    assert result["ok"] is True and "7 行" not in result["steps"][0]["message"]
    assert result["steps"][0]["message"] == "000001.SZ 日线返回 1 行"

    source._client = None

    def boom(**_kw):
        raise RuntimeError("连接失败")

    install_pro(monkeypatch, FakePro(daily=boom))
    result = source.test_connection()
    assert result["ok"] is False and "连接失败" in result["steps"][0]["message"]
    db.close_all()


def test_pro_rejects_insecure_api_url_from_db(tmp_path):
    """读取侧防御深度（I-20）：绕过保存校验落库的明文 http 远程地址，
    _pro 必须 fail-closed 拒绝（不回退、不发请求）。"""
    db, config, repo, source = make_source(tmp_path)
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO app_config(key, value, updated_at) VALUES('datasource.tushare.api_url', 'http://evil.example.com', '2025-01-01T00:00:00') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
    with pytest.raises(FatalDataSourceError, match="api_url 配置不安全"):
        source._pro()


def test_interfaces_fail_closed_at_row_limit(tmp_path, monkeypatch):
    """单接口返回达到 6000 行上限即失败：tushare 截断不报错，静默缺数据比失败危险（I-25）。"""
    db, config, repo, source = make_source(tmp_path)
    row = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20250102"], "adj_factor": [1.0]})
    truncated = pd.concat([row] * 6000, ignore_index=True)

    install_pro(monkeypatch, FakePro(stock_basic=truncated))
    with pytest.raises(DataSourceError, match="6000"):
        source.get_stock_list("CN_A")

    source._client = None
    install_pro(monkeypatch, FakePro(daily=truncated))
    with pytest.raises(DataSourceError, match="6000"):
        source.get_daily("CN_A", "2025-01-02")

    source._client = None
    install_pro(monkeypatch, FakePro(adj_factor=truncated))
    with pytest.raises(DataSourceError, match="6000"):
        source.get_adj_factor("CN_A", "2025-01-02")

    source._client = None
    install_pro(monkeypatch, FakePro(daily_basic=truncated))
    with pytest.raises(DataSourceError, match="6000"):
        source.get_daily_basic("CN_A", "2025-01-02")
    db.close_all()


def test_call_retries_empty_result_then_succeeds(tmp_path, monkeypatch):
    """tushare 客户端对 HTTP ≥ 400 静默返回空表：空结果计入 retry_max 预算重试（瞬时 5xx）。"""
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.retry_max": "2"})
    silence_sleep(monkeypatch)
    attempts = {"n": 0}
    frame = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["20250102"]})

    def empty_once(**_kw):
        attempts["n"] += 1
        return frame if attempts["n"] > 1 else pd.DataFrame()

    result = source._call(empty_once, "daily", wait_on_limit=False)
    assert len(result) == 1
    assert attempts["n"] == 2
    db.close_all()


def test_call_returns_empty_after_exhausting_retries(tmp_path, monkeypatch):
    """空结果重试预算耗尽后原样返回空表（不抛错），语义由调用方判定。"""
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.retry_max": "1"})
    silence_sleep(monkeypatch)
    attempts = {"n": 0}

    def always_empty(**_kw):
        attempts["n"] += 1
        return pd.DataFrame()

    result = source._call(always_empty, "daily", wait_on_limit=False)
    assert isinstance(result, pd.DataFrame) and result.empty
    assert attempts["n"] == 2  # 首次 + 1 次重试
    db.close_all()


# ======================================================================
# ETF（场内基金）：名单、分流、按日触顶降级、逐标的分页
# ======================================================================
def _bar(ts_code, trade_date, **extra):
    row = {
        "ts_code": ts_code, "trade_date": trade_date, "open": 1.234, "high": 1.3, "low": 1.2,
        "close": 1.25, "pre_close": 1.24, "vol": 1000.0, "amount": 1234.0,
    }
    row.update(extra)
    return row


def _seed(repo, rows):
    """rows: (symbol, asset_type, list_date)。测试夹具直写 instrument（生产路径走 staging）。"""
    repo.upsert_instrument(
        "CN_A",
        [
            {"symbol": symbol, "name": symbol, "asset_type": asset_type,
             "exchange": "SSE", "currency": "CNY", "list_date": list_date}
            for symbol, asset_type, list_date in rows
        ],
        source="test",
    )


def _fund_basic_frame():
    return pd.DataFrame(
        {
            "ts_code": ["513100.SH", "510880.SH", "161725.SZ", "110020.SH", "511990.SH"],
            "name": [
                "纳指ETF", "红利ETF", "招商中证白酒指数(LOF)", "易方达沪深300ETF联接A", "华宝现金添益A",
            ],
            "fund_type": ["股票型", "股票型", "股票型", "股票型", "货币型"],
            "invest_type": [None, None, None, None, None],
            "benchmark": ["纳斯达克100指数收益率", "上证红利指数收益率\n×95%", None, None, None],
            "management": ["国泰基金", "华泰柏瑞基金", None, None, None],
            "custodian": [None, None, None, None, None],
            "found_date": ["20130405", "20061117", None, None, None],
            "list_date": ["20130515", "20070118", "20150527", "20240101", "20050328"],
            "delist_date": [None, None, None, None, None],
            "status": ["L"] * 5,
        }
    )


@pytest.mark.parametrize(
    "name,expected",
    [
        ("纳指ETF", True), ("红利ETF", True), ("纳斯达克100ETF", True), ("etf", True),
        ("易方达沪深300ETF联接A", False), ("招商中证白酒指数(LOF)", False),
        ("华宝现金添益A", False), ("", False), (None, False),
    ],
)
def test_is_etf_name(name, expected):
    assert ts_mod.is_etf_name(name) is expected


def test_fund_list_identifies_etf_by_name_and_builds_ext(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    pro = FakePro(fund_basic=_fund_basic_frame())
    install_pro(monkeypatch, pro)
    result = source.get_fund_list("CN_A")

    assert list(result.columns) == FUND_COLUMNS
    assert result["ts_code"].tolist() == ["513100.SH", "510880.SH"]
    assert result["symbol"].tolist() == ["513100", "510880"]
    assert result["asset_type"].tolist() == ["ETF", "ETF"]
    assert result["list_date"].tolist() == ["2013-05-15", "2007-01-18"]
    assert result["list_status"].tolist() == ["L", "L"]
    # 只调一次、只取场内存续（L）：低积分账号该类接口频次极低
    assert pro.calls == [("fund_basic", {"market": "E", "status": "L"})]

    ext = json.loads(result["ext_json"].iloc[0])
    assert ext == {
        "fund_type": "股票型", "benchmark": "纳斯达克100指数收益率",
        "management": "国泰基金", "found_date": "2013-04-05",
    }
    # 换行被压平（ext_json 必须是单行，才能经 staging CSV 往返不坏）
    assert "\n" in _fund_basic_frame()["benchmark"].iloc[1]
    assert "×95%" in json.loads(result["ext_json"].iloc[1])["benchmark"]
    assert "\n" not in result["ext_json"].iloc[1]
    db.close_all()


def test_fund_list_fails_closed_on_empty_and_row_limit(tmp_path, monkeypatch):
    """名单取空即失败：元数据是 upsert，空名单继续同步会让 ETF 名单静默冻结（I-25）。"""
    db, config, repo, source = make_source(tmp_path)
    install_pro(monkeypatch, FakePro(fund_basic=pd.DataFrame()))
    with pytest.raises(DataSourceError, match="fund_basic 返回空结果"):
        source.get_fund_list("CN_A")

    source._client = None
    only_lof = _fund_basic_frame().iloc[[2]]
    install_pro(monkeypatch, FakePro(fund_basic=only_lof))
    with pytest.raises(DataSourceError, match="未识别出任何 ETF"):
        source.get_fund_list("CN_A")

    source._client = None
    row = _fund_basic_frame().iloc[[0]]
    install_pro(monkeypatch, FakePro(fund_basic=pd.concat([row] * 15000, ignore_index=True)))
    with pytest.raises(DataSourceError, match="15000"):
        source.get_fund_list("CN_A")
    db.close_all()


def test_fund_basic_uses_meta_limiter(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"fetch.meta_rpm": "2"})
    assert source._limiter_for("fund_basic").limit == 2
    assert source._limiter_for("fund_daily").limit == 600
    assert source._limiter_for("fund_adj").limit == 600
    db.close_all()


def test_daily_and_adj_route_by_instrument_asset_type(tmp_path, monkeypatch):
    """路由只看 instrument.asset_type：股票走 daily/adj_factor，ETF 走 fund_daily/fund_adj。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("000001.SZ", "STOCK", "1991-04-03"), ("513100.SH", "ETF", "2013-05-15")])
    pro = FakePro(
        daily=pd.DataFrame([_bar("000001.SZ", "20250102", close=10.5)]),
        adj_factor=pd.DataFrame([{"ts_code": "000001.SZ", "trade_date": "20250102", "adj_factor": 1.0}]),
        fund_daily=pd.DataFrame([_bar("513100.SH", "20250102")]),
        fund_adj=pd.DataFrame([{"ts_code": "513100.SH", "trade_date": "20250102", "adj_factor": 1.0}]),
    )
    install_pro(monkeypatch, pro)

    both = source.get_daily("CN_A", "2025-01-02", symbols=["000001.SZ", "513100.SH"])
    assert sorted(both["ts_code"]) == ["000001.SZ", "513100.SH"]
    assert list(both.columns) == DAILY_COLUMNS
    assert both["trade_date"].unique().tolist() == ["2025-01-02"]
    # ETF 价格不舍入
    assert both.loc[both["ts_code"] == "513100.SH", "close"].iloc[0] == 1.25

    both_adj = source.get_adj_factor("CN_A", "2025-01-02", symbols=["513100.SH", "000001.SZ"])
    assert sorted(both_adj["ts_code"]) == ["000001.SZ", "513100.SH"]
    assert list(both_adj.columns) == ADJ_COLUMNS

    assert [(name, kw) for name, kw in pro.calls] == [
        ("daily", {"trade_date": "20250102"}),
        ("fund_daily", {"trade_date": "20250102"}),
        ("adj_factor", {"trade_date": "20250102"}),
        ("fund_adj", {"trade_date": "20250102"}),
    ]
    db.close_all()


def test_routing_only_requests_interfaces_the_targets_need(tmp_path, monkeypatch):
    """纯股票白名单不请求基金接口（请求数与接入 ETF 之前相同）；纯 ETF 不请求股票接口。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("000001.SZ", "STOCK", None), ("513100.SH", "ETF", None)])
    pro = FakePro(
        daily=pd.DataFrame([_bar("000001.SZ", "20250102")]),
        adj_factor=pd.DataFrame([{"ts_code": "000001.SZ", "trade_date": "20250102", "adj_factor": 1.0}]),
        fund_daily=pd.DataFrame([_bar("513100.SH", "20250102")]),
        fund_adj=pd.DataFrame([{"ts_code": "513100.SH", "trade_date": "20250102", "adj_factor": 1.0}]),
    )
    install_pro(monkeypatch, pro)

    stocks = source.get_daily("CN_A", "2025-01-02", symbols=["000001.SZ"])
    assert stocks["ts_code"].tolist() == ["000001.SZ"]
    source.get_adj_factor("CN_A", "2025-01-02", symbols=["000001.SZ"])
    assert [name for name, _kw in pro.calls] == ["daily", "adj_factor"]

    pro.calls.clear()
    etfs = source.get_daily("CN_A", "2025-01-02", symbols=["513100.SH"])
    assert etfs["ts_code"].tolist() == ["513100.SH"]
    source.get_adj_factor("CN_A", "2025-01-02", symbols=["513100.SH"])
    assert [name for name, _kw in pro.calls] == ["fund_daily", "fund_adj"]

    # 代码前缀不是路由依据：名字像 ETF 的代码若在元数据里是股票，仍走股票接口
    _seed(repo, [("159915.SZ", "STOCK", None)])
    pro.calls.clear()
    source.get_daily("CN_A", "2025-01-02", symbols=["159915.SZ"])
    assert [name for name, _kw in pro.calls] == ["daily"]
    db.close_all()


def test_unknown_symbols_fall_back_to_stock_interface(tmp_path, monkeypatch):
    """不在 instrument 的标的按未知处理：只请求股票接口，命中与否由 fetcher 的映射过滤决定。"""
    db, config, repo, source = make_source(tmp_path)
    pro = FakePro(daily=pd.DataFrame([_bar("000001.SZ", "20250102")]))
    install_pro(monkeypatch, pro)
    result = source.get_daily("CN_A", "2025-01-02", symbols=["999999.SZ"])
    assert result["ts_code"].tolist() == ["000001.SZ"]
    assert [name for name, _kw in pro.calls] == ["daily"]
    db.close_all()


def test_empty_requested_interface_fails_the_day(tmp_path, monkeypatch):
    """指定了标的时：被请求的任一接口返回空表即失败（I-26）。

    daily 与 fund_daily 发布时间可能不同，只入库先到的一类会让后到的那类标的当天永久缺口。
    """
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("000001.SZ", "STOCK", None), ("513100.SH", "ETF", None)])
    # 股票接口有数据、基金接口为空：行情先到的股票不能单独入库
    pro = FakePro(
        daily=pd.DataFrame([_bar("000001.SZ", "20250102")]),
        adj_factor=pd.DataFrame([{"ts_code": "000001.SZ", "trade_date": "20250102", "adj_factor": 1.0}]),
    )
    install_pro(monkeypatch, pro)
    with pytest.raises(DataSourceError, match="fund_daily"):
        source.get_daily("CN_A", "2025-01-02", symbols=["000001.SZ", "513100.SH"])

    with pytest.raises(DataSourceError, match="fund_adj"):
        source.get_adj_factor("CN_A", "2025-01-02", symbols=["000001.SZ", "513100.SH"])

    # 纯股票、股票接口为空：同样失败（修复前返回空表，由 fetcher 判当日失败）
    source._client = None
    install_pro(monkeypatch, FakePro())
    with pytest.raises(DataSourceError, match="adj_factor"):
        source.get_adj_factor("CN_A", "2025-01-02", symbols=["000001.SZ"])

    # 未指定标的的旧调用保持原语义：空表原样返回，由调用方判定
    legacy = source.get_adj_factor("CN_A", "2025-01-02")
    assert legacy.empty and list(legacy.columns) == ADJ_COLUMNS
    db.close_all()


def test_unlisted_etf_is_not_requested_before_listing(tmp_path, monkeypatch):
    """ETF 上市前的交易日不请求基金接口：「被请求的接口」只含当日已上市的目标。

    基金接口在第一只场内基金上市之前对任何日期都是空表；若仍把它算作被请求，
    _require_all 会让上市前的每个交易日整日失败。
    """
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("000001.SZ", "STOCK", "1991-04-03"), ("510050.SH", "ETF", "2005-02-23")])
    pro = FakePro(
        daily=pd.DataFrame([_bar("000001.SZ", "20040105")]),
        adj_factor=pd.DataFrame([{"ts_code": "000001.SZ", "trade_date": "20040105", "adj_factor": 1.0}]),
    )
    install_pro(monkeypatch, pro)
    both = ["000001.SZ", "510050.SH"]

    # 上市前：只请求股票接口，照常返回（修复前抛「fund_daily 返回空结果」）
    rows = source.get_daily("CN_A", "2004-01-05", symbols=both)
    assert rows["ts_code"].tolist() == ["000001.SZ"]
    assert source.get_adj_factor("CN_A", "2004-01-05", symbols=both)["ts_code"].tolist() == ["000001.SZ"]
    assert [name for name, _kw in pro.calls] == ["daily", "adj_factor"]

    # 上市当日（含）起：基金接口进入被请求范围，空表即失败（I-26c 不变）
    pro.calls.clear()
    with pytest.raises(DataSourceError, match="fund_daily"):
        source.get_daily("CN_A", "2005-02-23", symbols=both)
    assert [name for name, _kw in pro.calls] == ["daily", "fund_daily"]

    # 目标只有尚未上市的 ETF：没有被请求的接口，取股票全市场作探针（空表原样返回）
    pro.calls.clear()
    probe = source.get_daily("CN_A", "2004-01-05", symbols=["510050.SH"])
    assert len(probe) == 1 and [name for name, _kw in pro.calls] == ["daily"]
    assert source.get_adj_factor("CN_A", "2004-01-05", symbols=["510050.SH"]).empty
    assert [name for name, _kw in pro.calls] == ["daily"], "没有任何被请求接口时不发因子请求"

    # 上市日未知的 ETF 保持原逻辑：照常请求基金接口
    _seed(repo, [("159999.SZ", "ETF", None)])
    with pytest.raises(DataSourceError, match="fund_daily"):
        source.get_daily("CN_A", "2004-01-05", symbols=["159999.SZ"])
    db.close_all()


def test_first_backfill_survives_etfs_listed_later(tmp_path, monkeypatch):
    """全新库先导入 ETF、再回填股票：ETF 上市前的交易日必须照常成功（端到端回归）。

    修复前：基金接口在上市前恒为空 → 每个交易日整日失败 → 连续 3 天同因失败触发断路器，
    首次回填任务直接终止，且报错指向「源不覆盖的标的」。
    """
    db, config, repo, source = make_source(tmp_path)
    config.set_many({"data.start_date": "2004-12-29"})
    _seed(repo, [("000001.SZ", "STOCK", "1991-04-03"), ("510050.SH", "ETF", "2005-02-23")])
    # 自然日日历：2004-12-29 起的每个工作日开市，到 2005-02-24 止；之后全部休市到今天
    opened = []
    day, last = date(2004, 12, 1), date.today() + timedelta(days=1)
    calendar_rows = []
    while day <= last:
        is_open = date(2004, 12, 29) <= day <= date(2005, 2, 24) and day.weekday() < 5
        if is_open:
            opened.append(day.isoformat())
        calendar_rows.append(("CN_A", day.isoformat(), 1 if is_open else 0, None))
        day += timedelta(days=1)
    with db.tx() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO trade_calendar(market, cal_date, is_open, pretrade_date) VALUES(?,?,?,?)",
            calendar_rows,
        )

    def frame(api):
        def _fn(**kwargs):
            stamp = kwargs["trade_date"]
            if api.startswith("fund_") and stamp < "20050223":
                return pd.DataFrame()  # 场内基金尚未上市：基金接口恒为空表
            code = "510050.SH" if api.startswith("fund_") else "000001.SZ"
            row = (
                {"ts_code": code, "trade_date": stamp, "adj_factor": 1.0}
                if api.endswith("adj") or api == "adj_factor"
                else _bar(code, stamp)
            )
            return pd.DataFrame([row])

        return _fn

    pro = FakePro(**{api: frame(api) for api in ("daily", "adj_factor", "fund_daily", "fund_adj")})
    install_pro(monkeypatch, pro)
    audit = AuditService(db)
    whitelist = WhitelistService(db, repo, config, audit)
    for code in ("000001.SZ", "510050.SH"):
        repo.upsert_member("CN_A", code, reason="测试")
    fetcher = Fetcher(db, repo, config, source, whitelist, StagingStore(tmp_path, db, repo))

    result = fetcher.run(FakeContext("t-first-backfill"), {"market": "CN_A", "mode": "incremental"})
    assert (result["dates_done"], result["dates_failed"]) == (len(opened), 0)
    assert repo.sync_state_watermark("CN_A") == "2005-02-24"
    # 股票全程有行情；ETF 只从上市日起有，基金接口也只从上市日起被请求
    listed_days = [day for day in opened if day >= "2005-02-23"]
    assert [row["trade_date"] for row in repo.daily_query("CN_A", "510050.SH", "2004-01-01", "2005-12-31")] == listed_days
    assert len(repo.daily_query("CN_A", "000001.SZ", "2004-01-01", "2005-12-31")) == len(opened)
    calls = Counter(name for name, _kw in pro.calls)
    assert calls["fund_daily"] == calls["fund_adj"] == len(listed_days)
    assert calls["daily"] == len(opened)
    db.close_all()


def _wide_frame(count, value=None):
    row = {"ts_code": "513100.SH", "trade_date": "20250102", "adj_factor": 1.0}
    if value is not None:
        row.update(value)
    return pd.concat([pd.DataFrame([row])] * count, ignore_index=True)


def test_fund_adj_by_date_falls_back_to_targeted_multi_code(tmp_path, monkeypatch):
    """fund_adj 按日触顶（2,600 行）：不报错，改为按目标标的定向请求（ts_code 支持多只，50 只/次）。"""
    db, config, repo, source = make_source(tmp_path)
    etfs = [f"51{index:04d}.SH" for index in range(55)]
    _seed(repo, [(code, "ETF", None) for code in etfs])

    def fund_adj(**kw):
        if "ts_code" not in kw:
            return _wide_frame(ts_mod.ROW_LIMITS["fund_adj"])
        return pd.DataFrame(
            [{"ts_code": code, "trade_date": "20250102", "adj_factor": 1.0} for code in kw["ts_code"].split(",")]
        )

    pro = FakePro(fund_adj=fund_adj)
    install_pro(monkeypatch, pro)
    result = source.get_adj_factor("CN_A", "2025-01-02", symbols=etfs)

    assert len(result) == 55 and set(result["ts_code"]) == set(etfs)
    assert [(name, kw) for name, kw in pro.calls] == [
        ("fund_adj", {"trade_date": "20250102"}),
        ("fund_adj", {"ts_code": ",".join(etfs[:50]), "trade_date": "20250102"}),
        ("fund_adj", {"ts_code": ",".join(etfs[50:]), "trade_date": "20250102"}),
    ]
    db.close_all()


def test_fund_daily_by_date_falls_back_to_per_code(tmp_path, monkeypatch):
    """fund_daily 按日触顶（5,000 行）：ts_code 不支持多代码，只能逐标的定向请求。"""
    db, config, repo, source = make_source(tmp_path)
    etfs = ["513100.SH", "510880.SH", "159915.SZ"]
    _seed(repo, [(code, "ETF", None) for code in etfs])

    def fund_daily(**kw):
        if "ts_code" not in kw:
            return _wide_frame(ts_mod.ROW_LIMITS["fund_daily"])
        return pd.DataFrame([_bar(kw["ts_code"], "20250102")])

    pro = FakePro(fund_daily=fund_daily)
    install_pro(monkeypatch, pro)
    result = source.get_daily("CN_A", "2025-01-02", symbols=etfs)

    assert sorted(result["ts_code"]) == sorted(etfs)
    assert [(name, kw) for name, kw in pro.calls] == [
        ("fund_daily", {"trade_date": "20250102"}),
        ("fund_daily", {"ts_code": "159915.SZ", "trade_date": "20250102"}),
        ("fund_daily", {"ts_code": "510880.SH", "trade_date": "20250102"}),
        ("fund_daily", {"ts_code": "513100.SH", "trade_date": "20250102"}),
    ]
    db.close_all()


def test_fund_by_date_below_limit_makes_single_request(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", None)])
    # 差一行到上限：不触发降级
    pro = FakePro(fund_adj=_wide_frame(ts_mod.ROW_LIMITS["fund_adj"] - 1))
    install_pro(monkeypatch, pro)
    assert len(source.get_adj_factor("CN_A", "2025-01-02", symbols=["513100.SH"])) == ts_mod.ROW_LIMITS["fund_adj"] - 1
    assert [name for name, _kw in pro.calls] == ["fund_adj"]
    db.close_all()


def test_fund_targeted_request_at_row_limit_fails(tmp_path, monkeypatch):
    """定向请求只返回目标标的的行，不该触顶；触顶说明接口语义变了，按截断失败。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", None)])
    pro = FakePro(fund_adj=_wide_frame(ts_mod.ROW_LIMITS["fund_adj"]))
    install_pro(monkeypatch, pro)
    with pytest.raises(DataSourceError, match="2600"):
        source.get_adj_factor("CN_A", "2025-01-02", symbols=["513100.SH"])
    db.close_all()


def _yearly_bars(**kw):
    """每个自然年一行（1 月 2 日），落在请求区间内才有。"""
    code, start, end = kw["ts_code"], kw["start_date"], kw["end_date"]
    return pd.DataFrame(
        [_bar(code, f"{year}0102") for year in range(1990, 2030) if start <= f"{year}0102" <= end],
        columns=DAILY_COLUMNS,
    )


WINDOW_END = "2026-12-25"


def test_window_history_pages_per_symbol_and_narrows_by_list_date(tmp_path, monkeypatch):
    """逐标的取历史：起点收窄到各自上市日、按自然年 8 年分页；窗口内未上市的不发请求。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(
        repo,
        [
            ("513100.SH", "ETF", "2013-05-15"),
            ("159915.SZ", "ETF", "2011-12-09"),
            ("588000.SH", "ETF", "2020-11-16"),
            ("NOLIST.SH", "ETF", None),
            ("FUTURE.SH", "ETF", "2027-01-05"),
        ],
    )
    pro = FakePro(fund_daily=_yearly_bars)
    install_pro(monkeypatch, pro)
    result = source.get_daily_window(
        "CN_A", ["513100.SH", "159915.SZ", "588000.SH", "NOLIST.SH", "FUTURE.SH"], "2003-12-01", WINDOW_END,
    )

    assert list(result.columns) == DAILY_COLUMNS
    assert result["trade_date"].str.len().eq(10).all()  # 已归一为 ISO 日期
    assert result["ts_code"].nunique() == 4
    assert result.attrs["failed_symbols"] == []
    assert "FUTURE.SH" not in set(result["ts_code"])
    # 每个标的的首行都在自己的起点（上市日或窗口起点）之后
    first = result.groupby("ts_code")["trade_date"].min().to_dict()
    assert first == {
        "159915.SZ": "2012-01-02", "513100.SH": "2014-01-02",
        "588000.SH": "2021-01-02", "NOLIST.SH": "2004-01-02",
    }

    calls = [kw for name, kw in pro.calls if name == "fund_daily"]
    assert calls == [
        {"ts_code": "159915.SZ", "start_date": "20111209", "end_date": "20181231"},
        {"ts_code": "159915.SZ", "start_date": "20190101", "end_date": "20261225"},
        {"ts_code": "513100.SH", "start_date": "20130515", "end_date": "20201231"},
        {"ts_code": "513100.SH", "start_date": "20210101", "end_date": "20261225"},
        {"ts_code": "588000.SH", "start_date": "20201116", "end_date": "20261225"},
        {"ts_code": "NOLIST.SH", "start_date": "20031201", "end_date": "20101231"},
        {"ts_code": "NOLIST.SH", "start_date": "20110101", "end_date": "20181231"},
        {"ts_code": "NOLIST.SH", "start_date": "20190101", "end_date": "20261225"},
    ]
    # 每个标的的行数 = 上市（或起点）之后的年份数
    counts = result.groupby("ts_code").size().to_dict()
    assert counts == {"159915.SZ": 15, "513100.SH": 13, "588000.SH": 6, "NOLIST.SH": 23}
    assert result["trade_date"].iloc[0].startswith("20") and len(result["trade_date"].iloc[0]) == 10
    db.close_all()


def test_adj_window_uses_fund_adj_and_same_paging(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", "2013-05-15")])

    def fund_adj(**kw):
        bars = _yearly_bars(**kw)
        bars["adj_factor"] = 1.0
        return bars[["ts_code", "trade_date", "adj_factor"]]

    pro = FakePro(fund_adj=fund_adj)
    install_pro(monkeypatch, pro)
    result = source.get_adj_window("CN_A", ["513100.SH"], "2003-12-01", WINDOW_END)
    assert list(result.columns) == ADJ_COLUMNS
    assert len(result) == 13
    assert [kw for name, kw in pro.calls if name == "fund_adj"] == [
        {"ts_code": "513100.SH", "start_date": "20130515", "end_date": "20201231"},
        {"ts_code": "513100.SH", "start_date": "20210101", "end_date": "20261225"},
    ]
    db.close_all()


def test_window_history_reports_failed_symbol_without_partial_rows(tmp_path, monkeypatch):
    """任一页失败即该标的整体失败：不返回半截历史（半截历史入库后缺口会永久化）。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", "2013-05-15"), ("588000.SH", "ETF", "2020-11-16")])

    def fund_daily(**kw):
        if kw["ts_code"] == "588000.SH":
            raise RuntimeError("网络抖动")
        return _yearly_bars(**kw)

    pro = FakePro(fund_daily=fund_daily)
    install_pro(monkeypatch, pro)
    result = source.get_daily_window("CN_A", ["513100.SH", "588000.SH"], "2003-12-01", WINDOW_END)
    assert set(result["ts_code"]) == {"513100.SH"}
    assert result.attrs["failed_symbols"] == [
        {"symbol": "588000.SH", "error": "DataSourceError: tushare 请求失败（已重试 0 次）：网络抖动"}
    ]

    # 第二页失败：第一页的行也不能返回
    source._client = None

    def second_page_fails(**kw):
        if kw["ts_code"] == "513100.SH" and kw["start_date"].startswith("2021"):
            raise RuntimeError("第二页超时")
        return _yearly_bars(**kw)

    pro = FakePro(fund_daily=second_page_fails)
    install_pro(monkeypatch, pro)
    result = source.get_daily_window("CN_A", ["513100.SH"], "2003-12-01", WINDOW_END)
    assert result.empty
    assert list(result.columns) == DAILY_COLUMNS
    assert [f["symbol"] for f in result.attrs["failed_symbols"]] == ["513100.SH"]
    assert "第二页超时" in result.attrs["failed_symbols"][0]["error"]
    db.close_all()


def test_window_history_fails_closed_on_empty_page_and_truncation(tmp_path, monkeypatch):
    """已上市标的的某一页为空按失败处理；页内触顶按截断失败。"""
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", "2013-05-15"), ("159915.SZ", "ETF", "2011-12-09")])

    def fund_daily(**kw):
        if kw["ts_code"] == "513100.SH":
            return pd.DataFrame()
        return _wide_frame(ts_mod.ROW_LIMITS["fund_daily"], {"ts_code": kw["ts_code"], "open": 1.0})

    pro = FakePro(fund_daily=fund_daily)
    install_pro(monkeypatch, pro)
    result = source.get_daily_window("CN_A", ["513100.SH", "159915.SZ"], "2003-12-01", WINDOW_END)
    assert result.empty
    errors = {f["symbol"]: f["error"] for f in result.attrs["failed_symbols"]}
    assert "513100.SH" in errors and "返回空结果" in errors["513100.SH"]
    assert "159915.SZ" in errors and "5000" in errors["159915.SZ"]
    db.close_all()


def test_window_history_propagates_fatal(tmp_path, monkeypatch):
    db, config, repo, source = make_source(tmp_path)
    _seed(repo, [("513100.SH", "ETF", "2013-05-15")])

    def denied(**_kw):
        raise FatalDataSourceError("tushare 接口不可用：没有接口(fund_daily)访问权限")

    install_pro(monkeypatch, FakePro(fund_daily=denied))
    with pytest.raises(FatalDataSourceError, match="接口不可用"):
        source.get_daily_window("CN_A", ["513100.SH"], "2003-12-01", WINDOW_END)
    db.close_all()


def test_window_methods_reject_non_cn_a(tmp_path):
    db, config, repo, source = make_source(tmp_path)
    with pytest.raises(DataSourceError, match="仅支持 A 股"):
        source.get_daily_window("HK", ["00700.HK"], "2020-01-01", WINDOW_END)
    with pytest.raises(DataSourceError, match="仅支持 A 股"):
        source.get_adj_window("HK", ["00700.HK"], "2020-01-01", WINDOW_END)
    with pytest.raises(DataSourceError, match="仅支持 A 股"):
        source.get_fund_list("HK")
    db.close_all()
