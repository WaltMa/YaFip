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

<<<<<<< HEAD
**备份（推荐，在线安全）**：
```bash
uv run python -c "import sqlite3,datetime; s=sqlite3.connect('data/yafip.db'); d=sqlite3.connect('data/backup-'+datetime.date.today().strftime('%Y%m%d')+'.db'); s.backup(d); d.close(); s.close()"
```
或停服（`start_yafip.bat stop`）后直接拷贝 `yafip.db` 单文件（正常停止后 WAL 已合并）。
**不要**在运行中只拷 `yafip.db` 不带 `-wal`——会丢最近提交。
=======
**备份（推荐，在线安全）**（以下命令均在项目根目录执行）：
```bash
uv run python -c "import sqlite3,datetime; s=sqlite3.connect('data/yafip.db'); d=sqlite3.connect('data/backup-'+datetime.date.today().strftime('%Y%m%d')+'.db'); s.backup(d); d.close(); s.close()"
```
或停服（`start_yafip.bat stop`）后直接拷贝 `data/yafip.db` 单文件（正常停止后 WAL 已合并）。
**不要**在运行中只拷 `data/yafip.db` 不带 `-wal`——会丢最近提交。
>>>>>>> b449b1c (up bug)

**恢复**：停服 → 用备份覆盖 `data/yafip.db` → 删除残留的 `yafip.db-wal`/`-shm` → 启动。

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
<<<<<<< HEAD
- 标的根本不在 instrument（如手工加的 ETF）→ 入口已拦截（I-23）；存量成员请移除，当前源不覆盖。
=======
- 标的根本不在 instrument（如旧库遗留的 ETF）→ 手工入口已拦截（I-23），当前源不覆盖；存量成员请人工移除（记审计）。
>>>>>>> b449b1c (up bug)

## 3. tushare 限频惩罚（被压到 1 次/小时）

**症状**：任务日志出现「频率超限（1次/3600秒）」；任务极慢或反复失败。
**诊断**：任务详情页日志；协商出的真实限额进程内保持，不被配置覆盖（改 `fetch.rpm` 无用）。
**处置**：
1. 停手，**静置约 1 小时**（反复重试会续惩罚）；
2. 重跑原任务即可断点续传：validated 单元复用不重抓、日历只拉剩余缺失段、10 年分段逐段落库；
3. 首次全量前建议先静置（README 同提示）；元数据接口 `fetch.meta_rpm=1` 已是保守值，勿调高。

## 4. token 疑似泄露 / 积分异常消耗

**症状**：tushare 官网积分异常减少、出现非本人调用。
**处置**：
1. tushare 官网**重置 token**（旧 token 立即作废）；
2. 「数据源配置」页重录新 token → 测试连接；
<<<<<<< HEAD
3. 核对 `api_url`：留空即官方 https（I-20）；自定义必须 https；
=======
3. 核对 `api_url`：留空即官方 `https://api.tushare.pro/dataapi`（I-20，缺 `/dataapi` 会被客户端拼成 `/daily` 返回空数据）；自定义须 https 或本机 http 调试地址，不接受远程明文 http；
>>>>>>> b449b1c (up bug)
4. 审计页查 `datasource.save` 历史，确认有无异常改动。
预防：token 只存本地 SQLite，不出现在日志/`/api/config`（I-08）；客户端无条件 https、设置失败即 Fatal（I-20）。

## 5. 旧库版本守卫（启动报错 user_version<10）

**症状**：启动直接报错，提示归档。
<<<<<<< HEAD
**处置**：停服 → 把 `yafip.db`（**含 `-wal`/`-shm`**）移入 `data/archive/` → 重启自动建全新库 → 页面重录 token → 重新同步。**不要尝试迁移旧库**（I-07，设计如此）。
=======
**处置**：停服 → 把 `data/yafip.db`（**含 `-wal`/`-shm`**）移入 `data/archive/` → 重启自动建全新库 → 页面重录 token → 重新同步。**不要尝试迁移旧库**（I-07，设计如此）。
>>>>>>> b449b1c (up bug)

## 6. 任务异常速查

| 症状 | 含义 | 处置 |
|---|---|---|
| FAILED「源返回 N 行但 0 命中目标集合」 | 白名单含源不覆盖标的 | 按 message 移除/更换标的（人工删除记审计），重跑 |
| 增量 SUCCESS 但 0 个交易日 | 水位已最新，空窗口 no-op（I-21） | 正常，无需处理 |
| message「日历疑似空洞，水位未推进」 | 密度守卫拦截（I-22），数据已入库 | 检查日历（多为 trade_cal 分段失败）→ 重跑增量自动补齐补推 |
| RUNNING 长时间不动 | 限频等待（单次 ≤180s）或 CPU 节流属正常 | 先看任务日志进度；确卡死再页面 kill → 重跑自动复用 staging |
| KILLED / FAILED 后重跑 | 断点续传 | 直接重跑；**不要手工删 staging**（validated 复用靠它） |
| 港美股任务 failed_symbols 有清单 | 单标的接口失败不阻断整日 | 清单内标的用 range 补抓；水位照常推进属设计 |
<<<<<<< HEAD
=======
| 提交任务报 400「参数 start 必须是 YYYY-MM-DD（补零）」 | 日期口径校验（ensure_iso_date；`2024-1-2`、`20240102` 均不合法） | 改成补零的 `2024-01-02` 再提交；数据查询页的 start/end 同样要求 |
| 手工新增标的报「当前 A 股抓取仅覆盖股票…ETF/基金/REITs/指数暂不支持」 | 白名单覆盖门禁（I-23），不是 bug | 当前 tushare `daily` 不覆盖这类代码；需先接入对应数据源，勿绕过入口 |
| 浏览器访问页面报 403「非法 Host 头」或「跨站写请求被拒绝（Origin 校验失败）」 | Host/Origin 防护（I-20）——用非 `127.0.0.1`/`localhost` 域名访问，或从第三方页面发请求 | 改用 `http://127.0.0.1:8203`；服务只绑回环，局域网/容器外访问需自行评估，不属项目支持范围 |
>>>>>>> b449b1c (up bug)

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

<<<<<<< HEAD
## 9. 启动 / 停止 / 端口
=======
## 9. 数据停更 / 水位落后于今天

**症状**：`MAX(trade_date)` 停在几天前，页面数据不新。
**判断**：本项目**全手动触发、无调度器**（I-09），停更是设计行为，不是故障。先核对日历——若当日为休市日则不产生数据属正常：
```sql
SELECT cal_date, is_open FROM trade_calendar WHERE market='CN_A' AND cal_date > '2026-12-04' ORDER BY cal_date;
```
**处置**：收盘后到「任务提交」跑一次 `bars.incremental`（CN_A）。未收盘时增量截止到市场本地昨日（I-21），想要当天数据须收盘后重跑；起点由水位自动推导，无需手工填。`stop --force` 中断的任务重跑可复用 staging（§6）。

## 10. 启动 / 停止 / 端口
>>>>>>> b449b1c (up bug)

- 启动失败：依次看 `logs/yafip.log`、`yafip.console.log`、`start_yafip.log`。
- 端口占用：`YAFIP_PORT` 环境变量或「系统设置」改端口。
- `stop`=平滑停止（停收新任务、等运行中结束）；`stop --force`=取消运行中任务尽快退出。被 force 的任务重跑可复用 staging。