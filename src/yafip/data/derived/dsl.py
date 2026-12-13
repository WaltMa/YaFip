"""自定义指标 DSL：白名单函数 + 四则运算，递归下降解析成 AST 后用 pandas 求值。

安全边界：
- 只识别数字、白名单字段、白名单函数与 `+ - * / ( ) ,`；
- 窗口参数必须是 1–MAX_WINDOW 的整数常量；
- 表达式长度 ≤ MAX_LENGTH，括号深度 ≤ MAX_DEPTH，函数调用总数 ≤ MAX_CALLS；
- 不使用 eval / exec，语法上不存在属性访问。
"""
from __future__ import annotations

import re
from typing import Any, Callable

import numpy as np
import pandas as pd

from yafip.data.derived import indicators as base
from yafip.data.derived.errors import DerivedParamError

MAX_LENGTH = 500
MAX_DEPTH = 8
MAX_CALLS = 50
MAX_WINDOW = 1000

FIELD_COLUMNS = {
    "CLOSE": "close",
    "OPEN": "open",
    "HIGH": "high",
    "LOW": "low",
    "VOL": "vol",
    "AMOUNT": "amount",
}
# DI=(最高+最低+2×收盘)/4，与内置 MACD 共用同一价格源
DI = "DI"


def _di(frame: pd.DataFrame) -> pd.Series:
    return (frame["high"] + frame["low"] + 2.0 * frame["close"]) / 4.0


def _elementwise(left: Any, right: Any, function: Callable) -> Any:
    """两个参数逐元素运算；允许一侧是数字常量。"""
    if not isinstance(left, pd.Series) and not isinstance(right, pd.Series):
        return float(function(left, right))
    if isinstance(left, pd.Series):
        index = left.index
    else:
        index = right.index
    a = left.to_numpy(dtype="float64") if isinstance(left, pd.Series) else float(left)
    b = right.to_numpy(dtype="float64") if isinstance(right, pd.Series) else float(right)
    return pd.Series(function(a, b), index=index, dtype="float64")


def _cross(left: Any, right: Any) -> pd.Series:
    if not isinstance(left, pd.Series) or not isinstance(right, pd.Series):
        raise DslError("CROSS 的两个参数都必须是序列")
    return base.cross(left, right)


# 窗口类函数：(窗口参数个数, 求值函数)；除第一个参数（序列）外都必须是数字常量
WINDOW_FUNCTIONS: dict[str, tuple[int, Callable]] = {
    "REF": (1, base.ref),
    "MA": (1, base.ma),
    "EMA": (1, base.ema),
    "STD": (1, base.std),
    "HHV": (1, base.hhv),
    "LLV": (1, base.llv),
    "SMA": (2, base.sma),
}
SERIES_FUNCTIONS: dict[str, tuple[int, Callable]] = {
    "CROSS": (2, _cross),
    "ABS": (1, abs),
    "MAX": (2, np.maximum),
    "MIN": (2, np.minimum),
}

_TOKEN = re.compile(r"(?P<number>\d+(?:\.\d+)?)|(?P<name>[A-Za-z_][A-Za-z0-9_]*)|(?P<symbol>[+\-*/(),])")


class DslError(DerivedParamError):
    """自定义指标表达式不合法。"""


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(text):
        if text[position].isspace():
            position += 1
            continue
        match = _TOKEN.match(text, position)
        if match is None:
            raise DslError(f"表达式含无法识别的字符（位置 {position + 1}）")
        kind = match.lastgroup or ""
        tokens.append((kind, match.group(kind)))
        position = match.end()
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.tokens = tokens
        self.position = 0
        self.depth = 0
        self.calls = 0

    def peek(self) -> str | None:
        return self.tokens[self.position][1] if self.position < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.tokens[self.position]
        self.position += 1
        return token

    def parse(self):
        node = self.expression()
        if self.position != len(self.tokens):
            raise DslError(f"表达式在「{self.peek()}」附近有多余内容")
        return node

    def expression(self):
        node = self.term()
        while self.peek() in ("+", "-"):
            operator = self.take()[1]
            node = ("bin", operator, node, self.term())
        return node

    def term(self):
        node = self.factor()
        while self.peek() in ("*", "/"):
            operator = self.take()[1]
            node = ("bin", operator, node, self.factor())
        return node

    def factor(self):
        if self.peek() in ("+", "-"):
            operator = self.take()[1]
            inner = self.factor()
            return ("neg", inner) if operator == "-" else inner
        return self.atom()

    def atom(self):
        if self.position >= len(self.tokens):
            raise DslError("表达式不完整")
        if self.peek() == "(":
            self.open()
            node = self.expression()
            self.close()
            return node
        kind, text = self.take()
        if kind == "number":
            return ("num", float(text))
        if kind == "name":
            name = text.upper()
            if self.peek() == "(":
                return self.call(name)
            if name not in FIELD_COLUMNS and name != DI:
                raise DslError(f"未知字段：{name}")
            return ("field", name)
        raise DslError(f"表达式在「{text}」附近不合法")

    def call(self, name: str):
        if name not in WINDOW_FUNCTIONS and name not in SERIES_FUNCTIONS:
            raise DslError(f"未知函数：{name}")
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise DslError(f"函数调用次数不能超过 {MAX_CALLS}")
        self.open()
        arguments = [self.expression()]
        while self.peek() == ",":
            self.take()
            arguments.append(self.expression())
        self.close()
        return ("call", name, arguments)

    def open(self) -> None:
        self.take()
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise DslError(f"括号深度不能超过 {MAX_DEPTH}")

    def close(self) -> None:
        if self.peek() != ")":
            raise DslError("表达式不完整：缺少右括号")
        self.take()
        self.depth -= 1


def _window_value(node, label: str) -> int:
    if node[0] != "num" or int(node[1]) != node[1]:
        raise DslError(f"{label} 必须是整数常量")
    value = int(node[1])
    if not (1 <= value <= MAX_WINDOW):
        raise DslError(f"{label} 取值应在 1–{MAX_WINDOW}")
    return value


def _has_field(node) -> bool:
    """AST 是否引用了行情字段（用于判断实参是否为序列表达式）。"""
    kind = node[0]
    if kind == "field":
        return True
    if kind == "call":
        return any(_has_field(item) for item in node[2])
    if kind == "bin":
        return _has_field(node[2]) or _has_field(node[3])
    if kind == "neg":
        return _has_field(node[1])
    return False


def _validate(node) -> None:
    """结构校验：参数个数、窗口参数必须是整数常量、序列实参必须引用字段。"""
    if node[0] == "call":
        name, arguments = node[1], node[2]
        if name in WINDOW_FUNCTIONS:
            expected = WINDOW_FUNCTIONS[name][0] + 1
            if len(arguments) != expected:
                raise DslError(f"{name} 需要 {expected} 个参数")
            if not _has_field(arguments[0]):
                raise DslError(f"{name} 的第一个参数必须是序列（字段或函数结果）")
            for item in arguments[1:]:
                _window_value(item, f"{name} 的窗口参数")
            if name == "SMA":
                n, m = int(arguments[1][1]), int(arguments[2][1])
                if m > n:
                    raise DslError("SMA 的权重 M 不能大于周期 N")
        else:
            expected = SERIES_FUNCTIONS[name][0]
            if len(arguments) != expected:
                raise DslError(f"{name} 需要 {expected} 个参数")
            if name == "CROSS" and any(not _has_field(item) for item in arguments):
                raise DslError("CROSS 的两个参数都必须是序列")
        for item in arguments:
            _validate(item)
    elif node[0] == "bin":
        _validate(node[2])
        _validate(node[3])
    elif node[0] == "neg":
        _validate(node[1])


def parse(expr: str):
    """解析并做语法层约束校验，返回 AST；不合法抛 DslError（中文原因）。"""
    if not isinstance(expr, str) or not expr.strip():
        raise DslError("表达式不能为空")
    if len(expr) > MAX_LENGTH:
        raise DslError(f"表达式长度不能超过 {MAX_LENGTH} 个字符")
    node = _Parser(_tokenize(expr)).parse()
    _validate(node)
    return node


def _evaluate(node, frame: pd.DataFrame):
    kind = node[0]
    if kind == "num":
        return node[1]
    if kind == "field":
        return _di(frame) if node[1] == DI else frame[FIELD_COLUMNS[node[1]]]
    if kind == "neg":
        return -_evaluate(node[1], frame)
    if kind == "bin":
        left, right = _evaluate(node[2], frame), _evaluate(node[3], frame)
        operator = node[1]
        if operator == "+":
            return left + right
        if operator == "-":
            return left - right
        if operator == "*":
            return left * right
        return left / right
    name, arguments = node[1], node[2]
    values = [_evaluate(item, frame) for item in arguments]
    if name in WINDOW_FUNCTIONS:
        if name == "SMA":
            return WINDOW_FUNCTIONS[name][1](values[0], int(arguments[1][1]), int(arguments[2][1]))
        return WINDOW_FUNCTIONS[name][1](values[0], int(arguments[1][1]))
    return SERIES_FUNCTIONS[name][1](*values)


def evaluate(expr: str, frame: pd.DataFrame) -> pd.Series:
    """在行情序列上求值，返回与 frame 等长的 Series。"""
    node = parse(expr)
    try:
        value = _evaluate(node, frame)
    except DslError:
        raise
    except Exception as exc:  # noqa: BLE001 - 用户表达式求值异常统一转为参数错误
        raise DslError(f"表达式求值失败：{type(exc).__name__}: {exc}") from None
    if not isinstance(value, pd.Series):
        value = pd.Series([value] * len(frame), index=frame.index, dtype="float64")
    return value.astype("float64")


def _probe_frame(size: int = 8) -> pd.DataFrame:
    """创建/更新定义时的确定性试算样本（不依赖数据库）。"""
    closes = [10.0 + index for index in range(size)]
    return pd.DataFrame(
        {
            "open": [value - 0.1 for value in closes],
            "high": [value + 0.5 for value in closes],
            "low": [value - 0.5 for value in closes],
            "close": closes,
            "vol": [1000.0 + index for index in range(size)],
            "amount": [10000.0 + index for index in range(size)],
        }
    )


def describe(expr: str) -> None:
    """解析 + 结构校验 + 样例试算（创建/更新定义时使用）。

    试算用于拦截 `1/0` 这类语法合法但必然求值失败的表达式，
    避免保存后所有引用该定义的请求都变成 500。
    """
    node = parse(expr)
    try:
        _evaluate(node, _probe_frame())
    except DslError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DslError(f"表达式求值失败：{type(exc).__name__}: {exc}") from None
