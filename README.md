# YaFip

**Yet Another Financial Independence Platform** —— 本地运行的量化平台（系统）：多市场（A股/港股/美股）日 K + 复权因子 + 派生数据层（多周期前复权行情与实时指标）+ 白名单 + 人工触发的任务系统 + K 线分析页。面向优质标的的日 K 波段决策，**不做实盘、不做日内高频**；策略训练与简单回测为后续规划（未实现）。

> 当前代码为多市场量化数据底座（初版）。AI 协作规则见 `AGENTS.md`（Claude 等自动读取 `CLAUDE.md`）；架构/红线/数据源见 `docs/ARCHITECTURE.md`、`docs/INVARIANTS.md`、`docs/DATA_SOURCES.md`。

## 功能一览

- **多市场数据**：A 股（tushare）、港美股（akshare）——元数据全量、日 K 仅白名单；`(market, symbol)` 唯一标识标的
- **日 K 双表**：`bar_daily`（原始）+ `bar_adj_factor`（复权因子），前复权/后复权查询时计算
- **白名单只进不出**：规则任务按市值指标只增不删；删除仅页面人工并记审计
- **任务系统**：全人工触发（无例行调度）；staging 三段式入库（临时文件校验后单事务提交，断点可续）；并发上限 10、单任务 ≤10% CPU
- **派生数据层**：`derived_bar` 存日/周/月/季/年前复权行情（原始价、复权因子、锚点与版本冗余在行上），由「重建派生数据」人工任务全量重建；指标（MA/BOLL/MACD/KDJ/RSI + 自定义公式 DSL）按请求实时计算、不物化，口径对标富途
- **数据消费**：`GET /api/derived/kline`（单标的对齐序列）、`GET /api/derived/export`（多标的 CSV，带版本元数据）、直接 SQL / pandas 读 `derived_bar`，供后续策略训练使用
- **Web 全操作**：任务提交、数据浏览、K 线分析（ECharts 蜡烛图、周期/复权切换、主副图指标、看盘模板）、质量扫描、审计日志；无密码（仅本机 127.0.0.1）

## 快速开始

```bash
# Windows
start_yafip.bat start        # 后台：start --background；停止：stop [--force]
# macOS / Linux
./start_yafip.sh start

# 或直接
uv sync
uv run python -m yafip.server
```

浏览器打开 `http://127.0.0.1:8203`（端口可在「系统设置」或 `YAFIP_PORT` 环境变量修改）。

**首次使用（A 股）：**
1. 「数据源配置」录入 tushare token → 测试连接（token 只存本地 SQLite；`api_url` 仅允许 https 或本机 http，防止 token 明文外发；留空时客户端无条件使用默认 `https://api.tushare.pro/dataapi`，官方地址缺 `/dataapi` 会返回空数据）
2. 「任务提交」→ 元数据全量同步（CN_A）→ 核对市值单位（万元）
3. 「白名单管理」→ 更新白名单（市值门槛，只进不出）或手工新增标的
4. 「任务提交」→ 日K增量同步（首次按 `data.start_date` 回填，默认 2003-12-01）→ 之后每日增量
5. 「数据浏览」按市场查原始/前复权/后复权行情
6. 「K线分析」→「重建派生数据」（等任务完成后刷新）→ 选标的看日/周/月/季/年 K 线与指标；CSV 导出也在该页

> ⚠️ 首次全量前建议**静置约 1 小时**：tushare 限频惩罚会把接口压到 1 次/小时。
> 港美股（akshare）是本地 Python 库：无需 token、无 API 地址、无源级限频（配置页按数据源类型只显示适用字段；限频在「系统设置」统一配）。白名单手工加标的（如 00700.HK / AAPL）→ 日K区间同步即可，样例已跑通。
> **A 股元数据只收录当前上市股票**（`stock_basic list_status='L'`，单次调用）：低积分账号该接口常被限到 1 次/小时，按 L/D/P 分 3 段拉取无法在单个任务内完成；退市/暂停上市待「分段抓取+断点落库」机制完善后再放开。
> **增量不取“今天未收盘”的数据**：市场未收盘时增量截止到最近一个已收盘的开市日（按市场本地时间判定，详见 `docs/INVARIANTS.md` I-21）；需要当天最终数据请在收盘后重跑增量或直接用日K区间同步。

## 后续方向（规划）

以下为后续迭代的重要参考，当前未实现：

- **策略训练与简单回测**：数据底座预留了扩展位（`instrument_metric` 记录当前指标快照及 `as_of_date`，尚非历史版本；`task_type` 可扩展 `strategy.*` 执行器）；属后续规划。
- **港美股执行器扩展**：当前已支持个股/指数日K（00700.HK / AAPL 样例跑通）；ETF、更多指数、VIX、港美股市值、完整未来交易日历待接入（机制就位，见 `docs/DATA_SOURCES.md`）。
- **A 股 ETF/指数数据源**：如 513100（ETF）、000688（指数）的元数据与日K接口待接入；手工新增该类标的现已被白名单入口拒绝（`infer_asset_type` 只用于元数据标注，不覆盖全部基金/REITs 代码段，门禁不依赖它）。

## 数据源

| 源 | 市场 | 说明 |
|---|---|---|
| tushare | A 股 | 需 token；日K/复权/市值/日历 |
| akshare | 港股/美股 | 本地 Python 库，免 token / 无 API 地址 / 无源级限频；日K/指数/标的（日历由指数日K推导，未来日未知） |

已知边界：A股 ETF/指数（如 513100、000688）与美股 VIX 的数据源接口待接入（schema 与资产类型分类已就位，但 A 股手工新增 ETF/基金/REITs/指数已被入口拦截）；港美股无市值接口，白名单靠手工维护。详见 `docs/DATA_SOURCES.md`。

## 关键约定

- 主键 `(market, symbol)`：CN_A（600519.SH / 688981.SH / 920045.BJ）、HK（00700.HK）、US（AAPL / QQQ）；CN_A 手工新增门禁见 `docs/INVARIANTS.md` I-23（仅接受 tushare daily 实际覆盖的股票代码）
- 日期 `YYYY-MM-DD`；单位显式落库（CNY/手/千元、HKD/股/港元、USD/股/美元）
- 增量水位 `sync_state`，与白名单内容解耦；指定同步（range）不推进水位；增量带显式 symbols 是部分抓取、也不推进整市场水位
- 旧库（user_version<10）启动即报错并提示归档，不迁移；当前 `user_version=11`
- **日 K 增量后必须手动重建派生数据**：派生层不随抓取自动更新，页面与 `/api/derived/state` 会提示「已过期」；在「K线分析」点「重建派生数据」即可（全量清理 + 全量重算）

## 环境变量

数据源配置全部在页面维护（不用环境变量）。仅运行时参数可选覆盖：`YAFIP_PORT`（`.env` 可写）、`YAFIP_HOME` / `YAFIP_ENV_FILE`（须真实环境变量，`.env` 无效）。

## 运维与验证

- **停止语义**：`stop` 为平滑停止（停止接收新任务、等待运行中任务结束后退出）；`stop --force` 取消运行中任务尽快退出（超时兜底）。
- **限频**：tushare 服务端限频惩罚（短时间高频触发会压到 1 次/分钟甚至 1 次/小时）——首次全量前静置约 1 小时；协商出的真实限额不被配置覆盖。akshare 港美股走 Sina（东财接口会触发 IP 限流）。
- **staging 清理**：任务成功后自动清理一次（读水位，回调失败仅记日志不影响任务状态）；也可手动 `/api/system/cleanup`。按 `staging.retention_days=30` 清理；规则——已提交（applied）文件：incremental 保留到水位覆盖、range 即清；已校验（validated）文件：incremental 保留到水位覆盖（覆盖后不再可能复用）、range 超保留期清理（range 从不参与复用）、无水位一律保留供续传。
- **交易日历补缺**：规划时只补齐窗口内的日历空洞；水位推进前有密度守卫（数据照常入库但不推进水位，任务结果 `message` 提示「日历疑似空洞，水位未推进」）；规则详见 `docs/INVARIANTS.md` I-22。
- **断点续传**：任务被杀/失败后重跑自动复用 staging 文件（按任务类型/执行器/标的集合隔离），不重复请求数据源。
- **旧库**：user_version<10 的旧库启动即报错并提示归档到 `data/archive/`；归档后重启建全新库，token 需在页面重新录入。
- **A 股真实数据验证流程**：录 token → 测试连接 → 元数据全量同步（核对市值单位万元）→ 白名单更新 → 日K增量（首次回填）→ 日K区间（幂等、水位不变）→ 数据浏览核对 qfq/hfq → 60s 采样核对单任务 CPU ≤10%（限流验收）。

## 开发

```bash
uv sync && uv run pytest && node tests/frontend_smoke.js
# 同一组检查已接入 CI：PR 到 main 时自动跑，且只接受从 dev 分支发起
uv run python -m yafip.cli start --background   # 启停工具
uv run python -m yafip.cli stop
```

提交代码时单测行覆盖率**强烈建议 ≥80%**（非强制）。测量：`uv run --with pytest-cov pytest --cov=yafip --cov-report=term-missing`。

文档索引：`AGENTS.md`（AI 协作）· `docs/ARCHITECTURE.md`（架构）· `docs/INVARIANTS.md`（红线）· `docs/DATA_DICTIONARY.md`（字段口径）· `docs/DATA_SOURCES.md`（数据源）· `docs/RUNBOOK.md`（排障/备份）· `docs/TESTING.md`（测试与文档守卫）。
