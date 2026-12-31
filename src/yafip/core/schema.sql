-- yafip 权威 DDL（/ user_version 12）
-- 多市场数据底座：统一 (market, symbol) 二元主键；日 K 仅白名单；元数据全量；
-- 研究域（选股策略，v12）：strategy_* 为非行情表，写入边界见 INVARIANTS I-27。
-- 所有 CREATE 均带 IF NOT EXISTS，服务启动可重复执行（幂等）。
-- 日期统一 ISO：YYYY-MM-DD；时间戳统一 YYYY-MM-DDTHH:MM:SS。
-- 市场：CN_A / HK / US；symbol 规范化只在 executor 边界发生。

PRAGMA journal_mode = WAL;
PRAGMA synchronous  = NORMAL;
PRAGMA page_size    = 4096;

-- ---------------------------------------------------------------------------
-- 配置与审计
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app_config (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- 数据源配置（token 等）并入 app_config，key 空间 datasource.{name}.{field}。

CREATE TABLE IF NOT EXISTS audit_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    actor  TEXT,
    action TEXT NOT NULL,
    target TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);

-- ---------------------------------------------------------------------------
-- 元数据（全量，所有市场共用最小集；异构字段放 ext_json / instrument_metric）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS instrument (
    market      TEXT NOT NULL,                -- CN_A / HK / US
    symbol      TEXT NOT NULL,                -- 内部规范化符号（如 600519.SH / 00700.HK / AAPL）
    name        TEXT,
    asset_type  TEXT NOT NULL,                -- STOCK / ETF / INDEX / VIX
    exchange    TEXT,
    currency    TEXT,
    list_date   TEXT,
    delist_date TEXT,
    status      TEXT,                         -- L 上市 / D 退市 / P 暂停
    ext_json    TEXT,                         -- 市场/类型特有字段 JSON，不打平
    source      TEXT,                         -- 数据源（tushare / akshare / ...）
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (market, symbol)
);
CREATE INDEX IF NOT EXISTS idx_instrument_type ON instrument(asset_type);

-- 异构指标（当前市值等；指数/VIX 无市值则不写行）
CREATE TABLE IF NOT EXISTS instrument_metric (
    market      TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    metric_key  TEXT NOT NULL,                -- total_mv / pe / lots / ...
    metric_value REAL,
    unit        TEXT,
    as_of_date  TEXT,
    source      TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (market, symbol, metric_key)
);

-- ---------------------------------------------------------------------------
-- 日 K（原始，权威）与复权因子（权威）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bar_daily (
    market     TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    pre_close  REAL,
    vol        REAL,
    amount     REAL,
    currency   TEXT,                          -- 显式币种，废除全局隐式约定
    vol_unit   TEXT,                          -- 股 / 手 / 份
    amount_unit TEXT,                         -- 元 / 千元 / 万美元 ...
    source     TEXT,                          -- 最近写入该行的数据源
    PRIMARY KEY (market, symbol, trade_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_bar_date ON bar_daily(market, trade_date);

CREATE TABLE IF NOT EXISTS bar_adj_factor (
    market     TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    adj_factor REAL NOT NULL,
    adj_type   TEXT NOT NULL DEFAULT 'FACTOR', -- FACTOR / SPLIT / NONE（无因子市场）
    PRIMARY KEY (market, symbol, trade_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_bar_adj_date ON bar_adj_factor(market, trade_date);

-- ---------------------------------------------------------------------------
-- 交易日历（按市场维度）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trade_calendar (
    market        TEXT NOT NULL,
    cal_date      TEXT NOT NULL,
    is_open       INTEGER NOT NULL,
    pretrade_date TEXT,
    PRIMARY KEY (market, cal_date)
);

-- ---------------------------------------------------------------------------
-- 白名单（纯集合：只进不出，删除只能人工；无 included 列）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS whitelist_member (
    market      TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    rule_key    TEXT,                         -- 命中规则（本期单条件，预留多规则）
    metric_value REAL,
    as_of_date  TEXT,                         -- 指标对应日期
    reason      TEXT,                         -- 人工维护说明
    source      TEXT,                         -- rule / manual
    computed_at TEXT NOT NULL,
    PRIMARY KEY (market, symbol)
);

-- ---------------------------------------------------------------------------
-- 同步水位（「上次更新日期」，与白名单内容解耦）
-- bars 用 scope='WHITELIST'（增量水位）；选股筛选运行记录用 dataset='STRATEGY' /
-- scope='SCREEN'（最近一次成功落库运行的筛选日，v12）。两者互不干扰。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sync_state (
    market         TEXT NOT NULL,
    dataset        TEXT NOT NULL,             -- bars / meta / STRATEGY / ...
    scope          TEXT NOT NULL DEFAULT 'WHITELIST',
    last_trade_date TEXT,
    last_success_at TEXT,
    status         TEXT,
    PRIMARY KEY (market, dataset, scope)
);

-- ---------------------------------------------------------------------------
-- staging 批次登记（临时文件确认后再入库的审计；文件本体在 data/staging/）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS staging_batch (
    batch_id     TEXT PRIMARY KEY,
    task_id      TEXT,
    market       TEXT,
    dataset      TEXT,
    file_path    TEXT,
    rows         INTEGER DEFAULT 0,
    checksum     TEXT,
    status       TEXT NOT NULL,               -- created / validated / applied / failed
    validated_at TEXT,
    applied_at   TEXT,
    error        TEXT,
    created_at   TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 任务（新模型：task_type × executor × market）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS task (
    id          TEXT PRIMARY KEY,
    task_type   TEXT NOT NULL,                -- meta.sync_all / meta.sync_symbols / whitelist.update / bars.incremental / bars.range
    executor    TEXT NOT NULL,                -- tushare.bars.incremental 等（注册中心驱动）
    market      TEXT,                         -- CN_A / HK / US / NULL（跨市场）
    source      TEXT NOT NULL,                -- manual / system
    lock_key    TEXT NOT NULL,                -- (task_type, market) 派生
    params      TEXT NOT NULL,
    handler     TEXT NOT NULL,                -- 提交时校验 executor.task_type == 请求 task_type
    status      TEXT NOT NULL,
    progress    REAL NOT NULL DEFAULT 0,
    stage       TEXT,
    message     TEXT,
    error       TEXT,
    result      TEXT,
    retry_of    TEXT,
    created_at  TEXT NOT NULL,
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_status_created ON task(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_lock ON task(lock_key, status);
CREATE INDEX IF NOT EXISTS idx_task_type ON task(task_type, created_at DESC);

-- ---------------------------------------------------------------------------
-- 任务日志
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS task_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasklog_task ON task_log(task_id, id);

-- ---------------------------------------------------------------------------
-- 数据质量（自然键含市场维度）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS data_quality_issue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    check_type  TEXT NOT NULL,
    market      TEXT NOT NULL DEFAULT '',
    symbol      TEXT NOT NULL DEFAULT '',
    trade_date  TEXT NOT NULL DEFAULT '',
    detail      TEXT,
    detected_at TEXT NOT NULL,
    resolved    INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    UNIQUE (check_type, market, symbol, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_quality_unresolved ON data_quality_issue(resolved, detected_at DESC);

-- ---------------------------------------------------------------------------
-- 派生数据层（v11）：由 derived.rebuild 任务从原始层全量重建，可删除后重建。
-- 这些表不是 I-01 约束的原始行情表；写入走 derived.rebuild 任务，
-- 并复用 staging 的提交单写队列（I-14）。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS derived_bar (
    market        TEXT NOT NULL,              -- CN_A / HK / US
    symbol        TEXT NOT NULL,
    period        TEXT NOT NULL,              -- D / W / M / Q / Y
    bar_date      TEXT NOT NULL,              -- D=交易日；其余=周期最后交易日
    first_date    TEXT NOT NULL,              -- 周期首个交易日
    last_date     TEXT NOT NULL,              -- 周期最后交易日（D 同 bar_date）
    is_partial    INTEGER NOT NULL DEFAULT 0, -- 残周期标记
    open_raw      REAL,
    high_raw      REAL,
    low_raw       REAL,
    close_raw     REAL,
    pre_close_raw REAL,
    open_qfq      REAL,
    high_qfq      REAL,
    low_qfq       REAL,
    close_qfq     REAL,
    pre_close_qfq REAL,
    change_qfq    REAL,                       -- close_qfq - pre_close_qfq
    pct_chg       REAL,                       -- change_qfq / pre_close_qfq * 100
    vol           REAL,                       -- 原始成交量，不随复权调整
    amount        REAL,                       -- 原始成交额，不随复权调整
    currency      TEXT,
    vol_unit      TEXT,
    amount_unit   TEXT,
    adj_factor    REAL,                       -- bar_date 当日因子（缺失已前向填充）
    anchor_factor REAL,                       -- 全历史最新有效因子
    data_version  TEXT NOT NULL,
    built_at      TEXT NOT NULL,
    PRIMARY KEY (market, symbol, period, bar_date)
) WITHOUT ROWID;
-- 主键已覆盖「单标的 + 单周期 + 日期区间」查询（可反向扫描）；
-- 本索引服务跨标的按日期取截面（全市场某日/某区间）。
CREATE INDEX IF NOT EXISTS idx_derived_market_period_date
    ON derived_bar(market, period, bar_date);

CREATE TABLE IF NOT EXISTS derived_state (
    market         TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    period         TEXT NOT NULL,
    built_through  TEXT,                      -- 预留：未来增量用；一期等于 last_date
    raw_fingerprint TEXT,                     -- 原始层指纹
    anchor_factor  REAL,
    config_version TEXT,                      -- 内置公式/指标定义版本
    data_version   TEXT,
    row_count      INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL,             -- success；building / failed 为增量模式预留
    last_built_at  TEXT,
    error          TEXT,
    PRIMARY KEY (market, symbol, period)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS indicator_def (
    id                 TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    kind               TEXT NOT NULL,          -- CUSTOM（内置指标不落库）
    expr               TEXT NOT NULL,          -- DSL 表达式
    panel              TEXT NOT NULL,          -- main / sub
    param_schema_json  TEXT NOT NULL,          -- 参数约束 JSON，如 {"N":{"min":5,"max":250,"default":20}}
    default_params_json TEXT NOT NULL,         -- 默认参数 JSON，如 {"N":20}
    builtin            INTEGER NOT NULL DEFAULT 0, -- 预留字段，恒为 0
    enabled            INTEGER NOT NULL DEFAULT 1,
    version            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chart_profile (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    market      TEXT,
    period      TEXT NOT NULL DEFAULT 'D',
    adj_mode    TEXT NOT NULL DEFAULT 'qfq',  -- raw / qfq / hfq
    main_json   TEXT NOT NULL,                -- 主图指标实例数组 JSON
    sub_json    TEXT NOT NULL,                -- 副图指标实例数组 JSON
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 研究域：选股策略子系统（v12）。非行情表，可直写；全部写入只经
-- src/yafip/strategy/repository.py（I-27）。定位：确定性规则判定的输入/输出与
-- 人工决策留痕；L1 只读建议（I-28）——不产生订单、不自动改持仓、无价格类规则。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS strategy_rule (
    rule_id         TEXT NOT NULL,
    version         INTEGER NOT NULL,
    layer           TEXT NOT NULL,        -- L1/L2/L3/L4（L0 为全集、L5 为人工，不设规则）
    severity        TEXT NOT NULL,        -- VETO / REVIEW / SCORE
    scope           TEXT NOT NULL,        -- universe / candidate / portfolio
    metric_key      TEXT NOT NULL,        -- 见 src/yafip/strategy/metrics.py 指标键字典
    op              TEXT NOT NULL,        -- '>' '>=' '<' '<=' '==' '!=' 'IN' 'NOT_IN' 'MISSING'
    threshold       REAL,
    enum_values     TEXT,                 -- IN / NOT_IN 的 JSON 数组
    on_missing      TEXT NOT NULL DEFAULT 'VETO',  -- VETO / REVIEW / SKIP（I-30）
    score_value     REAL NOT NULL DEFAULT 0,       -- SCORE 规则的分值；其余规则恒为 0
    industry_group  TEXT NOT NULL DEFAULT 'ALL',   -- ALL 或 industry_code
    effective_from  TEXT NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,    -- 版本内启停；停用/改阈值以新版本行表达（I-29）
    note            TEXT,
    PRIMARY KEY (rule_id, version)                  -- 改阈值 = 新 version 行，不原地 UPDATE
);

CREATE TABLE IF NOT EXISTS strategy_rule_hit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id       TEXT NOT NULL,
    rule_version  INTEGER NOT NULL,
    scope         TEXT NOT NULL,        -- universe（候选池剔除）/ portfolio（持仓清仓告警）
    market        TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    as_of_date    TEXT NOT NULL,
    outcome       TEXT NOT NULL,        -- VETO / REVIEW
    evidence_ref  TEXT,                 -- strategy_metric.id 或旁路产物的原文坐标 JSON
    detail        TEXT,                 -- 判定依据，如 pledge_ratio=0.35 > 0.3
    run_id        TEXT NOT NULL,
    detected_at   TEXT NOT NULL,
    resolved      INTEGER NOT NULL DEFAULT 0,
    resolved_at   TEXT,
    UNIQUE (rule_id, rule_version, scope, market, symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS strategy_pool_snapshot (
    run_id        TEXT NOT NULL,
    rule_version  INTEGER NOT NULL,
    as_of_date    TEXT NOT NULL,
    layer         TEXT NOT NULL,        -- L0/L1/L2/L3/L4（逐层快照，可重放漏斗）
    market        TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    score         REAL,                 -- SCORE 累加，只排序、不做准入
    reason        TEXT,                 -- REVIEW 原因列表，中文分号分隔
    created_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, layer, market, symbol)
);

CREATE TABLE IF NOT EXISTS strategy_position (
    market            TEXT NOT NULL,
    symbol            TEXT NOT NULL,
    as_of_date        TEXT NOT NULL,    -- 填报日
    weight            REAL,             -- 占总资产比例 0~1
    layer             TEXT NOT NULL DEFAULT 'core',  -- core / watch
    industry_code     TEXT,             -- 行业暴露的人工聚合依据
    invalid_condition TEXT,             -- 失效条件：清仓应在触发前评估完毕
    note              TEXT,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (market, symbol)
);

CREATE TABLE IF NOT EXISTS strategy_metric (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    market      TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    metric_key  TEXT NOT NULL,
    period      TEXT NOT NULL DEFAULT '',   -- 报告期 / 窗口（如 2026Q3 / 5Y / 20D）；事件类为事件标识
    value       REAL,
    text_value  TEXT,                      -- 事件类型、审计意见、行业代码等枚举/文本值
    unit        TEXT,
    as_of_date  TEXT NOT NULL,             -- 指标对应日期（不取未来数据：<= 筛选日）
    source      TEXT NOT NULL DEFAULT 'external',  -- external / tushare / llm
    doc_ref     TEXT,                      -- 原文坐标 JSON：doc_id/page/section/char_span/quote
    confidence  REAL,                      -- 抽取置信度；LLM 行低于阈值一律转人工复核
    calc_version TEXT NOT NULL DEFAULT '',  -- 估值分位等计算口径版本（普通指标为空串）
    created_at  TEXT NOT NULL,
    -- calc_version 进唯一键：换口径重算产生新行，旧口径的行保留不删（取数只认当前口径）
    UNIQUE (market, symbol, metric_key, period, as_of_date, source, calc_version)
);

CREATE TABLE IF NOT EXISTS strategy_decision (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    review_date       TEXT NOT NULL,
    market            TEXT NOT NULL,
    symbol            TEXT NOT NULL,
    scope             TEXT NOT NULL,     -- candidate / portfolio
    checklist_ver     TEXT,             -- 人工复核清单版本
    human_decision    TEXT NOT NULL,     -- hold / add / reduce / exit / reject / defer
    reason            TEXT,
    invalid_condition TEXT,
    hit_ids           TEXT,              -- 本次决策关联的命中 id（JSON 数组）
    actor             TEXT NOT NULL DEFAULT 'ui',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_decision_date
    ON strategy_decision(review_date, scope);

CREATE INDEX IF NOT EXISTS idx_strategy_hit_scope_date
    ON strategy_rule_hit(scope, as_of_date, outcome, resolved);
CREATE INDEX IF NOT EXISTS idx_strategy_hit_symbol
    ON strategy_rule_hit(market, symbol, as_of_date);
CREATE INDEX IF NOT EXISTS idx_strategy_pool_date
    ON strategy_pool_snapshot(as_of_date, layer);
CREATE INDEX IF NOT EXISTS idx_strategy_metric_lookup
    ON strategy_metric(market, symbol, metric_key, as_of_date);

-- ---------------------------------------------------------------------------
-- 预留表（一期只建表不写入）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS derived_indicator_cache (
    market       TEXT NOT NULL,
    symbol       TEXT NOT NULL,
    period       TEXT NOT NULL,
    indicator_id TEXT NOT NULL,
    params_hash  TEXT NOT NULL,
    data_version TEXT NOT NULL,
    series_json  TEXT NOT NULL,
    built_at     TEXT NOT NULL,
    PRIMARY KEY (market, symbol, period, indicator_id, params_hash, data_version)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS dataset_def (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    symbols_json    TEXT NOT NULL,
    market          TEXT,
    period          TEXT NOT NULL,
    adj_mode        TEXT NOT NULL,
    indicators_json TEXT NOT NULL,
    start_date      TEXT,
    end_date        TEXT,
    label_spec_json TEXT,
    data_version    TEXT,
    output_path     TEXT,
    row_count       INTEGER NOT NULL DEFAULT 0,
    version         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    built_at        TEXT
);

-- ---------------------------------------------------------------------------
-- 说明
-- 旧表 stock_basic / stock_daily / stock_adj_factor / fetch_progress /
-- datasource_config / schedule 不再建表；版本化迁移由最小迁移脚手架承载
-- （migrate_base_v10 / migrate_derived_v11 / migrate_strategy_v12 均为占位，仅框架）。
-- 版本守卫：user_version < 10 的旧库在 init_schema() 中直接报错并提示归档；
-- v10 / v11 库启动时执行本文件即可原地升级到 v12（全部 DDL 均为 IF NOT EXISTS）。
-- ---------------------------------------------------------------------------

PRAGMA user_version = 12;
