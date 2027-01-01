"""指标引擎：内置指标按富途口径实时计算，不物化。

基础函数（MA/EMA/SMA/STD/HHV/LLV/REF）同时供自定义指标 DSL 复用。
- EMA：Y[0]=X[0]，之后 Y = Y[-1] + 2/(N+1) × (X − Y[-1])；
- STD：总体标准差（ddof=0）；
- 不足周期数返回 NaN（对外为 null），分母为 0 也返回 NaN，不返回 inf；
- 指标值在 INDICATOR_START 之前一律为 null（行情本身不截断，由调用方处理）。
"""
from __future__ import annotations

import math
from typing import Any, Callable

import numpy as np
import pandas as pd

from yafip.data.derived.errors import DerivedParamError

INDICATOR_START = "2005-01-01"
# 内置公式 / 指标定义 / 原始层指纹组成版本：任一口径变更时必须递增。
# 参与 data_version 计算，并用于过期判定（derived_state.config_version 与当前值
# 不一致即视为过期，避免指纹算法升级后新旧指纹不可比却不被发现）。
# futu-3：原始层指纹精度提升到 0.001 并改为四舍五入（state.BAR_SCALES / _scaled）。
CONFIG_VERSION = "futu-3"
INDICATOR_SAMPLE_BARS = 60
MACD_ORDER_MESSAGE = "MACD 的快线周期 fast 必须小于慢线周期 slow"


# ---------------------------------------------------------------------------
# 基础函数（DSL 共用）
# ---------------------------------------------------------------------------
def ma(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).mean()


def ema(series: pd.Series, n: int) -> pd.Series:
    """首个有效值起递推：Y[0]=X[0]，alpha=2/(N+1)。"""
    return series.ewm(span=n, adjust=False).mean()


def sma(series: pd.Series, n: int, m: int) -> pd.Series:
    """通达信 SMA(X,N,M)：Y = (M×X + (N−M)×Y[-1]) / N，首值取首个有效值。"""
    return series.ewm(alpha=m / n, adjust=False).mean()


def std(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).std(ddof=0)


def hhv(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).max()


def llv(series: pd.Series, n: int) -> pd.Series:
    return series.rolling(n, min_periods=n).min()


def ref(series: pd.Series, n: int) -> pd.Series:
    return series.shift(n)


def cross(left: pd.Series, right: pd.Series) -> pd.Series:
    """上穿：当前 left > right 且前一周期 left <= right；前值缺失时为 NaN。"""
    previous_left, previous_right = left.shift(1), right.shift(1)
    known = previous_left.notna() & previous_right.notna()
    hit = (left > right) & (previous_left <= previous_right)
    return hit.astype("float64").where(known)


# ---------------------------------------------------------------------------
# 内置指标定义
# ---------------------------------------------------------------------------
def _def(name: str, label: str, panel: str, outputs: list[str], schema: dict, compute: Callable) -> dict[str, Any]:
    return {
        "id": f"builtin.{name}",
        "kind": name,
        "name": label,
        "panel": panel,
        "outputs": outputs,
        "param_schema": schema,
        "defaults": {key: meta["default"] for key, meta in schema.items()},
        "compute": compute,
    }


def _window(low: int, high: int, default: int) -> dict[str, Any]:
    return {"min": low, "max": high, "default": default, "int": True}


def _ma(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    return {"ma": ma(frame["close"], params["N"])}


def _boll(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    mid = ma(frame["close"], params["N"])
    deviation = std(frame["close"], params["N"]) * params["K"]
    return {"upper": mid + deviation, "mid": mid, "lower": mid - deviation}


def _vol_ma(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    return {"vol_ma": ma(frame["vol"], params["N"])}


def _enough(index: pd.Index, count: int) -> pd.Series:
    """前 count−1 根为 False：不足周期数时不输出。"""
    flag = pd.Series(False, index=index)
    if count > 0:
        flag.iloc[count - 1:] = True
    return flag


def _macd(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    if params["fast"] >= params["slow"]:
        raise DerivedParamError(MACD_ORDER_MESSAGE)
    # 富途口径：价格源为平均指数 DI=(最高+最低+2×收盘)/4
    average = (frame["high"] + frame["low"] + 2.0 * frame["close"]) / 4.0
    dif = ema(average, params["fast"]) - ema(average, params["slow"])
    dea = ema(dif, params["signal"])
    enough = _enough(frame.index, params["slow"])
    return {"dif": dif.where(enough), "dea": dea.where(enough), "hist": (dif - dea).where(enough)}


def _seeded(series: pd.Series, alpha: float, seed: float) -> pd.Series:
    """以 seed 作为「前一个值」做递推：Y = Y[-1] + alpha × (X − Y[-1])；X 缺失时跳过。"""
    values = series.to_numpy(dtype="float64")
    out = np.full(len(values), np.nan)
    previous = seed
    for index, current in enumerate(values):
        if math.isnan(current):
            continue
        previous += alpha * (current - previous)
        out[index] = previous
    return pd.Series(out, index=series.index)


def _kdj(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    lowest = llv(frame["low"], params["N"])
    highest = hhv(frame["high"], params["N"])
    width = highest - lowest
    rsv = ((frame["close"] - lowest) / width.where(width != 0)) * 100.0
    # 富途口径：K、D 的初值取 50；递推系数与通达信 SMA(X,3,1) 一致
    k = _seeded(rsv, 1.0 / params["M1"], 50.0)
    d = _seeded(k, 1.0 / params["M2"], 50.0)
    return {"k": k, "d": d, "j": 3.0 * k - 2.0 * d}


def _rsi(frame: pd.DataFrame, params: dict) -> dict[str, pd.Series]:
    # 富途口径：N 日内「涨幅的平均值 / 涨跌幅绝对值的平均值」，简单滚动平均
    delta = frame["close"].diff()
    up = delta.clip(lower=0.0)
    absolute = delta.abs()
    result: dict[str, pd.Series] = {}
    # 三条线按快/中/慢固定命名（rsi1/2/3），避免三个周期相同时键冲突
    for key, name in (("N1", "rsi1"), ("N2", "rsi2"), ("N3", "rsi3")):
        n = params[key]
        gain = up.rolling(n, min_periods=n).mean()
        loss = absolute.rolling(n, min_periods=n).mean()
        result[name] = 100.0 * gain / loss.where(loss != 0)
    return result


BUILTIN_INDICATORS: list[dict[str, Any]] = [
    _def("MA", "均线", "main", ["ma"], {"N": _window(5, 250, 20)}, _ma),
    _def(
        "BOLL",
        "布林带",
        "main",
        ["upper", "mid", "lower"],
        {"N": _window(5, 250, 20), "K": {"min": 0.1, "max": 5.0, "default": 2.0, "int": False}},
        _boll,
    ),
    _def("VOL_MA", "成交量均线", "sub", ["vol_ma"], {"N": _window(2, 250, 5)}, _vol_ma),
    _def(
        "MACD",
        "指数平滑异同移动平均线",
        "sub",
        ["dif", "dea", "hist"],
        {
            "fast": _window(2, 100, 12),
            "slow": _window(2, 200, 26),
            "signal": _window(2, 100, 9),
        },
        _macd,
    ),
    _def(
        "KDJ",
        "随机指标",
        "sub",
        ["k", "d", "j"],
        {"N": _window(2, 250, 9), "M1": _window(1, 100, 3), "M2": _window(1, 100, 3)},
        _kdj,
    ),
    _def(
        "RSI",
        "相对强弱指标",
        "sub",
        ["rsi1", "rsi2", "rsi3"],
        {"N1": _window(2, 250, 6), "N2": _window(2, 250, 12), "N3": _window(2, 250, 24)},
        _rsi,
    ),
]
BUILTIN_BY_KIND: dict[str, dict[str, Any]] = {str(spec["kind"]): spec for spec in BUILTIN_INDICATORS}


def builtin_definitions() -> list[dict[str, Any]]:
    """给 API 用的内置指标定义（不含计算函数）。"""
    items = []
    for spec in BUILTIN_INDICATORS:
        item = {key: value for key, value in spec.items() if key != "compute"}
        item["builtin"] = True
        items.append(item)
    return items


def validate_params(spec: dict[str, Any], params: Any) -> dict[str, Any]:
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise DerivedParamError(f"指标 {spec['kind']} 的 params 必须是对象")
    schema = spec["param_schema"]
    unknown = sorted(str(key) for key in params if key not in schema)
    if unknown:
        raise DerivedParamError(f"指标 {spec['kind']} 不支持的参数：{'、'.join(unknown)}")
    result: dict[str, Any] = {}
    for name, meta in schema.items():
        value = params.get(name, meta["default"])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise DerivedParamError(f"指标 {spec['kind']} 的参数 {name} 必须是数字")
        if meta.get("int", True):
            if int(value) != value:
                raise DerivedParamError(f"指标 {spec['kind']} 的参数 {name} 必须是整数")
            value = int(value)
        else:
            value = float(value)
        if not (meta["min"] <= value <= meta["max"]):
            raise DerivedParamError(
                f"指标 {spec['kind']} 的参数 {name} 取值应在 {meta['min']}–{meta['max']}，收到 {value}"
            )
        result[name] = value
    return result


# ---------------------------------------------------------------------------
# 计算入口
# ---------------------------------------------------------------------------
def _to_list(values: pd.Series, dates: np.ndarray) -> list:
    array = values.to_numpy(dtype="float64", copy=True)
    array[dates < INDICATOR_START] = np.nan
    return [float(item) if math.isfinite(item) else None for item in array]


def instance_key(instance: dict[str, Any], params: dict[str, Any]) -> str:
    explicit = instance.get("id")
    if explicit:
        return str(explicit)
    kind = str(instance.get("kind"))
    if instance.get("def_id"):
        return f"CUSTOM({instance['def_id']})"
    rendered = ",".join(f"{key}={params[key]}" for key in sorted(params))
    return f"{kind}({rendered})"


def _resolve(instance: Any) -> tuple[str, dict[str, Any], str, list[str | None]]:
    """校验一个指标实例并返回 (类型, 参数, 输出键, 输出子线列表)；None 表示单输出。"""
    if not isinstance(instance, dict):
        raise DerivedParamError("指标实例必须是对象")
    kind = str(instance.get("kind") or "").upper()
    params: dict[str, Any] = {}
    if kind == "CUSTOM":
        key = instance_key(instance, params)
        outputs: list[str | None] = [None]
    else:
        spec = BUILTIN_BY_KIND.get(kind)
        if spec is None:
            raise DerivedParamError(f"未知指标类型：{kind or '(空)'}")
        params = validate_params(spec, instance.get("params"))
        key = instance_key(instance, params)
        outputs = list(spec["outputs"]) if len(spec["outputs"]) > 1 else [None]
    return kind, params, key, outputs


def instance_columns(instances: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """指标输出列 (实例键, 子线名或 None)，与 compute() 的返回结构一一对应（导出表头用）。"""
    columns: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for instance in instances:
        _kind, _params, key, outputs = _resolve(instance)
        if key in seen:
            raise DerivedParamError(f"指标实例 id 重复：{key}")
        seen.add(key)
        columns.extend((key, name) for name in outputs)
    return columns


def _indicator_frame(bars: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray]:
    """行情列 float64 化（构造指标计算输入帧）与日期数组。"""
    frame = pd.DataFrame(
        {name: bars[name].astype("float64").reset_index(drop=True) for name in ("open", "high", "low", "close", "vol", "amount")}
    )
    dates = bars["bar_date"].astype(str).reset_index(drop=True).to_numpy(dtype=object)
    return frame, dates


def _compute_instance(
    instance: dict[str, Any], frame: pd.DataFrame, dates: np.ndarray, exprs: dict[str, str] | None
) -> tuple[str, Any]:
    kind, params, key, outputs = _resolve(instance)
    if kind == "CUSTOM":
        from yafip.data.derived import dsl  # 延迟导入：dsl 复用本模块的基础函数

        expr = (exprs or {}).get(str(instance.get("def_id") or ""))
        if not expr:
            raise DerivedParamError("自定义指标缺少 def_id 或定义不存在")
        return key, _to_list(dsl.evaluate(expr, frame), dates)
    computed = BUILTIN_BY_KIND[kind]["compute"](frame, params)
    if outputs == [None]:
        return key, _to_list(next(iter(computed.values())), dates)
    return key, {name: _to_list(computed[name], dates) for name in outputs}


def _compute_each(
    instances: list[dict[str, Any]], bars: pd.DataFrame, *, exprs: dict[str, str] | None
) -> tuple[dict[str, Any], list[dict[str, Any]], list[DerivedParamError]]:
    """compute_each 的内部实现：额外返回与 errors 对齐的原始异常（compute 严格模式重抛用）。"""
    if not isinstance(instances, list):
        raise DerivedParamError("indicators 必须是 JSON 数组")
    for instance in instances:
        if not isinstance(instance, dict):
            raise DerivedParamError("指标实例必须是对象")
    keys: set[str] = set()
    for instance in instances:
        try:
            _kind, _params, key, _outputs = _resolve(instance)
        except DerivedParamError:
            continue  # 无法解析的实例不参与查重，进入逐实例错误
        if key in keys:
            raise DerivedParamError(f"指标实例 id 重复：{key}")
        keys.add(key)
    frame, dates = _indicator_frame(bars)
    series: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    raised: list[DerivedParamError] = []
    for index, instance in enumerate(instances):
        try:
            key, value = _compute_instance(instance, frame, dates, exprs)
        except DerivedParamError as exc:
            errors.append(
                {
                    "index": index,
                    "id": str(instance.get("id")) if instance.get("id") else None,
                    "kind": str(instance.get("kind") or ""),
                    "message": str(exc),
                }
            )
            raised.append(exc)
            continue
        series[key] = value
    return series, errors, raised


def compute_each(
    instances: list[dict[str, Any]], bars: pd.DataFrame, *, exprs: dict[str, str] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按指标实例逐个计算：单个实例失败只记入 errors，不影响其他实例。

    bars 需含 bar_date / open / high / low / close / vol / amount，价格列必须是
    当前展示口径（raw / qfq / hfq）的序列。自定义指标通过 exprs（def_id → 表达式）提供公式。
    单输出指标返回与行情等长的数组；多输出指标返回以子线名为键的对象。
    errors 元素为 {index, id, kind, message}（中文原因）；请求级错误仍抛
    DerivedParamError：instances 不是数组、元素不是对象、可解析实例的 id 重复。
    """
    series, errors, _raised = _compute_each(instances, bars, exprs=exprs)
    return series, errors


def compute(instances: list[dict[str, Any]], bars: pd.DataFrame, *, exprs: dict[str, str] | None = None) -> dict:
    """严格计算：任一实例失败即抛出原始异常（导出与内部校验路径使用）。"""
    series, errors, raised = _compute_each(instances, bars, exprs=exprs)
    if errors:
        raise raised[0]
    return series


def validate_semantics(instances: list[dict[str, Any]]) -> None:
    """参数间约束校验（供导出等必须在流式开始前拦截的路径预检）：MACD fast 必须 < slow。"""
    for instance in instances:
        kind, params, _key, _outputs = _resolve(instance)
        if kind == "MACD" and params["fast"] >= params["slow"]:
            raise DerivedParamError(MACD_ORDER_MESSAGE)
