"""派生层指标引擎：富途口径的内置指标、边界与空值处理。"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from yafip.data.derived import indicators as ind
from yafip.data.derived.errors import DerivedParamError


def make_frame(closes, highs=None, lows=None, vols=None, dates=None) -> pd.DataFrame:
    size = len(closes)
    closes = np.asarray(closes, dtype="float64")
    return pd.DataFrame(
        {
            "bar_date": dates or [f"2024-01-{index + 1:02d}" for index in range(size)],
            "open": closes - 0.5,
            "high": closes + 1.0 if highs is None else np.asarray(highs, dtype="float64"),
            "low": closes - 1.0 if lows is None else np.asarray(lows, dtype="float64"),
            "close": closes,
            "vol": np.ones(size) if vols is None else np.asarray(vols, dtype="float64"),
            "amount": closes * 10.0,
        }
    )


def ema_reference(values, n: int) -> list[float]:
    """独立实现：Y[0]=X[0]，Y = Y[-1] + 2/(N+1) × (X − Y[-1])。"""
    out = []
    for index, value in enumerate(values):
        out.append(value if index == 0 else out[-1] + 2.0 / (n + 1.0) * (value - out[-1]))
    return out


def test_ma_rolling_mean_and_min_periods():
    values = ind.ma(pd.Series([1.0, 2.0, 3.0, 4.0, 5.0, 6.0]), 3)
    assert values.tolist()[2:] == pytest.approx([2.0, 3.0, 4.0, 5.0])
    assert pd.isna(values.tolist()[:2]).all()


def test_ema_starts_from_first_value():
    values = ind.ema(pd.Series([1.0, 2.0, 3.0, 4.0]), 3).tolist()
    assert values == pytest.approx([1.0, 1.5, 2.25, 3.125])
    closes = list(range(1, 31))
    assert ind.ema(pd.Series(closes, dtype="float64"), 12).tolist() == pytest.approx(ema_reference(closes, 12))


def test_std_is_population_ddof_zero():
    values = ind.std(pd.Series([1.0, 2.0, 3.0, 4.0]), 3).tolist()
    assert values[2] == pytest.approx(math.sqrt(2.0 / 3.0))
    assert values[2] != pytest.approx(1.0)  # 样本标准差（ddof=1）才是 1.0


def test_sma_uses_tdx_recursion():
    values = ind.sma(pd.Series([3.0, 6.0, 9.0]), 3, 1).tolist()
    # Y0=3；Y1=(1×6+2×3)/3=4；Y2=(1×9+2×4)/3=17/3
    assert values == pytest.approx([3.0, 4.0, 17.0 / 3.0])


def test_cross_and_ref():
    left = pd.Series([1.0, 2.0, 3.0, 2.0, 1.0])
    assert ind.cross(left, pd.Series([2.0] * 5)).tolist()[1:] == [0.0, 1.0, 0.0, 0.0]
    assert pd.isna(ind.ref(left, 1).tolist()[:1]).all() and ind.ref(left, 1).tolist()[1] == 1.0
    flat = pd.Series([1.0, 1.0, 1.0])
    assert pd.isna(ind.cross(flat, flat).iloc[0]) and ind.cross(flat, flat).tolist()[1:] == [0.0, 0.0]


def test_builtin_definitions_expose_schema_without_callables():
    items = ind.builtin_definitions()
    assert {item["kind"] for item in items} == {"MA", "BOLL", "VOL_MA", "MACD", "KDJ", "RSI"}
    ma = next(item for item in items if item["kind"] == "MA")
    assert ma["id"] == "builtin.MA" and ma["builtin"] is True
    assert ma["param_schema"]["N"] == {"min": 5, "max": 250, "default": 20, "int": True}
    assert all("compute" not in item for item in items)
    assert all(item["param_schema"]["N"]["max"] == 250 for item in items if item["kind"] in ("MA", "BOLL"))


def test_ma_indicator_output_and_param_bounds():
    frame = make_frame([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
    result = ind.compute([{"id": "m5", "kind": "MA", "params": {"N": 5}}], frame)
    assert result["m5"] == [None, None, None, None, 3.0, 4.0, 5.0]
    for bad in ({"N": 4}, {"N": 251}, {"N": 20.5}, {"N": "20"}, {"X": 1}):
        with pytest.raises(DerivedParamError):
            ind.compute([{"kind": "MA", "params": bad}], frame)
    # 不传 params 用默认值；未指定 id 时用「类型(参数)」作键
    default = ind.compute([{"kind": "MA"}], make_frame([float(i) for i in range(30)]))
    assert list(default) == ["MA(N=20)"]
    assert default["MA(N=20)"][-1] == pytest.approx(sum(range(10, 30)) / 20.0)


def test_boll_bands():
    frame = make_frame([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    band = ind.compute([{"id": "b", "kind": "BOLL", "params": {"N": 5, "K": 2}}], frame)["b"]
    assert list(band) == ["upper", "mid", "lower"]
    assert band["mid"] == [None, None, None, None, 3.0, 4.0]
    # 1..5 的总体标准差为 √2
    deviation = 2.0 * math.sqrt(2.0)
    assert band["upper"][4] == pytest.approx(3.0 + deviation)
    assert band["lower"][4] == pytest.approx(3.0 - deviation)


def test_vol_ma():
    frame = make_frame([1.0, 1.0, 1.0, 1.0], vols=[1.0, 2.0, 3.0, 4.0])
    assert ind.compute([{"id": "v", "kind": "VOL_MA", "params": {"N": 2}}], frame)["v"] == [None, 1.5, 2.5, 3.5]


def test_macd_uses_average_price_source_and_unscaled_histogram():
    # high=close+1、low=close−1 时 DI=(H+L+2C)/4 恰好等于收盘价，便于手算
    closes = [float(value) for value in range(1, 31)]
    frame = make_frame(closes)
    result = ind.compute([{"id": "macd", "kind": "MACD"}], frame)["macd"]
    assert list(result) == ["dif", "dea", "hist"]
    dif = [a - b for a, b in zip(ema_reference(closes, 12), ema_reference(closes, 26))]
    dea = ema_reference(dif, 9)
    assert result["dif"][:24] == [None] * 24  # 不足 26 根不用部分数据凑数
    assert result["dif"][25:] == pytest.approx(dif[25:])
    assert result["dea"][25:] == pytest.approx(dea[25:])
    # 柱值 = DIF − DEA，不乘 2
    assert result["hist"][25:] == pytest.approx([a - b for a, b in zip(dif[25:], dea[25:])])
    # 价格源不是收盘价：最高价随收盘价放大时 DI 不再等于收盘价，DIF 随之改变
    # （把最高价整体平移一个常数会被快慢 EMA 之差抵消，不能用来验证价格源）
    shifted = ind.compute([{"id": "macd", "kind": "MACD"}], make_frame(closes, highs=[v * 2 for v in closes]))["macd"]
    assert shifted["dif"][-1] != pytest.approx(result["dif"][-1])


def test_macd_rejects_fast_not_less_than_slow():
    frame = make_frame([float(value) for value in range(1, 31)])
    with pytest.raises(DerivedParamError, match="快线"):
        ind.compute([{"kind": "MACD", "params": {"fast": 26, "slow": 12}}], frame)


def test_kdj_seeds_with_fifty():
    # 前 9 根：RSV=(11−8)/(12−8)×100=75；第 10 根起最高价抬高到 14，RSV=50
    frame = make_frame([11.0] * 12, highs=[12.0] * 9 + [14.0] * 3, lows=[8.0] * 12)
    result = ind.compute([{"id": "k", "kind": "KDJ"}], frame)["k"]
    assert list(result) == ["k", "d", "j"]
    assert result["k"][:8] == [None] * 8  # RSV 需要 9 根
    first_rsv = 75.0
    first_k = 50.0 + (1.0 / 3.0) * (first_rsv - 50.0)
    first_d = 50.0 + (1.0 / 3.0) * (first_k - 50.0)
    second_k = first_k + (1.0 / 3.0) * (50.0 - first_k)
    assert result["k"][8:10] == pytest.approx([first_k, second_k])
    assert result["d"][8] == pytest.approx(first_d)
    assert result["j"][8] == pytest.approx(3.0 * first_k - 2.0 * first_d)
    # 初值 50 而不是首个 RSV（75）
    assert result["k"][8] != pytest.approx(first_rsv)


def test_kdj_flat_window_returns_null():
    frame = make_frame([10.0] * 5, highs=[10.0] * 5, lows=[10.0] * 5)
    result = ind.compute([{"id": "k", "kind": "KDJ", "params": {"N": 3}}], frame)["k"]
    assert result["k"][2:] == [None, None, None]


def test_rsi_uses_simple_rolling_average():
    frame = make_frame([10.0, 11.0, 12.0, 11.0, 10.0, 13.0])
    result = ind.compute([{"id": "r", "kind": "RSI", "params": {"N1": 3, "N2": 4, "N3": 5}}], frame)["r"]
    assert list(result) == ["rsi1", "rsi2", "rsi3"]
    # 简单滚动平均：涨幅均值 / 涨跌幅绝对值均值（Wilder 平滑会得到不同数值）
    assert result["rsi1"] == [None, None, None, pytest.approx(200.0 / 3.0), pytest.approx(100.0 / 3.0), pytest.approx(60.0)]
    assert result["rsi2"][4:] == pytest.approx([50.0, 200.0 / 3.0])
    assert result["rsi3"][5:] == pytest.approx([500.0 / 7.0])
    flat = make_frame([10.0] * 5)
    assert ind.compute([{"id": "r", "kind": "RSI", "params": {"N1": 3}}], flat)["r"]["rsi1"][3:] == [None, None]


def test_indicator_values_before_start_are_null():
    dates = ["2004-12-24", "2004-12-25", "2004-12-28", "2004-12-29", "2004-12-30", "2005-01-03"]
    frame = make_frame([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], dates=dates)
    # 第 5 根（2004-12-30）本可算出均值 3，但早于指标起点，返回 null
    assert ind.compute([{"id": "m", "kind": "MA", "params": {"N": 5}}], frame)["m"] == [None, None, None, None, None, 4.0]


def test_duplicate_ids_unknown_kind_and_bad_instance_are_rejected():
    frame = make_frame([1.0, 2.0, 3.0])
    with pytest.raises(DerivedParamError, match="重复"):
        ind.compute([{"id": "x", "kind": "MA", "params": {"N": 5}}, {"id": "x", "kind": "VOL_MA"}], frame)
    with pytest.raises(DerivedParamError, match="未知指标"):
        ind.compute([{"kind": "CCI"}], frame)
    with pytest.raises(DerivedParamError, match="def_id"):
        ind.compute([{"kind": "CUSTOM", "id": "c"}], frame)
    with pytest.raises(DerivedParamError, match="对象"):
        ind.compute(["MA"], frame)


def test_compute_each_isolates_instance_errors():
    """compute_each：单实例错误进 errors，其余照常；请求级错误与严格 compute 行为不变。"""
    frame = make_frame([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
    series, errors = ind.compute_each(
        [
            {"id": "m5", "kind": "MA", "params": {"N": 5}},
            {"id": "bad1", "kind": "CCI"},
            {"id": "bad2", "kind": "MA", "params": {"N": 4}},
            {"id": "macd", "kind": "MACD", "params": {"fast": 30, "slow": 26, "signal": 9}},
        ],
        frame,
    )
    assert series["m5"] == [None, None, None, None, 3.0, 4.0, 5.0]
    assert [item["id"] for item in errors] == ["bad1", "bad2", "macd"]
    assert [item["index"] for item in errors] == [1, 2, 3]
    assert "未知指标" in errors[0]["message"]
    assert "取值应在" in errors[1]["message"]
    assert "快线" in errors[2]["message"]
    # 请求级错误仍抛出：元素不是对象 / 可解析实例 id 重复
    with pytest.raises(DerivedParamError, match="对象"):
        ind.compute_each(["MA"], frame)
    with pytest.raises(DerivedParamError, match="重复"):
        ind.compute_each([{"id": "x", "kind": "MA"}, {"id": "x", "kind": "VOL_MA"}], frame)
    # 严格 compute 对同类输入仍抛错（导出路径不变）
    with pytest.raises(DerivedParamError, match="未知指标"):
        ind.compute([{"kind": "CCI"}], frame)
    assert ind.compute([{"id": "m5", "kind": "MA", "params": {"N": 5}}], frame) == series
