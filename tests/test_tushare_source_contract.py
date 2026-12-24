"""tushare 适配器契约测试：用可控 FakePro 覆盖接口/限频/重试，不连真实 API。"""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from conftest import make_db
from yafip.config import ConfigService
from yafip.data.base import (
    ADJ_COLUMNS,
    BASIC_COLUMNS,
    CALENDAR_COLUMNS,
    DAILY_COLUMNS,
    DataSourceError,
    FatalDataSourceError,
    MV_COLUMNS,
    TokenInvalid,
)
from yafip.data.repository import Repository
from yafip.data import rate_limit as rl_mod
from yafip.data import tushare_source as ts_mod
from yafip.data.rate_limit import RateLimiter
from yafip.data.tushare_source import TushareSource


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
