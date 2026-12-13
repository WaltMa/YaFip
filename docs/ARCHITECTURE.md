# YaFip 架构（当前代码）

> AI agent 协作规则见 `AGENTS.md`；红线见 `INVARIANTS.md`。

## 1. 分层

```
web/ (UMD 前端) ──fetch──> api/ (FastAPI 路由，含 /api/derived/*)
                                │ get_ctx → AppContext (context.py)
                                ▼
                        data/ (业务层)
           service(提交校验) · fetcher(抓取编排) · whitelist · quality · staging
           derived/(派生层：adjuster · aggregate · indicators · dsl · state · repository · service · params · definitions)
                                │                    │
                        executors.py(注册表)   repository.py(读写) + derived/repository.py(派生读写)
                                ▼                    ▼
                        data/tasks/(handler)   core/db.py(SQLite WAL)
                                                    │
                     原始层 bar_daily/bar_adj_factor ── derived.rebuild（人工全量重建）──> 派生层 derived_bar/derived_state
```

- **api/**：只做参数校验与响应包装（`ok/page/ApiError`），不含业务；跨站写请求有 Origin 校验。
- **core/**：`db.py` 线程本地连接 + `tx()`（BEGIN IMMEDIATE）；`task_center.py` 通用任务状态机 + 限流；`audit/sse/lifecycle`。
- **data/**：业务与数据源；`repository.py` 是唯一 DB 读写实现（行情写只被 staging 调用）。
- **data/derived/**：派生层——由原始层可重算的下游产物；`adjuster/aggregate` 算前复权与 D/W/M/Q/Y，`indicators/dsl` 实时算指标，`state/repository` 管指纹、版本与写入（复用 staging 的 `commit_lock`），`service` 编排重建任务与取数。
- **data/tasks/**：任务 handler（元数据/白名单/日K/派生重建），按数据源绑定独立 Fetcher。
- **分层边界**：原始层只经 staging 三段式写入（I-01，I-24 澄清派生表不属该约束）；派生层只由 `derived.rebuild` 任务重建，指标不落库。

## 2. 数据模型（19 张业务表，`core/schema.sql`，user_version=11）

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
- CN_A 手工新增白名单按 tushare daily 实际覆盖正向放行（沪 6 / 深 00,30 / BJ），其余 ETF/基金/REITs/指数入口拒绝；不删既有成员，`infer_asset_type` 只做元数据标注（I-23）；
- 复权价查询时用 CTE（`repository.daily_query`），LEFT JOIN + anchor 兜底（无因子不丢行）；
- 元数据全量、日 K 仅白名单（incremental 强制；range 显式 symbols 豁免）；
- 派生层覆盖所有有原始 bar 的标的（含 `bars.range` 补过的非白名单标的），策略标的池仍默认取白名单；
- `derived_bar` 每行带 `data_version = hash(raw_fingerprint + anchor_factor + config_version)`；原始层指纹涵盖 `open/high/low/close/vol/amount` 六列整数化求和、因子求和、行数与最大日期；过期（`stale`）由读路径比对当前指纹得到，不自动重建。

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
      → 全部单元完成 → commit_units（单事务 upsert；COMMIT 成功后才标 applied，跨 batch，单写队列 _COMMIT_LOCK）
  → 仅 bars.incremental 且整次无失败且未带显式 symbols → sync_state.last_trade_date 推进到窗口最后开市日
  → 任务 SUCCESS（守卫 UPDATE 生效）→ success_hooks：staging.cleanup_succeeded 自动清理
    （读 sync_state 水位，保留规则与手动 /api/system/cleanup 相同；回调异常仅 WARN，不影响任务状态）
  → 失败/被杀：文件保留（created/validated），重跑按 I-01~I-04 复用，DB 零污染
```

复用三分支（fetcher）：两 kind 全 applied → 跳过；两 kind 在（含 validated）→ 不重抓 + validated 入提交批次；覆盖不全 → 重抓。复用按 `task_type/executor/symbols 集合` 隔离：批次级 `target_symbols_hash` 指纹比对（等价集合全等；旧清单回退单元级 symbols_hash/旧 symbols 列表）。meta（sync_all/sync_symbols）kill 重跑复用同 task_type/executor 的 validated 单元（CN_A 需 instrument+metric 齐备），applied 不复用（全量刷新避免陈旧）。

增量水位语义：
- **未收盘截止到市场本地昨日**：增量窗口上限按 `policy.market_closed` 判定——先把 UTC 按市场本地时区换算（CN_A/HK UTC+8，US 美东近似 DST），得到「市场本地日期+时间」，再比较是否过收盘时刻（CN_A 15:00 / HK 16:00 / US 16:00 美东）；未收盘则不纳入市场本地“今天”，由 `latest_open_date` 收敛到最近一个已收盘的开市日。US 交易日相对服务器日期有偏移，绝不使用服务器 `today-1` 推导（会把正在交易的美股日期当作已收盘、抓盘中快照）；
- **带 symbols 不推水位**：增量带显式 symbols 是部分抓取，不推进整市场 WHITELIST 水位（其余白名单成员该段历史仍需覆盖）；
- **0 命中判失败**：源有数据但 0 命中目标集合 → 当日失败、不推水位（白名单含源不覆盖标的时持续失败直到移除，可见可处置，不再静默永久跳过）；
- **水位已最新 → 空窗口 no-op**：incremental 的 start=水位+1 > end 时返回成功、0 个交易日、水位不动（收盘后重跑/盘前跑属正常场景，不报参数错误）；range/full/repair 的 start>end 仍报错；
- **akshare 单标的失败写任务结果**：单标的接口失败只跳过该标的（不阻断整日），失败清单经 `df.attrs["failed_symbols"]` 传出并汇总进任务结果 `result["failed_symbols"]`（任务详情可见、可查），水位仍推进（避免退市标卡死整市场）；缺失数据需用日K区间/修复或质量页一键补缺。
- **交易日历缺窗补拉与水位密度守卫（I-22）**：`_plan` 先检测请求窗口内的日历空洞——dense 源（tushare `trade_cal` 返回全自然日）按“自然日无行”判缺，sparse 源（akshare 指数日K只返回开市日）按相邻开市日间隔 >31 自然日判洞；窗口外的日历不参与判定。`_ensure_calendar` 只补缺失窗口，tushare 按 `calendar_chunk_years=10` 分段、每段成功后立即落库，重跑只拉剩余段。增量推进水位前 `_watermark_density_ok` 做密度 sanity：实际清单跨度超过 1 年且交易日数 <150/年时不推进水位，并在 `result.message` 与任务日志记录“日历疑似空洞”；数据照常入库，检查/补齐日历后重跑即可。

### 3.1 辅助任务（直连提交）

`quality.scan` 与 `derived.rebuild` 是人工触发的辅助任务，经 `DataService.create_quality_scan` / `create_derived_rebuild` 直连 `TaskCenter.submit`，**不注册到 ExecutorRegistry**（不出现在「任务提交」表单）；handler 名 `data.quality_scan` / `data.derived_rebuild`，属 `data.*` 命名例外（常规 handler 为 `tasks.*` / `tasks_ak.*`），在 `register_handlers` 中注册。

`derived.rebuild`（规格 `.comate/specs/derived-data-layer/doc.md` §7）：一期只有 `mode=full`，支持 `scope=all|market` 与可选 `symbols`（指定标的同样全量重算）。计算在事务外、逐标的只读快照（指纹与数据同快照），可取消且受 CPU 占空比节流；写入按标的分批事务（每批 `DELETE` → 批量 `INSERT` → 写 `derived_state` → `COMMIT`，单标的五周期原子），复用 `staging.commit_lock()` 提交单写队列，事务内不 checkpoint、不写进度/日志。进度 5% 校验 → 5%→85% 逐标的计算 → 90% 写入 → 100% 完成。目标范围无原始行情、或 CN_A 标的有行情但全历史无有效因子时任务 FAILED 并给中文原因。不引入调度器（I-09）。

## 4. 执行器注册表扩展点（data/executors.py）

```python
ExecutorSpec(name, task_type, source, markets, handler, params_schema, implemented)
```
- 一个 executor = 一个 task_type + 一个数据源 + 一组市场；**1 executor 只绑 1 个 task_type**。
- `build_default_registry()`：tushare×5（CN_A）+ akshare×3（HK/US）；新增源/任务在此注册。
- `params_schema` 驱动前端动态表单（`GET /api/executors`）与后端校验（动态任务页）。
- handler 在 `data/tasks/handlers.py` 装配（`tasks.*` / `tasks_ak.*`）；新数据源：实现 `DataSource`（base.py 契约，方法带 market）+ 注册 executor + 装配 handler。

## 5. 数据源

| 源 | 市场 | 接口 | 复权 | 市值 |
|---|---|---|---|---|
| tushare | CN_A | stock_basic / daily / adj_factor / daily_basic / trade_cal | FACTOR | 有（meta 落 instrument_metric） |
| akshare | HK/US | Sina：stock_hk_hist_sina / stock_us_hist_sina / index_*_daily_sina；日历由指数日K推导 | NONE/1.0 | 无（白名单手工维护） |

限频：`fetch.rpm / meta_rpm` 令牌桶 + 服务端限频协商（协商值不被配置覆盖）；实测东财(EM)接口会触发 IP 限流 → 港美股走 Sina。详见 `DATA_SOURCES.md`。

日历补齐：tushare `trade_cal` 返回全自然日（dense，10 年分段、逐段落库）；akshare 指数日K只返回开市日（sparse，>31 自然日间隔判洞）。补齐与水位密度守卫见 §3 与 `INVARIANTS.md` I-22。

## 6. CPU/并发限流（task_center.py）

- 并发上限 `task.max_concurrency=10`（Semaphore；超限 PENDING 排队，不占工作线程）。
- 单任务占空比节流：`ctx.checkpoint()` 内 `sleep = min(cpu × (1/budget − 1), 10s)`（`time.thread_time()` 计量本线程 CPU 时间，IO 不计入；10 秒为防假死上限）。
- 全局预算分摊：`budget = min(cpu_ratio, cpu_budget_ratio / active)`。
- DB 提交单写队列：`staging._COMMIT_LOCK`。
- 配置：`task.max_concurrency / cpu_ratio=0.10 / cpu_budget_ratio=0.50`。

## 7. 前端（零构建）

- `web/vendor/` 提供 React 18 + antd 5 + htm/echarts UMD；无 npm/打包链。
- `web/app.js`：ROUTES（`#/data/fetch` 即「任务提交」）、菜单、SSE（`/api/tasks/stream` → `yafip-task` 事件）、`Y.api/Y.qs/Y.useApi`。
- 页面注册 `Y.pages.xxx`：overview/datasource/data_fetch(任务提交)/data_explore/data_kline/data_quality/data_whitelist/tasks/task_detail/system_settings/system_audit/system_about。
- 动态任务表单按 `GET /api/executors` 的 `params_schema` 渲染。
- `pages/kline.js` 用 `vendor/echarts.js` 画主图（candlestick + MA/BOLL）、成交量副图与可切换的 MACD/KDJ/RSI；指标参数与实例由 `Y.klineChart` 暴露，冒烟测试据此做契约断言。派生 API 集中在 `api/routes_derived.py`（`/api/derived/kline|indicators|profiles|rebuild|state|export`）。

## 8. 错误码（api/responses.py）

`1001 config · 1002 datasource · 1003 token · 2000 task 基类 · 2001~2004 任务错误 · 3001 executor · 4001 参数/查询 · 4002 派生数据未构建（HTTP 404） · 5001 whitelist · 5002 mv_unit（历史映射码，当前无抛出，保留兼容） · 6001 market · 7001 staging · 9999 兜底`

## 9. 配置键（config.py DEFAULTS）

`server.port=8203 · server.stop_wait_sec=0 · task.max_concurrency=10 · task.cpu_ratio=0.10 · task.cpu_budget_ratio=0.50 · fetch.rpm=120 · fetch.meta_rpm=1 · fetch.timeout_sec=15 · fetch.retry_max=3 · data.start_date=2003-12-01 · whitelist.metric=total_mv（预留，当前无读取方，口径硬编码 total_mv） · whitelist.threshold_wan=2000000.0 · staging.retention_days=30 · task.retention_days=90 · sse.heartbeat_sec=15`；`server.stop_wait_sec=0` 时 `/api/system/stop` 不设等待上限，关闭阶段 `server.py` 用 `or 5.0` 兜底等待 5 秒；非零值按配置秒数作为普通停止的等待上限（超时强制退出）；`datasource.*` 仅「数据源配置」页读写。A 股元数据只收录当前上市（L）股票（单次 `stock_basic` 调用），见 `data/tushare_source.py`。
