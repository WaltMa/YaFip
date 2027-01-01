"""派生层自定义指标 DSL：白名单、约束与安全边界。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from yafip.data.derived import dsl, indicators as ind
from yafip.data.derived.dsl import DslError


def make_frame(size: int = 40) -> pd.DataFrame:
    closes = [100.0 + index * 0.5 + (index % 7) for index in range(size)]
    return pd.DataFrame(
        {
            "open": [value - 0.5 for value in closes],
            "high": [value + 1.0 for value in closes],
            "low": [value - 1.0 for value in closes],
            "close": closes,
            "vol": [1000.0 + index for index in range(size)],
            "amount": [value * 1000.0 for value in closes],
        }
    )


def test_window_functions_match_builtin_implementations():
    frame = make_frame()
    close = frame["close"]
    same = lambda expr, expected: dsl.evaluate(expr, frame).tolist() == pytest.approx(expected.tolist(), nan_ok=True)  # noqa: E731
    assert same("MA(CLOSE,5)", ind.ma(close, 5))
    assert same("EMA(CLOSE,12)", ind.ema(close, 12))
    assert same("STD(CLOSE,20)", ind.std(close, 20))
    assert same("SMA(CLOSE,3,1)", ind.sma(close, 3, 1))
    assert same("HHV(HIGH,9)", ind.hhv(frame["high"], 9))
    assert same("LLV(LOW,9)", ind.llv(frame["low"], 9))
    assert same("REF(CLOSE,1)", ind.ref(close, 1))


def test_arithmetic_fields_and_functions():
    frame = make_frame()
    closes = frame["close"].to_numpy()
    assert dsl.evaluate("CLOSE*2+1", frame).tolist() == pytest.approx((closes * 2 + 1).tolist())
    assert dsl.evaluate("(CLOSE+OPEN)/2", frame).tolist() == pytest.approx(((closes + frame["open"].to_numpy()) / 2).tolist())
    assert dsl.evaluate("CLOSE - CLOSE + 1", frame).tolist() == pytest.approx([1.0] * len(frame))
    assert dsl.evaluate("-CLOSE + CLOSE", frame).tolist() == pytest.approx([0.0] * len(frame))
    assert dsl.evaluate("ABS(CLOSE-OPEN)", frame).tolist() == pytest.approx([0.5] * len(frame))
    assert dsl.evaluate("MAX(HIGH, REF(CLOSE,1))", frame).tolist()[1:] == pytest.approx(
        [max(a, b) for a, b in zip(frame["high"].tolist()[1:], closes[:-1])]
    )
    assert dsl.evaluate("MIN(LOW, CLOSE)", frame).tolist() == pytest.approx(frame["low"].tolist())
    assert dsl.evaluate("MAX(CLOSE, 150)", frame).tolist() == pytest.approx([max(value, 150.0) for value in closes])
    di = ((frame["high"] + frame["low"] + 2 * frame["close"]) / 4).to_numpy()
    assert dsl.evaluate("DI", frame).tolist() == pytest.approx(di.tolist())
    assert dsl.evaluate("VOL*AMOUNT", frame).tolist() == pytest.approx((frame["vol"] * frame["amount"]).tolist())
    cross = dsl.evaluate("CROSS(MA(CLOSE,5), MA(CLOSE,20))", frame)
    assert cross.iloc[20:].isin([0.0, 1.0]).all() and cross.isna().sum() == 20
    # 纯数字表达式广播成序列
    assert dsl.evaluate("1+2", frame).tolist() == [3.0] * len(frame)


def test_lower_case_and_whitespace_are_accepted():
    frame = make_frame()
    assert dsl.evaluate("  ma( close ,5 )", frame).tolist() == pytest.approx(
        dsl.evaluate("MA(CLOSE,5)", frame).tolist(), nan_ok=True
    )


@pytest.mark.parametrize(
    "expr, reason",
    [
        ("", "不能为空"),
        ("MA(CLOSE)", "参数"),
        ("MA(CLOSE, 5, 3)", "参数"),
        ("MA(CLOSE, N)", "未知字段"),
        ("MA(CLOSE, 2.5)", "整数常量"),
        ("MA(CLOSE, 0)", "取值应在"),
        ("MA(CLOSE, 1001)", "取值应在"),
        ("MA(1,5)", "第一个参数必须是序列"),
        ("REF(2,1)", "第一个参数必须是序列"),
        ("1/0", "求值失败"),
        ("SMA(CLOSE, 3, 5)", "权重"),
        ("CROSS(CLOSE)", "参数"),
        ("CROSS(CLOSE, 1)", "序列"),
        ("SIN(CLOSE)", "未知函数"),
        ("VWAP", "未知字段"),
        ("CLOSE.price", "无法识别的字符"),
        ("CLOSE; DROP TABLE x", "无法识别的字符"),
        ("__import__('os')", "无法识别的字符"),
        ("MA(CLOSE,5))", "多余内容"),
        ("MA(CLOSE,5", "右括号"),
        ("MA(CLOSE,5) CLOSE", "多余内容"),
        ("1 +", "不完整"),
        ("MA(CLOSE," + "(" * 8 + "1" + ")" * 8 + ")", "括号深度"),
        ("ABS(1)+" * 51 + "1", "函数调用次数"),
        ("CLOSE+" * 120 + "1", "长度"),
    ],
)
def test_invalid_expressions_are_rejected_in_chinese(expr, reason):
    with pytest.raises(DslError, match=reason):
        dsl.describe(expr)


def test_limits_boundaries_are_inclusive():
    dsl.describe("MA(CLOSE,1)")
    dsl.describe("MA(CLOSE,1000)")
    dsl.describe("+".join(["ABS(1)"] * dsl.MAX_CALLS))
    dsl.describe("(" * dsl.MAX_DEPTH + "CLOSE" + ")" * dsl.MAX_DEPTH)
    with pytest.raises(DslError, match="括号深度"):
        dsl.describe("(" * (dsl.MAX_DEPTH + 1) + "CLOSE" + ")" * (dsl.MAX_DEPTH + 1))
    with pytest.raises(DslError, match="函数调用次数"):
        dsl.describe("+".join(["ABS(1)"] * (dsl.MAX_CALLS + 1)))
    with pytest.raises(DslError, match="长度"):
        dsl.describe("CLOSE+" * 100 + "CLOSE" * 10)


def test_division_by_zero_does_not_raise():
    values = dsl.evaluate("CLOSE/(MA(CLOSE,5)-MA(CLOSE,5))", make_frame())
    assert len(values) == 40


def test_runtime_arithmetic_errors_are_wrapped_as_dsl_error():
    """语法合法但必然求值失败的表达式（如 1/0）不得以 ZeroDivisionError 冒到 500。"""
    with pytest.raises(DslError, match="求值失败"):
        dsl.evaluate("1/0", make_frame())


def test_custom_indicator_through_compute():
    frame = make_frame()
    frame["bar_date"] = ["2024-01-01"] * len(frame)
    result = ind.compute([{"id": "c1", "kind": "CUSTOM", "def_id": "d1"}], frame, exprs={"d1": "MA(CLOSE,5)/CLOSE"})
    expected = ind.ma(frame["close"], 5) / frame["close"]
    assert result["c1"][4:] == pytest.approx(expected.tolist()[4:])
    with pytest.raises(DslError):
        ind.compute([{"id": "c2", "kind": "CUSTOM", "def_id": "d1"}], frame, exprs={"d1": "SIN(CLOSE)"})


def test_dsl_module_does_not_use_eval_or_exec():
    source = Path(dsl.__file__).read_text(encoding="utf-8")
    assert "eval(" not in source
    assert "exec(" not in source
