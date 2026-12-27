# YaFip 测试与验证指南（TESTING）

> 规则见 `AGENTS.md`；红线与对应测试见 `docs/INVARIANTS.md`。改代码前先读本文。

## 1. 命令速查

```bash
uv run pytest                                                       # 全量（pyproject addopts: -q -m 'not slow'）
node tests/frontend_smoke.js                                        # 前端冒烟（12 页面 + 契约断言）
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
- `tests/conftest.py` 提供的夹具：
  - `FakeContext`：任务上下文桩（记录 `progress`/`log`，`checkpoint()` 空操作）。
  - `FakeSource`：3 个交易日 × 3 只股票（`000001.SZ` / `000002.SZ` / `600519.SH`）；最后一日因子翻倍（用于验证前复权锚点），含 `total_mv` 市值数据。
  - `make_db(tmp_path)`：在 `tmp_path` 建 `yafip_test.db` 并执行 `init_schema()` + `seed_defaults()`。
  - `seed_calendar(db, ...)`：写入 `FakeSource.OPEN_DATES` 交易日历。
- ETF 相关夹具：`tests/test_tushare_source_contract.py` 的 `FakePro` 带 `fund_basic` / `fund_daily` / `fund_adj`（值可为 callable，按 kwargs 返回，`calls` 记录调用形态）；`tests/test_fetcher.py` 的 `FakeEtfSource` / `build_etf` 模拟「date 源 + 按资产类型分流 + 按标的窗口取数」的 tushare。基金接口的真实调用形态（哪些参数组合可用）以 `docs/DATA_SOURCES.md` §1.1 为准，假源要与之一致——例如 `fund_daily` 的 `ts_code` 不支持多只。
- 前端冒烟只能测到页面初始状态下会解析的模板：只在弹窗/抽屉打开时才渲染的模板，要抽成独立的展示组件并挂到 `Y` 上（如 `web/pages/whitelist.js` 的 `Y.etfCatalogModal`），由冒烟直接调用渲染并断言捕获到的组件属性。新增断言后用「变异检查」确认它有效：临时把对应代码改坏，冒烟必须失败。
- 常规 `uv run pytest` 不访问网络。真实接口测试放在 `tests/test_tushare_e2e.py`（需 `YAFIP_TUSHARE_TOKEN`，无 token 自动 skip；含基金接口用例：名单 / 股票+ETF 混编按日分流 / ETF 历史分页）与 `tests/test_akshare_e2e.py`（仅在 akshare 未安装时 skip；已安装时执行真实网络请求），两类均标 `slow`；网络/接口错误会真实 FAIL。
- 每条 `docs/INVARIANTS.md` 红线必须有可执行的「检查方式」（测试、代码检查或 grep，与 `AGENTS.md` §4 一致）；适合自动化的行为约束应补回归测试。修复 bug 时在 `test_bugfix_regression.py` 或对应模块测试补回归用例。

## 3. 文档健康守卫

`tests/test_docs.py` 随 `uv run pytest` 自动运行，检查：
- 项目文档（`AGENTS.md`、`CLAUDE.md`、`README.md`、`docs/*.md`）不得含 git 冲突标记；
- 文档中反引号引用的 `src/yafip/...`、`tests/...` 路径必须存在；
- 文档中出现的 `test_*` 引用必须对应真实的测试文件或测试函数。

新增/改名文档路径或测试文件时，同步修正文档引用。
