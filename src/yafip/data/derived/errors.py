"""派生层业务异常：带 code / http_status，由 api/responses 统一转成响应。"""
from __future__ import annotations


class DerivedError(ValueError):
    """派生层业务异常基类（默认按数据异常处理）。"""

    code = "4003"
    http_status = 400


class DerivedParamError(DerivedError):
    """派生层请求参数不合法。"""

    code = "4001"
    http_status = 400


class DerivedNotBuiltError(DerivedError):
    """标的的派生数据尚未构建。"""

    code = "4002"
    http_status = 404


class DerivedDataError(DerivedError):
    """原始层数据不满足派生层构建条件（如 A 股标的全历史无有效复权因子）。"""
