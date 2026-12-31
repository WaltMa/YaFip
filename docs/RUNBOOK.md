# YaFip 排障手册（RUNBOOK）

> 条目式：症状 → 诊断 → 处置。只写可执行步骤，架构原理见 `ARCHITECTURE.md`，红线见 `INVARIANTS.md`。
> SQL 对 `data/yafip.db` 用任意 SQLite 工具执行；**只读查询可在线做，写操作一律先停服**。

## 0. 路径速查

| 路径 | 内容 |
|---|---|
| `data/yafip.db`（+ `-wal`/`-shm`） | 主库（含 token，备份文件注意保管） |
| `data/staging/<dataset>/<market>/<batch_id>/` | staging 单元 CSV + manifest.json |
| `data/archive/` | 旧库归档 |
| `logs/yafip.log` / `yafip.console.log` / `start_yafip.log` | 服务/控制台/启停日志 |
| 页面 | `http://127.0.0.1:8203`（`YAFIP_PORT` 或「系统设置」可改） |

## 1. 数据备份与恢复

**备份（推荐，在线安全）**（以下命令均在项目根目录执行）：
```bash
uv run python -c "import sqlite3,datetime; s=sqlite3.connect('data/yafip.db'); d=sqlite3.connect('data/backup-'+datetime.date.today().strftime('%Y%m%d')+'.db'); s.backup(d); d.close(); s.close()"
```
或停服（`start_yafip.bat stop`）后直接拷贝 `data/yafip.db` 单文件（正常停止后 WAL 已合并）。
**不要**在运行中只拷 `data/yafip.db` 不带 `data/yafip.db-wal`——会丢最近提交。

**恢复**：停服 → 用备份覆盖 `data/yafip.db` → 删除残留的 `data/yafip.db-wal`/`data/yafip.db-shm` → 启动。

**节奏建议**：每次大批量回填/修复前备一份；日常每周一次。备份含 token，勿入 git/网盘公开目录。

## 2. 怀疑数据缺口（某标的/某段日 K 缺失）

**诊断**（只读 SQL）：
```sql
-- 逐年实际覆盖 vs 日历开市日数（两列应逐年相等或接近，停牌略少属正常）
SELECT substr(trade_date,1,4) y, COUNT(DISTINCT trade_date) days
FROM bar_daily WHERE market='CN_A' GROUP BY y;
SELECT substr(cal_date,1,4) y, COUNT(*) open_days
FROM trade_calendar WHERE market='CN_A' AND is_open=1 GROUP BY y;

-- 水位 vs 实际数据边界（水位不应明显超前于 MAX(trade_date)）
SELECT market, dataset, last_trade_date FROM sync_state;
SELECT market, MAX(trade_date) FROM bar_daily GROUP BY market;

-- 标的是否在元数据/白名单里（不在 instrument 的标的质量扫描看不见）
SELECT * FROM instrument WHERE market='CN_A' AND symbol='510300.SH';
SELECT * FROM whitelist_member WHERE market='CN_A' AND symbol='510300.SH';
```
也可用页面「覆盖与质量」年度覆盖表 + 质量扫描。

**处置**：
- 日历有空洞 → 直接重跑增量，`_ensure_calendar` 只补缺失段（I-22），无需手工补日历。
- 个别标的缺段 → 「任务提交」日 K 区间同步（range，显式 symbols，幂等覆盖、不动水位）；或质量页一键补缺。
- 水位疑似虚高 → **不要手工改 sync_state**；用 range 重抓可疑窗口即可（range 不依赖水位）。
- 标的根本不在 instrument → 先看它是什么：ETF（名称含 ETF 的场内基金）跑一次「元数据全量同步」即可进入名单（§11）；指数 / LOF / REITs 当前源不覆盖，手工入口已拦截（I-23），存量成员请人工移除（记审计）。
- 新加入白名单的 ETF 没有历史行情 → 增量只从水位往后抓，新成员的过去行情不会自动补。到白名单页「精选ETF」弹窗点「回填历史」，或用日K指定区间同步填上该代码（§11）。

## 3. tushare 限频惩罚（被压到 1 次/小时）

**症状**：任务日志出现「频率超限（1次/3600秒）」；任务极慢或反复失败。
**诊断**：任务详情页日志；协商出的真实限额进程内保持、不被配置覆盖（改 `fetch.rpm` 无用），且**直到服务重启才解除**——不重启的话，静置后重跑仍按惩罚限额放行：被压到 1 次/小时会直接报「本地限频窗口需等待 … 秒，超过自动等待上限」，1 次/分钟则每个交易日要等约 2 分钟。
**处置**：
1. 停手，**静置约 1 小时**（反复重试会续惩罚）；
2. 静置期满后**先重启服务**（清除进程内协商限额），再重跑原任务断点续传：validated 单元复用不重抓、日历只拉剩余缺失段、10 年分段逐段落库；
3. 首次全量前建议先静置（README 同提示）；元数据接口 `fetch.meta_rpm=1` 已是保守值，勿调高。

## 4. token 疑似泄露 / 积分异常消耗

**症状**：tushare 官网积分异常减少、出现非本人调用。
**处置**：
1. tushare 官网**重置 token**（旧 token 立即作废）；
2. 「数据源配置」页重录新 token → 测试连接；
3. 核对 `api_url`：留空即官方 `https://api.tushare.pro/dataapi`（I-20，缺 `/dataapi` 会被客户端拼成 `/daily` 返回空数据）；自定义须 https 或本机 http 调试地址，不接受远程明文 http；
4. 审计页查 `datasource.save` 历史，确认有无异常改动。
预防：token 只存本地 SQLite，不出现在日志/`/api/config`（I-08）；客户端显式设置请求地址，默认 HTTPS，自定义仅允许 HTTPS 或本机 HTTP，设置失败即 Fatal（I-20）。

## 5. 旧库版本守卫（启动报错 user_version<10）

**症状**：启动直接报错，提示归档。
**处置**：停服 → 把 `data/yafip.db`（**含 `-wal`/`-shm`**）移入 `data/archive/` → 重启自动建全新库 → 页面重录 token → 重新同步。**不要尝试迁移旧库**（I-07，设计如此）。

## 6. 任务异常速查

| 症状 | 含义 | 处置 |
|---|---|---|
| FAILED「源返回 N 行但 0 命中目标集合」 | 白名单含源不覆盖标的 | 按 message 移除/更换标的（人工删除记审计），重跑 |
| 增量 SUCCESS 但 0 个交易日 | 水位已最新，空窗口 no-op（I-21）；日志会写明「计划窗口 … 内无开市日」 | 正常，无需处理 |
| FAILED「交易日历接口未返回数据：… 仍缺失」 | 日历补拉拿到的不是完整数据（多为接口异常 / 权限积分不足 / api_url 路径错误；tushare 客户端对 HTTP ≥ 400 也只返回空表）。修复前会静默留洞并让水位越过这些交易日 | 按提示检查数据源后重跑；重跑只补缺失段。已落库数据不受影响（任务在抓取前即中止） |
| meta.sync_all FAILED「市值指标为空：… 未返回数据」 | 市值口径日的数据尚未发布（收盘后晚间才更新）或接口异常；修复前会以 0 行市值报“同步完成” | 当日稍晚重跑；已有 instrument_metric 不会被清空，白名单仍用上一次快照 |
| message「日历疑似空洞，水位未推进」 | 密度守卫拦截（I-22），数据已入库 | 检查日历（多为 trade_cal 分段失败）→ 重跑增量自动补齐补推 |
| RUNNING 长时间不动 | 限频等待（单次 ≤180s）或 CPU 节流属正常 | 先看任务日志进度；确卡死再页面 kill → 重跑自动复用 staging |
| KILLED / FAILED 后重跑 | 断点续传 | 直接重跑；**不要手工删 staging**（validated 复用靠它） |
| 港美股任务 failed_symbols 有清单 | 单标的接口失败不阻断整日 | 清单内标的用 range 补抓；水位照常推进属设计 |
| 提交任务报 400「参数 start 必须是 YYYY-MM-DD（补零）」 | 日期口径校验（ensure_iso_date；`2024-1-2`、`20240102` 均不合法） | 改成补零的 `2024-01-02` 再提交；数据查询页的 start/end 同样要求 |
| 手工新增标的报「当前 A 股抓取仅覆盖股票与 ETF…ETF 须先经「元数据全量同步」进入基金名单…LOF/REITs/指数暂不支持」 | 白名单覆盖门禁（I-23），不是 bug | 加的是 ETF（名称含 ETF）→ 先跑「元数据全量同步」再加；LOF/REITs/指数/货币基金当前不收，勿绕过入口 |
| 报「tushare 接口不可用：…没有接口(fund_daily / fund_adj / fund_basic)访问权限」 | tushare 积分不足：`fund_daily`（ETF 日 K）需 5,000 积分，名单与因子接口需 2,000 积分 | 股票功能不受影响。积分不够时把白名单里的 ETF 移除（否则混编的日K增量每天都会失败），或升级积分后再试 |
| 日K增量 FAILED「tushare 接口 fund_daily（或 fund_adj）返回空结果…股票与 ETF 必须同时到齐，本次整日失败待重扫」 | 两类接口发布时间不同：股票行情先到、ETF 行情（或因子）还没到（I-26）。只入库先到的一类会让另一类当天永久缺口 | 当日稍晚重跑增量；已成功的日子自动复用，只重抓失败日 |
| 「精选ETF」弹窗里全部标「未同步元数据」，或顶部提示「元数据里还没有 ETF 名单」 | 还没跑过带 ETF 的元数据同步（或同步失败） | 到「任务提交」跑「元数据全量同步」，成功后重新打开弹窗 |
| 「精选ETF」导入后提示「无法导入 N 只」 | 这些标的不在元数据里（代码失效/更名）或不是 ETF；结果里逐只列了原因 | 核对代码；精选清单是代码常量（`src/yafip/data/etf_catalog.py`），确已失效的代码改清单并补测试 |
| ETF 回填任务 FAILED，`failed_symbols` 里有清单 | 这些标的行情或因子取数失败（已整体剔除，没有落半截历史），其余标的的数据已入库 | 看清单里的原因；网络/限频问题解决后对失败标的重新提交日K指定区间同步（幂等）。报「返回空结果（标的已上市，疑似源缺数据）」= 源缺这一段历史，属数据源问题 |
| ETF 回填任务最后一天报「窗口数据中无该交易日（未发布或源缺失）」 | 区间截止日写成了当天（行情收盘后才发布） | 把 `end` 改成已收盘的日期重跑；白名单页「回填历史」按钮已自动截止到昨日 |
| FAILED「tushare 接口 … 达到单次 6000 行上限，疑似被截断」 | 防截断保护（I-25）：tushare 单接口 6000 行上限，A 股上市数已逼近 | 属设计保护，勿绕过；若确认非截断（接口上限调整），需改造按代码段分批抓取后再放开。基金接口的上限另有一套（`fund_basic` 15,000 / `fund_daily` 5,000 / `fund_adj` 2,600，见 `DATA_SOURCES.md` §1.1） |
| 任务日志 WARN「…按日返回 N 行，达到单次上限（结果可能被截断），改为按 … 只目标标的定向请求」 | 基金接口按日结果触顶，自动切换成按目标标的定向请求（I-26） | 不是故障，数据完整；无需处理 |
| 浏览器访问页面报 403「非法 Host 头」或「跨站写请求被拒绝（Origin 校验失败）」 | Host/Origin 防护（I-20）——用非 `127.0.0.1`/`localhost` 域名访问，或从第三方页面发请求 | 改用 `http://127.0.0.1:8203`；服务只绑回环，局域网/容器外访问需自行评估，不属项目支持范围 |
| 「运行筛选」提交报 400「筛选日 … 早于市值快照日 …」 | 市值是覆盖写、没有历史，早于快照日无法复现（I-32）；提交前拦截，不让任务「成功」出一份全被否决的池 | 用不早于市值快照日的筛选日（表单已禁用更早的日期），默认值就是可用的 |
| 「运行筛选」提交报 400「没有市值数据，无法筛选」 | 还没同步过市值（`instrument_metric` 为空） | 先在「任务提交」跑「元数据全量同步」，成功后再筛选 |
| 「运行筛选」提交后报任务冲突（`TASK_CONFLICT`）或一直排队 | `strategy.screen:CN_A` 是同一把锁，同一时间只跑一个筛选 | 等上一个筛选结束；被杀或失败的筛选不留下任何数据，直接重跑 |
| 选股概览「待复核命中」很多（约为最终池的 9 倍），候选池每行都挂着「字段缺失」 | 还没有接入旁路指标：依赖财报 / 治理 / 估值数据的 9 条规则取不到值，按「缺失转人工」处理（I-30） | 属预期，不是故障。按 `docs/DATA_SOURCES.md` §6 把产物放进接入目录并扫描，再重新筛选，待复核才会收敛到真实疑点 |
| 最终池比预期小；被剔除明细里大量「字段缺失：avg_amount_20d（无日 K 数据）」 | 日 K 只覆盖白名单，不在白名单的大盘股没有行情，被流动性规则否决——数据未覆盖，不是流动性问题（I-31） | 概览页「白名单与市值对照」卡给出数量。要让它们可判定：更新白名单 → 日K增量 → 重新筛选（选股不会自动扩白名单） |
| 任务详情「否决命中」远大于「全集 − 最终池」 | 否决按命中条数计：同一标的命中多条规则计多条（如 L2 里市值不足且无日 K 的计 2 条） | 看卡片下方的「涉及 N 只标的」；各层剔除了多少只标的以漏斗表的「本层剔除」为准 |
| 「候选池」页提示「还没有完成过选股筛选」 | 还没有成功落库的筛选运行；带「调试标的」的运行不落库、不算一次运行 | 不填调试标的，提交一次完整筛选 |
| 服务停止时进程异常退出（退出码非 0，日志没有「yafip 已退出」），此前有任务刚结束或正卡住 | 连接关闭竞态的旧缺陷：任务线程还在收尾时数据库连接被关。v12 起已修复（I-14） | 已落库的数据不受影响（SQLite 事务保证）；重新启动即可。若仍复现，请记下当时的任务类型与日志反馈 |
| 「扫描接入目录」任务失败，错误里有「文件 x.csv：第 N 行：…」 | 该文件的第 N 行不合法（枚举越界、指标键未登记、大模型抽取的行缺原文坐标、日期格式不对等），这一批整批未入库；排在它前面的文件已经接入 | 按提示修正产物里的这一行，再扫描一次：已接入的文件会自动跳过。逐条规则见 `docs/DATA_SOURCES.md` §6 |
| 接入任务成功但「接入行数」为 0，日志写「接入目录不存在」或「没有待接入的文件」 | 还没有放置产物，或目录里的文件此前都已接入 | 不是故障。把产物放进接入目录后再扫描；文件内容没变不会重复接入 |
| 选股概览提示「指标在上次筛选之后有更新」 | 接入了新指标，但还没有重新筛选，候选池与待复核仍是旧结果 | 重新运行一次选股筛选 |
| 接入之后待复核数量没有减少 | 待复核只为走到最终池的标的保留；或者接入的不是对应规则用到的指标 | 对照覆盖卡片的「最终池」一列：仍有缺失的指标需要补数据；已覆盖时，剩下的待复核来自真实取值（如分红覆盖不足）或置信度不足的抽取 |
| 接口报 400「参数 path 必须是接入目录里的文件」 | `POST /api/strategy/metrics/ingest` 的 `path` 只接受接入目录内的相对路径 | 把文件放进接入目录，或改用 `rows` 直接提交 |
| 「人工复核」里「记录决策」按钮是灰的 | 九项复核清单还没有逐项确认 | 逐项确认后再记录；清单只帮你把该看的事项过一遍，判断仍由你做 |
| 记录决策报 400「只能关联同一标的…的命中」或「命中 … 已复核过」 | 决策只能关联同一标的、尚未复核的命中 | 去掉不属于该标的或已复核的命中；已复核的命中在队列里切到「已复核」可以看到 |
| 填报了持仓，但没有出现持仓告警 | 持仓告警由筛选任务在运行时计算，填报本身不产生命中 | 重新运行一次选股筛选 |
| 「批量复核」报 400「必须指定 rule_id」 | 批量复核只按规则逐条进行，不能一次清空整个队列 | 先在下拉里选择规则，再点「标记为已复核」 |
| 持仓里录不进某只 ETF | 持仓与决策本期只支持 A 股股票 | 不影响 ETF 的行情、K 线与白名单；持仓功能暂不含 ETF |

## 7. staging 残留 / manifest 损坏

**正常清理**：任务成功自动清（读水位）+ 手动 `/api/system/cleanup`；保留规则见 I-12（incremental 保留到水位覆盖，validated 保留供续传）。
**异常**（任务报 JSONDecodeError / manifest 读不出，多为旧版本遗留损坏）：
1. 停服；
2. 备份损坏批次目录 `data/staging/<dataset>/<market>/<batch_id>/`；
3. 删除该目录，并清登记行：`DELETE FROM staging_batch WHERE batch_id='<batch_id>';`
4. 重启 → 重跑任务重抓。
**只删确认损坏的批次**；awaiting 续传的 validated 批次不要动。新版 manifest 为原子写（I-18），正常运行不会再产生半截 JSON。

## 8. akshare 港美股被限流

**症状**：Sina 接口批量报错/超时。
**处置**：等几分钟重跑（断点续传）；**不要切东财(EM)接口**（IP 限流 5 分钟起、反复触发 40 分钟+）。
**预防**：akshare 每日每标的重拉全量历史，请求量=天数×标的数——长窗口请拆小段区间分次跑。

## 9. 数据停更 / 水位落后于今天

**症状**：`MAX(trade_date)` 停在几天前，页面数据不新。
**判断**：本项目**全手动触发、无调度器**（I-09），停更是设计行为，不是故障。先核对日历——若当日为休市日则不产生数据属正常：
```sql
SELECT cal_date, is_open FROM trade_calendar WHERE market='CN_A' AND cal_date > '2026-12-04' ORDER BY cal_date;
```
**处置**：收盘后到「任务提交」跑一次 `bars.incremental`（CN_A）。未收盘时增量最终收敛到最近一个已收盘的开市日（I-21），想要当天数据须收盘后重跑；起点由水位自动推导，无需手工填。`stop --force` 中断的任务重跑可复用 staging（§6）。
**回填提速（可选）**：长窗口回填的墙钟大头在本机 CPU 节流（`task.cpu_ratio=0.10`，I-14）——回填期间可临时在「系统设置」调到 1.0（抓取主要是限频等待，机器几无负载），完成后调回。分批提交已把单批写库规模封顶，回填耗时随窗口长度近似线性。

## 10. 启动 / 停止 / 端口

- 启动失败：依次看 `logs/yafip.log`、`yafip.console.log`、`start_yafip.log`。
- 端口占用：`YAFIP_PORT` 环境变量或「系统设置」改端口。
- `stop`=平滑停止（停收新任务、等运行中结束）；`stop --force`=取消运行中任务尽快退出。被 force 的任务重跑可复用 staging。

## 11. ETF：接入流程与排障

**首次接入（按顺序）**：
1. 重启服务加载带 ETF 的代码（旧进程不会同步 ETF 名单，白名单页也没有「精选ETF」按钮）；
2. 「任务提交」→ 元数据全量同步（CN_A）：任务结果的 `etf_rows` 应有上千（约 1,700）；为 0 或报 `fund_basic` 无权限 → 见 §6；
3. 「白名单管理」→「精选ETF」→ 默认已勾选全部可导入项 →「导入所选」（已在白名单的不可重复勾选；无法导入的逐只列原因）；
4. 同一弹窗 →「回填历史」：提交一次日K指定区间同步（逐只取全历史，不改水位），39 只约 160 次请求；
5. 「任务提交」→ 日K增量同步：把 ETF 的最新交易日与股票一起带上（此后每天自动）；
6. 「K线分析」→「重建派生数据」→ 打开 513100.SH / 510880.SH 核对。

**日常**：增量自动带上白名单里的全部 ETF，不需要单独任务。手工新加一只 ETF（「新增标的」按代码或名称搜索）后，要再提交一次日K指定区间同步并填上该代码，补上水位之前的历史。

**全新库可以直接先导入 ETF 再回填股票**：上市前的交易日会自动跳过基金接口（`tushare_source._listed_etfs`，按 `instrument.list_date` 判断），不会出现「fund_daily 返回空结果」的整日失败；ETF 上市后当日起基金接口照常进入成对校验（I-26c）。

**诊断**（只读 SQL）：

```sql
-- ETF 名单是否已同步（应看到 ETF 上千行）
SELECT asset_type, COUNT(*) FROM instrument WHERE market='CN_A' GROUP BY asset_type;

-- 白名单里的 ETF 与各自的行情范围（n_rows 为空 = 历史还没回填；last_date 明显早于水位 = 中间有缺口；
-- first_date 明显晚于 list_date = 加入白名单后没回填过历史，只有增量带来的最近几天）
SELECT w.symbol, i.name, i.list_date, b.first_date, b.last_date, b.n_rows
FROM whitelist_member w
JOIN instrument i ON i.market = w.market AND i.symbol = w.symbol
LEFT JOIN (SELECT symbol, MIN(trade_date) first_date, MAX(trade_date) last_date, COUNT(*) n_rows
           FROM bar_daily WHERE market='CN_A' GROUP BY symbol) b ON b.symbol = w.symbol
WHERE w.market='CN_A' AND i.asset_type='ETF' ORDER BY w.symbol;

-- 行情日与因子日必须成对（应返回 0）；反向多出来的因子行属正常（停牌日有因子无行情）
SELECT COUNT(*) FROM bar_daily d
LEFT JOIN bar_adj_factor a ON a.market=d.market AND a.symbol=d.symbol AND a.trade_date=d.trade_date
WHERE d.market='CN_A' AND a.adj_factor IS NULL;

-- ETF 行情单位应与股票一致（CNY / 手 / 千元）
SELECT currency, vol_unit, amount_unit, COUNT(*) FROM bar_daily
WHERE market='CN_A' AND symbol IN (SELECT symbol FROM instrument WHERE market='CN_A' AND asset_type='ETF')
GROUP BY 1, 2, 3;
```

**口径提醒**：已上市 ETF 的首个行情日应等于 `fund_basic` 给的上市日（精选 39 只实测全部一致）。上面第二条查询里 `first_date` 晚于 `list_date`，说明这只 ETF 的历史有缺口（或上市初期停牌），对该标的重跑一次日K指定区间同步即可。刚成立尚未上市的基金 `list_date` 为空，属正常。

**耗时预期**：回填的耗时与「交易日数」成正比，与 ETF 只数关系不大——入库以交易日为原子单元，39 只 ETF 的 22 年历史约 1 万个单元（和当年股票全量回填的单元数相同）。默认节流（单任务 CPU 占空比 10%）下需要一小时上下；想快可在「系统设置」把「单任务 CPU 占空比」与「全局 CPU 预算占比」临时都调到 1.0，约十几分钟，完成后调回。取数本身只要一百多次请求、一分钟左右。