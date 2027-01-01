# AGENTS.md — YaFip AI 协作指南

> 面向 AI agent 的规则文件。给人看的快速说明见 `README.md`；架构见 `docs/ARCHITECTURE.md`；红线见 `docs/INVARIANTS.md`。
> 只写规则，不写散文。

## 1. 项目定位

- 本地多市场日 K 量化数据底座（A 股优先），面向优质标的的日 K 波段决策；支持数据查询、多源抓取、白名单、异步任务、审计、**派生数据层（多周期前复权行情 + 实时指标）与 K 线分析页**、**选股策略（研究域 `strategy.*`：A 股候选池，版本化规则 + 只读建议）**；回测为后续规划（未实现）。
- **不做**：实盘接入/下单（永久不做）、日内/高频、长期投研分析、例行任务（全部人工触发，无调度器）、多用户/鉴权/密码；选股策略也不做价格止损 / 自动交易（I-28）。

## 2. 命令

- 依赖安装：`uv sync`。**pyproject.toml 变更后必须 `uv lock`**（uv.lock 是唯一真相；`uv sync --frozen` 必须可复现）。
- 测试：`uv run pytest`；前端冒烟 `node tests/frontend_smoke.js`；真实接口冒烟 `YAFIP_TUSHARE_TOKEN=xxx uv run pytest -m slow`（tushare 无 token 自动 skip；akshare 已安装时执行真实网络请求，网络/接口错误会 FAIL）；测试夹具与加测写法见 `docs/TESTING.md`。
- 运行：`start_yafip.bat start` / `./start_yafip.sh start`（start/stop/restart；`-b` 后台；`--force` 强停；`--no-browser`）。
  - 或 `uv run python -m yafip.server`；启停工具 `python -m yafip.cli start|stop|restart`。
- 默认端口 8203（`YAFIP_PORT` / 界面「系统设置」可改），页面 `http://127.0.0.1:8203`。
- 改动交付前必跑：`uv run pytest` + `node tests/frontend_smoke.js`。
- 单测行覆盖率：每次提交代码**强烈建议 ≥80%**，不强制；测量 `uv run --with pytest-cov pytest --cov=yafip --cov-report=term-missing`（pytest-cov 非项目依赖，用临时依赖注入）。

## 3. 目录地图

```
src/yafip/
  server.py            # FastAPI 装配 + lifespan（build_context 单一装配点）
  cli.py               # start/stop/restart
  bootstrap.py         # 建库/版本守卫/迁移脚手架（initialize）
  config.py            # 配置（app_config 持久化；DEFAULTS/VALIDATORS/REMOVED_KEYS）
  runtime.py context.py
  api/                 # 路由层：routes_{dataquery,datasource,executors,fetch,overview,system,task,whitelist,derived,strategy} + deps/responses
  core/                # db.py(线程本地连接+tx) schema.sql(25表权威DDL,user_version=12) task_center.py(状态机+限流+成功回调) audit.py sse.py lifecycle.py cancel_token.py
  data/
    market.py          # 市场常量/符号规范化/infer_asset_type/infer_exchange/price_digits(价格显示位数)
    base.py            # DataSource 抽象 + 源侧列契约（ts_code…；FUND_COLUMNS 场内 ETF 名单）
    repository.py      # 读写（含查询时复权 CTE）；行情写只经 staging
    staging.py         # created→validated→applied 状态机 + 校验器 + 单事务提交 + 复用/保留 + 原子manifest/成功后清理
    executors.py       # ExecutorSpec/Registry（扩展点）+ build_default_registry
    registry.py        # 数据源元数据注册表（数据源配置页与 API 校验的唯一来源）
    service.py         # DataService.submit（注册中心校验；注入 market/executor 到 params）+ create_quality_scan / create_derived_rebuild（辅助任务直连提交）
    derived/           # 派生层：adjuster/aggregate(前复权与D/W/M/Q/Y) · indicators/dsl(富途口径指标与受限DSL) · state(指纹/版本) · repository(只读快照+单事务写入) · service(重建编排/取数/导出) · params · definitions
    tasks/             # handler：meta_sync_all/symbols、whitelist_update、bars_incremental/range（handlers.py 装配，按 source 绑定 Fetcher）；derived.py 为 derived.rebuild handler
      policy.py        # 复权策略、市场单位、市场本地收盘判定
      meta.py          # 元数据同步 handler（validated 单元复用；as_of=最近已收盘交易日，市值空即失败 I-25；股票与场内 ETF 写同一个 instrument 单元）
    fetcher.py         # 水位增量/区间抓取编排（复用三分支；ETF 历史回填走按标的分支）
    calendar.py        # 交易日历补齐：缺失窗口判定/分段抓取/dense 留洞即失败（I-22/I-25；fetcher 与 meta 共用）
    whitelist.py       # 只进不出 + 读表规则 + 精选 ETF 一键导入
    etf_catalog.py     # 精选 ETF 清单（内置常量：代码/分类/主题，39 只）
    quality.py         # 质量扫描（market 维度）
    tushare_source.py  # A股源（仅 CN_A；限频/退避）；股票 + 场内 ETF（fund_basic/fund_daily/fund_adj，按 instrument.asset_type 分流）
    akshare_source.py  # 港美股源（Sina 为主；日历由指数日K推导）
    migrations.py      # 最小版本化迁移脚手架
  strategy/            # 研究域（选股策略，v12）：只读原始层与旁路表，写 strategy_*；不下单、不改白名单（I-27~I-33）
    errors.py          # StrategyError(8001) / RuleError(8002) / IngestError(8003)
    metrics.py         # 指标键字典 METRIC_SPECS（内置/旁路、period、缺失默认处置、枚举白名单）+ MetricValue（来源/置信度/证据）
    rules.py           # RULE_VERSION + DEFAULT_RULES(17 条) + validate_rules + evaluate（受限算子表，无 eval/exec）
    evaluator.py       # 漏斗纯函数 run_layer/run_funnel/run_portfolio（VETO 剔除 / REVIEW 记原因 / SCORE 加分）
    ingest.py          # 旁路产物校验流水线（整批成败，8003 带行号）+ CSV/JSON 解析 + .done 标记读写
    repository.py      # strategy_* 唯一写入点（seed_rules/replace_hits/save_pool/ingest_metrics/prune_snapshots）+ 原始层只读视图
    service.py         # StrategyService：create_screen / screen（筛选）；create_ingest / ingest（旁路接入）/ coverage（覆盖诊断）/ 查询
    handlers.py        # strategy.screen / strategy.ingest 常量 + handler 工厂（辅助任务，直连提交）
web/                   # 零构建 UMD 前端（app.js + components/{ui,strategy}.js + pages/*.js + vendor/）
tests/                 # pytest + frontend_smoke.js
docs/                  # 本文档 + ARCHITECTURE + INVARIANTS + DATA_DICTIONARY + DATA_SOURCES + RUNBOOK + TESTING + specs/（SDD 规格，不进 git）
data/                  # 运行时 DB/日志/staging（gitignore 根级锚定 /data/ /logs/，勿改动）
```

## 4. 核心约定（改代码前必读）

- **事实源分两层**：当前实现事实以代码与 `src/yafip/core/schema.sql` 为准；设计约束以 `docs/INVARIANTS.md` 为唯一规范源；其它文档（除 INVARIANTS 外的 `docs/*` 与 `README.md`）只做摘要，冲突时同步修正。
- **实现违反红线时按缺陷排查**，不得仅为匹配现有代码而降低红线；确需调整约束，必须显式修订对应 INVARIANTS 条目及检查方式。文档不得留 git 冲突标记（`tests/test_docs.py` 在 pytest 中守卫）。
- 日期 `YYYY-MM-DD`；时间戳用 `src/yafip/core/db.py` 的 `now_iso()`；**日志/message/UI 一律中文**。
- 统一主键 `(market, symbol)`；`market ∈ {CN_A, HK, US}`；symbol 规范化只发生在 executor 边界（`src/yafip/data/market.py`）；`ts_code` 是源侧字段，不是主键。
- **入库铁律**：行情/元数据必须走 `staging → validate → commit` 三段式（`src/yafip/data/staging.py`）；禁止直接 INSERT/UPDATE 行情表。白名单/任务/审计等非行情表可直写。**例外见 I-24**：派生表只由 `derived.rebuild` 人工任务重建，写边界与单写队列以 I-24 为准。**研究域见 I-27**：`strategy_*` 只经 `src/yafip/strategy/repository.py` 写入，命中 + 快照 + 水位在一个事务内，不写回原始层 / 派生层 / 白名单。
- 任务模型：`task_type × executor`；executor 在 `src/yafip/data/executors.py` 注册（**一个 executor 只绑 1 个 task_type**）；handler 名 = `tasks.*`（tushare）/ `tasks_ak.*`（akshare），在 `src/yafip/data/tasks/handlers.py` 装配；提交经 `DataService.submit`（校验不符 400，不进队列）。**辅助任务例外**：`quality.scan` / `derived.rebuild` / `strategy.screen` / `strategy.ingest` 不经注册中心，前两个由 `DataService.create_*`、选股的两个由 `StrategyService.create_screen` / `create_ingest` 直连 `TaskCenter.submit`，handler 名为 `data.*`（避免出现在「任务提交」表单），仍为 `source="manual"` 人工触发（I-09）。
- 增量水位 `sync_state(market, dataset, scope='WHITELIST')`：整次成功才推进；`bars.range` 任务及 fetcher 内部 `full/repair` mode 永不推进（`full/repair` 当前未暴露为 task_type）；水位与白名单内容解耦。研究域另有一行 `dataset='STRATEGY'` / `scope='SCREEN'`（选股筛选的运行水位，I-32）；读方按 `dataset='bars'` 过滤，两行互不影响。
- 选股策略（研究域）红线 I-27~I-33：规则只随代码升级（改 `DEFAULT_RULES` + 升 `RULE_VERSION`，**不设改规则的端点或配置键**，不原地改已生效规则行）；新增指标键进 `src/yafip/strategy/metrics.py` 的 `METRIC_SPECS`，**不得引入价格 / 涨跌幅字段**；每条规则的 `on_missing` 必须等于指标键默认值（I-30）；内核不联网、不调数据源与 LLM（旁路管道负责取数）；候选池与白名单隔离（I-31）；筛选日不得早于市值快照日（I-32）；**旁路接入边界（I-33）**：旁路指标只经 `strategy.ingest` 任务或 `POST /api/strategy/metrics/ingest` 入库，整批成败（任一行不合法即 8003、一行不写），只接受 `strategy.ingest_dir` 内的文件，内核不联网取数。新增旁路指标 = 在 `METRIC_SPECS` 登记 + 新规则版本 + `docs/DATA_SOURCES.md` §6 的产物格式。**人工处置只留痕（I-28）**：持仓 / 决策 / 命中复核只由人通过接口触发，每条决策恰好一行审计、只追加不修改；内核与页面都不写「是否超限」「行业暴露」「合规率」之类的自动判定。
- 复用/保留语义见 `docs/INVARIANTS.md` I-01~I-04（VALIDATED 状态必须被使用、复用按 task_type/executor/symbols 隔离、incremental 保留到水位覆盖）。
- 交易日历缺窗补拉与水位密度守卫：见 `docs/INVARIANTS.md` I-22；日历/市值静默空结果防线见 I-25。
- CN_A 手工新增白名单门禁：见 `docs/INVARIANTS.md` I-23（股票按代码段、ETF 只认元数据里的 `asset_type='ETF'`；`infer_asset_type` 只做 `instrument.asset_type` 标注，不作门禁依据）。
- ETF 数据链路：见 `docs/INVARIANTS.md` I-26（名单是源的正向名单、按 `instrument.asset_type` 路由接口、两类接口成对到齐否则整日失败、按日触顶即定向降级、历史回填按标的取数）。基金接口的调用形态与行数上限以 `docs/DATA_SOURCES.md` §1.1 的实测为准：不支持的参数组合（如 `fund_daily` 多只 `ts_code`）**静默返回空表**，新增调用形态必须先探测再写进适配器。
- 错误：业务异常带 `code` + `http_status`，挂到 `src/yafip/api/responses.py` 的 `install_error_handlers`（错误码见 ARCHITECTURE §错误码）。
- 配置：新键进 `src/yafip/config.py` 的 `DEFAULTS` + `VALIDATORS`；`datasource.*` 只经「数据源配置」页读写（/api/config 过滤、拒绝 set_many）。
- 迁移：`src/yafip/data/migrations.py` 最小脚手架（按 user_version 推进，当前 `user_version=12`，v11 / v12 为空操作占位）；schema 变更=新迁移；旧库（`user_version < 10`）由 `init_schema` 版本守卫**直接报错并提示归档**，不迁移；v10 / v11 库启动时原地建新表并升到 12。
- 前端：零构建 UMD（React 18 + antd 5 + htm），页面注册到 `Y.pages`，路由在 `web/app.js` ROUTES；接口经 `Y.api`。选股页面的口径纯函数与漏斗图放 `web/components/strategy.js`（`Y.strategyUi` / `Y.strategyChart`），页面只做编排；`sc_*.js` 文案不出现「实时 / 即时 / 推送」（告警是人工运行级），不展示涨跌色。

**改动同步映射（改代码时对照）**

| 改动 | 必须同步 |
|---|---|
| 表结构 / `src/yafip/core/schema.sql` | `src/yafip/data/migrations.py` + `bootstrap.py` 版本守卫 + `user_version`（当前 12）+ `docs/DATA_DICTIONARY.md` §2/§3/§4 + `docs/ARCHITECTURE.md` §2 |
| 配置键 `DEFAULTS` | `VALIDATORS` + `docs/ARCHITECTURE.md` §9 配置键清单 |
| executor / task_type / 新数据源 | `src/yafip/data/executors.py` + `src/yafip/data/tasks/handlers.py` + `src/yafip/data/registry.py` + `docs/DATA_SOURCES.md` §4 + `docs/ARCHITECTURE.md` §4 |
| 新增 task_type（含辅助任务） | 中文名登记到 `TASK_TYPE_LABELS` + `web/pages/tasks.js` 类型筛选选项（两者逐项一致，`test_api_executors` 守卫） |
| 任务状态机 / 水位 / 派生层语义 | 对应 `docs/INVARIANTS.md` 条目（唯一规范源）；其它文档只留一句摘要 + 链接 |
| 研究域规则集 / 指标键 / 落库语义 | 升 `RULE_VERSION` + `docs/DATA_DICTIONARY.md` §4（指标键表）+ 对应 `docs/INVARIANTS.md` 条目（I-27~I-33） |
| 旁路产物的格式或校验规则 | `docs/DATA_SOURCES.md` §6 + `docs/RUNBOOK.md` 的接入排障条目 + I-33 |
| 新增 `sc_*` 页面或改动选股页面口径 | `web/app.js` ROUTES/菜单 + `web/index.html` + `tests/frontend_smoke.js`（`pageFiles`、契约断言、文案守卫；新断言做变异验证；带参数的路由经 `Y.resolveRoute` 断言）+ `docs/TESTING.md` 里的页面数 |
| 新增红线 | 在 `docs/INVARIANTS.md` 加行，并写可执行的「检查方式」（测试名或 grep 命令） |
| 新 API 路由 / 错误码 | `docs/ARCHITECTURE.md` §8 错误码表 |

## 5. DO NOT 清单

- 不直接 `INSERT/UPDATE` `bar_daily / bar_adj_factor / instrument / instrument_metric`（走 staging）。
- 不引入 ORM / 消息队列 / 微服务 / 前端构建链 / 定时调度器。
- 不把 `task.business/action` 加回来；不加回 `ts_codes / enabled / included` 等已下线兼容字段。
- 不把 `.gitignore` 的 `/data/` `/logs/` 改回无锚定（`data/` 会吞掉 `src/yafip/data/`）。
- 不重建 `fetch_progress`（已删除；覆盖事实源 = bar 表 + staging + sync_state）。
- 不改 `src/yafip/core/schema.sql` 之外的表结构却不写迁移；不在 handler 里绕过 executor 注册中心。
- 不在 staging 校验通过后漏掉 `mark VALIDATED`（否则重跑会重复请求数据源）。
- 不新增例行/定时任务；任务一律 `source="manual"` 人工触发。
- 不把 token 写日志 / 环境变量 / /api/config 响应。
- 不绕过 `src/yafip/strategy/repository.py` 写 `strategy_*`；不原地修改已生效的规则行（改阈值 = 升 `RULE_VERSION`）；不往选股内核加价格类指标、下单 / 止损逻辑或联网取数；不为了迁就产物放宽接入校验（枚举白名单、口径版本、原文坐标、目录限制）；不在内核或页面里写「是否超限 / 行业暴露 / 合规率」之类的自动判定；不更新或删除决策记录。

## 6. 协作偏好

- 中文沟通；结论先行（完成情况 / 剩余问题 / 下一步）。
- **技术问题直接修**（含文档矛盾）；仅个人偏好/口味类选择先向用户确认。
- 大块交付后用户可能「自己先看看」——此时停止推进，简短收尾。
- 功能（独立完整功能，小功能可豁免）开发必须走 SDD（Spec-Driven Development，任何 agent，工具无关）：`docs/specs/{name}/doc.md → tasks.md → 逐任务执行 → summary.md`；每任务后跑 pytest，不许堆积未验证改动。`doc.md` 必须是完整自包含的方案文档（不依赖外部文档即可开发）：外部材料的依赖内容直接并入 `doc.md`，纯背景性材料在引用处标注状态（仓库外 / 无内容依赖），原则上不设 `doc-ref.md`，仅当材料无法并入且确需登记时才例外新增；`tasks.md` 是活文档，执行中发现方案问题先在 `tasks.md` / `doc.md` 留痕再改代码，禁止代码与规格静默分叉。该规则为开发协作约定，`docs/specs/` 不纳入 git 版本管理（`.gitignore` 已锚定，目录可能为空/缺失）；docs 不引用该目录，缺 spec 时以 `docs/INVARIANTS.md` 与代码为准。
- 交付前自查：pytest 全绿 + frontend_smoke 通过；CI 也在 PR 到 main 时执行同一组检查（且只接受从 dev 分支发起）。**版本管理由用户维护**：仓库中已有的 `.git/` 与 `.github/workflows/` 是用户设施；agent 不主动执行 git 写操作（commit/push/分支/reset 等），只读查询（status/diff/log）允许。

## 7. 文档索引

- `README.md` — 给人看的快速说明（启动/首次使用/边界）
- `docs/ARCHITECTURE.md` — 当前代码架构（分层/表/任务生命周期/扩展点）
- `docs/INVARIANTS.md` — 红线清单（验收对照，含派生层写入边界 I-24、研究域 I-27~I-33）
- `docs/DATA_DICTIONARY.md` — 数据字典（字段口径、枚举、派生层指纹、研究域表与指标键）
- `docs/DATA_SOURCES.md` — 数据源接口摸底与扩展指南（新增数据源先读它）；选股旁路指标产物的接入契约（§6）
- `docs/RUNBOOK.md` — 排障手册（症状→诊断→处置；备份/恢复、限频惩罚、staging 异常）
- `docs/TESTING.md` — 测试与验证指南（命令、夹具、加测写法、文档守卫）
- `docs/specs/` — SDD 规格目录（不进 git）：每个功能任务一个子目录，含 `doc.md` / `tasks.md` / `summary.md`（外部材料并入 doc.md，例外才设 doc-ref.md）；开工前先查有无相关先例
