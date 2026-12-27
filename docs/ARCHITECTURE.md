# YaFip 架构（当前代码）

> AI agent 协作规则见 `AGENTS.md`；红线见 `INVARIANTS.md`。

## 1. 分层

```
web/ (UMD 前端) ──fetch──> api/ (FastAPI 路由，含 /api/derived/*)
                                │ get_ctx → AppContext (context.py)
                                ▼
                        data/ (业务层)
           service(提交校验) · fetcher(抓取编排) · whitelist(+etf_catalog 精选清单) · quality · staging
           derived/(派生层：adjuster · aggregate · indicators · dsl · state · repository · service · params · definitions)
                                │                    │
                        executors.py(注册表)   repository.py(读写) + derived/repository.py(派生读写)
                                ▼                    ▼
                        data/tasks/(handler)   core/db.py(SQLite WAL)
                                                    │
                     原始层 bar_daily/bar_adj_factor ── derived.rebuild（人工全量重建）──> 派生层 derived_bar/derived_state
```

- **api/**：只做参数校验与响应包装（`ok/page/ApiError`），不含业务；跨站写请求有 Origin 校验。
- **core/**：`src/yafip/core/db.py` 线程本地连接 + `tx()`（BEGIN IMMEDIATE）；`src/yafip/core/task_center.py` 通用任务状态机 + 限流；`audit/sse/lifecycle`。
- **data/**：业务与数据源；`src/yafip/data/repository.py` 是原始层及多张业务表的统一 DB 访问入口，其中行情/元数据写方法只由 staging 调用。它不是全仓唯一 DB 写入者：派生表由 `src/yafip/data/derived/repository.py` 等派生层模块写入，任务、审计、配置和 staging 等也各有明确写入边界。`src/yafip/data/calendar.py` 是交易日历补齐的共用实现（日K任务与 meta 同步共用，只依赖 db/repository，避免 tasks ↔ fetcher 循环导入）。
- **data/derived/**：派生层——由原始层可重算的下游产物；`adjuster/aggregate` 算前复权与 D/W/M/Q/Y，`indicators/dsl` 实时算指标，`state/repository` 管指纹、版本与写入（复用 staging 的 `commit_lock`），`service` 编排重建任务与取数。
- **data/tasks/**：任务 handler（元数据/白名单/日K/派生重建），按数据源绑定独立 Fetcher。
- **分层边界**：原始层只经 staging 三段式写入（I-01，I-24 澄清派生表不属该约束）；派生层只由 `derived.rebuild` 任务重建，指标不落库。

## 2. 数据模型（19 张业务表，`src/yafip/core/schema.sql`，user_version=11）

| 表 | 主键 | 职责 |
|---|---|---|
| `instrument` | (market, symbol) | 全量元数据（ext_json 存异构字段） |
| `instrument_metric` | (market, symbol, metric_key) | 异构指标（当前市值等，不打平） |
| `bar_daily` | (market, symbol, trade_date) | 原始日 K（source/currency/vol_unit/amount_unit 显式入库） |
| `bar_adj_factor` | (market, symbol, trade_date) | 复权因子（adj_type: FACTOR/NONE） |
| `trade_calendar` | (market, cal_date) | 交易日历（按市场） |
| `whitelist_member` | (market, symbol) | 白名单（纯集合，无 included） |
| `sync_state` | (market, dataset, scope) | 增量水位（scope 恒 'WHITELIST'） |
| `staging_batch` | batch_id | staging 批次登记 |
| `task` | id | 任务（task_type/executor/market/handler/lock_key） |
| `task_log` | id | 任务日志 |
| `data_quality_issue` | 自然键(check_type, market, symbol, trade_date) | 质量问题 |
| `app_config` / `audit_log` | key / id | 配置（含 datasource.*）与审计 |
| `derived_bar` | (market, symbol, period, bar_date) | 派生行情：D/W/M/Q/Y 的原始价 + 前复权价 + 因子/锚点 + `data_version`；hfq 读时 `qfq×anchor` |
| `derived_state` | (market, symbol, period) | 构建水位、原始层指纹、`anchor_factor`、`config_version`、`data_version`、行数与状态 |
| `indicator_def` | id | 自定义指标定义（表达式、参数约束、面板、软删除）；内置指标以代码常量为唯一来源 |
| `chart_profile` | id | 看盘模板（周期/复权/主副图指标实例），每个 market+period 至多一个默认 |
| `derived_indicator_cache` | (market, symbol, period, indicator_id, params_hash, data_version) | **预留**：指标结果物化缓存，一期不写 |
| `dataset_def` | id | **预留**：训练数据配方与版本，一期不写 |

关系要点：
- 白名单成员可 JOIN instrument 取名称/类型；日 K 覆盖事实以 `bar_daily` 为准（**无 fetch_progress**）；
- 白名单只进不出与 CN_A 手工新增门禁见 I-03、I-23（股票按代码段、ETF 只认元数据里的 `asset_type='ETF'`；`infer_asset_type` 只做元数据标注，不作门禁与路由依据）；
- ETF 与股票同表同链路（I-26）：`instrument.asset_type='ETF'` 的行来自 `fund_basic` 的名称识别正向名单（与股票写入同一个 instrument 单元，`ext_json` 存基金类型/业绩基准/管理人等）；行情与因子同表，单位同股票；精选清单是代码常量（`src/yafip/data/etf_catalog.py`），不是另一张表；
- 复权价查询时用 CTE（`repository.daily_query`），LEFT JOIN + anchor 兜底（无因子不丢行）；
- 元数据全量、日 K 仅白名单（incremental 强制；range 显式 symbols 豁免）；
- 派生层覆盖所有有原始 bar 的标的（含 `bars.range` 补过的非白名单标的），策略标的池仍默认取白名单；
- `derived_bar` 每行带 `data_version = hash(raw_fingerprint + anchor_factor + config_version)`；原始层指纹涵盖 bars 行数/最大日期、七列行情内容（含 `pre_close`）、单位列、有效因子行数/最大日期及内容；按列缩放、单位列去重及有效因子规则见 `docs/DATA_DICTIONARY.md` 的 `derived_state` 说明（实现：`src/yafip/data/derived/state.py`）；过期（`stale`）由读路径比对当前指纹与 `config_version`（口径版本，指纹组成/公式变更必须递增）得到，不自动重建。`state_summary` 的全市场指纹扫描按签名（行数/最大日期/最近成功日 K 任务/版本）缓存，口径不一致时直接判过期、不做扫描。

## 3. 任务生命周期

```
POST /api/tasks {task_type, executor, market, params}
  → DataService.submit
      → ExecutorRegistry.validate_submission   # 串类型/越市场/缺参/非法 symbol → 400，不进队列
      → params 注入 market/executor
  → TaskCenter.submit
      → task 行 PENDING；lock_key=(task_type,market) 互斥
      → 并发闸门：Semaphore(max_concurrency) 有许可 → 工作线程；否则 _waiting 排队（不占线程）
  → handler（tasks.* / tasks_ak.*，按 source 绑定 Fetcher）
      → 抓取(网络IO, 限频) → staging.write_unit(created)
      → validate_unit（OHLC/日期/白名单合规/单位…；FACTOR 因子必须 >0）
      → 通过 → mark VALIDATED        # I-01：kill 后可复用（fetcher/meta 均实现）
      → 分段提交（fetcher.run）：每累积 CHUNK_COMMIT_UNITS=1000 个单元提交一段，段内 batch_id 独立——
        单批 manifest 规模与单次写事务时长被封顶（逐单元重写 manifest 的总成本 O(N²)→O(N)；写锁秒级），
        中断时已提交段已落库、重跑按 applied 跳过，未提交段按 validated 复用；
        commit_units 单事务 upsert，COMMIT 成功后才标 applied（I-18），跨 batch，单写队列 _COMMIT_LOCK；
        同批次 manifest 只读一次、applied 按批次一次性标记；
        按标的取数的路径（symbol-centric 源、ETF 回填）里每个标的批用独立的 batch 目录（`-wNN` 后缀）——
        单元文件路径 = batch 目录/日期/kind，多批共用会让后一批覆盖前一批同日的单元文件（I-26）
  → 仅 bars.incremental 且整次无失败且未带显式 symbols → sync_state.last_trade_date 推进到窗口最后开市日
  → 任务 SUCCESS（守卫 UPDATE 生效）→ success_hooks：staging.cleanup_succeeded 自动清理
    （读 sync_state 水位，保留规则与手动 /api/system/cleanup 相同；回调异常仅 WARN，不影响任务状态）
  → 失败/被杀：文件保留（created/validated），重跑按 I-01~I-04 复用，DB 零污染
```

复用三分支（fetcher）：两 kind 全 applied → 跳过；两 kind 在（含 validated）→ 不重抓 + validated 入提交批次；覆盖不全 → 重抓。复用按 `task_type/executor/symbols 集合` 隔离：批次级 `target_symbols_hash` 指纹比对（等价集合全等；旧清单回退单元级 symbols_hash/旧 symbols 列表）。meta（sync_all/sync_symbols）kill 重跑复用同 task_type/executor 的 validated 单元（CN_A 需 instrument+metric 齐备），applied 不复用（全量刷新避免陈旧）。

增量水位语义（唯一规范源：`docs/INVARIANTS.md` I-21、I-22；此处只留摘要）：
- 未收盘截止到最近一个已收盘的开市日（按市场本地时区+时间判定，US 不依赖服务器日期）；增量带显式 symbols 不推进整市场水位；水位已最新（start>end）时空窗口 no-op 成功（I-21）。
- 源有数据但 0 命中时，目标标的均已知则按上市前/停牌/退市等合法无成交跳过；存在源不覆盖标的才判失败且不推水位（I-21）。
- akshare 单标的失败只跳过该标的，失败清单经 `df.attrs["failed_symbols"]` 传出并汇总进任务结果 `result["failed_symbols"]`（任务详情可见），水位仍推进（避免退市标卡死整市场）；缺失数据用日K区间/修复或质量页一键补缺。
- 股票与 ETF 混编的按日抓取（唯一规范源 I-26）：fetcher 每个交易日把白名单整体交给 `get_daily(symbols)` / `get_adj_factor(symbols)`，tushare 适配器按 `repository.asset_types` 分流——股票走 `daily`/`adj_factor`、ETF 走 `fund_daily`/`fund_adj` 后合并；被请求的任一接口返回空表即当日失败、整日回退（两类接口发布时间不同，不得只入库先到的一类）。纯股票白名单的请求数不变。
- ETF 历史回填（唯一规范源 I-26）：`bars.range` + 显式 `symbols` 且全为元数据里的 ETF 时走按标的取数（`fetcher._use_etf_backfill` / `_etf_window`）——行情与因子都取窗口（`get_daily_window` / `get_adj_window`，逐标的按上市日收窄起点、按自然年 8 年分页），内存中按日切分后走与按日路径相同的写单元/校验/提交；行情或因子任一失败的标的整体剔除并进 `failed_symbols`；上市前的交易日不计失败。股票与 ETF 混编的指定同步仍走逐日请求。新加入白名单的 ETF 必须回填一次历史（增量只从水位往后抓），白名单页「精选ETF」弹窗按「已在白名单，且没有行情 / 行情止于水位之前 / 首根 K 线晚于上市日（容忍 10 天）」给出回填入口——第三条专门覆盖「导入后先跑了增量」的顺序：末根对齐水位但历史整体缺失。
- 交易日历只按缺失窗口补拉（tushare dense 10 年分段逐段落库、重跑只拉剩余段；akshare sparse >31 天判洞）；增量推进水位前做密度守卫——跨度 >1 年且 <150 交易日/年时不推进水位并写任务 message「日历疑似空洞」（I-22）。实现于 `src/yafip/data/calendar.py`（`Fetcher._ensure_calendar` 等为薄委托，meta 同步复用）；dense 源回填/补洞时某段抓取后仍有缺失即任务失败——tushare 客户端对 HTTP ≥ 400 返回空表而不抛异常，静默留洞会让水位越过未抓取的交易日；纯尾部请求源未返回数据时只写 WARN（I-25）。
- meta 同步（CN_A）：市值口径日 `as_of` = 市场本地最近**已收盘**交易日（与增量窗口同口径），同步前先补齐近 60 天日历缺窗；市值接口返回空即任务失败，不以 0 行市值报成功（I-25）。
- meta 同步（CN_A）同时同步全部场内 ETF：`get_stock_list` 与 `get_fund_list` 的结果写进同一个 instrument 单元（单事务，复用语义不变），ETF 没有市值所以不产生 `instrument_metric` 行；基金名单取空即整体失败。任务结果多一个 `etf_rows`。

### 3.1 辅助任务（直连提交）

`quality.scan` 与 `derived.rebuild` 是人工触发的辅助任务，经 `DataService.create_quality_scan` / `create_derived_rebuild` 直连 `TaskCenter.submit`，**不注册到 ExecutorRegistry**（不出现在「任务提交」表单）；handler 名分别为 `data.quality` / `data.derived_rebuild`，属 `data.*` 命名例外（常规 handler 为 `tasks.*` / `tasks_ak.*`），在 `register_handlers` 中注册。

任务类型中文名的唯一来源是 `src/yafip/data/executors.py` 的 `TASK_TYPE_LABELS`（5 类主任务 + 上述 2 个辅助任务，辅助任务只登记中文名、不进 `TASK_TYPES`）：「任务提交」下拉与执行器标题、任务列表 / 详情 / 概览最近任务行上的 `task_type_label` 字段都取自它（未知/已下线类型回退为代码）；任务列表页的类型筛选选项须与该表逐项一致（`test_api_executors` 守卫），列表关键词搜索同时按中文名命中。

`derived.rebuild`（实现见 `src/yafip/data/derived/` 与 `src/yafip/data/tasks/derived.py`，测试见 `test_derived_rebuild`）：一期只有 `mode=full`，支持 `scope=all|market` 与可选 `symbols`（指定标的同样全量重算）。写入边界、单写队列、事务与同快照语义见 I-24（唯一规范源）；进度 5% 校验 → 5%→85% 逐标的计算 → 90% 写入 → 100% 完成；目标范围无原始行情、或 CN_A 标的有行情但全历史无有效因子时任务 FAILED 并给中文原因。不引入调度器（I-09）。

## 4. 执行器注册表扩展点（src/yafip/data/executors.py）

```python
ExecutorSpec(name, task_type, source, markets, handler, params_schema, implemented)
```
- 一个 executor = 一个 task_type + 一个数据源 + 一组市场；**1 executor 只绑 1 个 task_type**。
- `build_default_registry()`：tushare×5（CN_A）+ akshare×3（HK/US）；新增源/任务在此注册。
- `params_schema` 驱动前端动态表单（`GET /api/executors`）与后端校验（动态任务页）。
- handler 在 `src/yafip/data/tasks/handlers.py` 装配（`tasks.*` / `tasks_ak.*`）；新数据源：实现 `DataSource`（`src/yafip/data/base.py` 契约，方法带 market）+ 注册 executor + 装配 handler。

## 5. 数据源

| 源 | 市场 | 接口 | 复权 | 市值 |
|---|---|---|---|---|
| tushare | CN_A | 股票：stock_basic / daily / adj_factor / daily_basic；ETF：fund_basic / fund_daily / fund_adj；trade_cal | FACTOR（股票与 ETF 同口径） | 有（meta 落 instrument_metric；ETF 无市值） |
| akshare | HK/US | Sina：stock_hk_hist_sina / stock_us_hist_sina / index_*_daily_sina；日历由指数日K推导 | NONE/1.0 | 无（白名单手工维护） |

tushare 是 `fetch_unit="date"` 的源，额外实现 `get_fund_list` 与 `get_daily_window` / `get_adj_window`（仅用于 ETF 回填）。基金接口的调用形态、行数上限与触顶降级见 `DATA_SOURCES.md` §1.1；各接口上限常量在 `src/yafip/data/tushare_source.py` 的 `ROW_LIMITS`。

限频：`fetch.rpm / meta_rpm` 令牌桶 + 服务端限频协商（协商值不被配置覆盖）；实测东财(EM)接口会触发 IP 限流 → 港美股走 Sina。详见 `DATA_SOURCES.md`。

日历补齐：tushare `trade_cal` 返回全自然日（dense，10 年分段、逐段落库）；akshare 指数日K只返回开市日（sparse，>31 自然日间隔判洞）。补齐与水位密度守卫的唯一规范源见 `docs/INVARIANTS.md` I-22。

## 6. CPU/并发限流（src/yafip/core/task_center.py）

- 并发上限 `task.max_concurrency=10`（Semaphore；超限 PENDING 排队，不占工作线程）。
- 单任务占空比节流：`ctx.checkpoint()` 内 `sleep = min(cpu × (1/budget − 1), 10s)`（`time.thread_time()` 计量本线程 CPU 时间，IO 不计入；10 秒为防假死上限）。
- 全局预算分摊：`budget = min(cpu_ratio, cpu_budget_ratio / active)`。
- DB 提交单写队列：`staging._COMMIT_LOCK`。
- 配置：`task.max_concurrency / cpu_ratio=0.10 / cpu_budget_ratio=0.50`。

## 7. 前端（零构建）

- `web/vendor/` 提供 React 18 + antd 5 + htm/echarts UMD；无 npm/打包链。
- `web/app.js`：ROUTES（`#/data/fetch` 即「任务提交」）、菜单、SSE（`/api/tasks/stream` → `yafip-task` 事件）、`Y.api/Y.qs/Y.useApi`。
- 页面注册 `Y.pages.xxx`：overview/data_source/data_fetch(任务提交)/data_explore/data_kline/data_quality/data_whitelist/tasks/task_detail/system_settings/system_audit/system_about；数据源页面注册 key 为 `data_source`，路由为 `#/data/source`。
- 动态任务表单按 `GET /api/executors` 的 `params_schema` 渲染。
- `web/pages/kline.js` 用 `web/vendor/echarts.js` 画主图（candlestick + MA/BOLL）、成交量副图与可切换的 MACD/KDJ/RSI/自定义指标；指标参数与实例由 `Y.klineChart` 暴露，冒烟测试据此做契约断言。派生 API 集中在 `src/yafip/api/routes_derived.py`（`/api/derived/kline|indicators|profiles|rebuild|state|export`）。`/api/derived/kline` 对单个指标实例的参数/表达式错误做实例级隔离（HTTP 200 + `indicator_errors`，行情照常返回，导出仍严格校验）；`/api/derived/indicators` 支持 `include_disabled=1` 返回停用项供管理列表。
- 白名单页（`web/pages/whitelist.js`）：「精选ETF」弹窗是独立的展示组件 `EtfCatalogModal`（挂在 `Y.etfCatalogModal`，冒烟测试直接渲染模板），数据来自 `GET /api/whitelist/etf-catalog`（精选清单 + 每只的状态：可导入 / 不在元数据 / 不是 ETF；是否已在白名单；历史是否待回填）；「导入所选」调 `POST /api/whitelist/etf-catalog/import`（逐只走手工新增的门禁与审计，无法导入的逐只返回原因）；「回填历史」提交 `bars.range`（`tushare.bars.range`，显式 symbols，起点 `2003-12-01`、截止到昨日）。明细表有「类型」列（ETF 无市值）。
- 价格显示精度由后端统一决定：`/api/derived/kline` 与 `/api/data/daily` 响应随带 `asset_type` 与 `price_digits`（规则 `src/yafip/data/market.py` 的 `price_digits`：ETF 3 位，其余 2 位），前端只读 `price_digits`、不按代码前缀猜；数值本身在各层都不舍入（I-26）。

## 8. 错误码（src/yafip/api/responses.py）

`1001 config · 1002 datasource · 1003 token · 2000 task 基类 · 2001~2004 任务错误 · 3001 executor · 4001 参数/查询 · 4002 派生数据未构建（HTTP 404） · 4003 派生数据异常（HTTP 400） · 5001 whitelist · 5002 mv_unit（历史映射码，当前无抛出，保留兼容） · 6001 market · 7001 staging · 9999 兜底`

## 9. 配置键（src/yafip/config.py DEFAULTS）

`server.port=8203 · server.stop_wait_sec=0 · task.max_concurrency=10 · task.cpu_ratio=0.10 · task.cpu_budget_ratio=0.50 · fetch.rpm=120 · fetch.meta_rpm=1 · fetch.timeout_sec=15 · fetch.retry_max=3 · data.start_date=2003-12-01 · whitelist.metric=total_mv（预留，当前无读取方，口径硬编码 total_mv） · whitelist.threshold_wan=2000000.0 · staging.retention_days=30 · task.retention_days=90 · sse.heartbeat_sec=15`；`server.stop_wait_sec=0` 时 `/api/system/stop` 不设等待上限，关闭阶段 `src/yafip/server.py` 用 `or 5.0` 兜底等待 5 秒；非零值按配置秒数作为普通停止的等待上限（超时强制退出）；`datasource.*` 仅「数据源配置」页读写。A 股元数据只收录当前上市（L）股票（单次 `stock_basic` 调用）与场内存续（L）的 ETF（单次 `fund_basic` 调用，按名称识别，`fetch.meta_rpm` 限频），见 `src/yafip/data/tushare_source.py`。
