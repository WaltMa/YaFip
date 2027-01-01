"""周期聚合：由前复权日线生成 D/W/M/Q/Y 五种周期的派生行。

口径：
- 聚合发生在 qfq 价格上：开取周期首日、高低取周期内极值、收取周期末日，量额求和；
  raw 价格按同样规则聚合；
- `pre_close_qfq` 取上一周期的 `close_qfq`，首周期取该周期首日的 `pre_close_qfq`；
- `is_partial`（残周期）只看首尾：
  * 头部（仅第一个周期）：周期自然起始日早于该市场日历的覆盖起点（数据起点落在
    周期中段），或 `first_date` 晚于该周期在日历中的首个开市日（上市日落在周期中段）；
  * 尾部：周期自然结束日不早于重建基准日（即当前周期）；
  * D 恒为 0；没有日历数据（HK/US）时，首个开市日退化为「自然起始日及之后的第一个工作日」。
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import date, timedelta

import pandas as pd

from yafip.data.derived.adjuster import PRICE_FIELDS

PERIODS: tuple[str, ...] = ("D", "W", "M", "Q", "Y")
_FREQ = {"W": "W", "M": "M", "Q": "Q-DEC", "Y": "Y"}

DERIVED_COLUMNS: tuple[str, ...] = (
    "trade_date",
    "first_date",
    "last_date",
    "is_partial",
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


def period_bounds(dates: pd.Series, period: str) -> tuple[pd.Series, pd.Series]:
    """每个日期所属周期的（自然起始日, 自然结束日），ISO 字符串。"""
    points = pd.to_datetime(dates).dt.to_period(_FREQ[period])
    start = points.dt.start_time.dt.strftime("%Y-%m-%d")
    end = points.dt.end_time.dt.normalize().dt.strftime("%Y-%m-%d")
    return start.reset_index(drop=True), end.reset_index(drop=True)


def _first_weekday(day: str) -> str:
    current = date.fromisoformat(day)
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current.isoformat()


def _first_open_day(calendar: list[str], start: str, end: str) -> str:
    """该周期在日历中的首个开市日；日历未覆盖时退化为首个工作日。"""
    if calendar:
        index = bisect_left(calendar, start)
        if index < len(calendar) and calendar[index] <= end:
            return calendar[index]
    return _first_weekday(start)


def mark_partial(frame: pd.DataFrame, *, period: str, calendar: list[str], today: str) -> pd.Series:
    """按首尾规则计算 is_partial；frame 需含 first_date，且按日期升序。"""
    partial = pd.Series(0, index=frame.index, dtype="int64")
    if period == "D" or frame.empty:
        return partial
    start, end = period_bounds(frame["first_date"], period)
    partial[end >= today] = 1
    first_start = str(start.iloc[0])
    head = bool(calendar) and first_start < calendar[0]
    if str(frame["first_date"].iloc[0]) > _first_open_day(calendar, first_start, str(end.iloc[0])):
        head = True
    if head:
        partial.iloc[0] = 1
    return partial


def _finish_change(frame: pd.DataFrame) -> pd.DataFrame:
    frame["change_qfq"] = frame["close_qfq"] - frame["pre_close_qfq"]
    frame["pct_chg"] = (frame["change_qfq"] / frame["pre_close_qfq"].where(frame["pre_close_qfq"] != 0)) * 100.0
    return frame


def _aggregate(daily: pd.DataFrame, period: str, calendar: list[str], today: str) -> pd.DataFrame:
    keys = pd.to_datetime(daily["trade_date"]).dt.to_period(_FREQ[period]).to_numpy()
    # daily 已按日期升序：sort=False 让分组按首次出现的顺序（即时间顺序）排列
    grouped = daily.groupby(keys, sort=False)
    out = pd.DataFrame(index=range(grouped.ngroups))
    out["first_date"] = grouped["trade_date"].first().to_numpy()
    out["last_date"] = grouped["trade_date"].last().to_numpy()
    for suffix in ("raw", "qfq"):
        out[f"open_{suffix}"] = grouped[f"open_{suffix}"].first().to_numpy()
        out[f"high_{suffix}"] = grouped[f"high_{suffix}"].max().to_numpy()
        out[f"low_{suffix}"] = grouped[f"low_{suffix}"].min().to_numpy()
        out[f"close_{suffix}"] = grouped[f"close_{suffix}"].last().to_numpy()
        out[f"pre_close_{suffix}"] = grouped[f"pre_close_{suffix}"].first().to_numpy()
    previous_close = out["close_qfq"].shift(1)
    out["pre_close_qfq"] = previous_close.where(previous_close.notna(), out["pre_close_qfq"])
    # min_count=1：全 NaN 组保留 NaN（写入为 NULL），不能把“未知成交额”聚合为 0
    out["vol"] = grouped["vol"].sum(min_count=1).to_numpy()
    out["amount"] = grouped["amount"].sum(min_count=1).to_numpy()
    for name in ("currency", "vol_unit", "amount_unit"):
        out[name] = grouped[name].first().to_numpy()
    out["adj_factor"] = grouped["adj_factor"].last().to_numpy()
    out["anchor_factor"] = grouped["anchor_factor"].last().to_numpy()
    out["trade_date"] = out["last_date"]
    _finish_change(out)
    out["is_partial"] = mark_partial(out, period=period, calendar=calendar, today=today)
    return out.loc[:, list(DERIVED_COLUMNS)]


def build_periods(
    daily: pd.DataFrame,
    *,
    calendar: list[str] | None,
    today: str,
) -> dict[str, pd.DataFrame]:
    """把复权后的日线展开为五种周期；`calendar` 为该市场升序的开市日列表。"""
    open_days = list(calendar or [])
    result: dict[str, pd.DataFrame] = {}
    if daily.empty:
        return {period: pd.DataFrame({column: pd.Series(dtype="float64") for column in DERIVED_COLUMNS}) for period in PERIODS}
    frame = daily.reset_index(drop=True)
    base = frame.copy()
    base["first_date"] = base["trade_date"]
    base["last_date"] = base["trade_date"]
    base["is_partial"] = 0
    result["D"] = base.loc[:, list(DERIVED_COLUMNS)]
    for period in ("W", "M", "Q", "Y"):
        result[period] = _aggregate(frame, period, open_days, today)
    return result
