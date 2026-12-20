# YaFip 红线清单（INVARIANTS）

> 改代码/评审时逐条对照；违反即缺陷。每条附「检查方式」。

| # | 红线 | 检查方式 |
|---|---|---|
| I-01 | 入库必须过 staging 三段式（staging → validate → commit）；禁止直接 INSERT/UPDATE 行情表 | `grep -rn -e "INSERT INTO bar_daily" -e "INSERT INTO bar_adj_factor" -e "INSERT INTO instrument" src/yafip --include=*.py` 应只命中 repository.py 的 upsert_*（仅被 staging.commit 调用） |
| I-02 | `(market, symbol)` 复合主键；`ts_code` 只是源侧字段 | schema.sql 各业务表主键；repository 查询均带 market |
| I-03 | 白名单只进不出：无 `included`/`enabled`/整表替换；删除仅 Web 人工 + audit | schema.sql whitelist_member 无 included；whitelist.py 无 DELETE 全表/`included=0` 写入 |
| I-04 | 水位与白名单内容解耦；`bars.range` 任务及 fetcher 内部 `full/repair` mode 永不推进 `sync_state`；`full/repair` 当前未暴露为 task_type | fetcher：`set_sync_state` 仅在 `mode=="incremental"` 分支出现 |
| I-05 | 一个 executor 只绑 1 个 task_type；提交校验不符直接 400 不进队列 | executors.py ExecutorRegistry.validate_submission；test_executors.py |
| I-06 | `.gitignore` 的 `/data/`、`/logs/` 必须根级锚定（禁止无前导斜杠） | `git check-ignore -v src/yafip/data/fetcher.py` 应返回空；root `data/` 仍被忽略 |
| I-07 | 旧库（`user_version<10`）直接报错并提示归档，不迁移 | db.init_schema 版本守卫；test_migrations.py 的 SchemaVersionError 用例 |
| I-08 | token 只存本地 SQLite（app_config `datasource.*`），页面维护；不出现在 /api/config，不走环境变量 | config.py DATASOURCE_KEY_PREFIX 过滤；test_datasource_api 断言 |
| I-09 | 无实盘 / 无日内 / 无策略回测（后续规划）；任务全人工触发（无调度器） | `grep -ri "apscheduler" src` 为空；task.source 仅 manual/system |
| I-10 | VALIDATED 状态必须被使用（校验通过即标；kill 后重跑复用） | fetcher/meta 校验通过后均有 `mark_unit_status(...,"validated")`；meta kill 重跑复用 validated 单元（`meta._sync` reusable_units）；test_staging VALIDATED 生命周期用例 |
| I-11 | 复用必须按 `task_type/executor/symbols` 隔离；range 文件不得被 incremental 误用 | staging.reusable_units 过滤参数；test_fetcher::test_incremental_does_not_reuse_range_files |
| I-12 | 保留策略——applied：incremental 保留到水位覆盖（无水位也保留）、range applied 即清；validated：incremental 在 `unit_key ≤ 水位` 后可清（复用窗口从水位+1 起，不再可能复用）、range validated 超保留期可清（复用仅 incremental 分支，range validated 从不参与复用）、无水位一律保留；created/failed 超保留期清 | staging.cleanup 分支；test_staging cleanup 与 validated 清理用例 |
| I-13 | pyproject 变更后必须 `uv lock`（uv.lock 与依赖一致，`--frozen` 可复现） | `uv lock --check`；uv.lock 含 akshare |
| I-14 | CPU 限流：单任务 ≤10% 占空比、并发 ≤10、全局预算分摊；DB 提交单写队列 | task_center 常量/current_budget/_COMMIT_LOCK；test_cpu_throttle/test_concurrency |
| I-15 | 数据写入必须显式落 `currency/vol_unit/amount_unit`（`market_units`），无全局隐式单位约定 | staging.commit_units 对 bars dataset 断言三参数非空（缺失抛 StagingError）；fetcher commit 传 market_units |
| I-16 | 前端零构建（UMD），不引入 npm/打包链 | web/vendor UMD；无 package.json 构建步骤 |
| I-17 | FACTOR 模式复权因子必须 >0（0/负值会让查询除零出 NULL 价格）；查询层因子取值（anchor 与缺失日前向填充）一律过滤 `adj_factor > 0` | staging.validate_unit FACTOR 分支；repository.daily_query 因子子查询 |
| I-18 | staging 提交：manifest 标 applied 必须在 DB COMMIT 成功之后（防止断电留“已 applied 但无数据”假象导致水位跳过）；manifest 重写必须临时文件 + `os.replace` 原子替换（并发读/写中途被杀不得留半截 JSON） | staging._commit_locked 中 mark applied 位于 tx 块外；staging._save_manifest 走 tmp+os.replace；test_staging 提交与写失败原子性用例 |
| I-19 | 配置/白名单门槛拒绝 nan/inf 毒值（否则持久化后 JSON 序列化 500） | config._require_int/_require_float 的 isfinite 检查；whitelist.update_config |
| I-20 | 服务仅接受本机回环 Host（127.0.0.1/localhost/::1），防 DNS rebinding；api_url 仅 https 或本机 http（防 token 明文外发），且只对支持端点的源生效——akshare 等本地库型源忽略 token/api_url/源级限频，只保留启用开关（registry 的 requires_token/supports_api_url/supports_rpm 为唯一来源）；api_url 校验规则实现在 `data/base.py` 的 `api_url_violation`，保存侧与读取侧共用——tushare `_pro` 读取时同样校验（防直改库/历史脏值绕过保存校验），违规即 Fatal；tushare 客户端无条件显式设置请求地址，默认 `https://api.tushare.pro/dataapi`（缺 `/dataapi` 会请求 `/daily` 得到空数据），设置失败即 Fatal、不回退明文 http | server._hostname_allowed；base.api_url_violation；routes_datasource._validate_api_url / save_datasource；tushare_source.DEFAULT_API_URL / _pro；test_origin_guard / test_tushare_source_contract / test_datasource_api |
| I-21 | 增量 0 命中分两种：目标标的均源侧已知（instrument 存在或历史落过行情）视为上市前/停牌/退市等合法无成交并跳过；存在源不覆盖标的时判失败、不推水位；date 源连续 ≥3 个交易日同因失败时断路提前终止（防止无水位时扫完整窗才 FAILED）。无水位增量按 instrument.list_date 收窄起点（不要求原始层为空）。增量带显式 symbols 不推进整市场水位；未收盘不纳入“市场本地今天”（按市场本地日期+时间判定，US 不依赖服务器日期）；水位已最新（start>end）时增量空窗口 no-op 成功，不报参数错误、不动水位 | fetcher._process_unit / run / _plan；repository.known_symbols / instrument_list_dates；test_bugfix_regression；test_fetcher 空窗口/断路器用例 |
| I-22 | 交易日历只按缺失窗口补拉：dense 源按自然日空洞判缺；sparse 源除内部 >31 天空洞外，还按全局 MIN/MAX 补窗口首尾未覆盖段（否则新交易日永不补拉）；tushare 10 年分段且每段成功后立即落库；水位推进前做密度 sanity——跨年清单交易日 <150/年时不推进水位，并在任务结果 message / 任务日志记录“日历疑似空洞” | fetcher._calendar_missing_windows / _ensure_calendar / _fetch_calendar / _watermark_density_ok；tushare_source.calendar_chunk_years=10 与 calendar_dense=True；test_fetcher 的日历补缺、分段续传、密度守卫用例 |
| I-23 | CN_A 白名单手工新增按 tushare daily 实际覆盖正向放行（沪 6 / 深 00,30 / 全部 BJ），其余 ETF/基金/REITs/指数一律入口拒绝（fail-closed，不依赖 `infer_asset_type` 前缀黑名单）；不删除既有成员，HK/US 不受影响 | whitelist._cn_a_daily_covered / add_member；test_whitelist 的拒绝与放行用例 |
| I-24 | **派生层写入边界**：I-01 的「行情表」指原始层 `bar_daily`/`bar_adj_factor`/`instrument`/`instrument_metric`；`derived_bar`/`derived_state` 是可删除可重建的下游产物，**不属于**该约束，只由人工任务 `derived.rebuild` 写入，禁止写回原始层。派生写入必须复用 I-14 的提交单写队列（`staging.commit_lock()`），按标的分批事务（每批 `DELETE`→批量 `INSERT`→写 state→`COMMIT`，单标的五周期原子），事务内不 checkpoint、不写进度/日志；计算在事务外且指纹与数据来自同一只读快照。一期只全量，不自动重建（I-09），过期由读路径比对指纹返回 `stale`。指标不物化，MA/BOLL/MACD/KDJ/RSI 与自定义 DSL 按请求实时算 | `src/yafip/data/derived/repository.py` 与 `src/yafip/data/tasks/derived.py`；`test_derived_rebuild` 的幂等、回滚、同快照与单写队列用例 |

