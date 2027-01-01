# 数据源接口摸底与扩展指南

> 实测结论（akshare 1.20.x；当前环境 1.20.65，早期记录为 1.20.64）。新增/替换数据源执行器前先读本文。

## 1. 现有数据源

| 源 | 市场 | token | 日 K | 元数据 | 日历 | 复权 | 市值 |
|---|---|---|---|---|---|---|---|
| tushare | CN_A | 需要 | `daily`（股票）/ `fund_daily`（ETF） | `stock_basic`（股票）/ `fund_basic`（ETF 名单） | `trade_cal(SSE)` | `adj_factor`（股票）/ `fund_adj`（ETF）→ FACTOR | `daily_basic` → instrument_metric（仅股票；ETF 无市值） |
| akshare | HK/US | 无需 | Sina 系列 | `stock_hk_spot_sina` / `stock_us_name_sina` | 由指数日K推导 | 无 → NONE/1.0 | 无（白名单手工） |

akshare 是本地 Python 库（`import akshare as ak` 直接调接口）：没有 token、没有服务端点、没有源级限频概念——配置页对这类源只显示「启用」开关，限频走全局 `fetch.rpm`/`fetch.meta_rpm`（每次接口调用前经共享 `rate_limit.RateLimiter` acquire：日 K 走 `fetch.rpm`，元数据/日历走 `fetch.meta_rpm`）。文档里的代理/访问令牌属于另一个项目 AKTools（把 akshare 包装成 HTTP 服务），本项目未使用。源能力标记在 `registry.py` 的 `requires_token` / `supports_api_url` / `supports_rpm`，由 `routes_datasource` 序列化到配置页。

抓取单元形态：akshare 的 `fetch_unit="symbol"`（Sina 接口只能按标的取全历史），fetcher 经 `get_daily_window` 按标的分批取一次窗口数据再按日切分入库——请求数为「标的数」级；新接入的按标的取数源应实现同一契约（`src/yafip/data/base.py`）。

日历口径：tushare `trade_cal` 返回全自然日（dense），单次最多约 6000 行 → 按 10 年分段、每段成功后立即落库；akshare 指数日K只返回开市日（sparse），相邻开市日间隔 >31 自然日视为空洞。缺窗补齐与水位密度守卫见 `INVARIANTS.md` I-22，dense 源留洞即失败见 I-25。

CN_A 日 K 覆盖事实：tushare `daily` 按 `trade_date` 返回全市场，实测只含沪 6xxxxx、深 00/30xxxx、全部北交所代码；ETF/LOF/REITs（50/52/15/16/18 段）与指数不在返回中。ETF 自 2026-12 起经基金接口接入（见 §1.1）：股票走 `daily`/`adj_factor`，ETF 走 `fund_daily`/`fund_adj`，路由只看 `instrument.asset_type`（I-26）。白名单手工新增：股票按代码段放行（沪 6 / 深 00,30 / BJ），ETF 只认元数据里的 `asset_type='ETF'`，其余拒绝，见 `INVARIANTS.md` I-23；`infer_asset_type` 的代码段分类只用于源未提供类型时的 `instrument.asset_type` 标注，既不作门禁依据也不作路由依据（对 501/508/526/180 等基金/REITs 段有漏判）。tushare 客户端默认请求地址为 `https://api.tushare.pro/dataapi`，无条件覆盖库内明文 http 默认值；官方地址缺 `/dataapi` 会被拼成 `/daily` 而返回空数据。

### 1.1 tushare 基金接口（ETF，2026-12 实测）

| 接口 | 用途 | 调用形态 | 权限（官方文档） | 单次行数上限（本账号实测） |
|---|---|---|---|---|
| `fund_basic` | 场内基金名单 → ETF 正向名单 | `market='E', status='L'`，一次取全（2,321 行） | 2000 积分 | 15,000 |
| `fund_daily` | ETF 日 K（价 3 位小数，量手、额千元） | 按 `trade_date`（全市场场内基金）；按 `ts_code`（**单只**）+ `start_date`/`end_date` | **5000 积分** | 按日 5,000（文档值，按日实测 2,197 行）；按标的 5,000（实测，超限静默截掉最旧部分） |
| `fund_adj` | ETF 复权因子 | 按 `trade_date`；按 `ts_code`（**支持逗号分隔多只**）+ 单日或区间 | 2000 积分（文档写单次 2,000 行） | 2,600（按标的实测；按日实测 2,259 行） |

- **ETF 识别**：`fund_basic` 没有 ETF 标记字段（`type` 只有 股票型/混合型/债券型/其他型/货币型）。规则是名称含 "ETF" 且不含「联接」（`tushare_source.is_etf_name`），1,772 只，与 ETF 代码段交叉核对零误判。专用名单接口 `etf_basic`（自带跟踪指数 `index_code`/`index_name`）需 5000 积分，**当前账号无权限**。
- **不支持的调用形态静默返回空表**：`fund_daily` 的 `ts_code` 不支持多只（配单日或区间都返回空、不报错），适配器只使用上表列出的形态；空结果还会空耗 `fetch.retry_max` 重试。
- **按日触顶即降级**（I-26）：按日返回行数达到上限时不报错，改为按目标标的定向请求——`fund_adj` 用多代码 `ts_code`（50 只/次），`fund_daily` 逐标的。`fund_adj` 按日已 2,259 行，离 2,600 只差约 340 行。
- **按标的取历史必须分页**：适配器按自然年 8 年分页（约 1,950 行/页），并把每个标的的起点收窄到它的上市日。
- **行情与因子对齐**：每个行情日都有因子；反向不要求相等（停牌日可能有因子无行情）。
- **上市前不请求基金接口**：`fund_daily` / `fund_adj` 在首只场内基金上市（2005-02-23）之前对任何日期都是空表。按日取数时，上市日晚于交易日的目标 ETF 不算「被请求的接口」（`tushare_source._listed_etfs`），否则全新库先导入 ETF 再回填股票会在 2003-12-01 起连续失败并触发断路器。
- 三个接口每分钟的频次官方未公开数值，交给 `_call` 的服务端限频协商；`fund_basic` 归入元数据限频组（`fetch.meta_rpm`）。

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
- **基金接口各有自己的上限**（`fund_basic` 15,000 / `fund_daily` 5,000 / `fund_adj` 2,600，见 §1.1，常量在 `tushare_source.ROW_LIMITS`）：官方文档的数字不可全信（`fund_adj` 文档写 2,000、本账号实测 2,600），阈值必须用实测值——写低了会把正常返回误判成截断。
- **接口对参数组合的支持要用实测，不能类推**：`fund_adj` 的 `ts_code` 支持多只，`fund_daily` 不支持且静默返回空表（§1.1）。新增调用形态前先单独探测。
- **东财(EM)接口限流严格**：`push2 行情服务器断开，IP 临时限流约 5 分钟，反复触发 40 分钟+` → 港美股以 Sina 为主路径；接入 EM 接口（如 `index_global_hist_em`）需独立限频并容忍惩罚。
- tushare 服务端限频协商值**不被配置覆盖**（`_server_rates`）；`daily_basic` 积分门槛通常高于 `daily`。协商值保持到**服务重启**：惩罚期静置后先重启再重跑，否则该接口仍按惩罚限额（如 1 次/小时）放行。
- **tushare 客户端把 HTTP ≥ 400 变成空表**：`tushare.pro.client.DataApi.query` 对非 2xx 响应（`if res:` 为假，如网关 5xx / 429 / api_url 路径错误的 404）直接返回空 DataFrame 而不抛异常，`fetch.retry_max` 重试与限频协商都看不到。因此空结果不能当“数据集为空”：日历回填/补洞留洞即失败、CN_A 市值为空即失败（I-25）；日历纯尾部请求为空只告警，日K单元返回空按当日失败（不推水位）；日K/因子/市值/标的列表的空结果先在 `fetch.retry_max` 预算内退避重试（瞬时 5xx / 网关抖动），耗尽后才按上述语义判定。

## 4. 扩展一个新数据源（步骤）

1. 实现 `DataSource`（`src/yafip/data/base.py` 契约，方法均带 `market`；`get_daily(market, date, symbols=None)`；`get_adj_factor(market, date, symbols=None)`；可选 `get_fund_list`（场内 ETF 名单）、`get_daily_window` / `get_adj_window`（按标的取历史，供 `fetch_unit="symbol"` 的源与 ETF 回填使用））；
2. `src/yafip/data/registry.py` SOURCES 登记（数据源配置页可见；按能力设置 `requires_token` / `supports_api_url` / `supports_rpm`，本地库型源三者皆 False 即只显示「启用」）；
3. `src/yafip/data/executors.py` 注册 `ExecutorSpec(name, task_type, source, markets, handler, params_schema, implemented)`（**1 executor = 1 task_type**）；
4. `src/yafip/data/tasks/handlers.py` 装配 handler（按 source 绑定独立 Fetcher）；
5. `src/yafip/server.py` 的 `build_context` 接入源实例；`routes_datasource` 按名解析（`ctx.source` / `ctx.akshare_source`）；
6. 复权策略走 `src/yafip/data/tasks/policy.py` 的 `resolve_adj_policy`（CN_A→FACTOR，其余→NONE/1.0）；单位走 `market_units`。

选股策略的旁路指标不经过这里：它们是文件形式的产物，不是 `DataSource`，接入契约见本文 §6。

## 5. 待接入清单（机制已就位）

- A股指数（`index_daily`）——tushare 接口待接线；指数不在 `daily`/`fund_daily` 返回中，白名单入口按 I-23 拒绝。
- ETF 名单改用专用接口 `etf_basic`（自带跟踪指数 `index_code`/`index_name`，可替换按名称识别并补上「跟踪指数」元数据）——需 5000 积分，当前账号无权限，接入前先探测。
- 场内其它品种（LOF、REITs、货币/债券基金）：`fund_basic` 名单里都有，`fund_daily`/`fund_adj` 也返回它们的行情，但本项目只把名称含 ETF 的识别为 ETF；要放开需在 `get_fund_list` 扩展识别规则并同步修订 I-23/I-26，不是改代码前缀。
- ETF 净值/溢价（`fund_nav`、IOPV）、基金规模、指数日线（作对照基准）——未接入。
- 美股 VIX（`^VIX`）——Sina 无接口；可选 `index_global_hist_em`（限流风险）。
- 港美股市值接口——评估 akshare 估值类接口数据质量后再定。
- HK/US 未来交易日历——需 HKEX/NYSE 日历数据源（当前由指数日K推导历史日）。

## 6. 旁路指标产物（选股策略的接入契约）

选股策略用到的财报 / 治理 / 公告事件 / 估值分位不来自上面的数据源，也不由系统联网获取：它们由**旁路管道**（你自己的脚本、数据供应商的导出文件，或大模型抽取结果）产出到文件，系统只做校验与入库（`src/yafip/strategy/ingest.py`，红线 I-33）。新增一种产物前先对照本节；产物不合规时修正产物，不要为了迁就产物放宽校验。

**放置与触发**

- 目录：`strategy.ingest_dir`（默认 `data/research/ingest`，相对项目根；已被 `.gitignore` 的 `/data/` 忽略）。目录不会自动创建，需要自己建。
- 触发：在选股概览页点「扫描接入目录」，或调用 `POST /api/strategy/ingest`（任务 `strategy.ingest`，人工触发）；也可以不放文件，直接用 `POST /api/strategy/metrics/ingest` 提交一批行。
- 文件：目录下的 `*.csv`（UTF-8，可带 BOM）和 `*.json`（行数组，或形如 `{"rows": [...]}`）。不递归，按文件名顺序处理。**每个文件是一批，整批成败**。接入成功的文件会留下 `<文件名>.done` 标记（含文件校验和）；文件内容变化后才会重新接入。

**行格式**（列与 `strategy_metric` 表对齐；`market` / `symbol` / `metric_key` / `as_of_date` 必填，其余可省略）

| 列 | 说明 |
|---|---|
| `market` / `symbol` | 本期只接 `CN_A`；`symbol` 带交易所后缀（如 `600519.SH`），入库前规范化 |
| `metric_key` | 必须是 `src/yafip/strategy/metrics.py` 里登记的**旁路**指标。内置指标（ST 标记、上市年限、总市值、成交额等）由系统从原始层推导，不接受接入 |
| `as_of_date` | 指标对应的日期（`YYYY-MM-DD`），不得晚于今天；筛选只读取不晚于筛选日的行 |
| `value` / `text_value` | 数值型指标填 `value`，枚举 / 文本型填 `text_value`，另一列留空 |
| `period` | 报告期或窗口的规范键（如 `5Y` / `3Y`），留空取该指标的默认值。公告事件是自由标识，留空时取「日期:事件类型」；同一标的同一天的多条事件请给出各不相同的 `period` |
| `source` | `external`（默认）/ `tushare` / `llm`。同一指标有多个来源时都保留，读取时按 `tushare > external > llm` 取一行 |
| `doc_ref` | JSON 对象。`source=llm` 的行必须带原文坐标 `doc_id` / `page` / `section` / `char_span` / `quote`（抽取结果要能回溯）；`pe_pct_5y` 必须申报 `window_start` / `window_end` / `excluded_ratio`，排除比例超过 20% 的分位值会被拒绝 |
| `confidence` | 0 到 1，大模型抽取的置信度。低于 `strategy.llm_confidence_min`（默认 0.75）的行照常入库，但只会转人工，不会否决 |
| `calc_version` | `pe_pct_5y` 必填，且必须等于当前口径 `pct-v1`；其它指标留空 |
| `unit` | 可选的说明文字，不参与判定 |

示例（CSV；`doc_ref` 里的双引号按 CSV 规则写成两个双引号）：

```csv
market,symbol,metric_key,period,value,text_value,as_of_date,source,doc_ref,confidence,calc_version
CN_A,600519.SH,roe_5y_mean,5Y,0.28,,2026-12-28,external,,,
CN_A,600519.SH,audit_opinion,,,标准无保留,2026-12-28,llm,"{""doc_id"":""ann-1"",""page"":3,""section"":""二"",""char_span"":[120,168],""quote"":""……""}",0.86,
CN_A,600519.SH,pe_pct_5y,5Y,0.32,,2026-12-28,external,"{""window_start"":""2021-12-28"",""window_end"":""2026-12-28"",""excluded_ratio"":0.04}",,pct-v1
```

**会被整批拒绝的情况**（返回错误码 8003，并指出是第几行、什么问题；这一批一行都不入库）：指标键未登记或是内置指标；枚举值不在白名单内（审计意见五种、公告事件九种，见 `docs/DATA_DICTIONARY.md` 的指标键表）；`period` 与规范报告期不一致；`calc_version` 不是当前口径；大模型抽取的行缺少原文坐标或坐标字段不全；估值分位没有申报口径，或排除比例过高；日期格式不对或晚于今天；`value` 不是有限数值；单批行数超过 `strategy.ingest_max_rows`（默认 200,000）；文件不是 UTF-8 编码。

**接入之后**：必须重新运行一次选股筛选，新指标才会影响候选池与待复核（选股概览页的「旁路指标覆盖」卡片会提示）。接入只写旁路指标表，不改动原始层、白名单、规则和已有的候选池。
