"""旁路产物接入：校验流水线与产物文件解析（设计稿 §2.5）。

内核不取数——不调财务接口、不读 PDF、不调 LLM。旁路管道把产物放进接入目录（或直接提交 JSON），
这里只做校验、规范化与文件解析；写入由 StrategyRepository 完成（I-27）。

整批成败：任何一行不合法就抛 IngestError（8003，带首个出错的数据行号与中文原因），调用方不写任何行。
低置信度的 LLM 行不在这一层丢弃——照常入库，由判定器强制转人工（I-30）。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Mapping

from yafip.data.market import MARKET_CN_A, MarketError, validate_symbol
from yafip.strategy.errors import IngestError
from yafip.strategy.metrics import CALC_VERSIONS, ENUM_VALUES, METRIC_SPECS, SOURCES

# 产物列（与 strategy_metric 对齐）；除 market / symbol / metric_key / as_of_date 外都可省略
COLUMNS: tuple[str, ...] = (
    "market", "symbol", "metric_key", "period", "value", "text_value", "unit", "as_of_date",
    "source", "doc_ref", "confidence", "calc_version",
)
REQUIRED_COLUMNS: tuple[str, ...] = ("market", "symbol", "metric_key", "as_of_date")
FILE_SUFFIXES: tuple[str, ...] = (".csv", ".json")
DONE_SUFFIX = ".done"
DEFAULT_SOURCE = "external"

# LLM 抽取行的原文坐标：五字段齐全，抽取结果才能回溯
DOC_REF_FIELDS: tuple[str, ...] = ("doc_id", "page", "section", "char_span", "quote")
# 估值分位的口径申报：窗口起止与被排除的样本比例
WINDOW_FIELDS: tuple[str, ...] = ("window_start", "window_end", "excluded_ratio")
# 分位样本里亏损或异常值（PE ≤ 0 或 > 1000）被排除的比例超过它，分位值不可靠，不得入库
EXCLUDED_RATIO_MAX = 0.20

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TYPE_LABEL = {"num": "数值型", "enum": "枚举型", "text": "文本型"}


@dataclass(frozen=True)
class Batch:
    """一批通过校验的旁路指标。rows 为规范化后的行，已按唯一键去重（批内后者覆盖前者）。"""

    rows: list[dict]
    received: int      # 收到的原始行数
    duplicates: int    # 批内唯一键重复的行数


class _RowError(Exception):
    """单行校验失败；由 validate_batch 换成带行号的 IngestError。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _fail(reason: str) -> None:
    raise _RowError(reason)


def _text(value: Any) -> str | None:
    """字段文本：None / 空白视为「没给」。"""
    if value is None:
        return None
    if isinstance(value, Mapping) or isinstance(value, (list, tuple)):
        _fail(f"字段值应是文本或数字，收到 {value!r}")
    if isinstance(value, bool):
        return str(value)
    text = str(value).strip()
    return text or None


def _given(value: Any) -> bool:
    """字段是否被提供（CSV 的空串、JSON 的 null 都算没给）。"""
    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def _number(value: Any) -> float | None:
    """有限数值；bool、NaN / inf、非数字文本都算「不是数值」。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iso_date(value: Any, label: str) -> str:
    text = _text(value)
    if text is None or not _ISO_DATE_RE.match(text):
        _fail(f"{label} 必须是 YYYY-MM-DD（补零），收到：{value}")
    try:
        date.fromisoformat(str(text))
    except ValueError:
        _fail(f"{label} 不是合法日期：{value}")
    return str(text)


def _json_object(value: Any, label: str) -> dict:
    """doc_ref 既可以是 JSON 文本（CSV），也可以直接是对象（JSON 产物）。"""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            _fail(f"{label} 不是合法 JSON：{value[:80]}")
        if isinstance(parsed, dict):
            return parsed
    _fail(f"{label} 必须是 JSON 对象，收到：{value!r}")


def _check_coordinates(doc: Mapping[str, Any]) -> None:
    missing = [name for name in DOC_REF_FIELDS if doc.get(name) in (None, "")]
    if missing:
        _fail(f"doc_ref 缺少原文坐标字段：{'、'.join(missing)}（LLM 抽取结果必须可回溯）")
    for name in ("doc_id", "quote", "section"):
        if not isinstance(doc[name], str) or not doc[name].strip():
            _fail(f"doc_ref.{name} 应为非空文本")
    page = doc["page"]
    page_ok = (isinstance(page, int) and not isinstance(page, bool) and page >= 1) or (
        isinstance(page, str) and page.strip()
    )
    if not page_ok:
        _fail("doc_ref.page 应为正整数页码或非空文本")
    span = doc["char_span"]
    span_ok = (
        isinstance(span, (list, tuple)) and len(span) == 2
        and all(isinstance(item, int) and not isinstance(item, bool) for item in span)
        and 0 <= span[0] < span[1]
    )
    if not span_ok:
        _fail("doc_ref.char_span 应为 [起始, 结束] 两个非负整数，且起始小于结束")


def _check_window(doc: Mapping[str, Any]) -> None:
    """估值分位的口径申报（B11）：窗口起止与排除比例由旁路计算并申报，内核只校验申报值。"""
    missing = [name for name in WINDOW_FIELDS if doc.get(name) is None]
    if missing:
        _fail(f"doc_ref 需申报估值分位的计算口径，缺少：{'、'.join(missing)}")
    start = _iso_date(doc["window_start"], "doc_ref.window_start")
    end = _iso_date(doc["window_end"], "doc_ref.window_end")
    if start > end:
        _fail(f"doc_ref 的窗口起止颠倒：{start} 晚于 {end}")
    ratio = _number(doc["excluded_ratio"])
    if ratio is None or not 0 <= ratio <= 1:
        _fail(f"doc_ref.excluded_ratio 应是 0~1 的比例，收到：{doc['excluded_ratio']!r}")
    if ratio > EXCLUDED_RATIO_MAX:
        _fail(f"分位样本的排除比例为 {ratio:.0%}，超过 {EXCLUDED_RATIO_MAX:.0%}：该分位值不可靠，不得入库")


def _validate_row(raw: Any, *, today: str) -> dict:
    if not isinstance(raw, Mapping):
        _fail("每一行必须是对象（CSV 的一行，或 JSON 数组里的一个对象）")
    market = _text(raw.get("market"))
    if market is None:
        _fail("缺少 market")
    if market != MARKET_CN_A:
        _fail(f"本期只接入 CN_A 的指标，收到：{market}")

    symbol = _text(raw.get("symbol"))
    if symbol is None:
        _fail("缺少 symbol")
    try:
        symbol = validate_symbol(market, symbol)
    except MarketError as exc:
        _fail(f"symbol 不合法（{exc}）")

    key = _text(raw.get("metric_key"))
    if key is None:
        _fail("缺少 metric_key")
    spec = METRIC_SPECS.get(key)
    if spec is None:
        _fail(f"metric_key「{key}」未在指标键字典注册")
    if spec.internal:
        _fail(f"metric_key「{key}」是内置指标，由原始层推导，不接受旁路接入")

    as_of = _iso_date(raw.get("as_of_date"), "as_of_date")
    if as_of > today:
        _fail(f"as_of_date {as_of} 晚于今天 {today}：不接入未来数据")

    raw_value, raw_text = raw.get("value"), raw.get("text_value")
    value: float | None = None
    text_value: str | None = None
    if spec.value_type == "num":
        if _given(raw_text):
            _fail(f"指标「{key}」是数值型，text_value 应为空")
        if not _given(raw_value):
            _fail(f"指标「{key}」是数值型，value 不能为空")
        value = _number(raw_value)
        if value is None:
            _fail(f"value 不是有限数值：{raw_value!r}")
        if key in CALC_VERSIONS and not 0 <= value <= 1:
            _fail(f"「{key}」是 0~1 的分位值，收到：{value}")
    else:
        if _given(raw_value):
            _fail(f"指标「{key}」是{_TYPE_LABEL[spec.value_type]}，value 应为空")
        text_value = _text(raw_text)
        if text_value is None:
            _fail(f"指标「{key}」是{_TYPE_LABEL[spec.value_type]}，text_value 不能为空")
        whitelist = ENUM_VALUES.get(key)
        if whitelist is not None and text_value not in whitelist:
            _fail(f"「{text_value}」不在 {key} 的枚举白名单内（可选：{'、'.join(whitelist)}）")

    period = _text(raw.get("period"))
    if spec.free_period:
        # 事件标识缺省取「日期 + 事件类型」：同一天的不同事件各有各的键，不会互相覆盖；重复接入仍然幂等
        period = period or f"{as_of}:{text_value}"
    elif period is None:
        period = spec.period_default
    elif period != spec.period_default:
        expected = spec.period_default or "空"
        _fail(f"指标「{key}」的 period 应为「{expected}」，收到「{period}」")

    source = _text(raw.get("source")) or DEFAULT_SOURCE
    if source not in SOURCES:
        _fail(f"source 只能是 {' / '.join(SOURCES)}，收到：{source}")

    calc_version = _text(raw.get("calc_version")) or ""
    current = CALC_VERSIONS.get(key)
    if current is not None:
        if calc_version != current:
            _fail(f"指标「{key}」要求 calc_version 为当前口径「{current}」，收到：{calc_version or '空'}")
    elif calc_version:
        _fail(f"指标「{key}」不使用 calc_version，收到：{calc_version}")

    doc: dict | None = None
    if _given(raw.get("doc_ref")):
        doc = _json_object(raw["doc_ref"], "doc_ref")
    needs_coordinates = source == "llm" or spec.doc_ref_required
    if needs_coordinates:
        if doc is None:
            _fail("LLM 抽取的行必须带 doc_ref 原文坐标（抽取结果要能回溯）")
        _check_coordinates(doc)
    if current is not None:
        if doc is None:
            _fail(f"指标「{key}」的 doc_ref 需申报计算口径（{' / '.join(WINDOW_FIELDS)}）")
        _check_window(doc)
    doc_ref = json.dumps(doc, ensure_ascii=False, sort_keys=True) if doc is not None else None

    confidence: float | None = None
    if _given(raw.get("confidence")):
        confidence = _number(raw["confidence"])
        if confidence is None or not 0 <= confidence <= 1:
            _fail(f"confidence 应是 0~1 的数值，收到：{raw['confidence']!r}")

    return {
        "market": market, "symbol": symbol, "metric_key": key, "period": period,
        "value": value, "text_value": text_value, "unit": _text(raw.get("unit")),
        "as_of_date": as_of, "source": source, "doc_ref": doc_ref,
        "confidence": confidence, "calc_version": calc_version,
    }


def row_key(row: Mapping[str, Any]) -> tuple:
    """strategy_metric 的唯一键（不含自增 id）。"""
    return (
        row["market"], row["symbol"], row["metric_key"], row["period"], row["as_of_date"],
        row["source"], row["calc_version"],
    )


def validate_batch(raw_rows: Any, *, max_rows: int, today: str) -> Batch:
    """七步校验流水线。任一行不合法即抛 IngestError（8003），不返回部分结果。

    - 行数不超过 max_rows；每一行必须是对象；
    - market / symbol / metric_key / as_of_date 必填，symbol 用 market.py 的既有函数规范化；
    - metric_key 必须是指标键字典里的旁路指标；取值类型与 value / text_value 匹配；枚举不得越界；
    - period 与规范报告期一致（事件类为自由标识）；需要 calc_version 的键只认当前口径；
      LLM 行的 doc_ref 必须是五字段齐全的原文坐标，估值分位必须申报窗口与排除比例；
    - as_of_date 不晚于 today；
    - 批内唯一键重复时后者覆盖前者（幂等），重复行数记在 duplicates 里供旁路管道核对。
    """
    if isinstance(raw_rows, Mapping):
        raw_rows = raw_rows.get("rows")
    if not isinstance(raw_rows, (list, tuple)):
        raise IngestError("旁路产物必须是行数组（或形如 {\"rows\": [...]} 的对象）")
    if len(raw_rows) > max_rows:
        raise IngestError(f"行数 {len(raw_rows)} 超过单批上限 {max_rows}（strategy.ingest_max_rows）")
    unique: dict[tuple, dict] = {}
    duplicates = 0
    for index, raw in enumerate(raw_rows, 1):
        try:
            row = _validate_row(raw, today=today)
        except _RowError as exc:
            raise IngestError(f"第 {index} 行：{exc.reason}", row=index) from None
        key = row_key(row)
        if key in unique:
            duplicates += 1
        unique[key] = row
    return Batch(list(unique.values()), len(raw_rows), duplicates)


# ---------------------------------------------------------------------------
# 产物文件
# ---------------------------------------------------------------------------
def read_product(path: Path) -> tuple[Any, str]:
    """读一个产物文件 → (原始行, 文件的 sha256)。编码或结构不对即 IngestError。"""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")  # 带 BOM 的 CSV（Excel 另存）也能读
    except UnicodeDecodeError as exc:
        raise IngestError(f"文件 {path.name} 不是 UTF-8 编码（{exc.reason}）：请另存为 UTF-8 CSV") from None
    suffix = path.suffix.lower()
    if suffix == ".csv":
        reader = csv.DictReader(io.StringIO(text, newline=""))
        header = reader.fieldnames
        if not header:
            raise IngestError(f"文件 {path.name} 没有表头")
        missing = [name for name in REQUIRED_COLUMNS if name not in header]
        if missing:
            raise IngestError(f"文件 {path.name} 的表头缺少必填列：{'、'.join(missing)}")
        return [dict(row) for row in reader], hashlib.sha256(raw).hexdigest()
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise IngestError(f"文件 {path.name} 不是合法 JSON：{exc}") from None
    if not isinstance(payload, (list, dict)):
        raise IngestError(f"文件 {path.name} 应为 JSON 数组，或形如 {{\"rows\": [...]}} 的对象")
    return payload, hashlib.sha256(raw).hexdigest()


def file_checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def done_marker_path(path: Path) -> Path:
    return path.with_name(path.name + DONE_SUFFIX)


def read_done_marker(path: Path) -> dict | None:
    """已处理标记（<文件>.done）：记录 checksum / 行数 / 接入时间；不存在或损坏按未处理处理。"""
    marker = done_marker_path(path)
    if not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def is_processed(path: Path) -> bool:
    """文件已处理 = 有 .done 标记且 checksum 与当前文件一致；文件被替换后会重新接入。"""
    marker = read_done_marker(path)
    return bool(marker) and marker.get("checksum") == file_checksum(path)


def write_done_marker(path: Path, payload: Mapping[str, Any]) -> Path:
    """原子写入 .done 标记（临时文件 + 替换），中途被杀不会留下半截 JSON。"""
    marker = done_marker_path(path)
    temp = marker.with_name(marker.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, marker)
    return marker


def product_files(directory: Path) -> list[Path]:
    """接入目录下的产物文件（不递归，按文件名排序，保证处理顺序确定）。"""
    return sorted(
        (item for item in directory.iterdir() if item.is_file() and item.suffix.lower() in FILE_SUFFIXES),
        key=lambda item: item.name,
    )


__all__ = [
    "Batch", "COLUMNS", "DOC_REF_FIELDS", "DONE_SUFFIX", "EXCLUDED_RATIO_MAX", "FILE_SUFFIXES",
    "IngestError", "REQUIRED_COLUMNS", "done_marker_path", "file_checksum", "is_processed", "product_files",
    "read_done_marker", "read_product", "row_key", "validate_batch", "write_done_marker",
]
