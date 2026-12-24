"""交易日历补齐：Fetcher（日K任务）与 meta 同步共用。

独立成模块（不依赖 tasks 包）的原因：meta 需要复用同一套「只补缺失窗口」逻辑，
而 tasks 包会经由 handlers → meta 循环导入 fetcher。

- dense 源（tushare trade_cal，返回全部自然日）：按「某自然日无行」判缺；
- sparse 源（akshare 指数日K，只返回开市日）：内部相邻开市日间隔 > MAX_CAL_GAP_DAYS 判洞，
  并按全局 MIN/MAX 补窗口首尾未覆盖段（否则新交易日永不补拉）；
- 按源声明的分段粒度（tushare 10 年）逐段抓取，每段成功后立即落库（I-22）；
- **dense 源留洞即失败（I-25）**：tushare 客户端把 HTTP ≥ 400 也变成空表（不抛异常），
  若静默放过，日历缺日会让计划清单少掉这些交易日，增量水位越过它们 → 永久数据空洞。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from yafip.core.db import Database
from yafip.data.base import DataSource, DataSourceError, FatalDataSourceError
from yafip.data.repository import Repository

# 开市日相邻间隔超过该自然日数视为可疑空洞（长假 + 余量）；
# 更小空洞与休市不可区分，靠质量扫描 missing_days 兜底。
MAX_CAL_GAP_DAYS = 31


def missing_windows(
    db: Database, repo: Repository, source: DataSource, market: str, start: str, end: str,
) -> list[tuple[str, str]]:
    """请求窗口内日历的缺失区间（极大连续段）；窗口首尾之外的已有日历不参与判断。"""
    start_d = date.fromisoformat(start)
    end_d = date.fromisoformat(end)
    if getattr(source, "calendar_dense", False):
        rows = db.query(
            "SELECT cal_date FROM trade_calendar WHERE market=? AND cal_date BETWEEN ? AND ?",
            (market, start, end),
        )
        covered = {str(r["cal_date"]) for r in rows}
        windows: list[tuple[str, str]] = []
        hole_start: date | None = None
        cursor = start_d
        while cursor <= end_d:
            if cursor.isoformat() in covered:
                if hole_start is not None:
                    windows.append((hole_start.isoformat(), (cursor - timedelta(days=1)).isoformat()))
                    hole_start = None
            elif hole_start is None:
                hole_start = cursor
            cursor += timedelta(days=1)
        if hole_start is not None:
            windows.append((hole_start.isoformat(), end))
        return windows

    # sparse 源：表全空时整窗缺失；否则补窗口首尾未覆盖段 + 内部大空洞。
    # 只看窗口内已存开市日会漏掉「日历最大日之后的新交易日」（尾部永远不再补拉）
    # 和「日历最小日之前的历史」，所以首尾要按全局 MIN/MAX 判断。
    bounds = db.query_one(
        "SELECT MIN(cal_date) AS first_date, MAX(cal_date) AS last_date "
        "FROM trade_calendar WHERE market=? AND is_open=1",
        (market,),
    )
    if bounds is None or bounds["first_date"] is None:
        return [(start, end)]

    first_date = str(bounds["first_date"])
    last_date = str(bounds["last_date"])

    windows = []
    if start < first_date:
        head_end = min(date.fromisoformat(first_date) - timedelta(days=1), end_d)
        if start_d <= head_end:
            windows.append((start, head_end.isoformat()))
    if last_date < end:
        tail_start = max(date.fromisoformat(last_date) + timedelta(days=1), start_d)
        if tail_start.isoformat() <= end:
            windows.append((tail_start.isoformat(), end))

    open_dates = repo.open_dates(market, start, end)
    for left, right in zip(open_dates, open_dates[1:]):
        l = date.fromisoformat(left)
        r = date.fromisoformat(right)
        if (r - l).days > MAX_CAL_GAP_DAYS:
            windows.append(((l + timedelta(days=1)).isoformat(), (r - timedelta(days=1)).isoformat()))
    return windows


def chunks(start: str, end: str, years: int) -> list[tuple[str, str]]:
    """按自然年切窗，与 tushare.get_calendar 的分段口径一致。"""
    cursor = date.fromisoformat(start)
    last = date.fromisoformat(end)
    result: list[tuple[str, str]] = []
    while cursor <= last:
        chunk_end = min(date(cursor.year + years - 1, 12, 31), last)
        result.append((cursor.isoformat(), chunk_end.isoformat()))
        cursor = chunk_end + timedelta(days=1)
    return result


def _frontier(db: Database, market: str) -> str | None:
    """该市场已入库日历的最大日期（dense 源即「已覆盖到哪天」）。"""
    value = db.scalar("SELECT MAX(cal_date) FROM trade_calendar WHERE market=?", (market,))
    return None if value is None else str(value)


def _require_dense_covered(
    db: Database, repo: Repository, source: DataSource, market: str,
    window_start: str, window_end: str, today: str,
) -> None:
    """dense 源抓取后，窗口的「非未来」部分必须已被覆盖，否则判失败（I-25）。

    - 未来日期（源尚未发布的日历）不要求；
    - 源日历起点之前的历史（如交易所开市前）允许缺失。
    """
    if not getattr(source, "calendar_dense", False):
        return
    check_end = min(window_end, today)
    if window_start > check_end:
        return
    remaining = missing_windows(db, repo, source, market, window_start, check_end)
    if not remaining:
        return
    first = db.scalar("SELECT MIN(cal_date) FROM trade_calendar WHERE market=?", (market,))
    if first is not None and all(hole_end < str(first) for _hole_start, hole_end in remaining):
        return
    raise DataSourceError(
        f"交易日历接口未返回数据：{market} {remaining[0][0]} ~ {remaining[-1][1]} 仍缺失"
        "（dense 源不应留洞，多为接口异常、权限/积分不足或 api_url 配置错误）。任务已中止，"
        "避免日历缺日后增量水位越过未抓取的交易日"
    )


def fetch(
    ctx: Any,
    db: Database,
    repo: Repository,
    source: DataSource,
    market: str,
    fetch_start: str,
    fetch_end: str,
    *,
    today: str | None = None,
) -> int:
    """抓取 [fetch_start, fetch_end] 的日历并落库；返回入库行数。

    tushare 的 trade_cal 单次最多 6000 行（约 10 年），且低积分账号可能 1 次/小时；
    按段抓取并在每段成功后立即落库，后续段失败时已完成的段不会丢失，
    下一次任务由 missing_windows 算出剩余缺失段（饥饿修复）。

    dense 源的空结果分两种（I-25）：
    - 回填 / 补洞（请求窗口不在已有日历末端之后）：任何一段的非未来部分没补上即失败，
      且在下一段之前判定——否则整窗“成功”返回却带着洞，水位会越过洞内的交易日；
    - 纯尾部请求（日常增量 / 元数据同步的常态：窗口起点在已有日历之后）：源一行未返回时
      只告警不阻断——计划清单不会越过日历末端，下次任务会再补，不会产生数据空洞。
    """
    ctx.log("INFO", f"更新交易日历：{market} {fetch_start} ~ {fetch_end}")
    chunk_years = getattr(source, "calendar_chunk_years", None)
    windows = chunks(fetch_start, fetch_end, chunk_years) if chunk_years else [(fetch_start, fetch_end)]
    today = today or date.today().isoformat()
    dense = bool(getattr(source, "calendar_dense", False))
    frontier_before = _frontier(db, market) if dense else None
    soft_tail = frontier_before is not None and fetch_start > frontier_before
    total = 0
    for index, (window_start, window_end) in enumerate(windows, 1):
        try:
            df = source.get_calendar(market, window_start, window_end)
        except FatalDataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DataSourceError(f"交易日历获取失败：{exc}") from exc
        rows = repo.upsert_calendar(market, df.to_dict("records")) if df is not None else 0
        total += rows
        if len(windows) > 1:
            ctx.log(
                "INFO",
                f"交易日历分段入库：{market} {window_start} ~ {window_end}，"
                f"{rows} 行（{index}/{len(windows)}）",
            )
        if dense and soft_tail and _frontier(db, market) == frontier_before:
            # 纯尾部请求且到目前为止源一行未返回：不阻断，留痕供排查
            ctx.log(
                "WARN",
                f"交易日历 {market} {window_start} ~ {window_end} 未返回数据"
                "（源尚未发布到该段或接口暂时异常），本次计划不包含这段日期，下次任务会再补",
            )
            continue
        # 留洞即失败：必须在下一段之前判定，否则整窗“成功”返回却带着洞
        _require_dense_covered(db, repo, source, market, window_start, window_end, today)
    if dense and soft_tail and _frontier(db, market) != frontier_before:
        # 纯尾部请求中途才拿到数据：前面被容忍的空段如今位于已覆盖日期之前，按补洞口径复核
        _require_dense_covered(db, repo, source, market, fetch_start, fetch_end, today)
    return total


def ensure(
    ctx: Any,
    db: Database,
    repo: Repository,
    source: DataSource,
    market: str,
    start: str,
    end: str,
    *,
    today: str | None = None,
) -> None:
    """统一按缺失区间补拉日历：已覆盖段永不重复请求，任何分支都无检测绕过。"""
    for window_start, window_end in missing_windows(db, repo, source, market, start, end):
        ctx.log("INFO", f"补齐交易日历：{market} {window_start} ~ {window_end}")
        fetch(ctx, db, repo, source, market, window_start, window_end, today=today)
