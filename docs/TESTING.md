# YaFip 测试与验证指南（TESTING）

> 规则见 `AGENTS.md`；红线与对应测试见 `docs/INVARIANTS.md`。改代码前先读本文。

## 1. 命令速查

```bash
uv run pytest                                                       # 全量（pyproject addopts: -q -m 'not slow'）
node tests/frontend_smoke.js                                        # 前端冒烟（17 页面 + 契约断言）
uv run pytest tests/test_fetcher.py -q                              # 单文件
uv run pytest tests/test_fetcher.py::test_incremental_does_not_reuse_range_files -q  # 单用例
YAFIP_TUSHARE_TOKEN=xxx uv run pytest -m slow                       # tushare 无 token skip；akshare 需网络
uv run --with pytest-cov pytest --cov=yafip --cov-report=term-missing  # 覆盖率（pytest-cov 非项目依赖）
```

- 依赖变更：`uv lock` 后 `uv lock --check`；`uv sync --frozen` 必须可复现（I-13）。
- 交付前必跑：`uv run pytest` 全绿 + `node tests/frontend_smoke.js` 通过；并按 `AGENTS.md` §4 同步映射更新文档。
- 覆盖率：每次提交代码**强烈建议 ≥80%**（不强制）。

## 2. 测试布局与夹具

- 文件命名 `tests/test_<area>.py`，与模块对应（如 `test_staging.py`、`test_derived_rebuild.py`、`test_routes_task.py`、`test_whitelist.py`）；前端冒烟单列 `tests/frontend_smoke.js`。
- 带真实任务线程的用例：结束前让任务线程退出（等状态终态后再 `center.shutdown()`，或直接等 `inflight_count() == 0`），不要在 handler 仍可能访问数据库时由主线程 `db.close_all()`。`close_all()` 本身不会关闭别的线程正在使用的连接（`tests/test_db.py`），但直接拿 `db.connect()` 的返回值执行语句不受这层保护——在连接上直接操作一律写 `with db.connection() as conn:`。
- `tests/conftest.py` 提供的夹具：
  - `FakeContext`：任务上下文桩（记录 `progress`/`log`，`checkpoint()` 空操作）。
  - `FakeSource`：3 个交易日 × 3 只股票（`000001.SZ` / `000002.SZ` / `600519.SH`）；最后一日因子翻倍（用于验证前复权锚点），含 `total_mv` 市值数据。
  - `make_db(tmp_path)`：在 `tmp_path` 建 `yafip_test.db` 并执行 `init_schema()` + `seed_defaults()`。
  - `seed_calendar(db, ...)`：写入 `FakeSource.OPEN_DATES` 交易日历。
- ETF 相关夹具：`tests/test_tushare_source_contract.py` 的 `FakePro` 带 `fund_basic` / `fund_daily` / `fund_adj`（值可为 callable，按 kwargs 返回，`calls` 记录调用形态）；`tests/test_fetcher.py` 的 `FakeEtfSource` / `build_etf` 模拟「date 源 + 按资产类型分流 + 按标的窗口取数」的 tushare。基金接口的真实调用形态（哪些参数组合可用）以 `docs/DATA_SOURCES.md` §1.1 为准，假源要与之一致——例如 `fund_daily` 的 `ts_code` 不支持多只。
- 选股策略夹具（`tests/conftest.py`）：`make_strategy_service(tmp_path, stocks=None, *, seed=True, db=None)` 装配真实 `TaskCenter` + 已注册的 `strategy.screen` handler，返回 `(db, service, tasks)`；`seed_screen_data(db, stocks, ...)` 写 instrument / 市值 / 20 个交易日成交额 / 白名单；`run_screen(service, params)` / `run_ingest(service)` 直接调筛选 / 接入两个 handler 主体（`FakeContext` 桩，不进任务线程）；接入目录是 `service.ingest_dir`（即 `tmp_path/data/research/ingest`，测试里自己创建并写入产物文件）。人工处置（持仓 / 决策 / 命中复核）直接调服务方法（`service.put_position` / `record_decision` / `resolve_hit` / `resolve_hits`），它们自己开事务。基准常量 `SCREEN_AS_OF="2025-01-06"`（`FakeSource` 日历的最后一日，不依赖机器当前日期）、`SCREEN_PASS_MV` / `SCREEN_PASS_AMOUNT`、`SCREEN_STOCKS`（7 只：达标 / ST / 市值不足 / 成交额不足 / 无日 K / 次新 / 达标不在白名单）。
- 前端冒烟只能测到页面初始状态下会解析的模板：只在弹窗/抽屉打开时才渲染的模板，要抽成独立的展示组件并挂到 `Y` 上（如 `web/pages/whitelist.js` 的 `Y.etfCatalogModal`、`web/pages/sc_pool.js` 的 `Y.strategyUi.poolComponents`），由冒烟直接调用渲染并断言捕获到的组件属性。嵌套组件在桩环境不会自动执行：用 `componentIn(tree, "组件名")` 从元素树里取出组件函数后直接调用（`antd.Tabs` 的页内容是 prop，要先从 `items[0].children` 取）；嵌套在子面板里的表单要先渲染面板再找。按钮按文字找而不是按下标（htm 先求值嵌套模板，记录顺序与界面顺序相反）。带参数的路由直接断言 `Y.resolveRoute(path)`。需要渲染非初始状态（空数据、加载失败、带路由参数）时用 `renderWith(override, fn)` 一次性替换接口桩，`override` 返回数据或抛错，`calls` 记录请求过的路径。新增断言后用「变异检查」确认它有效：临时把对应代码改坏，冒烟必须失败。
- 常规 `uv run pytest` 不访问网络。真实接口测试放在 `tests/test_tushare_e2e.py`（需 `YAFIP_TUSHARE_TOKEN`，无 token 自动 skip；含基金接口用例：名单 / 股票+ETF 混编按日分流 / ETF 历史分页）与 `tests/test_akshare_e2e.py`（仅在 akshare 未安装时 skip；已安装时执行真实网络请求），两类均标 `slow`；网络/接口错误会真实 FAIL。
- 每条 `docs/INVARIANTS.md` 红线必须有可执行的「检查方式」（测试、代码检查或 grep，与 `AGENTS.md` §4 一致）；适合自动化的行为约束应补回归测试。修复 bug 时在 `test_bugfix_regression.py` 或对应模块测试补回归用例。
- 真库副本预演（改动迁移 / 抓取 / 选股链路后、阶段验收时）：用 SQLite backup API 把真实运行库**只读**拷到临时目录（`sqlite3.connect("file:data/yafip.db?mode=ro", uri=True)` 的 `.backup(...)`，根目录用 `tempfile.mkdtemp()`），再 `YAFIP_HOME=<临时根> YAFIP_PORT=<空闲端口>` 起一个临时实例（或直接 `build_context(<临时根>)` 调服务层）。约束：真实库只读（只读连接上不要建临时表，会空转）；**只停自己起的实例**，不碰用户正在用的端口；副本含 token，用完删除整个临时目录；临时脚本放系统临时目录，不落进仓库。

## 3. 文档健康守卫

`tests/test_docs.py` 随 `uv run pytest` 自动运行，检查：
- 项目文档（`AGENTS.md`、`CLAUDE.md`、`README.md`、`docs/*.md`）不得含 git 冲突标记；
- 文档中反引号引用的 `src/yafip/...`、`tests/...` 路径必须存在；
- 文档中出现的 `test_*` 引用必须对应真实的测试文件或测试函数。

新增/改名文档路径或测试文件时，同步修正文档引用。
