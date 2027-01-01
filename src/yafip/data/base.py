"""数据源抽象与统一 Schema。

所有适配器返回统一列名、ISO 日期（YYYY-MM-DD）的 DataFrame。
单位：price 元、vol 手、amount 千元、total_mv 万元。
"""
from __future__ import annotations

import math
from abc import ABC, abstractmethod
from typing import Any

import pandas as pd

BASIC_COLUMNS = [
    "ts_code", "symbol", "name", "area", "industry", "market",
    "list_date", "delist_date", "list_status", "is_north",
]
CALENDAR_COLUMNS = ["exchange", "cal_date", "is_open", "pretrade_date"]
DAILY_COLUMNS = [
    "ts_code", "trade_date", "open", "high", "low", "close",
    "pre_close", "vol", "amount",
]
ADJ_COLUMNS = ["ts_code", "trade_date", "adj_factor"]
MV_COLUMNS = ["ts_code", "trade_date", "total_mv"]
# 场内 ETF 名单列契约（get_fund_list）：在 BASIC_COLUMNS 之上多两列——
# asset_type 恒为 "ETF"（源的正向名单，元数据同步不再靠代码前缀推断）；
# ext_json 为 JSON 字符串，存基金特有字段（None 表示没有）。
FUND_COLUMNS = [
    "ts_code", "symbol", "name", "list_date", "delist_date", "list_status",
    "asset_type", "ext_json",
]
ETF_ASSET_TYPE = "ETF"

# §4.2 预留：港美股复权本期只留逻辑，不实现具体数据源折算。
# 未来由 executor 的 normalize_adj() 钩子决定 adj_type，无因子市场写 NONE / 1.0。
ADJ_TYPES = ("FACTOR", "SPLIT", "NONE")


class DataSourceError(Exception):
    code = "1002"
    http_status = 502


class FatalDataSourceError(DataSourceError):
    code = "1003"
    http_status = 400


class TokenInvalid(FatalDataSourceError):
    pass


# api_url 白名单（I-20）：保存侧与读取侧（tushare._pro 的防御深度）共用同一规则。
# token 会随请求发送到该地址——明文 http 到任意远程主机会导致 token 被重定向窃取。
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def api_url_violation(url: str | None) -> str | None:
    """校验 api_url（纯函数）：返回违规原因，None = 通过。"""
    from urllib.parse import urlsplit

    text = str(url or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text if "://" in text else "https://" + text)
    except ValueError:
        return "api_url 不是合法 URL"
    scheme = (parts.scheme or "https").lower()
    hostname = (parts.hostname or "").lower()
    if not hostname:
        return "api_url 缺少主机名"
    if scheme == "https":
        return None  # 官方 / 自定义 https 网关均可（token 走 TLS）
    if scheme == "http" and hostname in _LOCAL_HOSTS:
        return None  # 本机调试网关
    return "api_url 仅允许 https（或本机 http://127.0.0.1 调试地址），防止 token 被明文发送到远程主机"


def normalize_date(value: Any) -> str | None:
    """tushare 的 20250103 / Timestamp / '2025-01-03' 统一为 ISO。"""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat"}:
        return None
    if len(text) >= 8 and text[:8].isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text[:10]


def to_tushare_date(value: str) -> str:
    return str(value).replace("-", "")[:8]


def empty_frame(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame({column: pd.Series(dtype="object") for column in columns})


def ensure_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    if df is None:
        return empty_frame(columns)
    if df.empty:
        return empty_frame(columns)
    for column in columns:
        if column not in df.columns:
            df[column] = None
    return df[columns]


class DataSource(ABC):
    name: str = "base"
    # 单次 get_calendar 最多覆盖多少年；None 表示该源可一次取全窗。
    # tushare 的 trade_cal 单次最多 6000 行，需按 10 年分段；
    # fetcher 据此在每段成功后立即落库，避免限频时整窗进度丢失。
    calendar_chunk_years: int | None = None
    # 日历是否覆盖全部自然日（含休市日）。True → 缺失按“无行”判定；
    # False → 只按相邻开市日的大间隔判洞（周末/节假日属正常形态）。
    calendar_dense: bool = False
    # 抓取单元形态：
    # - "date"：源支持按交易日取全市场（tushare daily），fetcher 逐日调 get_daily；
    # - "symbol"：源只能按标的取历史（akshare/Sina），逐日调用会退化为
    #   「窗口天数 × 标的数」次全历史下载——fetcher 改走 get_daily_window，
    #   按标的批量取一次再按日切分（入库/复用/水位语义不变）。
    fetch_unit: str = "date"

    @abstractmethod
    def get_stock_list(self, market: str) -> pd.DataFrame: ...

    @abstractmethod
    def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame: ...

    @abstractmethod
    def get_daily(
        self,
        market: str,
        trade_date: str,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame: ...

    @abstractmethod
    def get_adj_factor(
        self,
        market: str,
        trade_date: str,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame: ...

    @abstractmethod
    def get_daily_basic(self, market: str, trade_date: str) -> pd.DataFrame: ...

    @abstractmethod
    def test_connection(self) -> dict: ...

    def get_fund_list(self, market: str) -> pd.DataFrame | None:
        """场内 ETF 名单（列契约 FUND_COLUMNS）；None = 该源不提供，元数据同步只同步股票。"""
        return None

    def get_daily_window(
        self,
        market: str,
        symbols: list[str],
        start: str,
        end: str,
    ) -> pd.DataFrame:
        """按窗口取数：返回 [start, end] 内全部标的的日线（ts_code 契约同 get_daily）。

        仅 fetch_unit="symbol" 的源需要实现；单标的失败经
        `df.attrs["failed_symbols"]` 透传（与 get_daily 一致，fetcher 汇总进任务结果）。
        """
        raise NotImplementedError(f"{self.name} 不支持按窗口取数（fetch_unit != symbol）")

    def get_adj_window(
        self,
        market: str,
        symbols: list[str],
        start: str,
        end: str,
    ) -> pd.DataFrame:
        """按窗口取复权因子（ts_code 契约同 get_adj_factor），与 get_daily_window 配套。

        供「按标的取历史再按日切分」的路径使用：行情走窗口时因子也必须走窗口，
        否则每个交易日都要回落到一次全市场按日请求。失败标的透传方式同上。
        """
        raise NotImplementedError(f"{self.name} 不支持按窗口取复权因子")
