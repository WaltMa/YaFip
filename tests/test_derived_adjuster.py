"""派生层复权引擎：qfq / hfq 口径、因子前向填充、锚点、无因子处理。"""
from __future__ import annotations

import pandas as pd
import pytest

from conftest import make_db
from yafip.data.derived.adjuster import adjust, to_hfq, valid_factors
from yafip.data.derived.errors import DerivedDataError
from yafip.data.repository import Repository

# 三天行情：第三天 10 送 10，原始价减半
ROWS = [
    ("2024-01-02", 20.0, 22.0, 19.0, 21.0, 20.0),
    ("2024-01-03", 21.0, 23.0, 20.0, 22.0, 21.0),
    ("2024-01-04", 11.0, 12.0, 10.0, 11.5, 11.0),
]


def make_bars(rows=ROWS, **extra) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=["trade_date", "open", "high", "low", "close", "pre_close"])
    frame["vol"] = 100.0
    frame["amount"] = 1000.0
    for key, value in extra.items():
        frame[key] = value
    return frame


def make_factors(pairs) -> pd.DataFrame:
    return pd.DataFrame(pairs, columns=["trade_date", "adj_factor"])


def test_anchor_is_latest_factor_and_qfq_scales_raw():
    frame = adjust(make_bars(), make_factors([(r[0], 1.0) for r in ROWS[:2]] + [(ROWS[2][0], 2.0)]), market="CN_A")
    assert frame["anchor_factor"].tolist() == [2.0, 2.0, 2.0]
    assert frame["adj_factor"].tolist() == [1.0, 1.0, 2.0]
    # 最新一天前复权价等于原始价；除权前按 factor / anchor 缩放
    assert frame["close_qfq"].tolist() == pytest.approx([10.5, 11.0, 11.5])
    assert frame["open_qfq"].tolist() == pytest.approx([10.0, 10.5, 11.0])
    assert frame["close_raw"].tolist() == [21.0, 22.0, 11.5]


def test_missing_factor_uses_latest_factor_on_or_before_the_day():
    factors = make_factors([(ROWS[0][0], 1.0), (ROWS[2][0], 4.0)])
    frame = adjust(make_bars(), factors, market="CN_A")
    assert frame["adj_factor"].tolist() == [1.0, 1.0, 4.0]
    assert frame["close_qfq"].tolist() == pytest.approx([21.0 / 4, 22.0 / 4, 11.5])


def test_factor_dated_between_bars_still_applies():
    """因子日期不必与行情日期重合：取「≤ 当日最近一个有效因子」。"""
    bars = make_bars([ROWS[0], ROWS[2]])
    factors = make_factors([(ROWS[0][0], 1.0), (ROWS[1][0], 5.0)])
    frame = adjust(bars, factors, market="CN_A")
    assert frame["adj_factor"].tolist() == [1.0, 5.0]
    assert frame["close_qfq"].tolist() == pytest.approx([21.0 / 5, 11.5])


def test_non_positive_factors_are_ignored():
    factors = make_factors([(ROWS[0][0], 0.0), (ROWS[1][0], -1.0), (ROWS[2][0], 2.0)])
    frame = adjust(make_bars(), factors, market="CN_A")
    # 只有第三天有有效因子：此前没有任何因子，取 1.0；锚点为 2.0
    assert frame["adj_factor"].tolist() == [1.0, 1.0, 2.0]
    assert frame["close_qfq"].tolist() == pytest.approx([10.5, 11.0, 11.5])
    assert valid_factors(factors)[1].tolist() == [2.0]


def test_anchor_ignores_query_range():
    """锚点取全历史最新因子，即使本次只传入区间内的行情。"""
    bars = make_bars([ROWS[2]])
    factors = make_factors([(ROWS[0][0], 1.0), (ROWS[1][0], 1.0), (ROWS[2][0], 3.0)])
    frame = adjust(bars, factors, market="CN_A")
    assert frame["anchor_factor"].tolist() == [3.0]
    assert frame["close_qfq"].tolist() == pytest.approx([11.5])


def test_none_market_keeps_raw_prices():
    for market in ("HK", "US"):
        frame = adjust(make_bars(), make_factors([]), market=market)
        assert frame["adj_factor"].tolist() == [1.0, 1.0, 1.0]
        assert frame["anchor_factor"].tolist() == [1.0, 1.0, 1.0]
        assert frame["close_qfq"].tolist() == frame["close_raw"].tolist()


def test_cn_a_without_valid_factor_is_rejected():
    with pytest.raises(DerivedDataError, match="复权因子"):
        adjust(make_bars(), make_factors([]), market="CN_A")
    with pytest.raises(DerivedDataError, match="复权因子"):
        adjust(make_bars(), make_factors([(ROWS[0][0], 0.0)]), market="CN_A")


def test_change_and_pct_chg():
    factors = make_factors([(row[0], 2.0) for row in ROWS])
    frame = adjust(make_bars(), factors, market="CN_A")
    # 因子恒定：涨跌幅与原始口径一致
    assert frame["change_qfq"].tolist() == pytest.approx([1.0, 1.0, 0.5])
    assert frame["pct_chg"].tolist() == pytest.approx([5.0, 100.0 / 21.0, 0.5 / 11.0 * 100.0])
    zero = make_bars([("2024-01-02", 20.0, 22.0, 19.0, 21.0, 0.0)])
    frame = adjust(zero, factors, market="CN_A")
    assert pd.isna(frame["pct_chg"].iloc[0])


def test_hfq_equals_raw_times_daily_factor():
    factors = make_factors([(r[0], 1.0) for r in ROWS[:2]] + [(ROWS[2][0], 2.0)])
    frame = adjust(make_bars(), factors, market="CN_A")
    hfq = to_hfq(frame["close_qfq"], 2.0)
    assert hfq.tolist() == pytest.approx((frame["close_raw"] * frame["adj_factor"]).tolist())
    assert hfq.tolist() == pytest.approx([21.0, 22.0, 23.0])


def test_empty_bars_return_empty_frame():
    frame = adjust(pd.DataFrame(columns=["trade_date", "open"]), None, market="CN_A")
    assert frame.empty
    assert "close_qfq" in frame.columns


def test_matches_repository_daily_query(tmp_path):
    """与现有查询层前/后复权对账：两者锚点口径相同，应逐点一致。"""
    db = make_db(tmp_path)
    try:
        repo = Repository(db)
        bars = make_bars()
        bars.insert(0, "symbol", "600519.SH")
        factors = make_factors([(r[0], 1.0) for r in ROWS[:2]] + [(ROWS[2][0], 2.0)])
        factors.insert(0, "symbol", "600519.SH")
        repo.upsert_bars("CN_A", bars, source="test")
        repo.upsert_adj("CN_A", factors, source="test")

        raw_bars = pd.read_sql_query("SELECT * FROM bar_daily", db.connect())
        raw_factors = pd.read_sql_query("SELECT * FROM bar_adj_factor", db.connect())
        frame = adjust(raw_bars, raw_factors, market="CN_A")

        qfq = repo.daily_query("CN_A", "600519.SH", "2024-01-01", "2024-01-31", price_type="qfq")
        hfq = repo.daily_query("CN_A", "600519.SH", "2024-01-01", "2024-01-31", price_type="hfq")
        for index, row in enumerate(qfq):
            for name in ("open", "high", "low", "close", "pre_close"):
                assert row[name] == pytest.approx(frame[f"{name}_qfq"].iloc[index])
                assert hfq[index][name] == pytest.approx(frame[f"{name}_raw"].iloc[index] * frame["adj_factor"].iloc[index])
            assert abs(row["pct_chg"] - frame["pct_chg"].iloc[index]) < 0.01
    finally:
        db.close_all()
