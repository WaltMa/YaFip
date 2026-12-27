"""tushare pro 适配器（本期主力数据源）。

- 令牌桶限速（fetch.rpm 次/分钟；元数据类接口用 fetch.meta_rpm）
- 指数退避重试（fetch.retry_max）
- token / 积分 / 权限类错误立即 Fatal，不静默降级
- ETF：名单取自 fund_basic（名称识别的正向名单），行情/因子按 instrument.asset_type
  分流到 fund_daily / fund_adj；两个接口的调用形态与行数上限均为实测，见 ROW_LIMITS
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, timedelta
from typing import Any, Callable

import pandas as pd

from yafip.config import ConfigService
from yafip.data import calendar
from yafip.data.base import (
    ADJ_COLUMNS,
    BASIC_COLUMNS,
    CALENDAR_COLUMNS,
    DAILY_COLUMNS,
    ETF_ASSET_TYPE,
    FUND_COLUMNS,
    MV_COLUMNS,
    DataSource,
    DataSourceError,
    FatalDataSourceError,
    TokenInvalid,
    api_url_violation,
    ensure_columns,
    normalize_date,
    to_tushare_date,
)
from yafip.data.rate_limit import RateLimiter
from yafip.data.repository import Repository

FATAL_HINTS = (
    "token",
    "权限",
    "积分",
    "没有访问",
    "无权",
    "不存在",
    "invalid",
    "permission",
    "not found",
)

RATE_LIMIT_RE = re.compile(r"频率超限\((\d+)次/(?:(\d+))?(秒|分钟|小时)\)")
# 元数据类接口：低积分账号常被限到极低频次，单独用 fetch.meta_rpm（默认 1 次/分钟）
META_INTERFACES = {"trade_cal", "stock_basic", "fund_basic"}
RATE_LIMIT_WAIT_MAX = 180.0
# tushare 库默认地址是明文 http（token 随请求体发送）；必须无条件显式覆盖为 https
DEFAULT_API_URL = "https://api.tushare.pro/dataapi"
# 单接口单次返回行数上限（tushare 服务端截断不报错）：达到即判失败，防静默缺数据。
# trade_cal 已按 10 年分段（约 3652 行）不会触达，不检查。
TUSHARE_ROW_LIMIT = 6000
# 各接口的单次行数上限，未列出的按 TUSHARE_ROW_LIMIT。
# 股票四个接口取官方文档值；基金三个接口取本账号实测值（官方文档写 fund_adj 2,000 行，
# 实测 2,600；fund_basic 用 market='O' 实测恰好 15,000 行；fund_daily 按标的全历史恰好 5,000 行）。
ROW_LIMITS = {
    "stock_basic": 6000,
    "daily": 6000,
    "adj_factor": 6000,
    "daily_basic": 6000,
    "fund_basic": 15000,
    "fund_daily": 5000,
    "fund_adj": 2600,
}
STOCK_INTERFACES = {"stock_basic", "daily", "adj_factor", "daily_basic"}
# 基金接口里 ts_code 支持逗号分隔多只代码的接口。
# fund_daily 不支持：多代码（无论配单日还是区间）不报错、只静默返回空表，只能逐标的请求。
FUND_MULTI_CODE_INTERFACES = {"fund_adj"}
# 按标的定向请求时每次携带的代码数（实测 60 只可用，留余量）
FUND_CODE_BATCH = 50
# 按标的取历史的分页跨度（自然年）：8 年约 1,950 行，低于 fund_adj 的 2,600 行上限
FUND_PAGE_YEARS = 8

logger = logging.getLogger("yafip")


def is_etf_name(name: Any) -> bool:
    """fund_basic 没有 ETF 标记字段（type 只有 股票型/混合型/债券型/其他型/货币型）。

    以名称识别：含 "ETF" 且不是「ETF联接」。与 ETF 代码段交叉核对过，零误判。
    """
    text = str(name or "").upper()
    return "ETF" in text and "联接" not in text


def _reject_truncation(df: pd.DataFrame | None, interface: str) -> None:
    """返回行数达到单次上限即抛错：tushare 截断不报错，静默缺数据比失败更危险。"""
    limit = ROW_LIMITS.get(interface, TUSHARE_ROW_LIMIT)
    if df is not None and len(df) >= limit:
        hint = ""
        if interface in STOCK_INTERFACES:
            hint = "；若 A 股上市数确已达到 6000，需改造为按代码段分批抓取后再放开"
        raise DataSourceError(
            f"tushare 接口 {interface} 返回 {len(df)} 行，达到单次 {limit} 行上限，"
            f"疑似被截断——任务失败以防静默缺数据（I-25）{hint}"
        )


def _clean_text(value: Any) -> str | None:
    """源侧文本字段的空值（None/NaN）归一为 None，并压掉多余空白与换行。"""
    if value is None or value is pd.NA:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = " ".join(str(value).split())
    return text or None


def _fund_ext(row: dict) -> str | None:
    """基金特有字段 → instrument.ext_json（单行 JSON，中文明文）；没有可用字段时为 None。"""
    fields = {
        "fund_type": _clean_text(row.get("fund_type")),
        "invest_type": _clean_text(row.get("invest_type")),
        "benchmark": _clean_text(row.get("benchmark")),
        "management": _clean_text(row.get("management")),
        "custodian": _clean_text(row.get("custodian")),
        "found_date": normalize_date(row.get("found_date")),
    }
    fields = {key: value for key, value in fields.items() if value}
    return json.dumps(fields, ensure_ascii=False, sort_keys=True) if fields else None


class TushareSource(DataSource):
    name = "tushare"
    calendar_chunk_years = 10  # trade_cal 单次最多 6000 行，按 10 年分段
    calendar_dense = True  # trade_cal 返回全部自然日（含 is_open=0 的休市日）

    def __init__(self, repo: Repository, config: ConfigService):
        self.repo = repo
        self.config = config
        self._client: Any = None
        self._token: str | None = None
        self._api_url: str | None = None
        self._limiters: dict[str, RateLimiter] = {}
        # 服务端限频错误解析出的真实限额：本进程内保持该值，
        # 避免 _limiter_for 每次循环顶部又用配置值覆盖回去
        self._server_rates: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    # -- 客户端 -------------------------------------------------------------
    def _pro(self, *, check_enabled: bool = True):
        row = self.repo.get_datasource("tushare") or {}
        if check_enabled and not bool(row.get("enabled", 1)):
            raise DataSourceError("tushare 数据源已停用，请在「数据源配置」页启用")
        token = str(row.get("token") or "").strip()
        api_url = str(row.get("api_url") or "").strip()
        if not token:
            raise TokenInvalid("未配置 tushare token，请在「数据源配置」页录入")
        # 读取侧防御深度（I-20）：绕过保存校验落库的脏值（直改库/历史遗留）
        # 不得让 token 明文发往远程 http。fail-closed，不回退明文。
        violation = api_url_violation(api_url)
        if violation is not None:
            raise FatalDataSourceError(f"tushare api_url 配置不安全（请在「数据源配置」页修正）：{violation}")
        with self._lock:
            if self._client is None or token != self._token or api_url != self._api_url:
                import tushare as ts

                timeout = self.config.get_int("fetch.timeout_sec", 15)
                try:
                    client = ts.pro_api(token, timeout=timeout)
                except TypeError:
                    client = ts.pro_api(token)
                # tushare 官方客户端未暴露 server 参数，且默认地址是明文 http；
                # 无论是否配置自定义网关都必须显式设置，失败即 fail-closed。
                target_url = (api_url or DEFAULT_API_URL).rstrip("/")
                # 兼容历史脏配置（保存时未带 scheme）：requests 需要完整 URL
                if "://" not in target_url:
                    target_url = "https://" + target_url
                try:
                    client._DataApi__http_url = target_url
                except Exception as exc:  # noqa: BLE001 - 内部结构变更不得静默回退明文地址
                    raise FatalDataSourceError(
                        f"无法设置 tushare 请求地址（客户端内部结构可能已变更）：{exc}"
                    ) from exc
                if getattr(client, "_DataApi__http_url", None) != target_url:
                    raise FatalDataSourceError("tushare 请求地址设置未生效，拒绝发送请求")
                self._client = client
                self._token = token
                self._api_url = api_url
            return self._client

    def _limiter_for(self, interface: str) -> RateLimiter:
        with self._lock:
            negotiated = self._server_rates.get(interface)
            if negotiated is not None:
                # 服务端限频错误已协商出真实限额（可能远低于配置值），
                # 保持该值直至重启，不要被配置覆盖回去
                limiter = self._limiters.get(interface)
                if limiter is None:
                    limiter = RateLimiter(*negotiated)
                    self._limiters[interface] = limiter
                return limiter
            if interface in META_INTERFACES:
                limit = self.config.get_int("fetch.meta_rpm", 1)
            else:
                limit = self.repo.datasource_rpm() or self.config.get_int("fetch.rpm", 120)
            limiter = self._limiters.get(interface)
            if limiter is None:
                limiter = RateLimiter(limit)
                self._limiters[interface] = limiter
            else:
                limiter.set_rate(limit)
            return limiter

    @staticmethod
    def _parse_rate_limit(message: str) -> tuple[int, int] | None:
        match = RATE_LIMIT_RE.search(message)
        if not match:
            return None
        per = max(1, int(match.group(1)))
        value = max(1, int(match.group(2) or 1))
        unit = match.group(3)
        seconds = value * {"秒": 1, "分钟": 60, "小时": 3600}[unit]
        return per, seconds

    def _call(
        self,
        func: Callable[..., Any],
        interface: str,
        *,
        wait_on_limit: bool = True,
        **kwargs: Any,
    ):
        retry_max = max(0, self.config.get_int("fetch.retry_max", 3))
        last_error: Exception | None = None
        attempt = 0
        limit_retries = 0

        while attempt <= retry_max:
            limiter = self._limiter_for(interface)
            if wait_on_limit:
                wait = limiter.wait_seconds()
                if wait > RATE_LIMIT_WAIT_MAX:
                    raise DataSourceError(
                        f"tushare 接口 {interface} 本地限频窗口需等待 {wait:.0f} 秒，"
                        f"超过自动等待上限；请稍后重试或提升积分"
                    )
                limiter.acquire()
            else:
                if not limiter.try_acquire():
                    wait = limiter.wait_seconds()
                    raise DataSourceError(
                        f"tushare 接口 {interface} 本地限频窗口未释放（还需约 {wait:.0f} 秒），请稍后重试"
                    )
            try:
                result = func(**kwargs)
                if result is None:
                    raise DataSourceError("数据源返回空结果（非数据集为空）")
                if isinstance(result, pd.DataFrame) and result.empty and attempt < retry_max:
                    # tushare 客户端对 HTTP ≥ 400 静默返回空表（不抛异常，重试/限频协商都看不到）：
                    # 空结果按可重试处理（瞬时 5xx / 网关抖动），预算耗尽后原样返回空表，
                    # 语义由调用方判定（fetcher 按当日失败 / I-25 市值失败 / 日历 soft-tail 告警）
                    attempt += 1
                    logger.warning(
                        "tushare 接口 %s 返回空结果，第 %s/%s 次重试", interface, attempt, retry_max,
                    )
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                return result
            except FatalDataSourceError:
                raise
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                rate = self._parse_rate_limit(message)
                if rate is not None:
                    per, window_sec = rate
                    with self._lock:
                        self._server_rates[interface] = (per, window_sec)
                    self._limiter_for(interface).set_rate(per, window_sec)
                    wait = window_sec / per + 1.0
                    if not wait_on_limit or wait > RATE_LIMIT_WAIT_MAX or limit_retries >= 3:
                        raise DataSourceError(
                            f"tushare 接口 {interface} 频率超限（{per} 次/{window_sec} 秒），"
                            f"约需等待 {wait:.0f} 秒；请降低 fetch.rpm / fetch.meta_rpm 或稍后重试"
                        ) from exc
                    limit_retries += 1
                    time.sleep(wait)
                    continue
                if any(hint in message.lower() for hint in FATAL_HINTS):
                    raise FatalDataSourceError(f"tushare 接口不可用：{message}") from exc
                last_error = exc
                attempt += 1
                if attempt > retry_max:
                    break
                time.sleep(min(2 ** (attempt - 1), 10))
        raise DataSourceError(f"tushare 请求失败（已重试 {retry_max} 次）：{last_error}")

    # -- 接口 ---------------------------------------------------------------
    def _require_cn_a(self, market: str) -> None:
        if market != "CN_A":
            raise DataSourceError(f"tushare 仅支持 A 股（CN_A），收到市场：{market}（港美股请用 akshare 执行器）")

    def get_stock_list(self, market: str) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        # 只同步当前上市（L）股票，且只调 1 次 stock_basic：
        # 低积分账号该接口常被限到 1 次/小时，按 L/D/P 分 3 段拉取在单个任务内无法完成
        # （第一次成功后第二次即被拒，且前序结果不会落库，重试会永远卡住）；
        # 退市/暂停上市（D/P）暂不收录，待「分段抓取+断点落库」机制完善后再放开。
        df = self._call(
            pro.stock_basic,
            "stock_basic",
            exchange="",
            list_status="L",
            fields="ts_code,symbol,name,area,industry,market,list_date,delist_date",
        )
        _reject_truncation(df, "stock_basic")
        if df is None or df.empty:
            return pd.DataFrame(columns=BASIC_COLUMNS)
        result = df.copy()
        result["list_status"] = "L"
        result["is_north"] = 0
        result["list_date"] = result["list_date"].map(normalize_date)
        result["delist_date"] = result["delist_date"].map(normalize_date)
        return ensure_columns(result, BASIC_COLUMNS)

    def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        start_date = date.fromisoformat(start)
        end_date = date.fromisoformat(end)
        frames: list[pd.DataFrame] = []
        cursor = start_date
        while cursor <= end_date:
            # 单次最多返回 6000 行，按 10 年分段
            chunk_end = min(date(cursor.year + self.calendar_chunk_years - 1, 12, 31), end_date)
            df = self._call(
                pro.trade_cal,
                "trade_cal",
                exchange="SSE",
                start_date=to_tushare_date(cursor.isoformat()),
                end_date=to_tushare_date(chunk_end.isoformat()),
            )
            if df is not None and not df.empty:
                frames.append(df)
            cursor = chunk_end + timedelta(days=1)

        if not frames:
            return pd.DataFrame(columns=CALENDAR_COLUMNS)
        result = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["cal_date"]).copy()
        result["cal_date"] = result["cal_date"].map(normalize_date)
        result["pretrade_date"] = result["pretrade_date"].map(normalize_date)
        result["is_open"] = result["is_open"].astype(int)
        result["exchange"] = "SSE"
        result = result.sort_values("cal_date").reset_index(drop=True)
        return ensure_columns(result, CALENDAR_COLUMNS)

    # -- 日线 / 复权因子（股票与 ETF 按 instrument.asset_type 分流，I-26）---------
    def get_daily(
        self,
        market: str,
        trade_date: str,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        if not symbols:
            # 未指定标的（连接测试等旧调用）：只取股票全市场，空表原样返回，语义由调用方判定
            df = self._call(pro.daily, "daily", trade_date=to_tushare_date(trade_date))
            _reject_truncation(df, "daily")
            return self._normalize(df, DAILY_COLUMNS)
        stocks, etfs = self._split_codes(market, symbols)
        etfs = self._listed_etfs(market, etfs, trade_date)
        frames: list[tuple[str, pd.DataFrame]] = []
        if stocks:
            df = self._call(pro.daily, "daily", trade_date=to_tushare_date(trade_date))
            _reject_truncation(df, "daily")
            frames.append(("daily", df))
        if etfs:
            frames.append(("fund_daily", self._fund_by_date(pro, "fund_daily", etfs, trade_date)))
        if not frames:
            return self._normalize(self._probe_daily(pro, trade_date), DAILY_COLUMNS)
        self._require_all(frames, trade_date, "行情")
        return self._normalize(pd.concat([df for _, df in frames], ignore_index=True), DAILY_COLUMNS)

    def get_adj_factor(
        self,
        market: str,
        trade_date: str,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        if not symbols:
            df = self._call(pro.adj_factor, "adj_factor", trade_date=to_tushare_date(trade_date))
            _reject_truncation(df, "adj_factor")
            return self._normalize(df, ADJ_COLUMNS)
        stocks, etfs = self._split_codes(market, symbols)
        etfs = self._listed_etfs(market, etfs, trade_date)
        frames: list[tuple[str, pd.DataFrame]] = []
        if stocks:
            df = self._call(pro.adj_factor, "adj_factor", trade_date=to_tushare_date(trade_date))
            _reject_truncation(df, "adj_factor")
            frames.append(("adj_factor", df))
        if etfs:
            frames.append(("fund_adj", self._fund_by_date(pro, "fund_adj", etfs, trade_date)))
        if not frames:
            # 目标里没有股票、ETF 又都还没上市：没有任何被请求的接口，返回空表（fetcher 在
            # 行情 0 命中时已按「上市前」跳过，正常不会走到这里取因子）
            return pd.DataFrame(columns=ADJ_COLUMNS)
        self._require_all(frames, trade_date, "复权因子")
        return self._normalize(pd.concat([df for _, df in frames], ignore_index=True), ADJ_COLUMNS)

    def _probe_daily(self, pro: Any, trade_date: str) -> pd.DataFrame | None:
        """当日没有任何已上市目标时的探针：取一次股票全市场，空表原样返回（旧语义）。

        fetcher 需要靠「源侧这一天有没有数据」来区分上市前与源未发布：
        源有数据但目标 0 命中 → 合法跳过、水位可推进；源本身为空 → 当日失败。
        """
        df = self._call(pro.daily, "daily", trade_date=to_tushare_date(trade_date))
        _reject_truncation(df, "daily")
        return df

    def _listed_etfs(self, market: str, etfs: list[str], trade_date: str) -> list[str]:
        """剔除当日尚未上市的 ETF。

        基金接口在第一只场内基金上市之前对任何日期都返回空表；若仍把它算作「被请求的
        接口」，_require_all 会让上市前的每个交易日都整日失败（全新库先导入 ETF 再回填
        股票时，首次回填会被断路器直接终止）。上市前的目标不属于被请求的范围。
        上市日未知（None）的保留，按原逻辑请求。
        """
        if not etfs:
            return etfs
        list_dates = self.repo.instrument_list_dates(market, etfs)
        return [
            code for code in etfs
            if not (list_dates.get(code) and str(list_dates[code])[:10] > trade_date)
        ]

    @staticmethod
    def _normalize(df: pd.DataFrame | None, columns: list[str]) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(columns=columns)
        result = df.copy()
        result["trade_date"] = result["trade_date"].map(normalize_date)
        return ensure_columns(result, columns)

    @staticmethod
    def _require_all(frames: list[tuple[str, pd.DataFrame]], trade_date: str, label: str) -> None:
        """指定了标的时：被请求的接口任一返回空表即失败（I-26）。

        daily 与 fund_daily 的发布时间可能不同；若只入库先到的那一类并照常推进水位，
        后到的那类标的当天就永久缺口。宁可整日失败待重扫。
        """
        missing = [name for name, df in frames if df is None or df.empty]
        if missing:
            raise DataSourceError(
                f"tushare 接口 {'、'.join(missing)} 返回空结果（{trade_date} 的{label}未发布或接口不可用）："
                "股票与 ETF 必须同时到齐，本次整日失败待重扫"
            )

    def _split_codes(self, market: str, symbols: list[str]) -> tuple[list[str], list[str]]:
        """按 instrument.asset_type 把目标标的分成（走股票接口，走基金接口）。

        只认元数据落库的 asset_type，不看代码前缀。不在 instrument 的标的归到股票接口一侧：
        它们只影响「请求了哪些接口」，能否命中仍由 fetcher 的映射过滤决定。
        """
        codes = sorted({str(s) for s in symbols if str(s).strip()})
        types = self.repo.asset_types(market, codes)
        etfs = [code for code in codes if types.get(code) == ETF_ASSET_TYPE]
        stocks = [code for code in codes if types.get(code) != ETF_ASSET_TYPE]
        return stocks, etfs

    def _fund_by_date(
        self, pro: Any, interface: str, symbols: list[str], trade_date: str
    ) -> pd.DataFrame:
        """基金接口按日取数：先取全市场；行数触顶（结果可能被截断）时改为按目标标的定向请求。

        fund_adj 按日已 2,259 行、上限 2,600：与其等到触线后每天失败，不如触线即切换。
        """
        func = getattr(pro, interface)
        td = to_tushare_date(trade_date)
        df = self._call(func, interface, trade_date=td)
        if df is None or len(df) < ROW_LIMITS[interface]:
            return df
        logger.warning(
            "tushare 接口 %s 按日返回 %s 行，达到单次上限（结果可能被截断），改为按 %s 只目标标的定向请求",
            interface, len(df), len(symbols),
        )
        frames: list[pd.DataFrame] = []
        if interface in FUND_MULTI_CODE_INTERFACES:
            for index in range(0, len(symbols), FUND_CODE_BATCH):
                part = self._call(
                    func, interface,
                    ts_code=",".join(symbols[index:index + FUND_CODE_BATCH]), trade_date=td,
                )
                _reject_truncation(part, interface)  # 定向请求不该触顶；触顶说明接口语义变了
                if part is not None and not part.empty:
                    frames.append(part)
        else:
            for code in symbols:
                part = self._call(func, interface, ts_code=code, trade_date=td)
                if part is not None and not part.empty:
                    frames.append(part)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    # -- ETF（场内基金）------------------------------------------------------
    def get_fund_list(self, market: str) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        df = self._call(pro.fund_basic, "fund_basic", market="E", status="L")
        _reject_truncation(df, "fund_basic")
        if df is None or df.empty:
            # 元数据是 upsert：名单取不到却继续同步，ETF 名单会被静默冻结在旧状态
            raise DataSourceError(
                "tushare 接口 fund_basic 返回空结果（场内基金名单未获取）：本次元数据不同步，请稍后重跑"
            )
        result = df.loc[df["name"].map(is_etf_name)].copy()
        if result.empty:
            raise DataSourceError(
                f"tushare 接口 fund_basic 返回 {len(df)} 行但未识别出任何 ETF"
                "（识别规则：名称含 ETF 且非联接），请检查接口返回"
            )
        result["symbol"] = result["ts_code"].astype(str).str[:6]
        result["asset_type"] = ETF_ASSET_TYPE
        result["list_date"] = result["list_date"].map(normalize_date)
        result["delist_date"] = result["delist_date"].map(normalize_date)
        result["list_status"] = "L"
        result["ext_json"] = [_fund_ext(row) for row in result.to_dict("records")]
        return ensure_columns(result, FUND_COLUMNS)

    def get_daily_window(
        self, market: str, symbols: list[str], start: str, end: str
    ) -> pd.DataFrame:
        return self._fund_history(market, symbols, start, end, "fund_daily", DAILY_COLUMNS)

    def get_adj_window(
        self, market: str, symbols: list[str], start: str, end: str
    ) -> pd.DataFrame:
        return self._fund_history(market, symbols, start, end, "fund_adj", ADJ_COLUMNS)

    def _fund_history(
        self,
        market: str,
        symbols: list[str],
        start: str,
        end: str,
        interface: str,
        columns: list[str],
    ) -> pd.DataFrame:
        """逐标的取 [start, end] 的历史，按自然年分页。

        - 每个标的的起点收窄到自己的上市日，窗口内尚未上市的不发请求
          （否则每个未上市年份的窗口都会空耗一轮重试）；
        - 任一页失败即该标的整体失败、不返回半截历史，经 attrs["failed_symbols"] 透传；
        - 已上市标的的某一页为空按失败处理：静默少一段比失败更危险（I-25）。
        """
        self._require_cn_a(market)
        pro = self._pro()
        func = getattr(pro, interface)
        codes = sorted({str(s) for s in symbols})
        list_dates = self.repo.instrument_list_dates(market, codes)
        frames: list[pd.DataFrame] = []
        failed: list[dict] = []
        for code in codes:
            code_start = start
            listed = list_dates.get(code)
            if listed:
                if listed > end:
                    continue
                code_start = max(start, listed)
            try:
                frames.append(self._fund_pages(interface, func, code, code_start, end))
            except FatalDataSourceError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单标的失败不阻断其余标的
                failed.append({"symbol": code, "error": f"{type(exc).__name__}: {exc}"[:300]})
        result = self._normalize(
            pd.concat(frames, ignore_index=True) if frames else None, columns
        )
        result.attrs["failed_symbols"] = failed
        return result

    def _fund_pages(
        self, interface: str, func: Callable[..., Any], code: str, start: str, end: str
    ) -> pd.DataFrame:
        frames: list[pd.DataFrame] = []
        for page_start, page_end in calendar.chunks(start, end, FUND_PAGE_YEARS):
            df = self._call(
                func, interface, ts_code=code,
                start_date=to_tushare_date(page_start), end_date=to_tushare_date(page_end),
            )
            _reject_truncation(df, interface)
            if df is None or df.empty:
                raise DataSourceError(
                    f"tushare 接口 {interface} 对 {code} 在 {page_start}~{page_end} 返回空结果"
                    "（标的已上市，疑似源缺数据）"
                )
            frames.append(df)
        return (
            pd.concat(frames, ignore_index=True)
            .drop_duplicates(subset=["ts_code", "trade_date"])
            .reset_index(drop=True)
        )

    def get_daily_basic(self, market: str, trade_date: str) -> pd.DataFrame:
        self._require_cn_a(market)
        pro = self._pro()
        df = self._call(
            pro.daily_basic,
            "daily_basic",
            trade_date=to_tushare_date(trade_date),
            fields="ts_code,trade_date,total_mv",
        )
        _reject_truncation(df, "daily_basic")
        if df is None or df.empty:
            return pd.DataFrame(columns=MV_COLUMNS)
        df = df.copy()
        df["trade_date"] = df["trade_date"].map(normalize_date)
        return ensure_columns(df, MV_COLUMNS)

    # -- 连接测试 -----------------------------------------------------------
    # 只调一次非复权日线 daily：120 积分即可用，取单只股票一小段历史区间（约 7 行），
    # 不连带请求 trade_cal / daily_basic 等高积分或抓数接口，仅验证 token 是否可用。
    # 固定历史区间避免节假日/周末导致 0 行误判。
    def test_connection(self) -> dict:
        row = self.repo.get_datasource("tushare") or {}
        token = str(row.get("token") or "").strip()
        if not token:
            return {"ok": False, "steps": [{"name": "token", "ok": False, "message": "未配置 token"}]}

        steps: list[dict] = []
        try:
            pro = self._pro(check_enabled=False)
            df = self._call(
                pro.daily,
                "daily",
                wait_on_limit=False,
                ts_code="000001.SZ",
                start_date="20240102",
                end_date="20240110",
                fields="ts_code,trade_date,close",
            )
            count = len(df)
            steps.append(
                {
                    "name": "daily",
                    "ok": count > 0,
                    "message": f"000001.SZ 日线返回 {count} 行" if count else "返回 0 行（积分或权限不足）",
                }
            )
        except Exception as exc:  # noqa: BLE001
            steps.append({"name": "daily", "ok": False, "message": str(exc)})

        ok = all(step["ok"] for step in steps)
        self.repo.set_datasource_test("tushare", ok, "; ".join(s["message"] for s in steps if not s["ok"]) or "ok")
        return {"ok": ok, "steps": steps}
