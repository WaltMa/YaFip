"""市场常量与符号规范化。

统一标识 `(market, symbol)` 为业务主键；规范化只发生在 executor 边界，
内部一律纯字符串，不引入数字 ID。

市场
- CN_A：A 股，symbol 同展示（600519.SH / 513100.SH / 000688.SH），ETF/指数复用 A 股日历
- HK：港股，symbol 补 `.HK` 后缀（00700.HK / 800700.HK）
- US：美股，symbol 原样（AAPL / QQQ / ^VIX）
"""
from __future__ import annotations

import re

MARKET_CN_A = "CN_A"
MARKET_HK = "HK"
MARKET_US = "US"

MARKETS: tuple[str, ...] = (MARKET_CN_A, MARKET_HK, MARKET_US)

MARKET_LABELS: dict[str, str] = {
    MARKET_CN_A: "A股",
    MARKET_HK: "港股",
    MARKET_US: "美股",
}

# A 股代码格式：6 位数字 + 交易所后缀（SH/SZ/BJ），ETF/指数/股票共用
_CN_A_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
# 港股：5~6 位数字 + .HK
_HK_RE = re.compile(r"^\d{4,6}\.HK$")
# 美股：字母/数字/点（ticker），VIX 用 ^VIX 前缀形式
_US_RE = re.compile(r"^[A-Z0-9.\-^]{1,10}$")
# 串市场形态（600519.SH / 00700.HK）：US 正则过宽会放行，validate_symbol 显式拒绝
_CROSS_MARKET_SUFFIX_RE = re.compile(r"^[A-Z0-9]{1,6}\.(SH|SZ|BJ|HK)$")


class MarketError(ValueError):
    code = "6001"


def is_market(market: str) -> bool:
    return market in MARKETS


def require_market(market: str) -> str:
    if not is_market(market):
        raise MarketError(f"未知市场：{market}（可用 {', '.join(MARKETS)}）")
    return market


def normalize_symbol(market: str, raw: str) -> str:
    """把数据源原始符号规范化为内部 symbol；不做市场猜测。

    - CN_A：严格要求带交易所后缀（600519.SH），裸 600519 会被源侧
      ts_code（600519.SH）匹配不上而全被过滤，直接抛错提示格式；
    - HK：数字代码补零到 5 位（Sina 需要 00700 而非 700/0700），
      800700 等 6 位保持原样；带后缀则校验后补零；
    - US：原样（AAPL / QQQ / ^VIX）。
    """
    require_market(market)
    text = str(raw or "").strip().upper()
    if not text:
        raise MarketError(f"{market} 标的名称为空")
    if market == MARKET_CN_A:
        if not _CN_A_RE.match(text):
            raise MarketError(
                f"A 股 symbol 格式应为 600519.SH / 513100.SH / 000688.SH，收到：{raw}"
            )
        return text
    if market == MARKET_HK:
        if text.endswith(".HK"):
            code = text[:-3]
            if not code.isdigit():
                raise MarketError(f"港股 symbol 格式应为 00700.HK / 800700.HK，收到：{raw}")
            return f"{code.zfill(5)}.HK"
        if text.isdigit():
            return f"{text.zfill(5)}.HK"
        raise MarketError(f"港股 symbol 格式应为 00700.HK / 800700.HK，收到：{raw}")
    # US：原样（AAPL / QQQ / ^VIX）
    return text


def validate_symbol(market: str, symbol: str) -> str:
    """校验内部 symbol 格式；不合法抛 MarketError。"""
    require_market(market)
    text = str(symbol or "").strip().upper()
    if market == MARKET_CN_A and not _CN_A_RE.match(text):
        raise MarketError(f"A 股 symbol 格式应为 600519.SH / 513100.SH / 000688.SH，收到：{symbol}")
    if market == MARKET_HK and not _HK_RE.match(text):
        raise MarketError(f"港股 symbol 格式应为 00700.HK / 800700.HK，收到：{symbol}")
    if market == MARKET_US:
        if _CROSS_MARKET_SUFFIX_RE.match(text):
            raise MarketError(f"美股 symbol 不应带 A 股/港股交易所后缀：{symbol}")
        if not _US_RE.match(text):
            raise MarketError(f"美股 symbol 格式应为 AAPL / QQQ / ^VIX，收到：{symbol}")
    return text


def display_symbol(market: str, symbol: str) -> str:
    """展示层统一 market + symbol 拼接，避免跨市场同名歧义。"""
    require_market(market)
    return f"{market}:{symbol}"


def market_of_symbol(symbol: str) -> str:
    """按 symbol 后缀猜测市场（仅用于旧数据/展示兜底，不入库逻辑）。"""
    text = str(symbol or "").strip().upper()
    if text.endswith(".HK"):
        return MARKET_HK
    if _CN_A_RE.match(text):
        return MARKET_CN_A
    if text.startswith("^") or _US_RE.match(text):
        return MARKET_US
    raise MarketError(f"无法按 symbol 推断市场：{symbol}")


def infer_asset_type(market: str, symbol: str) -> str:
    """按市场代码规则推断资产类型（executor 边界，纯函数）。

    - CN_A 确定性规则：SH 000/880/888/899/999→INDEX、51/56/58→ETF；
      SZ 399→INDEX、15/16→ETF；其余（含 BJ）→STOCK；
    - HK/US 无代码规则：默认 STOCK（指数/ETF 待数据源接入后由源显式提供
      asset_type，本函数不猜测）。
    """
    require_market(market)
    text = str(symbol or "").strip().upper()
    if market != MARKET_CN_A:
        return "STOCK"
    if "." not in text:
        return "STOCK"
    code, exchange = text.split(".", 1)
    if not (code.isdigit() and len(code) == 6):
        return "STOCK"
    if exchange == "SH":
        if code.startswith(("000", "880", "888", "899", "999")):
            return "INDEX"
        if code.startswith(("51", "56", "58")):
            return "ETF"
    elif exchange == "SZ":
        if code.startswith("399"):
            return "INDEX"
        if code.startswith(("15", "16")):
            return "ETF"
    return "STOCK"


# CN_A 代码后缀 → 交易所（tushare stock_basic 不带 exchange 列，按后缀判定）
_CN_A_EXCHANGES = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}


def infer_exchange(market: str, symbol: str) -> str | None:
    """推断交易所（executor 边界，纯函数）：源未提供 exchange 时的兜底。

    - CN_A：按代码后缀 SH→SSE、SZ→SZSE、BJ→BSE；
    - HK：SEHK；
    - US：NYSE/NASDAQ 等无法由代码判定 → None（仅源显式提供时才有值）。
    """
    require_market(market)
    if market == MARKET_CN_A:
        return _CN_A_EXCHANGES.get(str(symbol or "").rsplit(".", 1)[-1].upper())
    if market == MARKET_HK:
        return "SEHK"
    return None


# 价格显示小数位：ETF 报价 3 位（如 1.234），其余 2 位。只影响展示——
# 存储、校验、派生计算与接口返回的数值一律不舍入（I-26）。
DEFAULT_PRICE_DIGITS = 2
ETF_PRICE_DIGITS = 3


def price_digits(asset_type: str | None) -> int:
    """价格显示小数位：接口响应随带 price_digits，前端不各自按代码前缀猜。"""
    return ETF_PRICE_DIGITS if str(asset_type or "").strip().upper() == "ETF" else DEFAULT_PRICE_DIGITS
