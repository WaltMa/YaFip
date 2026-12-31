"""研究域错误（带 code + http_status，经 api/responses.install_error_handlers 映射为统一响应）。

- 8001 参数 / 任务 / 查询非法（日期格式、分页越界、标的非法）；
- 8002 规则集校验失败、版本不存在或无启用规则；
- 8003 旁路产物校验失败（枚举越界、缺 calc_version、非法 doc_ref、行数超限）。
"""
from __future__ import annotations


class StrategyError(ValueError):
    code = "8001"
    http_status = 400


class RuleError(StrategyError):
    code = "8002"


class IngestError(StrategyError):
    """旁路产物校验失败。row 为首个出错的数据行号（从 1 起）；文件级错误（编码、表头、行数）没有行号。"""

    code = "8003"

    def __init__(self, message: str, *, row: int | None = None):
        super().__init__(message)
        self.row = row


class StrategyNotFound(StrategyError):
    """运行 / 命中 / 持仓等研究对象不存在。"""

    http_status = 404
