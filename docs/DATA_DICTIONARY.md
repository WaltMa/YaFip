# YaFip 数据字典（当前库 user_version=11）

> 权威 DDL 见 `src/yafip/core/schema.sql`（19 张表）；本文解释**字段口径与枚举来源**，不复制 DDL。
> 架构见 `ARCHITECTURE.md`；红线见 `INVARIANTS.md`；排障见 `RUNBOOK.md`。
> 通用约定：日期 `YYYY-MM-DD`，时间戳 `YYYY-MM-DDTHH:MM:SS`；`market ∈ {CN_A, HK, US}`；`symbol` 是内部规范化符号（executor 边界生成），`ts_code` 只是源侧字段。

## 1. 全局口径

**市场与单位**（`src/yafip/data/tasks/policy.py` 的 `market_units`，写入时显式落库，无全局隐式约定）：

| market | currency | vol_unit | amount_unit |
|---|---|---|---|
| CN_A | CNY | 手 | 千元 |
| HK | HKD | 股 | 港元 |
| US | USD | 股 | 美元 |

库中实际分布应与上表一致（以 `bar_daily` 按 `currency/vol_unit/amount_unit` 分组查询为准，不一致属 I-15 缺陷）。

**复权**（`resolve_adj_policy`）：CN_A → `FACTOR`（股票 tushare `adj_factor`、ETF tushare `fund_adj`，查询时 CTE 计算前/后复权）；HK/US → `NONE` + 占位因子 `1.0`（源不提供复权）。`adj_factor > 0` 是硬约束（I-17）。

**资产类型**（`instrument.asset_type`，取值 `STOCK` / `ETF` / `INDEX`，DDL 注释另有 `VIX` 预留、尚未接入）。取值来源有两种，源显式提供优先：
- **源的正向名单**：tushare 场内 ETF——`fund_basic(market='E', status='L')` 中名称含 "ETF" 且不含「联接」的基金（`src/yafip/data/tushare_source.py` 的 `get_fund_list`），恒为 `ETF`。这是白名单门禁（I-23）与接口路由（I-26）的唯一依据。
- **代码段推断**（`src/yafip/data/market.py` 的 `infer_asset_type`，仅 **executor 边界**、源未提供类型时使用）：CN_A 的 SH `000/880/888/899/999` 与 SZ `399` → `INDEX`，SH `51/56/58`、SZ `15/16` → `ETF`，其余 → `STOCK`（含 SH `6`、SZ `00/30`、全部 BJ 及未命中上述规则的代码）；HK/US 一律 `STOCK`。**只做标注，不作白名单门禁，也不作接口路由依据**；它对 501/508/526/180 等基金/REITs 段有漏判。

**价格精度**：存储、校验、派生计算与接口返回的数值一律不舍入（tushare ETF 报价为 3 位小数）；显示位数由接口响应的 `price_digits` 给出（`src/yafip/data/market.py` 的 `price_digits`：ETF 3 位，其余 2 位），只影响前端展示。

**来源**：`source` 字段在各表中的取值不同——行情/元数据为数据源名（`tushare` / `akshare`），任务为 `manual` / `system`，白名单为 `rule` / `manual`。不要混用。

## 2. 表与字段

### `app_config` / `audit_log` — 配置与审计

| 字段 | 口径 |
|---|---|
| `app_config.key` | 配置键；`datasource.{name}.{field}` 命名空间存 token 等（仅页面读写，`/api/config` 过滤，I-08）；其它键见 `src/yafip/config.py` 的 `DEFAULTS` |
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
| `instrument.asset_type` | `STOCK` / `ETF` / `INDEX`（`VIX` 预留）；来源见 §1「资产类型」。ETF 是白名单门禁与接口路由的依据（I-23 / I-26） |
| `instrument.exchange` | 交易所（`SSE` / `SZSE` / `BSE` / `SEHK`）；源未提供时按代码后缀推断（`src/yafip/data/market.py` 的 `infer_exchange`，tushare `stock_basic` / `fund_basic` 不带该列）；US 多交易所无法由代码判定，为空 |
| `instrument.currency` | 币种，与行情表 `market_units` 同源（源未提供时取 `market_units(market)`，I-25） |
| `instrument.list_date` / `delist_date` | 上市/退市日；退市日期多数为空。ETF：刚成立尚未上市的基金 `list_date` 为空（实测 1,772 只里 8 只，上市后下次同步补上）；已上市基金的首个行情日等于上市日（精选 39 只实测全部一致） |
| `instrument.status` | `L` 上市 / `D` 退市 / `P` 暂停；**A 股当前只同步 `L`**（`stock_basic` / `fund_basic` 的 `list_status`/`status` = `'L'`），库中全为 `L` |
| `instrument.ext_json` | 市场/类型特有字段的 JSON，不打平（异构扩展位）。单行 JSON、中文明文。当前只有 ETF 写入：`fund_type`（基金类型：股票型/债券型/货币型等）、`invest_type`（投资风格，可为空）、`benchmark`（业绩比较基准）、`management`（管理人）、`custodian`（托管人）、`found_date`（成立日）；缺失的键不写。股票为 NULL |
| `instrument.source` | 写入该行的数据源名 |
| `instrument.updated_at` | 最近更新时间 |
| `instrument_metric.market`, `symbol`, `metric_key` | 复合主键；同一 `(market,symbol,key)` 覆盖更新 |
| `instrument_metric.metric_value` | 指标值（REAL） |
| `instrument_metric.unit` | 单位；当前 `total_mv` 为 `万元`（tushare `daily_basic` 原单位） |
| `instrument_metric.as_of_date` | 指标快照日期 = 市场本地最近**已收盘**交易日（未收盘取昨日，与增量窗口同口径，I-25）。**不是历史版本**：同 key 覆盖写，无法回溯旧值（README「后续方向」已说明） |
| `instrument_metric.source` | 数据源名 |
| `instrument_metric.updated_at` | 最近更新时间 |

当前实现：`metric_key` 仅 `total_mv`，单位 `万元`。指数/ETF/VIX 无市值则不写行（ETF 在白名单明细里「市值」为空属正常，可看「类型」列）。

### `bar_daily` / `bar_adj_factor` — 行情（权威，仅经 staging 写入）

| 字段 | 口径 |
|---|---|
| `bar_daily.market`, `symbol`, `trade_date` | 复合主键（WITHOUT ROWID）；`(market,symbol)` 对齐 `instrument` |
| `open` / `high` / `low` / `close` / `pre_close` | 原始价（未复权）；校验要求 OHLC 合法（I-17 关联因子校验）。股票与 ETF 同表：股票来自 tushare `daily`，ETF 来自 `fund_daily`（价格 3 位小数，各层不舍入），单位相同 |
| `vol` | 成交量，单位见 `vol_unit` |
| `amount` | 成交额，单位见 `amount_unit` |
| `currency` / `vol_unit` / `amount_unit` | 显式单位三元组，非空约定由 `market_units` 保证（I-15） |
| `bar_daily.source` | **最近**写入该行的数据源（覆盖写时更新） |
| `bar_adj_factor.adj_factor` | 复权因子；`FACTOR` 模式必须 >0（I-17），`NONE` 模式写占位 `1.0` |
| `bar_adj_factor.adj_type` | `FACTOR`（tushare 真实因子）/ `NONE`（源无因子，占位）；DDL 注释中的 `SPLIT` 当前未使用 |
| `bar_adj_factor.market`, `symbol`, `trade_date` | 复合主键（WITHOUT ROWID），与 `bar_daily` 一一对齐 |

实际 `adj_type` 分布以查询为准（CN_A 为 `FACTOR`，HK/US 为 `NONE`）；`bar_adj_factor` 行数略多于 `bar_daily` 属正常（不同批次覆盖节奏）。

### `trade_calendar` — 交易日历

| 字段 | 口径 |
|---|---|
| `market`, `cal_date` | 复合主键 |
| `is_open` | 1 开市 / 0 休市；tushare `trade_cal` 返回**全自然日（dense）**，akshare 指数日K只返回开市日（sparse） |
| `pretrade_date` | 上一开市日；源提供则填，可能为空 |

日历只按**缺失窗口**补拉；水位推进前有密度守卫。判定与分段规则以 `docs/INVARIANTS.md` I-22 为唯一规范源；dense 源抓取后仍留洞即任务失败（I-25），实现于 `src/yafip/data/calendar.py`。

### `whitelist_member` — 白名单

| 字段 | 口径 |
|---|---|
| `market`, `symbol` | 复合主键；**只进不出**，删除只能页面人工操作并记审计（I-03） |
| `rule_key` | 命中的规则标识（本期单条件，预留多规则）；手工新增为空 |
| `metric_value` | 入选时的指标值（市值，与 `whitelist.threshold_wan` 比较） |
| `as_of_date` | 指标对应日期 |
| `reason` | 人工维护说明。精选清单导入默认写 `精选ETF·<分类>·<主题>`（如 `精选ETF·跨境指数·纳斯达克100`），清单见 `src/yafip/data/etf_catalog.py` |
| `source` | `rule`（自动）/ `manual`（手工；「新增标的」与「精选ETF」导入都是它） |
| `computed_at` | 入选时间（非空） |

CN_A 手工新增门禁见 `docs/INVARIANTS.md` I-23。相关审计动作：`whitelist.member_add`（逐只）、`whitelist.etf_import`（一次导入的汇总）。

### `sync_state` — 增量水位

| 字段 | 口径 |
|---|---|
| `market`, `dataset`, `scope` | 复合主键；`dataset` 当前 `bars`（`meta` 预留），`scope` 恒 `WHITELIST` |
| `last_trade_date` | 上次整次成功的窗口最后开市日；仅 `bars.incremental` 且无失败、无显式 symbols 时推进（I-04/I-21） |
| `last_success_at` | 最近一次成功推进时间 |
| `status` | 最近同步状态；当前库为 `ok` |

**水位与白名单内容解耦**（脱钩、`bars.range` 任务及 fetcher 内部 `full/repair` mode 不推进、空窗口 no-op 等语义见 I-04、I-21；`full/repair` 当前未暴露为 task_type）。不要手工改此表（见 `docs/RUNBOOK.md` §2）。

### `staging_batch` — staging 批次登记（文件本体在 `data/staging/`）

| 字段 | 口径 |
|---|---|
| `batch_id` | 主键，批次标识 |
| `task_id` / `market` / `dataset` | 归属任务、市场、数据集 |
| `file_path` | staging 单元文件路径（CSV + `manifest.json`） |
| `rows` | 登记行数 |
| `checksum` | 文件校验和 |
| `status` | 从 manifest 单元状态推导：全 `applied` → `applied`；任一 `failed` → `failed`；含 `applied`/`validated` 混合 → `validated`（最保守）；否则 `created` |
| `validated_at` / `applied_at` | 单元校验/提交时间（取批次内最大值；`applied` 在 DB COMMIT **成功之后**标记，I-18） |
| `error` | 任一 `failed` 单元的失败原因 |
| `created_at` | 创建时间 |

消费方：`GET /api/tasks/{id}` 响应附 `staging_batches`，任务详情页展示「Staging 批次」卡片。

复用规则见 `docs/INVARIANTS.md` I-11；含 `failed_symbols` 的单元不完整、禁止复用（重跑强制重抓）。VALIDATED 单元 kill 后重跑必须复用，不要手工删 staging；清理规则（含 bars validated 的水位/保留期边界）见 I-12。

### `task` / `task_log` / `data_quality_issue` — 任务与质量

| 字段 | 口径 |
|---|---|
| `task.id` | 主键（文本 ID） |
| `task.task_type` | `meta.sync_all` / `meta.sync_symbols` / `whitelist.update` / `bars.incremental` / `bars.range`（+ 辅助任务 `quality.scan` / `derived.rebuild`） |
| `task.executor` | 常规任务为注册名，如 `tushare.bars.incremental`；1 executor 只绑 1 task_type（I-05）。辅助任务不经注册表，落库标识分别为 `tushare.quality.scan`（`quality.scan`）/ `local.derived.rebuild`（`derived.rebuild`） |
| `task.market` | `CN_A` / `HK` / `US` / NULL（跨市场） |
| `task.source` | `manual` / `system`；无例行调度，一律人工触发（I-09） |
| `task.lock_key` | `(task_type, market)` 派生，同键互斥 |
| `task.params` | 参数 JSON（提交时已注入 market/executor） |
| `task.handler` | 常规提交为 `tasks.*` / `tasks_ak.*`，提交时校验与 executor 匹配；辅助任务为 `data.quality` / `data.derived_rebuild`，直连提交；历史兼容 handler `data.fetch` / `data.whitelist` 仅用于旧任务重试，不用于新提交 |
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
| `data_quality_issue.check_type` | 五类：`invalid_ohlc`（OHLC 非法）/ `adj_missing`（复权因子缺失或 ≤0）/ `preclose_mismatch`（前收不连续：复权因子与上一根 K 线相同，前收却不等于上一根收盘——源侧前收或因子有误，或同一代码更换了主体；因子只与上一根 K 线当天比，停牌期间除权不误报）/ `missing_days`（缺失交易日，可能含停牌）/ `row_count_anomaly`（单日行数偏离中位数） |
| `data_quality_issue.market`, `symbol`, `trade_date` | 自然键维度；市场级问题（如 row_count_anomaly）symbol 为空，段级问题（missing_days）trade_date 为空；四者构成 UNIQUE |
| `data_quality_issue.detail` | 具体描述（如 `missing=3/20`、`adj_factor=0`、`rows=1 median=550`） |
| `data_quality_issue.detected_at` | 检出时间；扫描开始时清空本轮未解决项的时间戳，结束后清除未复现项 |
| `data_quality_issue.resolved` / `resolved_at` | 是否已解决/解决时间（0=未解决） |

**质量扫描的盲区**：`missing_days` 从 `instrument` 表出发取白名单标的；不在 `instrument` 的标的不会被扫描——这正是 I-23 入口门禁要防的静默缺口。ETF 已随元数据同步进入 `instrument`（带上市日），所以同样在扫描范围内；但它只核对「上市日之后交易日有没有行情」，发现不了「加入白名单晚于水位、历史没回填」这种缺口——那种情况由白名单页「精选ETF」弹窗的「历史待回填」提示（I-26）。

## 3. 派生层表（schema v11 新增，仅由 `derived.rebuild` 任务写入）

### `derived_bar` — 多周期派生行情

| 字段 | 口径 |
|---|---|
| `market`, `symbol`, `period`, `bar_date` | 复合主键（WITHOUT ROWID）；`period ∈ {D,W,M,Q,Y}`；`bar_date` 对 D 为交易日，其余为**周期最后一个交易日** |
| `first_date` / `last_date` | 周期内首个 / 最后一个交易日（D 时同 `bar_date`） |
| `is_partial` | 0/1；首尾不完整周期（数据起点落在周期中段、上市日落在周期中段的首周期、当前未结束周期）；D 恒为 0。头部按 `trade_calendar.cal_date`（CN_A），HK/US 无日历时降级按周期自然边界判断 |
| `open_raw` / `high_raw` / `low_raw` / `close_raw` / `pre_close_raw` | 原始价；聚合周期取首日开盘、周期极值、末日收盘 |
| `open_qfq` / `high_qfq` / `low_qfq` / `close_qfq` / `pre_close_qfq` | 前复权价 = 原始价 × 当日因子 ÷ `anchor_factor`；**hfq 不落列**，读时 `qfq × anchor_factor`（全周期通用） |
| `change_qfq` / `pct_chg` | `close_qfq − pre_close_qfq`；涨跌幅为百分数（1.5 表示 1.5%），前收为 0/NULL 时为 NULL |
| `vol` / `amount` | 原始成交量额，**不随复权调整**；聚合周期为周期内求和 |
| `currency` / `vol_unit` / `amount_unit` | 单位三元组，与 `bar_daily` 一致（见 §1 市场与单位） |
| `adj_factor` | `bar_date` 对应因子（缺失按「≤ 当日最近一个有效因子」前向填充，必须 > 0）；港美股恒 1.0 |
| `anchor_factor` | 该 `(market,symbol)` 全历史最新有效因子，不受查询区间影响；港美股恒 1.0 |
| `data_version` / `built_at` | 数据版本与构建时间，同一 `(market,symbol,period)` 内为常量 |

索引：主键覆盖单标的 + 单周期 + 日期区间；`idx_derived_market_period_date(market, period, bar_date)` 服务跨标的按日期取截面。

### `derived_state` — 构建状态与指纹

| 字段 | 口径 |
|---|---|
| `market`, `symbol`, `period` | 复合主键（WITHOUT ROWID） |
| `built_through` | 一期等于 `last_date`；预留给未来增量模式 |
| `raw_fingerprint` | 原始层指纹；完整组成与整数化规则见下文 |
| `anchor_factor` / `config_version` / `data_version` | 锚点、内置公式版本（当前 `futu-3`）、`hash(raw_fingerprint + anchor_factor + config_version)`。**指纹组成或指标公式变更必须递增 `CONFIG_VERSION`**：新旧指纹/口径不可比，靠版本号暴露过期 |
| `row_count` / `status` / `last_built_at` / `error` | 行数、状态（一期成功写 `success`）、构建时间、错误；`building`/`failed` 为增量模式预留 |

**指纹组成**：`bars 行数 : 最大 bar 日期 : 七列行情整数化求和 : 单位列去重值 : 有效因子行数 : 最大有效因子日期 : 因子整数化求和`。七列行情为 `open/high/low/close/pre_close/vol/amount`；`pre_close` 参与派生 `pre_close/change/pct_chg` 计算，单位列会被复制进派生行，因此一并纳入。单位列取 `currency/vol_unit/amount_unit` 每列去重后的非空值，不做数值缩放；只有 `adj_factor > 0` 的有效因子参与因子行数、日期和求和。

**整数化规则**：每个数值列分别计算 `Σ round(value × scale)`，NULL/NaN 跳过，四舍五入到 scale 精度，再用 Python 大整数求和。行情七列（`open/high/low/close/pre_close/vol/amount`）的 `scale=1000`（按 0.001：ETF 报价 3 位小数，成交量、成交额也带小数），`adj_factor` 的 `scale=1000000`；重建与过期检测复用同一函数。不能向零截断：浮点乘法误差会让相邻的两个三位小数（如 1.000 与 1.001）截断成同一个整数，末位被数据源修正时指纹不变。

**过期（stale）**：当前原始层指纹 ≠ `derived_state.raw_fingerprint`，或 `derived_state.config_version` ≠ 代码当前 `CONFIG_VERSION`（口径升级），即派生数据过期；`/api/derived/state` 与 `/api/derived/kline` 返回该标记，一期不自动重建。`state_summary` 的全市场指纹扫描按签名（行数/最大日期/最近成功日 K 任务/版本）缓存。

### `indicator_def` / `chart_profile` — 指标定义与看盘模板

| 字段 | 口径 |
|---|---|
| `indicator_def.id` / `name` / `kind` | 内置指标**不落库**（代码常量为唯一来源，id 前缀 `builtin.`）；库内只存 `kind=CUSTOM` 的自定义定义 |
| `indicator_def.expr` | 受限 DSL 表达式；白名单函数 `REF/MA/EMA/SMA/STD/HHV/LLV/CROSS/ABS/MAX/MIN` + 四则运算，字段 `CLOSE/OPEN/HIGH/LOW/VOL/AMOUNT/DI`；禁止 `eval` |
| `indicator_def.panel` | `main` / `sub` |
| `indicator_def.param_schema_json` / `default_params_json` | 参数约束与默认值 JSON；内置 MA/BOLL 的 N 限 5–250（写在代码常量里） |
| `indicator_def.builtin` | 恒 0 的预留字段（内置与否看 `kind` 与 id 前缀） |
| `indicator_def.enabled` / `version` / `created_at` / `updated_at` | 启用状态（删除为软删除 `enabled=0`）、版本与时间戳 |
| `chart_profile.period` / `adj_mode` | `D/W/M/Q/Y`；`raw/qfq/hfq`。一个模板绑定一个周期，指标参数按周期独立 |
| `chart_profile.main_json` / `sub_json` | 指标实例数组（id / kind / params / color / visible；自定义实例带 `def_id`）；副图含成交量均线与当前副图指标实例及参数 |
| `chart_profile.is_default` | 每个 `market + period` 至多一个默认模板 |

### 预留表（一期建表不写入）

- `derived_indicator_cache`：主键 `(market, symbol, period, indicator_id, params_hash, data_version)`，`series_json` 存指标结果；实时计算成为瓶颈时启用，不改其他表。
- `dataset_def`：训练数据配方（`symbols_json` / `period` / `adj_mode` / `indicators_json` / `label_spec_json` / `data_version` / `output_path` 等）与版本；保证实验可复现。导出的 CSV 文件本身是最终产物，不依赖 DB 回滚。

## 4. 已废弃表（不要再引用）

`stock_basic` / `stock_daily` / `stock_adj_factor` / `fetch_progress` / `datasource_config` / `schedule` —— 均不再建表；覆盖事实以 `bar_daily` + staging + `sync_state` 为准（I-06/DO NOT 清单）。
