# YaFip 数据字典（当前库 user_version=10）

> 权威 DDL 见 `src/yafip/core/schema.sql`（13 张表）；本文解释**字段口径与枚举来源**，不复制 DDL。
> 架构见 `ARCHITECTURE.md`；红线见 `INVARIANTS.md`；排障见 `RUNBOOK.md`。
> 通用约定：日期 `YYYY-MM-DD`，时间戳 `YYYY-MM-DDTHH:MM:SS`；`market ∈ {CN_A, HK, US}`；`symbol` 是内部规范化符号（executor 边界生成），`ts_code` 只是源侧字段。

## 1. 全局口径

**市场与单位**（`data/tasks/policy.py:market_units`，写入时显式落库，无全局隐式约定）：

| market | currency | vol_unit | amount_unit |
|---|---|---|---|
| CN_A | CNY | 手 | 千元 |
| HK | HKD | 股 | 港元 |
| US | USD | 股 | 美元 |

库中实际分布已核对与上表一致（`bar_daily` 三组各 1,625,419 / 5 / 5 行）。

**复权**（`resolve_adj_policy`）：CN_A → `FACTOR`（tushare `adj_factor`，查询时 CTE 计算前/后复权）；HK/US → `NONE` + 占位因子 `1.0`（源不提供复权）。`adj_factor > 0` 是硬约束（I-17）。

**资产类型**（`data/market.py:infer_asset_type`，仅 **executor 边界**推断，用于 `instrument.asset_type` 标注，**不作白名单门禁**，见 I-23）：CN_A 的 SH `000/880/888/899/999` → `INDEX`，SH `51/56/58`、SZ `15/16` → `ETF`，SH `6`、SZ `00/30`、全部 BJ → `STOCK`；HK/US 一律 `STOCK`。DDL 注释列 `STOCK/ETF/INDEX/VIX`，VIX 尚未接入；当前库 5583 行全为 `STOCK`。该函数对 501/508/526/180 等基金/REITs 段有漏判，故白名单门禁走正向覆盖规则而非它。

**来源**：`source` 字段在各表中的取值不同——行情/元数据为数据源名（`tushare` / `akshare`），任务为 `manual` / `system`，白名单为 `rule` / `manual`。不要混用。

## 2. 表与字段

### `app_config` / `audit_log` — 配置与审计

| 字段 | 口径 |
|---|---|
| `app_config.key` | 配置键；`datasource.{name}.{field}` 命名空间存 token 等（仅页面读写，`/api/config` 过滤，I-08）；其它键见 `config.DEFAULTS` |
| `app_config.value` | 配置值，TEXT 存储（数值/布尔按 VALIDATORS 解析，拒绝 nan/inf） |
| `app_config.updated_at` | 最近修改时间 |
| `audit_log.id` | 自增主键 |
| `audit_log.ts` | 事件时间 |
| `audit_log.actor` | 操作者（本地单用户，可空） |
| `audit_log.action` | 动作名（如 `datasource.save`、白名单人工删除） |
| `audit_log.target` | 作用对象（symbol / 配置键等） |
| `audit_log.detail` | 附加信息；**不含 token**（I-08） |

### `instrument` / `instrument_metric` — 元数据

| 字段 | 口径 |
|---|---|
| `instrument.market`, `symbol` | 复合主键；`symbol` 为内部规范化符号 |
| `instrument.name` | 名称（源提供则填） |
| `instrument.asset_type` | `STOCK` / `ETF` / `INDEX`（`VIX` 预留）；仅源/代码段推断，非门禁依据 |
| `instrument.exchange` | 交易所（如 `SSE` / `SZSE` / `HKEX`） |
| `instrument.currency` | 币种，与行情表 `market_units` 一致 |
| `instrument.list_date` / `delist_date` | 上市/退市日；退市日期多数为空 |
| `instrument.status` | `L` 上市 / `D` 退市 / `P` 暂停；**A 股当前只同步 `L`**（`stock_basic list_status='L'`），库中全为 `L` |
| `instrument.ext_json` | 市场/类型特有字段的 JSON，不打平（异构扩展位） |
| `instrument.source` | 写入该行的数据源名 |
| `instrument.updated_at` | 最近更新时间 |
| `instrument_metric.market`, `symbol`, `metric_key` | 复合主键；同一 `(market,symbol,key)` 覆盖更新 |
| `instrument_metric.metric_value` | 指标值（REAL） |
| `instrument_metric.unit` | 单位；当前 `total_mv` 为 `万元`（tushare `daily_basic` 原单位） |
| `instrument_metric.as_of_date` | 指标快照日期。**不是历史版本**：同 key 覆盖写，无法回溯旧值（README「后续方向」已说明） |
| `instrument_metric.source` | 数据源名 |
| `instrument_metric.updated_at` | 最近更新时间 |

当前库：`metric_key` 仅 `total_mv`，5580 行，单位 `万元`。指数/VIX 无市值则不写行。

### `bar_daily` / `bar_adj_factor` — 行情（权威，仅经 staging 写入）

| 字段 | 口径 |
|---|---|
| `bar_daily.market`, `symbol`, `trade_date` | 复合主键（WITHOUT ROWID）；`(market,symbol)` 对齐 `instrument` |
| `open` / `high` / `low` / `close` / `pre_close` | 原始价（未复权）；校验要求 OHLC 合法（I-17 关联因子校验） |
| `vol` | 成交量，单位见 `vol_unit` |
| `amount` | 成交额，单位见 `amount_unit` |
| `currency` / `vol_unit` / `amount_unit` | 显式单位三元组，非空约定由 `market_units` 保证（I-15） |
| `bar_daily.source` | **最近**写入该行的数据源（覆盖写时更新） |
| `bar_adj_factor.adj_factor` | 复权因子；`FACTOR` 模式必须 >0（I-17），`NONE` 模式写占位 `1.0` |
| `bar_adj_factor.adj_type` | `FACTOR`（tushare 真实因子）/ `NONE`（源无因子，占位）；DDL 注释中的 `SPLIT` 当前未使用 |
| `bar_adj_factor.market`, `symbol`, `trade_date` | 复合主键（WITHOUT ROWID），与 `bar_daily` 一一对齐 |

当前库：`adj_type` 分布 `FACTOR` 1,654,805 行 / `NONE` 10 行。`bar_adj_factor` 行数略多于 `bar_daily` 属正常（不同批次覆盖节奏）。

### `trade_calendar` — 交易日历

| 字段 | 口径 |
|---|---|
| `market`, `cal_date` | 复合主键 |
| `is_open` | 1 开市 / 0 休市；tushare `trade_cal` 返回**全自然日（dense）**，akshare 指数日K只返回开市日（sparse） |
| `pretrade_date` | 上一开市日；源提供则填，可能为空 |

日历按**缺失窗口**补拉（I-22）：dense 源按"自然日无行"判洞，sparse 源按相邻开市日间隔 >31 自然日判洞；水位推进前有密度守卫（跨年 <150 交易日/年不推进）。

### `whitelist_member` — 白名单

| 字段 | 口径 |
|---|---|
| `market`, `symbol` | 复合主键；**只进不出**，删除只能页面人工操作并记审计（I-03） |
| `rule_key` | 命中的规则标识（本期单条件，预留多规则）；手工新增为空 |
| `metric_value` | 入选时的指标值（市值，与 `whitelist.threshold_wan` 比较） |
| `as_of_date` | 指标对应日期 |
| `reason` | 人工维护说明 |
| `source` | `rule`（自动）/ `manual`（手工） |
| `computed_at` | 入选时间（非空） |

CN_A 手工新增按 tushare `daily` 实际覆盖正向放行（沪 `6` / 深 `00,30` / 全部 BJ），其余 ETF/基金/REITs/指数入口拒绝（I-23）；当前库 562 行全为 `rule`。

### `sync_state` — 增量水位

| 字段 | 口径 |
|---|---|
| `market`, `dataset`, `scope` | 复合主键；`dataset` 当前 `bars`（`meta` 预留），`scope` 恒 `WHITELIST` |
| `last_trade_date` | 上次整次成功的窗口最后开市日；仅 `bars.incremental` 且无失败、无显式 symbols 时推进（I-04/I-21） |
| `last_success_at` | 最近一次成功推进时间 |
| `status` | 最近同步状态；当前库为 `ok` |

**水位与白名单内容解耦**：白名单变动不影响水位；`range/full/repair` 永不推进；水位已最新时增量空窗口 no-op 成功。不要手工改此表（见 `RUNBOOK.md` §2）。

### `staging_batch` — staging 批次登记（文件本体在 `data/staging/`）

| 字段 | 口径 |
|---|---|
| `batch_id` | 主键，批次标识 |
| `task_id` / `market` / `dataset` | 归属任务、市场、数据集 |
| `file_path` | staging 单元文件路径（CSV + `manifest.json`） |
| `rows` | 登记行数 |
| `checksum` | 文件校验和 |
| `status` | 状态机：`created` → `validated` → `applied`；异常为 `failed`（I-01/I-10） |
| `validated_at` / `applied_at` | 校验/提交时间；`applied` 在 DB COMMIT **成功之后**标记（I-18） |
| `error` | 失败原因 |
| `created_at` | 创建时间 |

复用按 `task_type/executor/symbols 集合` 隔离（批次级 `target_symbols_hash` 指纹，I-11）；VALIDATED 单元 kill 后重跑必须复用，不要手工删 staging。

### `task` / `task_log` / `data_quality_issue` — 任务与质量

| 字段 | 口径 |
|---|---|
| `task.id` | 主键（文本 ID） |
| `task.task_type` | `meta.sync_all` / `meta.sync_symbols` / `whitelist.update` / `bars.incremental` / `bars.range`（+ `quality.scan`） |
| `task.executor` | 注册名，如 `tushare.bars.incremental`；1 executor 只绑 1 task_type（I-05） |
| `task.market` | `CN_A` / `HK` / `US` / NULL（跨市场） |
| `task.source` | `manual` / `system`；无例行调度，一律人工触发（I-09） |
| `task.lock_key` | `(task_type, market)` 派生，同键互斥 |
| `task.params` | 参数 JSON（提交时已注入 market/executor） |
| `task.handler` | handler 名（`tasks.*` / `tasks_ak.*`），提交时校验与 executor 匹配 |
| `task.status` | 状态机：`PENDING` → `RUNNING` → `SUCCESS` / `FAILED` / `KILLED`；停止中 `STOPPING`。终态集合 `{SUCCESS,FAILED,KILLED}` |
| `task.progress` | 进度 0~100 |
| `task.stage` | 阶段描述（中文） |
| `task.message` | 面向用户的说明（中文；如"日历疑似空洞，水位未推进"） |
| `task.error` | 错误详情 |
| `task.result` | 结果 JSON（如 `failed_symbols`、日历 message） |
| `task.retry_of` | 重试来源任务 ID（预留） |
| `task.created_at` / `started_at` / `finished_at` | 生命周期时间戳 |
| `task_log.id` / `task_id` / `ts` / `level` / `message` | 任务日志（自增主键；level 如 INFO/WARN；message 中文，**不含 token**） |
| `data_quality_issue.id` | 自增主键 |
| `data_quality_issue.check_type` | 四类：`invalid_ohlc`（OHLC 非法）/ `adj_missing`（复权因子缺失或 ≤0）/ `missing_days`（缺失交易日，可能含停牌）/ `row_count_anomaly`（单日行数偏离中位数） |
| `data_quality_issue.market`, `symbol`, `trade_date` | 自然键维度；市场级问题（如 row_count_anomaly）symbol 为空，段级问题（missing_days）trade_date 为空；四者构成 UNIQUE |
| `data_quality_issue.detail` | 具体描述（如 `missing=3/20`、`adj_factor=0`、`rows=1 median=550`） |
| `data_quality_issue.detected_at` | 检出时间；扫描开始时清空本轮未解决项的时间戳，结束后清除未复现项 |
| `data_quality_issue.resolved` / `resolved_at` | 是否已解决/解决时间（0=未解决） |

**质量扫描的盲区**：`missing_days` 从 `instrument` 表出发取白名单标的；不在 `instrument` 的标的（如未接入的 ETF）不会被扫描——这正是 I-23 入口门禁要防的静默缺口。

## 3. 已废弃表（不要再引用）

`stock_basic` / `stock_daily` / `stock_adj_factor` / `fetch_progress` / `datasource_config` / `schedule` —— 均不再建表；覆盖事实以 `bar_daily` + staging + `sync_state` 为准（I-06/DO NOT 清单）。
