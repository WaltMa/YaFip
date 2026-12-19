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
- API 测试：`from fastapi.testclient import TestClient`；`TestClient(create_app(tmp_path), base_url="http://127.0.0.1")`，用临时目录隔离 DB，**不碰真实 `data/`**。
- 常规 `uv run pytest` 不访问网络。真实接口测试放在 `tests/test_tushare_e2e.py`（需 `YAFIP_TUSHARE_TOKEN`，无 token 自动 skip）与 `tests/test_akshare_e2e.py`（仅在 akshare 未安装时 skip；已安装时执行真实网络请求），两类均标 `slow`；网络/接口错误会真实 FAIL。
- 每条 `docs/INVARIANTS.md` 红线必须有可执行的「检查方式」（测试、代码检查或 grep，与 `AGENTS.md` §4 一致）；适合自动化的行为约束应补回归测试。修复 bug 时在 `test_bugfix_regression.py` 或对应模块测试补回归用例。

## 3. 文档健康守卫

`tests/test_docs.py` 随 `uv run pytest` 自动运行，检查：
- 项目文档（`AGENTS.md`、`CLAUDE.md`、`README.md`、`docs/*.md`）不得含 git 冲突标记；
- 文档中反引号引用的 `src/yafip/...`、`tests/...` 路径必须存在；
- 文档中出现的 `test_*` 引用必须对应真实的测试文件或测试函数。

新增/改名文档路径或测试文件时，同步修正文档引用。
