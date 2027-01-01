"""派生层构建状态：原始层指纹与数据版本。

指纹用于两件事：生成 `data_version`，以及判断派生数据是否落后于原始层（过期）。
只看行数和最大日期识别不了「等行数的覆盖修正」（如 bars.range 修复中间区间），
所以必须带内容项。内容项统一做整数化求和：用 Python 大整数（不会溢出，也不受
浮点求和顺序影响），重建时与过期检测时调用同一个函数，结果逐位一致。
"""
from __future__ import annotations

import hashlib
from typing import Any, Sequence

import pandas as pd

from yafip.data.derived.indicators import CONFIG_VERSION

# pre_close 参与派生行（pre_close_raw/qfq、change_qfq、pct_chg）计算，必须纳入指纹；
# 单位列虽由市场常量决定，但会被复制进派生行，口径变化同样需要触发重建。
BAR_COLUMNS = ("open", "high", "low", "close", "pre_close", "vol", "amount")
# 行情数值列统一按 0.001 取整：ETF 报价是 3 位小数（1.234），股票与 ETF 的成交量
# （科创板按股成交折成手）、成交额也都带小数。按 0.01 / 整数取整会把这些末位丢掉，
# 数据源修正末位时指纹不变、过期检测发现不了。
# scale 的变更 = 指纹组成变更，必须递增 CONFIG_VERSION。
BAR_SCALES = {
    "open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0,
    "pre_close": 1000.0, "vol": 1000.0, "amount": 1000.0,
}
UNIT_COLUMNS = ("currency", "vol_unit", "amount_unit")
FACTOR_SCALE = 1_000_000.0


def _scaled(values: Sequence[Any], scale: float) -> int:
    """整数化求和：NULL/NaN 跳过，其余四舍五入到 scale 精度。

    不能向零截断：浮点乘法误差会让相邻的两个三位小数截断成同一个整数
    （1.000 与 1.001 都得 1000，约 0.6% 的相邻对会撞车），
    末位被修正时指纹不变。四舍五入对合法的 k/1000 取值是单射。
    """
    return sum(int(round(value * scale)) for value in values if value is not None and value == value)


def _latest(dates: Sequence[Any]) -> str:
    return max((str(day) for day in dates), default="")


def _units(columns: dict[str, Sequence[Any]]) -> str:
    """单位列指纹：取每列去重后的非空值（正常情况每个标的每列只有一个值）。"""
    return "|".join(
        ",".join(sorted({str(value) for value in columns[name] if value is not None and value == value}))
        for name in UNIT_COLUMNS
    )


def _build(
    bar_dates: Sequence[Any],
    columns: dict[str, Sequence[Any]],
    factor_dates: Sequence[Any],
    factor_values: Sequence[Any],
) -> str:
    parts = [
        str(len(bar_dates)),
        _latest(bar_dates),
        *(str(_scaled(columns[name], BAR_SCALES[name])) for name in BAR_COLUMNS),
        _units(columns),
        str(len(factor_dates)),
        _latest(factor_dates),
        str(_scaled(factor_values, FACTOR_SCALE)),
    ]
    return ":".join(parts)


def fingerprint_from_frame(bars: pd.DataFrame, factors: pd.DataFrame) -> str:
    """重建时使用：bars 为完整日线（含 trade_date / 行情列 / 单位列），factors 含 trade_date / adj_factor。"""
    valid = factors[factors["adj_factor"] > 0] if not factors.empty else factors
    return _build(
        bars["trade_date"].tolist(),
        {name: bars[name].tolist() for name in (*BAR_COLUMNS, *UNIT_COLUMNS)},
        valid["trade_date"].tolist(),
        valid["adj_factor"].tolist(),
    )


def fingerprint_from_rows(bars: Sequence[Sequence[Any]], factors: Sequence[Sequence[Any]]) -> str:
    """过期检测时使用：bars 为 (trade_date, open, high, low, close, pre_close, vol, amount,
    currency, vol_unit, amount_unit) 行，factors 为 (trade_date, adj_factor) 行。"""
    valid = [row for row in factors if row[1] is not None and row[1] > 0]
    offset = 1 + len(BAR_COLUMNS)
    return _build(
        [row[0] for row in bars],
        {
            name: [row[index + 1] for row in bars]
            for index, name in enumerate(BAR_COLUMNS)
        }
        | {
            name: [row[offset + index] for row in bars]
            for index, name in enumerate(UNIT_COLUMNS)
        },
        [row[0] for row in valid],
        [row[1] for row in valid],
    )


def data_version(fingerprint: str, anchor_factor: float) -> str:
    """派生行的数据版本 = hash(原始层指纹 + 锚点因子 + 内置公式版本)。"""
    digest = hashlib.sha256(f"{fingerprint}|{anchor_factor!r}|{CONFIG_VERSION}".encode("utf-8")).hexdigest()
    return digest[:16]
