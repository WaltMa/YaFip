"""派生层周期聚合：D→W/M/Q/Y 规则、残周期标记、周期内除权的后复权一致性。"""
from __future__ import annotations

import pandas as pd
import pytest

from yafip.data.derived.adjuster import adjust
from yafip.data.derived.aggregate import DERIVED_COLUMNS, PERIODS, build_periods

# 两个自然周、跨 1/2 月：1/29(一)~2/2(五)，2/5(一)~2/7(三)
DATES = ["2024-01-29", "2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02", "2024-02-05", "2024-02-06", "2024-02-07"]
CALENDAR = ["2024-01-02", *DATES]  # 日历覆盖早于行情起点


def make_daily(dates=DATES) -> pd.DataFrame:
    closes = [10.0 + index for index in range(len(dates))]
    rows = []
    for index, (day, close) in enumerate(zip(dates, closes)):
        rows.append((day, close - 0.5, close + 1.0, close - 1.0, close, closes[index - 1] if index else 9.5))
    bars = pd.DataFrame(rows, columns=["trade_date", "open", "high", "low", "close", "pre_close"])
    bars["vol"] = 100.0
    bars["amount"] = 1000.0
    bars["currency"] = "CNY"
    factors = pd.DataFrame({"trade_date": dates, "adj_factor": 1.0})
    return adjust(bars, factors, market="CN_A")


def by_date(frame: pd.DataFrame) -> dict[str, dict]:
    return {str(row["trade_date"]): row for _, row in frame.iterrows()}


def test_build_periods_returns_five_periods_with_full_columns():
    periods = build_periods(make_daily(), calendar=CALENDAR, today="2024-03-01")
    assert set(periods) == set(PERIODS)
    for period, frame in periods.items():
        assert list(frame.columns) == list(DERIVED_COLUMNS)
    assert [len(periods[p]) for p in PERIODS] == [8, 2, 2, 1, 1]


def test_daily_rows_are_copied_with_dates_and_never_partial():
    daily = build_periods(make_daily(), calendar=CALENDAR, today="2024-02-07")["D"]
    assert daily["first_date"].tolist() == DATES
    assert daily["last_date"].tolist() == DATES
    assert daily["is_partial"].tolist() == [0] * 8
    # 日线前收沿用原始前收（第一天为 9.5）
    assert daily["pre_close_qfq"].tolist()[0] == 9.5


def test_weekly_aggregation_rules():
    weekly = build_periods(make_daily(), calendar=CALENDAR, today="2024-03-01")["W"].reset_index(drop=True)
    first, second = weekly.iloc[0], weekly.iloc[1]
    assert (first["first_date"], first["last_date"], first["trade_date"]) == ("2024-01-29", "2024-02-02", "2024-02-02")
    assert (first["open_qfq"], first["high_qfq"], first["low_qfq"], first["close_qfq"]) == (9.5, 15.0, 9.0, 14.0)
    assert (first["vol"], first["amount"]) == (500.0, 5000.0)
    # 首周期前收取周期首日的前收；后续周期取上一周期收盘
    assert first["pre_close_qfq"] == 9.5
    assert first["change_qfq"] == pytest.approx(4.5)
    assert first["pct_chg"] == pytest.approx(4.5 / 9.5 * 100.0)
    assert (second["first_date"], second["last_date"]) == ("2024-02-05", "2024-02-07")
    assert (second["open_qfq"], second["high_qfq"], second["low_qfq"], second["close_qfq"]) == (14.5, 18.0, 14.0, 17.0)
    assert second["pre_close_qfq"] == 14.0
    assert second["change_qfq"] == pytest.approx(3.0)
    assert (second["vol"], second["adj_factor"]) == (300.0, 1.0)
    assert second["currency"] == "CNY"


def test_monthly_quarterly_yearly_aggregation():
    periods = build_periods(make_daily(), calendar=CALENDAR, today="2024-03-01")
    months = periods["M"].reset_index(drop=True)
    assert (months.loc[0, "first_date"], months.loc[0, "last_date"], months.loc[0, "close_qfq"]) == ("2024-01-29", "2024-01-31", 12.0)
    assert (months.loc[1, "first_date"], months.loc[1, "last_date"], months.loc[1, "close_qfq"]) == ("2024-02-01", "2024-02-07", 17.0)
    assert months.loc[1, "pre_close_qfq"] == 12.0
    for period in ("Q", "Y"):
        frame = periods[period].reset_index(drop=True)
        assert len(frame) == 1
        row = frame.iloc[0]
        assert (row["first_date"], row["last_date"]) == ("2024-01-29", "2024-02-07")
        assert (row["open_qfq"], row["high_qfq"], row["low_qfq"], row["close_qfq"], row["vol"]) == (9.5, 18.0, 9.0, 17.0, 800.0)


def test_partial_marks_head_when_data_starts_mid_period():
    periods = build_periods(make_daily(), calendar=CALENDAR, today="2024-03-01")
    # 行情从 1/29 开始：1 月、2024Q1、2024 年都不是完整周期；所在自然周是完整的
    assert periods["W"]["is_partial"].tolist() == [0, 0]
    assert periods["M"]["is_partial"].tolist() == [1, 0]
    assert periods["Q"]["is_partial"].tolist() == [1]
    assert periods["Y"]["is_partial"].tolist() == [1]


def test_partial_marks_current_period_at_tail():
    periods = build_periods(make_daily(), calendar=CALENDAR, today="2024-02-07")
    assert periods["W"]["is_partial"].tolist() == [0, 1]
    assert periods["M"]["is_partial"].tolist() == [1, 1]
    assert periods["Q"]["is_partial"].tolist() == [1]
    assert periods["Y"]["is_partial"].tolist() == [1]


def test_period_before_calendar_coverage_is_partial():
    """数据起点落在周期中段：2003Q4 与 2003 年是残周期，2003 年 12 月的首周、首月是完整周期。"""
    daily = make_daily(["2003-12-01", "2003-12-02", "2003-12-03"])
    periods = build_periods(daily, calendar=["2003-12-01", "2003-12-02", "2003-12-03"], today="2004-01-05")
    assert periods["W"]["is_partial"].tolist() == [0]
    assert periods["M"]["is_partial"].tolist() == [0]
    assert periods["Q"]["is_partial"].tolist() == [1]
    assert periods["Y"]["is_partial"].tolist() == [1]


def test_listing_mid_period_marks_first_period_partial():
    daily = make_daily(["2024-01-31", "2024-02-01", "2024-02-02"])
    periods = build_periods(daily, calendar=CALENDAR, today="2024-03-01")
    assert periods["W"]["is_partial"].tolist() == [1]
    # 1/31 属于 1 月（上市落在月中，残周期）；2 月是完整周期
    assert periods["M"]["is_partial"].tolist() == [1, 0]


def test_without_calendar_head_rule_falls_back_to_first_weekday():
    periods = build_periods(make_daily(), calendar=[], today="2024-03-01")
    # 1/29 是周一，所在自然周完整；1 月从 1/1 开始，行情起点落在月中
    assert periods["W"]["is_partial"].tolist() == [0, 0]
    assert periods["M"]["is_partial"].tolist() == [1, 0]


def test_hfq_of_aggregated_period_matches_daily_hfq():
    """周期内除权：后复权必须等于「逐日后复权再聚合」，不能用原始价乘周期末因子。"""
    dates = ["2024-01-02", "2024-01-03", "2024-01-04"]
    closes = [21.0, 22.0, 11.5]
    bars = pd.DataFrame(
        [(d, c - 1.0, c + 1.0, c - 2.0, c, c) for d, c in zip(dates, closes)],
        columns=["trade_date", "open", "high", "low", "close", "pre_close"],
    )
    bars["vol"] = 1.0
    bars["amount"] = 10.0
    factors = pd.DataFrame({"trade_date": dates, "adj_factor": [1.0, 1.0, 2.0]})
    daily = adjust(bars, factors, market="CN_A")
    week = build_periods(daily, calendar=dates, today="2024-02-01")["W"].iloc[0]

    daily_hfq_high = (daily["high_raw"] * daily["adj_factor"]).max()
    assert daily_hfq_high == pytest.approx(25.0)  # 22、23、12.5×2
    assert week["high_qfq"] * week["anchor_factor"] == pytest.approx(daily_hfq_high)
    # 错误算法（原始最高价 × 周期末因子）会得到 46
    assert week["high_raw"] * week["adj_factor"] == pytest.approx(46.0)
    assert week["close_qfq"] * week["anchor_factor"] == pytest.approx(23.0)


def test_missing_amount_stays_null_across_periods():
    """美股无 amount：聚合不能把全 NaN 组求和成 0（未知成交额 ≠ 零成交）。"""
    daily = make_daily()
    daily["amount"] = float("nan")
    periods = build_periods(daily, calendar=CALENDAR, today="2024-03-01")

    assert periods["D"]["amount"].isna().all()
    for period in ("W", "M", "Q", "Y"):
        assert periods[period]["amount"].isna().all(), period
    # vol 正常数据仍按周期求和
    assert periods["W"]["vol"].tolist() == [500.0, 300.0]


def test_empty_daily_returns_empty_frames():
    empty = pd.DataFrame(columns=["trade_date", "open", "high", "low", "close", "pre_close", "vol", "amount"])
    periods = build_periods(adjust(empty, None, market="HK"), calendar=[], today="2024-02-07")
    for frame in periods.values():
        assert frame.empty
        assert list(frame.columns) == list(DERIVED_COLUMNS)
