# 数据源接口摸底与扩展指南

> 实测结论（akshare 1.20.x；当前环境 1.20.65，早期记录为 1.20.64）。新增/替换数据源执行器前先读本文。

## 1. 现有数据源

| 源 | 市场 | token | 日 K | 元数据 | 日历 | 复权 | 市值 |
|---|---|---|---|---|---|---|---|
| tushare | CN_A | 需要 | `daily` | `stock_basic`（仅股票） | `trade_cal(SSE)` | `adj_factor` → FACTOR | `daily_basic` → instrument_metric |
| akshare | HK/US | 无需 | Sina 系列 | `stock_hk_spot_sina` / `stock_us_name_sina` | 由指数日K推导 | 无 → NONE/1.0 | 无（白名单手工） |

akshare 是本地 Python 库（`import akshare as ak` 直接调接口）：没有 token、没有服务端点、没有源级限频概念——配置页对这类源只显示「启用」开关，限频走全局 `fetch.rpm`/`fetch.meta_rpm`（每次接口调用前经共享 `rate_limit.RateLimiter` acquire：日 K 走 `fetch.rpm`，元数据/日历走 `fetch.meta_rpm`）。文档里的代理/访问令牌属于另一个项目 AKTools（把 akshare 包装成 HTTP 服务），本项目未使用。源能力标记在 `registry.py` 的 `requires_token` / `supports_api_url` / `supports_rpm`，由 `routes_datasource` 序列化到配置页。

抓取单元形态：akshare 的 `fetch_unit="symbol"`（Sina 接口只能按标的取全历史），fetcher 经 `get_daily_window` 按标的分批取一次窗口数据再按日切分入库——请求数为「标的数」级；新接入的按标的取数源应实现同一契约（`src/yafip/data/base.py`）。

日历口径：tushare `trade_cal` 返回全自然日（dense），单次最多约 6000 行 → 按 10 年分段、每段成功后立即落库；akshare 指数日K只返回开市日（sparse），相邻开市日间隔 >31 自然日视为空洞。缺窗补齐与水位密度守卫见 `INVARIANTS.md` I-22，dense 源留洞即失败见 I-25。

CN_A 日 K 覆盖事实：tushare `daily` 按 `trade_date` 返回全市场，实测只含沪 6xxxxx、深 00/30xxxx、全部北交所代码；ETF/LOF/REITs（50/52/15/16/18 段）与指数不在返回中。白名单手工新增据此正向放行（沪 6 / 深 00,30 / BJ，其余拒绝），见 `INVARIANTS.md` I-23；`infer_asset_type` 的代码段分类只用于 `instrument.asset_type` 标注，不作门禁依据（对 501/508/526/180 等基金/REITs 段有漏判）。tushare 客户端默认请求地址为 `https://api.tushare.pro/dataapi`，无条件覆盖库内明文 http 默认值；官方地址缺 `/dataapi` 会被拼成 `/daily` 而返回空数据。

## 2. akshare 接口实测（列名与单位）

- 港股个股日K `stock_hk_hist_sina(symbol='00700', period='daily', adjust='')`：
  `date/open/high/low/close/volume/amount`（volume 股、amount 港元）
- 美股个股日K `stock_us_hist_sina(symbol='AAPL', period='daily', adjust='')`：
  `date/open/high/low/close/volume`（**无 amount**；含非交易日 NaN 占位行，适配器按 close 过滤）
- 指数日K：HK `index_hk_daily_sina(symbol='CES100')`；US `index_us_daily_sina(symbol='.INX')`（**仅 .IXIC/.DJI/.INX/.NDX，无 VIX**）
- 元数据：HK `stock_hk_spot_sina()` → `代码/中文名称/英文名称`（分页慢）；US `stock_us_name_sina()` → `name/cname/symbol`（轻量；US 全量同步仍分钟级）
- A股日历：`calendar_trade_date_hist_sina()`（akshare 侧可用；本项目 A 股实际走 tushare `trade_cal`，见 §1 日历口径）

## 3. 实测风险

- **单接口单次 6000 行上限**：`daily` / `adj_factor` / `daily_basic` / `stock_basic` 返回行数达到 6000 即判失败（fail-closed，防截断静默缺数据，I-25）。A 股上市数约 5,583（2026-12）已逼近上限；触线后需改造按代码段分批抓取。`trade_cal` 已按 10 年分段（约 3652 行）不受影响。
- **东财(EM)接口限流严格**：`push2 行情服务器断开，IP 临时限流约 5 分钟，反复触发 40 分钟+` → 港美股以 Sina 为主路径；接入 EM 接口（如 `index_global_hist_em`）需独立限频并容忍惩罚。
- tushare 服务端限频协商值**不被配置覆盖**（`_server_rates`）；`daily_basic` 积分门槛通常高于 `daily`。协商值保持到**服务重启**：惩罚期静置后先重启再重跑，否则该接口仍按惩罚限额（如 1 次/小时）放行。
- **tushare 客户端把 HTTP ≥ 400 变成空表**：`tushare.pro.client.DataApi.query` 对非 2xx 响应（`if res:` 为假，如网关 5xx / 429 / api_url 路径错误的 404）直接返回空 DataFrame 而不抛异常，`fetch.retry_max` 重试与限频协商都看不到。因此空结果不能当“数据集为空”：日历回填/补洞留洞即失败、CN_A 市值为空即失败（I-25）；日历纯尾部请求为空只告警，日K单元返回空按当日失败（不推水位）；日K/因子/市值/标的列表的空结果先在 `fetch.retry_max` 预算内退避重试（瞬时 5xx / 网关抖动），耗尽后才按上述语义判定。

## 4. 扩展一个新数据源（步骤）

1. 实现 `DataSource`（`src/yafip/data/base.py` 契约，方法均带 `market`；`get_daily(market, date, symbols=None)`）；
2. `src/yafip/data/registry.py` SOURCES 登记（数据源配置页可见；按能力设置 `requires_token` / `supports_api_url` / `supports_rpm`，本地库型源三者皆 False 即只显示「启用」）；
3. `src/yafip/data/executors.py` 注册 `ExecutorSpec(name, task_type, source, markets, handler, params_schema, implemented)`（**1 executor = 1 task_type**）；
4. `src/yafip/data/tasks/handlers.py` 装配 handler（按 source 绑定独立 Fetcher）；
5. `src/yafip/server.py` 的 `build_context` 接入源实例；`routes_datasource` 按名解析（`ctx.source` / `ctx.akshare_source`）；
6. 复权策略走 `src/yafip/data/tasks/policy.py` 的 `resolve_adj_policy`（CN_A→FACTOR，其余→NONE/1.0）；单位走 `market_units`。

## 5. 待接入清单（机制已就位）

- A股 ETF（`fund_basic`）/ 指数（`index_daily`）——tushare 接口待接线；`infer_asset_type` 仅做代码段标注且不覆盖全部基金/REITs 段，不能据此判断抓取覆盖，门禁走 `INVARIANTS.md` I-23。
- 美股 VIX（`^VIX`）——Sina 无接口；可选 `index_global_hist_em`（限流风险）。
- 港美股市值接口——评估 akshare 估值类接口数据质量后再定。
- HK/US 未来交易日历——需 HKEX/NYSE 日历数据源（当前由指数日K推导历史日）。
