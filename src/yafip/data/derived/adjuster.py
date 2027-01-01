"""复权引擎：由原始日线与复权因子计算前复权（qfq）价格序列。

口径：
- 有效因子：`adj_factor > 0`；
- 当日因子：取当日值，缺失时取「≤ 当日最近一个有效因子」；更早的行情没有任何
  因子时，沿用查询层 `repository.daily_query` 的做法取 1.0；
- 锚点因子：该标的全历史最新有效因子，不受区间影响；
- `qfq = raw × factor / anchor`；`hfq = qfq × anchor`（全周期通用）；
- 港美股（NONE 市场）因子与锚点恒为 1.0；
- CN_A 标的有行情但全历史没有任何有效因子时抛 DerivedDataError，不降级为 1.0。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from yafip.data.derived.errors import DerivedDataError
from yafip.data.market import MARKET_CN_A

PRICE_FIELDS = ("open", "high", "low", "close", "pre_close")
FRAME_COLUMNS: tuple[str, ...] = (
    "trade_date",
    *(f"{name}_raw" for name in PRICE_FIELDS),
    *(f"{name}_qfq" for name in PRICE_FIELDS),
    "change_qfq",
    "pct_chg",
    "vol",
    "amount",
    "currency",
    "vol_unit",
    "amount_unit",
    "adj_factor",
    "anchor_factor",
)


def empty_frame() -> pd.DataFrame:
    return pd.DataFrame({column: pd.Series(dtype="float64") for column in FRAME_COLUMNS})


def valid_factors(factors: pd.DataFrame | None) -> tuple[np.ndarray, np.ndarray]:
    """返回按日期升序去重后的有效因子 `(日期数组, 因子数组)`。"""
    if factors is None or factors.empty:
        return np.empty(0, dtype=object), np.empty(0, dtype="float64")
    frame = factors.loc[:, ["trade_date", "adj_factor"]].copy()
    frame["adj_factor"] = pd.to_numeric(frame["adj_factor"], errors="coerce")
    frame = frame[frame["trade_date"].notna() & (frame["adj_factor"] > 0)]
    frame = frame.sort_values("trade_date").drop_duplicates("trade_date", keep="last")
    return frame["trade_date"].astype(str).to_numpy(dtype=object), frame["adj_factor"].to_numpy(dtype="float64")


def _factor_series(
    dates: np.ndarray,
    valid_dates: np.ndarray,
    valid_values: np.ndarray,
    *,
    market: str,
) -> tuple[np.ndarray, float]:
    """当日因子（缺失前向填充）与锚点因子。"""
    if len(valid_values) == 0:
        if market == MARKET_CN_A:
            raise DerivedDataError("全历史没有有效的复权因子（adj_factor > 0），拒绝构建派生数据")
        return np.ones(len(dates), dtype="float64"), 1.0
    # 最近一个「≤ 当日」的有效因子；之前没有任何因子时取 1.0（与查询层一致）
    positions = np.searchsorted(valid_dates, dates, side="right") - 1
    values = np.where(positions >= 0, valid_values[np.maximum(positions, 0)], 1.0)
    return values.astype("float64"), float(valid_values[-1])


def to_hfq(values, anchor_factor: float):
    """后复权 = 前复权 × 锚点；日线与聚合周期通用（不能改用 raw × 周期末因子）。"""
    return values * anchor_factor


def adjust(bars: pd.DataFrame | None, factors: pd.DataFrame | None, *, market: str) -> pd.DataFrame:
    """单标的复权：输入完整日线与因子，输出 FRAME_COLUMNS 列的日线序列（按日期升序）。"""
    if bars is None or bars.empty:
        return empty_frame()
    src = bars.sort_values("trade_date").reset_index(drop=True)
    frame = pd.DataFrame({"trade_date": src["trade_date"].astype(str)})
    factor, anchor = _factor_series(
        frame["trade_date"].to_numpy(dtype=object), *valid_factors(factors), market=market
    )
    scale = pd.Series(factor, index=frame.index, dtype="float64") / anchor
    for name in PRICE_FIELDS:
        raw = pd.to_numeric(src[name], errors="coerce").astype("float64").reset_index(drop=True)
        frame[f"{name}_raw"] = raw
        frame[f"{name}_qfq"] = raw * scale
    pre_close = frame["pre_close_qfq"]
    frame["change_qfq"] = frame["close_qfq"] - pre_close
    frame["pct_chg"] = (frame["change_qfq"] / pre_close.where(pre_close != 0)) * 100.0
    for name in ("vol", "amount"):
        if name in src.columns:
            frame[name] = pd.to_numeric(src[name], errors="coerce").astype("float64").reset_index(drop=True)
        else:
            frame[name] = np.nan
    for name in ("currency", "vol_unit", "amount_unit"):
        frame[name] = src[name].to_numpy() if name in src.columns else None
    frame["adj_factor"] = factor
    frame["anchor_factor"] = anchor
    return frame.loc[:, list(FRAME_COLUMNS)]
