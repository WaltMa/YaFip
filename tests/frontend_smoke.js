/*
 * 前端冒烟测试：加载真实 app.js/components/ui.js/components/strategy.js + 全部页面，
 * 用后端形状 fixture 驱动渲染，捕获模板/字段/单元错误（无 DOM，antd 用 Proxy 桩 + props 捕获）。
 *
 * 运行：node tests/frontend_smoke.js
 */
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");

// ---------------------------------------------------------------------
// antd Proxy 桩：组件经 React.createElement 构造（无 DOM 不会真正调用），
// 因此在 createElement 处捕获（name + props），供契约断言
// ---------------------------------------------------------------------
const rendered = [];
const SMOKE_MARKER = "__smoke_name__";

function makeComponent(name) {
  const fn = function () {
    return null;
  };
  return new Proxy(fn, {
    get: function (_target, prop) {
      if (prop === "then") return undefined;
      if (prop === SMOKE_MARKER) return name;
      if (prop === "useForm") {
        return function () {
          return [
            {
              setFieldsValue: function () {},
              setFieldValue: function () {},
              getFieldValue: function () {},
              resetFields: function () {},
              validateFields: async function () {
                return {};
              },
            },
          ];
        };
      }
      return makeComponent(name + "." + String(prop));
    },
    apply: function (_target, _thisArg, args) {
      if (args && args[0] && typeof args[0] === "object") {
        rendered.push({ name: name, props: args[0] });
      }
      return null;
    },
  });
}

const antd = makeComponent("antd");
const icons = makeComponent("icons");

const sandbox = {
  console: console,
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  setInterval: setInterval,
  clearInterval: clearInterval,
  URLSearchParams: URLSearchParams,
  Blob: function () {},
  URL: { createObjectURL: function () { return ""; }, revokeObjectURL: function () {} },
  setTimeoutRef: null,
};

sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
sandbox.antd = antd;
sandbox.icons = icons;

const React = {
  createElement: function (type, props) {
    if (type && typeof type === "function" && type[SMOKE_MARKER]) {
      rendered.push({
        name: type[SMOKE_MARKER],
        props: props || {},
        children: Array.prototype.slice.call(arguments, 2),
      });
    }
    return { type: type, props: props, children: Array.prototype.slice.call(arguments, 2) };
  },
  useState: function (initial) {
    return [typeof initial === "function" ? initial() : initial, function () {}];
  },
  useEffect: function () {},
  useCallback: function (fn) {
    return fn;
  },
  useRef: function (value) {
    return { current: value };
  },
  useMemo: function (fn) {
    return fn();
  },
  Fragment: "Fragment",
};
sandbox.React = React;
sandbox.ReactDOM = { createRoot: function () { return { render: function () {} }; } };

function fakeDayjs() {
  return {
    format: function () { return "2025-01-01"; },
    subtract: function () { return fakeDayjs(); },
    add: function () { return fakeDayjs(); },
    startOf: function () { return fakeDayjs(); },
    endOf: function () { return fakeDayjs(); },
    toISOString: function () { return "2025-01-01T00:00:00"; },
  };
}
sandbox.dayjs = fakeDayjs;

sandbox.location = { hash: "#/overview" };
sandbox.addEventListener = function () {};
sandbox.removeEventListener = function () {};
sandbox.dispatchEvent = function () {};
sandbox.scrollTo = function () {};
sandbox.document = { title: "" };
sandbox.CustomEvent = function (name, options) { return { type: name, detail: options && options.detail }; };
sandbox.EventSource = function () { return { close: function () {} }; };
sandbox.fetch = async function () { return { ok: true, json: async function () { return { code: 0, data: {} }; } }; };

// htm UMD
vm.runInNewContext(fs.readFileSync(path.join(ROOT, "web/vendor/htm.js"), "utf8"), sandbox, {
  filename: "htm.js",
});

// 先加载真实 app.js（Y.api/Y.qs/Y.fmt/Y.useApi/路由）与 components/ui.js（共享组件），
// 再加载页面——修复前 smoke 只加载 pages，app.js/ui.js 的绑定错误全部测不到。
vm.runInNewContext(fs.readFileSync(path.join(ROOT, "web/app.js"), "utf8"), sandbox, {
  filename: "app.js",
});
vm.runInNewContext(fs.readFileSync(path.join(ROOT, "web/components/ui.js"), "utf8"), sandbox, {
  filename: "ui.js",
});

vm.runInNewContext(fs.readFileSync(path.join(ROOT, "web/components/strategy.js"), "utf8"), sandbox, {
  filename: "strategy.js",
});

// ---------------------------------------------------------------------
// 后端形状 fixture + 同步 API 桩（真实 Y.api 走 fetch，无 DOM 环境不可用）
// ---------------------------------------------------------------------
// 选股策略漏斗：真库基准（2026-12-29 只读实测），各层 = 该层规则执行后的存活数
const STRATEGY_FUNNEL = [
  { layer: "L0", n: 5586 }, { layer: "L1", n: 5389 }, { layer: "L2", n: 4291 },
  { layer: "L3", n: 705 }, { layer: "L4", n: 475 },
];
const STRATEGY_RUN = "run20261229a0000001";
// 一条大模型抽取结果的原文坐标（命中证据 / 复核上下文夹具共用）
const DOC_FIXTURE = { doc_id: "ann-2026-001", page: 3, section: "二", char_span: [120, 168], "quote": "……被立案调查……" };

const FIXTURES = [
  ["/overview", {
    instruments: 5236,
    bar_rows: 1234567,
    bar_dates: 3000,
    adj_rows: 2900,
    latest_bar_date: "2026-11-20",
    db_bytes: 104857600,
    quality_open: 3,
    watermark: "2026-11-19",
    whitelist: { members: 88, as_of_date: "2026-11-19", computed_at: "2026-11-20T10:00:00" },
    tasks: { PENDING: 1, RUNNING: 0, STOPPING: 0, SUCCESS: 100, FAILED: 5, KILLED: 1 },
    datasource: { name: "tushare", has_token: true, enabled: true, last_test_at: null, last_test_ok: null, last_test_msg: "" },
    recent_tasks: [
      { id: "abc1234567890abcdef", task_type: "bars.incremental", task_type_label: "日K增量同步",
        executor: "tushare.bars.incremental",
        source: "manual", status: "SUCCESS", progress: 100, stage: "完成", created_at: "2026-11-20T09:00:00" },
    ],
  }],
  ["/system/health", {
    version: "0.1.0", db_ok: true, db_bytes: 104857600, stopping: false, sse_subscribers: 2, active_tasks: 0,
    tasks: { PENDING: 0, RUNNING: 0, STOPPING: 0, SUCCESS: 100, FAILED: 5, KILLED: 1 },
    whitelist: { members: 88, as_of_date: "2026-11-19", computed_at: "2026-11-20T10:00:00",
                 threshold_wan: 500000, threshold_yi: 50, metric_label: "最新交易日总市值（万元）" },
  }],
  ["/datasources", { items: [
    { name: "tushare", title: "tushare pro", description: "A 股日 K", homepage: "https://tushare.pro",
      requires_token: true, supports_api_url: true, supports_rpm: true, supports_test: true, implemented: true,
      token_masked: "123****cdef", has_token: true, api_url: "https://api.tushare.pro/dataapi", rpm_limit: 0, enabled: true,
      last_test_at: null, last_test_ok: null, last_test_msg: "" },
    { name: "akshare", title: "akshare", description: "港美股日 K", homepage: "https://akshare.akfamily.xyz",
      requires_token: false, supports_api_url: false, supports_rpm: false, supports_test: true, implemented: true,
      token_masked: "", has_token: false, api_url: null, rpm_limit: null, enabled: true,
      last_test_at: null, last_test_ok: null, last_test_msg: "" },
  ] }],
  ["/whitelist/config", { members: 88, as_of_date: "2026-11-19", computed_at: "2026-11-20T10:00:00",
                           threshold_wan: 500000, threshold_yi: 50, metric: "total_mv",
                           metric_label: "最新交易日总市值（万元）" }],
  ["/data/quality-issues", { items: [], total: 0 }],
  ["/data/coverage", [{ bucket: "2026", rows: 120, symbols: 3, first_date: "2026-01-02", last_date: "2026-12-04" }]],
  // 派生层：形状对应 DerivedService.state_summary / kline / definitions / profiles
  ["/derived/state", {
    market: "CN_A", raw_rows: 1727665, raw_max_date: "2026-12-10",
    built: true, stale: false, unbuilt: 0,
    periods: {
      D: { symbols: 682, rows: 1720000, stale: 0, unbuilt: 0, built_through: "2026-12-10",
           last_built_at: "2026-12-12T21:00:00", data_version: "a1b2c3" },
      W: { symbols: 682, rows: 360000, stale: 0, unbuilt: 0, built_through: "2026-12-10",
           last_built_at: "2026-12-12T21:00:00", data_version: "a1b2c3" },
      M: { symbols: 682, rows: 84000, stale: 0, unbuilt: 0, built_through: "2026-12-10",
           last_built_at: "2026-12-12T21:00:00", data_version: "a1b2c3" },
      Q: { symbols: 682, rows: 28000, stale: 0, unbuilt: 0, built_through: "2026-12-10",
           last_built_at: "2026-12-12T21:00:00", data_version: "a1b2c3" },
      Y: { symbols: 682, rows: 7200, stale: 0, unbuilt: 0, built_through: "2026-12-10",
           last_built_at: "2026-12-12T21:00:00", data_version: "a1b2c3" },
    },
  }],
  ["/derived/kline", {
    market: "CN_A", symbol: "600519.SH", period: "D", adj_mode: "qfq",
    data_version: "a1b2c3", built_at: "2026-12-12T21:00:00",
    stale: false, indicator_start: "2005-01-01",
    items: [
      { bar_date: "2024-01-02", open: 1700.1, high: 1720.0, low: 1690.0, close: 1715.0,
        pre_close: 1695.0, change: 20.0, pct_chg: 1.18, vol: 30000, amount: 510000,
        is_partial: 0, adj_factor: 12.34 },
      { bar_date: "2024-01-03", open: 1715.0, high: 1718.0, low: 1700.0, close: 1702.0,
        pre_close: 1715.0, change: -13.0, pct_chg: -0.76, vol: 28000, amount: 480000,
        is_partial: 0, adj_factor: 12.34 },
    ],
    indicator_series: {
      ma5: [null, 1701.2],
      ma10: [null, 1702.4],
      ma20: [null, 1703.6],
      ma60: [null, 1704.8],
      ma250: [null, 1705.0],
      vol_ma: [null, 29000],
    },
  }],
  ["/derived/indicators", { items: [
    { id: "builtin.MA", kind: "MA", name: "均线", panel: "main", outputs: ["ma"],
      param_schema: { N: { min: 5, max: 250, default: 20, int: true } }, defaults: { N: 20 }, builtin: true },
    { id: "builtin.BOLL", kind: "BOLL", name: "布林带", panel: "main", outputs: ["upper", "mid", "lower"],
      param_schema: { N: { min: 5, max: 250, default: 20, int: true }, K: { min: 0.1, max: 5, default: 2, int: false } },
      defaults: { N: 20, K: 2 }, builtin: true },
    { id: "cust_1", kind: "CUSTOM", name: "乖离率", panel: "main", enabled: 1,
      expr: "CLOSE/MA(CLOSE,20)-1", param_schema_json: {}, default_params_json: {}, builtin: false },
  ] }],
  ["/derived/profiles", { items: [
    { id: "prof_1", name: "默认日线", market: "CN_A", period: "D", adj_mode: "qfq",
      main_json: [{ id: "ma5", kind: "MA", params: { N: 5 }, visible: true }],
      sub_json: [{ id: "sub", kind: "MACD" }], is_default: true },
  ] }],
  ["/tasks/", {
    id: "abc1234567890abcdef", task_type: "bars.incremental", task_type_label: "日K增量同步",
    executor: "tushare.bars.incremental",
    market: "CN_A", source: "manual", status: "SUCCESS", progress: 100, stage: "完成",
    lock_key: "bars.incremental:CN_A", retry_of: null, created_at: "2026-11-20T09:00:00",
    started_at: "2026-11-20T09:00:01", finished_at: "2026-11-20T09:00:10",
    params: {}, error: null, message: null,
    result: { dates_total: 3, dates_done: 3, dates_failed: 0, dates_reused: 2,
              rows_daily: 9, filtered_rows: 0, hit_count: 3, elapsed_sec: 2.1 },
  }],
  ["/tasks", { items: [], total: 0, page: 1, page_size: 20 }],
  ["/config", { "server.port": "8203", "task.max_concurrency": "10", "fetch.rpm": "120",
                "data.start_date": "2010-01-01", "sse.heartbeat_sec": "15" }],
  ["/system/audit", { items: [], total: 0, page: 1, page_size: 50 }],
  // 选股策略：形状对应 StrategyService.summary / rules / runs / pool / pool/excluded
  ["/strategy/summary", {
    market: "CN_A", default_as_of: "2026-12-29", latest_run_id: STRATEGY_RUN,
    as_of_date: "2026-12-29", rule_version: 1, last_success_at: "2026-12-29T10:00:00",
    funnel: STRATEGY_FUNNEL, pool_size: 475, runs: 2, rule_versions: [1], rules: 17,
    metric_rows: 0, positions: 0, decisions: 7,
    hit_counts: { "universe/VETO/open": 8688, "universe/REVIEW/open": 4275 },
    unresolved_hits: 4275,
    alert_mode: "人工运行级：只在你运行筛选时检测，没有定时任务与推送",
    diagnostics: {
      threshold_wan: 2000000, large_cap_total: 823, large_cap_in_whitelist: 705, large_cap_without_bars: 18,
      metric_as_of: "2026-12-25", bar_as_of: "2026-12-25",
    },
  }],
  ["/strategy/rules", {
    version: 1, versions: [1], seeded: true,
    items: [
      { rule_id: "R-ST-01", version: 1, layer: "L1", severity: "VETO", scope: "universe", metric_key: "is_st", op: "==",
        threshold: 1, on_missing: "VETO", score_value: 0, industry_group: "ALL", effective_from: "2026-12-28",
        enabled: 1, note: "非 ST/*ST：名称以 ST / *ST 开头即否决", enum_values: [], metric_unit: null, metric_label: "ST 标记" },
      { rule_id: "R-LAW-01", version: 1, layer: "L1", severity: "VETO", scope: "universe", metric_key: "event_type",
        op: "IN", threshold: null, on_missing: "SKIP", score_value: 0, industry_group: "ALL",
        effective_from: "2026-12-28", enabled: 1, note: "法务事件：公告抽取", enum_values: ["立案调查", "行政处罚"],
        metric_unit: null },
      { rule_id: "R-DIV-01", version: 1, layer: "L3", severity: "REVIEW", scope: "universe", metric_key: "fcf_div_cover",
        op: "<", threshold: 1.5, on_missing: "REVIEW", score_value: 0, industry_group: "ALL",
        effective_from: "2026-12-28", enabled: 1, note: "自由现金流覆盖分红 < 1.5 倍只转人工", enum_values: [],
        metric_unit: "倍", metric_label: "自由现金流覆盖分红" },
      { rule_id: "S-VAL-01", version: 1, layer: "L4", severity: "SCORE", scope: "universe", metric_key: "pe_pct_5y",
        op: "<", threshold: 0.7, on_missing: "SKIP", score_value: 1, industry_group: "ALL",
        effective_from: "2026-12-28", enabled: 1, note: "PE 5 年分位 < 70% 加 1 分", enum_values: [], metric_unit: "%" },
      { rule_id: "R-SIZE-01", version: 1, layer: "L2", severity: "VETO", scope: "universe", metric_key: "total_mv",
        op: "<", threshold: 2000000, on_missing: "VETO", score_value: 0, industry_group: "ALL",
        effective_from: "2026-12-28", enabled: 1, note: "总市值 ≥ 200 亿（instrument_metric 单位万元）", enum_values: [],
        metric_unit: "万元" },
    ],
  }],
  ["/strategy/runs", { items: [
    { run_id: STRATEGY_RUN, rule_version: 1, as_of_date: "2026-12-29", created_at: "2026-12-29T10:00:00",
      funnel: STRATEGY_FUNNEL, pool_size: 475 },
    { run_id: "run20261228b0000002", rule_version: 1, as_of_date: "2026-12-28", created_at: "2026-12-28T10:00:00",
      funnel: [{ layer: "L0", n: 5586 }, { layer: "L1", n: 5388 }, { layer: "L2", n: 4290 },
               { layer: "L3", n: 704 }, { layer: "L4", n: 474 }], pool_size: 474 },
  ] }],
  ["/strategy/pool/excluded", {
    run_id: STRATEGY_RUN, as_of_date: "2026-12-29", layer: "L1",
    items: [
      { symbol: "000001.SZ", name: "*ST平安", reasons: "R-ST-01：is_st=1 == 1；R-LIST-01：list_years=34.6 < 5" },
      { symbol: "301999.SZ", name: "新股", reasons: "R-LIST-01：list_years=1.6016 < 5" },
    ],
  }],
  // 注意：/strategy/pool/excluded 的前缀更长，lookupFixture 按最长前缀匹配，不会被本条吞掉
  ["/strategy/pool", {
    run_id: STRATEGY_RUN, rule_version: 1, as_of_date: "2026-12-29", layer: "L4", funnel: STRATEGY_FUNNEL,
    items: [
      { symbol: "600519.SH", name: "贵州茅台", score: 0,
        reason: "R-QUA-01：字段缺失：deduct_np_5y_min；R-GOV-01：字段缺失：audit_opinion", in_whitelist: 1 },
      { symbol: "601318.SH", name: "中国平安", score: 0, reason: "", in_whitelist: 1 },
    ],
    total: 475, page: 1, page_size: 50, pool_top_n: 50, top_n: false,
  }],
  // 旁路指标覆盖诊断：形状对应 StrategyService.coverage
  ["/strategy/metrics/coverage", {
    market: "CN_A", ingest_dir: "data/research/ingest", ingest_dir_exists: true,
    pending_files: 2, pending_names: ["roe.csv", "events.json"],
    metric_rows: 1692, as_of_date: "2026-12-29", pool_size: 475,
    metrics_updated_at: "2026-12-29T09:00:00", last_run_at: "2026-12-29T10:00:00", stale: false,
    items: [
      { metric_key: "roe_5y_mean", label: "5 年 ROE 均值", unit: "比率", value_type: "num", multi: false,
        on_missing_default: "REVIEW", rows: 1200, symbols: 1200, latest_as_of: "2026-09-30",
        latest_created_at: "2026-12-29T09:00:00", sources: { external: 1200 }, low_confidence: 0, stale_rows: 0,
        pool_covered: 475, pool_missing: 0, pool_untrusted: 0 },
      { metric_key: "audit_opinion", label: "审计意见", unit: "枚举", value_type: "enum", multi: false,
        on_missing_default: "REVIEW", rows: 480, symbols: 470, latest_as_of: "2026-06-30",
        latest_created_at: "2026-12-29T09:00:00", sources: { llm: 480 }, low_confidence: 30, stale_rows: 0,
        pool_covered: 470, pool_missing: 5, pool_untrusted: 30 },
      { metric_key: "event_type", label: "公告事件", unit: "枚举", value_type: "enum", multi: true,
        on_missing_default: "SKIP", rows: 12, symbols: 12, latest_as_of: "2026-12-20",
        latest_created_at: "2026-12-29T09:00:00", sources: { llm: 12 }, low_confidence: 2, stale_rows: 0,
        pool_covered: 3, pool_missing: 472, pool_untrusted: 2 },
      { metric_key: "pe_pct_5y", label: "PE 5 年分位", unit: "比率", value_type: "num", multi: false,
        on_missing_default: "SKIP", rows: 0, symbols: 0, latest_as_of: null, latest_created_at: null,
        sources: {}, low_confidence: 0, stale_rows: 0, pool_covered: 0, pool_missing: 475, pool_untrusted: 0 },
    ],
  }],
  // 命中队列：形状对应 GET /api/strategy/hits（单值证据 / 多值证据 / 无证据 / 持仓范围）
  ["/strategy/hits", {
    items: [
      { id: 101, rule_id: "R-GOV-01", rule_version: 1, layer: "L1", rule_note: "审计意见非标即否决；旁路未接入转人工",
        scope: "universe", market: "CN_A", symbol: "600519.SH", name: "贵州茅台", as_of_date: "2026-12-29",
        outcome: "REVIEW",
        evidence_ref: JSON.stringify({ metric_id: 7, doc_ref: DOC_FIXTURE }),
        detail: "LLM 置信度 0.6 不足（阈值 0.75），转人工复核：audit_opinion=保留意见 NOT_IN [标准无保留]",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 0, resolved_at: null },
      { id: 102, rule_id: "R-LAW-01", rule_version: 1, layer: "L1", rule_note: "法务事件：公告抽取；无事件 = 无行，不是缺数据",
        scope: "universe", market: "CN_A", symbol: "601318.SH", name: "中国平安", as_of_date: "2026-12-29",
        outcome: "REVIEW",
        evidence_ref: JSON.stringify({ doc_ref: [{ metric_id: 9, text: "立案调查", as_of_date: "2026-12-20", source: "llm",
          confidence: 0.5, doc_ref: { doc_id: "ann-2026-002", page: 7, section: "三", char_span: [40, 96], "quote": "……" } }] }),
        detail: "LLM 置信度 0.5 不足（阈值 0.75），转人工复核：event_type=立案调查 IN [立案调查/…]",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 1, resolved_at: "2026-12-30T09:00:00" },
      { id: 103, rule_id: "R-ST-01", rule_version: 1, layer: "L1", rule_note: "非 ST/*ST：名称以 ST / *ST 开头即否决",
        scope: "universe", market: "CN_A", symbol: "000001.SZ", name: "*ST平安", as_of_date: "2026-12-29",
        outcome: "VETO", evidence_ref: null, detail: "is_st=1 == 1",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 0, resolved_at: null },
      { id: 104, rule_id: "R-ST-01", rule_version: 1, layer: "L1", rule_note: "非 ST/*ST：名称以 ST / *ST 开头即否决",
        scope: "portfolio", market: "CN_A", symbol: "000001.SZ", name: "*ST平安", as_of_date: "2026-12-29",
        outcome: "VETO", evidence_ref: null, detail: "is_st=1 == 1",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 0, resolved_at: null },
    ],
    total: 18, page: 1, page_size: 50,
  }],
  // 持仓 / 决策 / 月度统计 / 复核上下文：形状对应 StrategyService.positions / decisions / decision_stats / review_context
  ["/strategy/positions", { market: "CN_A", items: [
    { market: "CN_A", symbol: "600519.SH", name: "贵州茅台", as_of_date: "2026-12-30", weight: 0.12, layer: "core",
      industry_code: "C27", invalid_condition: "扣非转亏即清仓", note: "", updated_at: "2026-12-30T09:00:00" },
    { market: "CN_A", symbol: "000858.SZ", name: "五粮液", as_of_date: "2026-12-30", weight: 0.08, layer: "core",
      industry_code: "C27", invalid_condition: null, note: null, updated_at: "2026-12-30T09:00:00" },
    { market: "CN_A", symbol: "601318.SH", name: "中国平安", as_of_date: "2026-12-30", weight: 0.05, layer: "watch",
      industry_code: null, invalid_condition: null, note: null, updated_at: "2026-12-30T09:00:00" },
  ] }],
  ["/strategy/decisions/stats", {
    market: "CN_A", total: 7, note: "仅统计人工填报的决策，不代表实际成交",
    decision_labels: { hold: "继续持有", add: "加仓", reduce: "减仓", exit: "清仓", reject: "不纳入", defer: "暂缓" },
    months: [
      { month: "2026-12", total: 4, by_decision: { hold: 2, reduce: 1, reject: 1 },
        by_scope: { candidate: 3, portfolio: 1 }, linked: 2 },
      { month: "2026-11", total: 3, by_decision: { defer: 3 }, by_scope: { candidate: 3 }, linked: 0 },
    ],
  }],
  ["/strategy/decisions", { items: [
    { id: 7, review_date: "2026-12-30", market: "CN_A", symbol: "600519.SH", name: "贵州茅台", scope: "candidate",
      checklist_ver: "checklist-v1", human_decision: "hold", decision_label: "继续持有", reason: "估值处于低位，行业集中度可接受",
      invalid_condition: "扣非转亏即清仓", hit_ids: [101], actor: "ui", created_at: "2026-12-30T09:30:00" },
    { id: 6, review_date: "2026-11-28", market: "CN_A", symbol: "601318.SH", name: "中国平安", scope: "candidate",
      checklist_ver: "checklist-v1", human_decision: "defer", decision_label: "暂缓", reason: "等年报",
      invalid_condition: null, hit_ids: [], actor: "ui", created_at: "2026-11-28T15:00:00" },
  ], total: 7, page: 1, page_size: 20 }],
  ["/strategy/review/", {
    market: "CN_A", symbol: "600519.SH", name: "贵州茅台", latest_run_id: STRATEGY_RUN, as_of_date: "2026-12-29",
    in_pool: true, position: null,
    open_hits: [
      { id: 101, rule_id: "R-GOV-01", rule_version: 1, layer: "L1", rule_note: "审计意见非标即否决", scope: "universe",
        market: "CN_A", symbol: "600519.SH", name: "贵州茅台", as_of_date: "2026-12-29", outcome: "REVIEW",
        evidence_ref: JSON.stringify({ metric_id: 7, doc_ref: DOC_FIXTURE }),
        detail: "LLM 置信度 0.6 不足（阈值 0.75），转人工复核：audit_opinion=保留意见 NOT_IN [标准无保留]",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 0, resolved_at: null },
      { id: 105, rule_id: "R-DIV-01", rule_version: 1, layer: "L3", rule_note: "自由现金流覆盖分红 < 1.5 倍只转人工", scope: "universe",
        market: "CN_A", symbol: "600519.SH", name: "贵州茅台", as_of_date: "2026-12-29", outcome: "REVIEW",
        evidence_ref: null, detail: "字段缺失：fcf_div_cover",
        run_id: STRATEGY_RUN, detected_at: "2026-12-29T10:00:00", resolved: 0, resolved_at: null },
    ],
  }],
];

function lookupFixture(pathname) {
  let best = null;
  let bestLen = -1;
  for (const [prefix, data] of FIXTURES) {
    if (pathname.indexOf(prefix) === 0 && prefix.length > bestLen) {
      best = data;
      bestLen = prefix.length;
    }
  }
  return best;
}

const Y = sandbox.YAFIP;
Y.api = function (pathname) {
  const data = lookupFixture(String(pathname));
  return data === null ? {} : data;
};
Y.useApi = function (loader) {
  let data = null;
  let error = null;
  try {
    if (typeof loader === "string") data = lookupFixture(loader);
    else if (typeof loader === "function") data = loader(); // 同步桩：loader 调 Y.api 直接返回值
  } catch (exc) {
    error = exc && exc.message ? exc.message : String(exc);
  }
  return { data: data, loading: false, error: error, reload: function () {} };
};

// ---------------------------------------------------------------------
// 加载全部页面并渲染
// ---------------------------------------------------------------------
const pageFiles = [
  "overview",
  "datasource",
  "fetch",
  "explore",
  "kline",
  "quality",
  "whitelist",
  "tasks",
  "task_detail",
  "settings",
  "audit",
  "about",
  "sc_overview",
  "sc_run",
  "sc_pool",
  "sc_hits",
  "sc_review",
];

for (const file of pageFiles) {
  const source = fs.readFileSync(path.join(ROOT, "web/pages", file + ".js"), "utf8");
  vm.runInNewContext(source, sandbox, { filename: file + ".js" });
}

let failures = 0;
function fail(message) {
  failures += 1;
  console.error("FAIL " + message);
}

for (const key of Object.keys(Y.pages)) {
  const Component = Y.pages[key];
  try {
    Component({ params: { id: "abc1234567890abcdef" } });
    console.log("OK   " + key);
  } catch (error) {
    failures += 1;
    console.error("FAIL " + key + ": " + (error && error.stack ? error.stack : error));
  }
}

// ---------------------------------------------------------------------
// 契约断言：修复过的字段/单位/展示必须与后端形状一致
// ---------------------------------------------------------------------
function statValue(title) {
  const hit = rendered.find((r) => r.name === "antd.Statistic" && r.props && r.props.title === title);
  return hit ? hit.props.value : undefined;
}

function overviewTable() {
  return rendered.find(
    (r) => r.name === "antd.Table" && Array.isArray(r.props.dataSource) &&
      r.props.dataSource.length && r.props.dataSource[0].id === "abc1234567890abcdef"
  );
}

// F2 overview：统计值来自后端字段
if (statValue("股票列表") !== 5236) fail("overview 股票列表应读 instruments（fixture=5236），实际 " + statValue("股票列表"));
if (statValue("日 K 行数") !== 1234567) fail("overview 日 K 行数应读 bar_rows");
if (statValue("覆盖交易日") !== 3000) fail("overview 覆盖交易日应读 bar_dates");
if (statValue("白名单明细") !== 88) fail("overview 白名单明细应读 whitelist.members");

// F2 overview 最近任务列：task_type/executor，不含已下线的 business/action
const table = overviewTable();
if (table) {
  const indexes = (table.props.columns || []).map((c) => c.dataIndex);
  if (indexes.indexOf("task_type") < 0 || indexes.indexOf("executor") < 0) {
    fail("overview 最近任务列应含 task_type/executor：" + indexes.join(","));
  }
  if (indexes.indexOf("business") >= 0 || indexes.indexOf("action") >= 0) {
    fail("overview 最近任务列不应含已下线的 business/action");
  }
} else {
  fail("overview 未渲染最近任务表");
}

// F3 任务类型显示中文名（与「任务提交」下拉同源）：任务列表 / 概览最近任务的「任务类型」列读后端
// task_type_label，悬停提示保留类型代码，未知类型回退显示代码。列的 render 在桩环境不会自动执行，直接调用。
const typeTables = rendered.filter(function (r) {
  return r.name === "antd.Table" && (r.props.columns || []).some(function (c) { return c.dataIndex === "task_type"; });
});
if (typeTables.length !== 2) fail("任务列表与概览最近任务各应有一列「任务类型」，实际 " + typeTables.length);
typeTables.forEach(function (table, index) {
  const column = table.props.columns.find(function (c) { return c.dataIndex === "task_type"; });
  if (typeof column.render !== "function") {
    fail("「任务类型」列应渲染中文名，而不是直接输出 task_type 代码（表 " + index + "）");
    return;
  }
  const cell = column.render("bars.range", { task_type: "bars.range", task_type_label: "日K指定区间同步" });
  const text = cell && Array.isArray(cell.children) ? cell.children[0] : cell;
  const tip = cell && cell.props ? cell.props.title : undefined;
  if (text !== "日K指定区间同步" || tip !== "bars.range") {
    fail("「任务类型」列应显示后端中文名并以类型代码作悬停提示（表 " + index + "），实际：" + text);
  }
  const legacy = column.render("legacy.type", { task_type: "legacy.type" });
  const legacyText = legacy && Array.isArray(legacy.children) ? legacy.children[0] : legacy;
  if (legacyText !== "legacy.type") fail("未知任务类型应回退显示类型代码（表 " + index + "）");
});
// 任务列表的类型筛选：9 个类型全部是中文选项（名称与后端中文名表逐项一致由 test_api_executors 守卫）
const typeFilter = rendered.find(function (r) {
  return r.name === "antd.Select" && r.props.placeholder === "任务类型";
});
const filterOptions = (typeFilter && typeFilter.props.options) || [];
if (filterOptions.length !== 9 || filterOptions.some(function (o) { return !/[^\x00-\x7f]/.test(o.label); })) {
  fail("任务列表「任务类型」筛选应为 9 个中文选项，实际 " + JSON.stringify(filterOptions));
}

// F7 task_detail：副标题与「任务类型」项显示中文名，类型代码保留在旁
function findElements(node, predicate, found) {
  const out = found || [];
  if (Array.isArray(node)) {
    node.forEach(function (child) { findElements(child, predicate, out); });
  } else if (node && typeof node === "object") {
    if (predicate(node)) out.push(node);
    (node.children || []).forEach(function (child) { findElements(child, predicate, out); });
  }
  return out;
}
(function () {
  const mark = rendered.length;
  const tree = Y.pages.task_detail({ params: { id: "abc1234567890abcdef" } });
  const header = findElements(tree, function (n) { return n.type === Y.PageHeader; })[0];
  if (!header || String(header.props.subtitle).indexOf("日K增量同步 · ") !== 0) {
    fail("任务详情副标题应以任务类型中文名开头，实际：" + (header && header.props.subtitle));
  }
  const item = rendered.slice(mark).find(function (r) {
    return r.name === "antd.Descriptions.Item" && r.props.label === "任务类型";
  });
  const code = item && item.children[1];
  if (!item || childrenText(item) !== "日K增量同步" || !code || code.children[0] !== "bars.incremental") {
    fail("任务详情「任务类型」项应显示中文名并保留类型代码，实际：" + JSON.stringify(item && item.children));
  }
})();

// F7 task_detail：复用卡片（dates_reused），不是 dates_skipped
if (statValue("复用") !== 2) fail("task_detail 应展示 dates_reused=2 的「复用」卡片");

// F6 settings：白名单展示 members（不再读 enabled/included）
const wlItem = rendered.find((r) => r.name === "antd.Descriptions.Item" && r.props && r.props.label === "白名单");
const wlChildren = wlItem ? (Array.isArray(wlItem.children) ? wlItem.children.join("") : String(wlItem.children || "")) : "";
if (!wlItem || wlChildren.indexOf("88") < 0) {
  fail("settings 白名单项应展示明细数量（fixture members=88），实际：" + wlChildren);
}

// quality：年度覆盖表「股票数」列必须读后端 symbols（不是 stocks）
const coverageTable = rendered.find(
  (r) => r.name === "antd.Table" && Array.isArray(r.props.dataSource) &&
    r.props.dataSource.length && r.props.dataSource[0].bucket === "2026"
);
if (coverageTable) {
  const coverageIndexes = (coverageTable.props.columns || []).map((c) => c.dataIndex);
  if (coverageIndexes.indexOf("symbols") < 0 || coverageIndexes.indexOf("stocks") >= 0) {
    fail("quality 覆盖表列应含 symbols 且不含 stocks：" + coverageIndexes.join(","));
  }
  if (coverageTable.props.dataSource[0].symbols !== 3) fail("quality 覆盖表 fixture 应含 symbols=3");
} else {
  fail("quality 未渲染年度覆盖表（coverage fixture 应为裸数组）");
}

// ---------------------------------------------------------------------
// Task 10 契约断言：K 线分析页
// ---------------------------------------------------------------------
// 递归拼接元素树里的全部文字（单元格渲染返回嵌套结构时用）
function deepText(node) {
  if (node === null || node === undefined) return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(deepText).join("");
  return deepText(node.children);
}

function childrenText(entry) {
  if (!entry || !entry.children) return "";
  return entry.children
    .map(function (child) { return typeof child === "string" || typeof child === "number" ? String(child) : ""; })
    .join("");
}
function buttonWith(text) {
  return rendered.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf(text) >= 0; });
}
function segmentedWith(values) {
  return rendered.find(function (r) {
    if (r.name !== "antd.Segmented" || !Array.isArray(r.props.options)) return false;
    const own = r.props.options.map(function (o) { return o.value; });
    return values.every(function (v) { return own.indexOf(v) >= 0; });
  });
}

if (!Y.pages.data_kline || !Y.klineChart) {
  fail("kline.js 应注册 Y.pages.data_kline 并暴露 Y.klineChart 契约常量");
} else {
  const chart = Y.klineChart;

  // 周期 / 复权 / 副图切换
  if (!segmentedWith(["D", "W", "M", "Q", "Y"])) fail("K线页周期切换应含 D/W/M/Q/Y");
  if (!segmentedWith(["raw", "qfq", "hfq"])) fail("K线页复权切换应含 raw/qfq/hfq");
  if (!segmentedWith(["VOL", "MACD", "KDJ", "RSI"])) fail("K线页副图切换应含成交量/MACD/KDJ/RSI");

  // 默认 MA 参数与指标请求
  const expectedMa = [5, 10, 15, 20, 30, 60, 120, 250];
  if (JSON.stringify(chart.MA_DEFAULTS) !== JSON.stringify(expectedMa)) {
    fail("默认 MA 参数应为 5/10/15/20/30/60/120/250，实际 " + JSON.stringify(chart.MA_DEFAULTS));
  }
  const mainDefault = chart.defaultMain();
  const mainNs = mainDefault.map(function (i) { return i.params && i.params.N; });
  if (JSON.stringify(mainNs) !== JSON.stringify(expectedMa)) {
    fail("默认主图指标实例应为 MA5/10/15/20/30/60/120/250，实际 " + JSON.stringify(mainNs));
  }
  const request = chart.indicatorRequest(mainDefault, "VOL");
  const requestNs = request.filter(function (i) { return i.kind === "MA"; }).map(function (i) { return i.params.N; });
  if (JSON.stringify(requestNs) !== JSON.stringify(expectedMa)) fail("指标请求应带上全部默认 MA 实例");
  if (!request.some(function (i) { return i.id === "vol_ma" && i.kind === "VOL_MA"; })) {
    fail("指标请求应包含成交量均线 vol_ma");
  }
  if (chart.indicatorRequest(mainDefault, "MACD").slice(-1)[0].kind !== "MACD") {
    fail("切换到 MACD 副图时指标请求应带 MACD 实例");
  }

  // 涨红跌绿与图表配置（用 /derived/kline fixture 驱动真实 buildOption）
  if (chart.COLORS.up !== "#f5222d" || chart.COLORS.down !== "#52c41a") {
    fail("K线页应为涨红跌绿（#f5222d / #52c41a）");
  }
  const fixture = FIXTURES.find(function (pair) { return pair[0] === "/derived/kline"; })[1];
  const option = chart.buildOption(fixture.items, fixture.indicator_series, mainDefault, "VOL");
  const candle = option.series.find(function (s) { return s.type === "candlestick"; });
  if (!candle || candle.itemStyle.color !== chart.COLORS.up || candle.itemStyle.color0 !== chart.COLORS.down) {
    fail("蜡烛图 itemStyle 应使用涨红跌绿配色");
  }
  if (option.animation !== false) fail("K线图应关闭动画（animation:false）");
  if (!Array.isArray(option.dataZoom) || !option.dataZoom.some(function (z) { return z.type === "inside"; }) ||
      !option.dataZoom.some(function (z) { return z.type === "slider"; })) {
    fail("K线图应同时有 inside 与 slider 缩放");
  }
  if (!option.tooltip || option.tooltip.axisPointer.type !== "cross") fail("K线图应启用十字光标");
  if (!option.axisPointer || !option.axisPointer.link) fail("K线图主副图十字光标应联动");
  const volume = option.series.find(function (s) { return s.name === "成交量"; });
  if (!volume || volume.data[0].itemStyle.color !== chart.COLORS.up ||
      volume.data[1].itemStyle.color !== chart.COLORS.down) {
    fail("成交量柱也应按涨跌着色（涨红跌绿）");
  }
}

// 重建 / 导出 / 指标抽屉入口
if (!buttonWith("重建派生数据")) fail("K线页应提供「重建派生数据」入口");
if (!buttonWith("导出 CSV")) fail("K线页应提供「导出 CSV」入口");
if (!rendered.some(function (r) { return r.name === "antd.Drawer" && r.props.title === "指标设置与看盘模板"; })) {
  fail("K线页应渲染指标设置抽屉");
}
if (!buttonWith("校验表达式") || !buttonWith("保存指标")) fail("指标抽屉应提供自定义指标的校验与保存入口");

// ---------------------------------------------------------------------
// Task 11 契约断言：指标面板与看盘模板
// ---------------------------------------------------------------------
if (Y.klineChart) {
  const chart = Y.klineChart;
  const subParams = chart.defaultSubParams();
  if (!subParams.MACD || subParams.MACD.fast !== 12 || subParams.MACD.slow !== 26 || subParams.MACD.signal !== 9) {
    fail("副图 MACD 默认参数应为 12/26/9");
  }
  if (!subParams.KDJ || subParams.KDJ.N !== 9) fail("副图 KDJ 默认参数 N 应为 9");
  if (!subParams.RSI || subParams.RSI.N1 !== 6 || subParams.RSI.N2 !== 12 || subParams.RSI.N3 !== 24) {
    fail("副图 RSI 默认参数应为 6/12/24");
  }
  if (!subParams.VOL_MA || subParams.VOL_MA.N !== 5) fail("成交量均线默认参数 N 应为 5");
  const withSub = chart.indicatorRequest(chart.defaultMain(), "MACD", subParams);
  const subInstance = withSub.find(function (i) { return i.id === "sub"; });
  if (!subInstance || subInstance.kind !== "MACD" || !subInstance.params || subInstance.params.fast !== 12) {
    fail("副图指标参数应随 /derived/kline 请求传给后端");
  }
  if (chart.indicatorRequest(chart.defaultMain(), "VOL", subParams, false)
      .some(function (i) { return i.kind === "VOL_MA"; })) {
    fail("成交量均线停用时不应再请求该指标实例");
  }
  if (chart.indicatorRequest(chart.defaultMain(), "VOL", subParams)
      .some(function (i) { return i.id === "sub"; })) {
    fail("副图为成交量时不该请求副图指标实例");
  }
  // 面板与模板入口
  if (!buttonWith("添加均线") || !buttonWith("添加 BOLL")) fail("指标面板应能新增主图指标实例");
  if (!rendered.some(function (r) { return r.name === "antd.Select" && r.props.placeholder === "看盘模板"; })) {
    fail("控制栏应提供看盘模板加载入口");
  }
  if (!buttonWith("保存为模板")) fail("指标面板应提供模板保存入口");
  if (!buttonWith("校验表达式")) fail("指标面板应提供 dry-run 校验入口");
  if (!rendered.some(function (r) { return r.name === "antd.InputNumber" && r.props.min === 5 && r.props.max === 250; })) {
    fail("主图 MA 参数编辑应限制 5–250");
  }
}

// ---------------------------------------------------------------------
// 源码级回归守卫：修复过的前端字段引用不允许回退
// ---------------------------------------------------------------------
function readPage(name) {
  return fs.readFileSync(path.join(ROOT, "web/pages", name + ".js"), "utf8");
}

const overviewSrc = readPage("overview");
for (const bad of ["s.stocks", "s.daily_rows", "s.daily_dates", "s.next_pending_date", "business", "wl.included", "wl.enabled"]) {
  if (overviewSrc.indexOf(bad) >= 0) fail("overview.js 不应再引用已下线字段：" + bad);
}

const detailSrc = readPage("task_detail");
if (detailSrc.indexOf("dates_skipped") >= 0) fail("task_detail.js 不应再读 dates_skipped");

const exploreSrc = readPage("explore");
if (exploreSrc.indexOf("成交量(手)") >= 0) fail("explore.js 不应再硬编码「成交量(手)」");
if (exploreSrc.indexOf("港元") < 0 || exploreSrc.indexOf("美元") < 0) {
  fail("explore.js 应按市场映射单位（股/港元、股/美元）");
}

const datasourceSrc = readPage("datasource");
if (datasourceSrc.indexOf("requires_token") < 0) fail("datasource.js 应使用 requires_token 判定 Token 必填");
if (datasourceSrc.indexOf("supports_api_url") < 0) fail("datasource.js 应按 supports_api_url 判定是否渲染 API 地址字段");
if (datasourceSrc.indexOf("supports_rpm") < 0) fail("datasource.js 应按 supports_rpm 判定是否渲染源级限频字段");
if (datasourceSrc.indexOf("https://api.tushare.pro") >= 0) fail("datasource.js 不应写死 tushare API 地址作为通用 placeholder");

const qualitySrc = readPage("quality");
if (qualitySrc.indexOf("akshare.bars.range") < 0) fail("quality.js 一键补缺应按市场选 akshare.bars.range");

const whitelistSrc = readPage("whitelist");
if (whitelistSrc.indexOf("disabled=${market !== \"CN_A\"}") < 0) fail("whitelist.js 更新白名单按钮应在港美股禁用");

const fetchSrc = readPage("fetch");
if (fetchSrc.indexOf("props.onChange") < 0) fail("fetch.js FieldControl 应透传 value/onChange");
if (fetchSrc.indexOf("${currentExecutor.task_type_label || currentExecutor.task_type}") < 0) {
  fail("fetch.js 提交成功弹窗应显示任务类型中文名（与下拉一致），而不是类型代码");
}

// Task 10：页面接入与任务筛选
const indexSrc = fs.readFileSync(path.join(ROOT, "web/index.html"), "utf8");
if (indexSrc.indexOf('./pages/kline.js') < 0) fail("index.html 应引入 pages/kline.js");
if (indexSrc.indexOf('./pages/explore.js') > indexSrc.indexOf('./pages/kline.js')) {
  fail("index.html 应在 explore.js 之后引入 kline.js");
}
const appSrc = fs.readFileSync(path.join(ROOT, "web/app.js"), "utf8");
if (appSrc.indexOf('"data/kline": { page: "data_kline"') < 0) fail("app.js 应注册 data/kline 路由");
if (appSrc.indexOf('key: "data/kline"') < 0) fail("app.js 菜单应包含 K线分析入口");
const tasksSrc = readPage("tasks");
if (tasksSrc.indexOf('value: "derived.rebuild"') < 0) fail("tasks.js 任务类型筛选应包含 derived.rebuild");

// Task 11：自定义指标与 dry-run 必须走后端接口
const klineSrc = readPage("kline");
if (klineSrc.indexOf("/derived/indicators/dry-run") < 0) fail("kline.js 应调用 dry-run 校验表达式");
if (klineSrc.indexOf("def_id") < 0) fail("kline.js 自定义指标应通过 def_id 引用定义");
if (klineSrc.indexOf("/derived/profiles") < 0) fail("kline.js 应接入看盘模板接口");
// 图表容器条件渲染：echarts.init 的 effect 必须跟随容器挂载条件，不能用 [] 只跑一次
if (klineSrc.indexOf("[symbol, notBuilt]") < 0) {
  fail("kline.js 的 echarts 初始化 effect 依赖应包含 [symbol, notBuilt]，否则选中标的后 K 线区域空白");
}
// 指标实例隔离：单个指标报错时展示警告并保留图表，而不是清空整图
if (klineSrc.indexOf("indicator_errors") < 0) fail("kline.js 应展示 indicator_errors 警告而不是清空图表");
if (klineSrc.indexOf("快线周期应小于慢线周期") < 0) fail("指标抽屉应行内提示 MACD fast 需小于 slow");
if (klineSrc.indexOf("appliedProfilesRef") < 0) fail("kline.js 应在「市场+周期」组合首次进入时自动套用默认模板");
// tooltip 格式化与容器自适应
const kchart = Y.klineChart;
const kfixture = FIXTURES.find(function (pair) { return pair[0] === "/derived/kline"; })[1];
if (typeof kchart.formatVol !== "function" || typeof kchart.formatPct !== "function") {
  fail("Y.klineChart 应暴露 tooltip 数值格式化纯函数（formatVol / formatPct）");
}
if (kchart.formatVol(29000) !== "2.9万" || kchart.formatVol(123456789) !== "1.23亿" || kchart.formatVol(999) !== "999") {
  fail("formatVol 应做万/亿换算并去尾零，实际 " + kchart.formatVol(29000) + " / " + kchart.formatVol(123456789));
}
if (kchart.formatPct(1.5) !== "+1.50%" || kchart.formatPct(-0.4) !== "-0.40%" || kchart.formatPct(null) !== "-") {
  fail("formatPct 应带符号与百分号，空值为 -");
}
const tooltipText = kchart.tooltipHTML(
  [{ dataIndex: 0, axisValue: "2024-01-02", seriesName: "MA5", value: 1701.25, marker: "<m>" }],
  kfixture.items
);
if (tooltipText.indexOf("2024-01-02") < 0 || tooltipText.indexOf("开：") < 0 || tooltipText.indexOf("MA5") < 0) {
  fail("tooltipHTML 应包含日期、开高低收与指标行");
}
const tooltipOption = kchart.buildOption(kfixture.items, kfixture.indicator_series, kchart.defaultMain(), "VOL");
if (typeof tooltipOption.tooltip.formatter !== "function") fail("K线图 tooltip 应提供中文格式化 formatter");
if (klineSrc.indexOf("ResizeObserver") < 0) fail("K线图应监听容器尺寸变化（ResizeObserver）");
// 副图自定义指标：请求形状与渲染分支
const customSubReq = kchart.indicatorRequest(kchart.defaultMain(), "ind_abc123", kchart.defaultSubParams());
const subInst = customSubReq.find(function (i) { return i.id === "sub"; });
if (!subInst || subInst.kind !== "CUSTOM" || subInst.def_id !== "ind_abc123") {
  fail("副图选择自定义指标时请求应带 kind=CUSTOM 与 def_id");
}
const customOption = kchart.buildOption(
  kfixture.items, Object.assign({}, kfixture.indicator_series, { sub: [1.0, 2.0] }),
  kchart.defaultMain(), "ind_abc123", ["#f00", "#0f0", "#00f"], "#1677ff", "我的指标"
);
const customLine = customOption.series.find(function (s) { return s.name === "我的指标"; });
if (!customLine || customLine.data.length !== 2 || customLine.xAxisIndex !== 2) {
  fail("副图自定义指标应渲染在副图网格的单线");
}
if (klineSrc.indexOf("自定义副图") < 0) fail("工具栏应提供自定义副图选择入口");
if (klineSrc.indexOf("自定义指标管理") < 0) fail("指标抽屉应提供自定义指标管理列表");
if (klineSrc.indexOf("include_disabled") < 0) fail("kline.js 拉取指标定义应带 include_disabled 以覆盖停用项");
// 质量页：前收不连续检查类型可选、类型列显示中文
const qualityRuleSrc = readPage("quality");
if (qualityRuleSrc.indexOf("preclose_mismatch") < 0 || qualityRuleSrc.indexOf("前收不连续") < 0) {
  fail("质量页应提供「前收不连续」(preclose_mismatch) 检查类型");
}
if (qualityRuleSrc.indexOf('dataIndex: "check_type", width: 150 },') >= 0) {
  fail("质量页「类型」列应显示中文标签，而不是直接输出 check_type 代码");
}

// ---------------------------------------------------------------------
// ETF 接入契约：白名单页精选清单弹窗（直接渲染模板）、K 线页与浏览页价格精度
// ---------------------------------------------------------------------
const etfCatalogFixture = {
  market: "CN_A", meta_synced: true, watermark: "2026-12-24",
  categories: ["跨境指数", "红利", "A股宽基", "扩展·黄金", "扩展·行业主题", "扩展·债券商品"],
  items: [
    { symbol: "513100.SH", category: "跨境指数", theme: "纳斯达克100", name: "纳指ETF", state: "available",
      in_whitelist: false, bars: null, needs_backfill: false },
    { symbol: "510880.SH", category: "红利", theme: "上证红利", name: "红利ETF", state: "available",
      in_whitelist: true, bars: { first_date: "2007-01-18", last_date: "2026-12-18", rows: 4800 }, needs_backfill: true },
    { symbol: "510300.SH", category: "A股宽基", theme: "沪深300", name: "300ETF", state: "available",
      in_whitelist: true, bars: { first_date: "2012-05-28", last_date: "2026-12-24", rows: 3400 }, needs_backfill: false },
    { symbol: "159920.SZ", category: "跨境指数", theme: "恒生指数", name: null, state: "missing",
      hint: "元数据里没有这只基金：请先运行「元数据全量同步」", in_whitelist: false, bars: null, needs_backfill: false },
    { symbol: "515080.SH", category: "红利", theme: "中证红利", name: "某基金", state: "not_etf",
      hint: "元数据里它不是 ETF，无法导入", in_whitelist: false, bars: null, needs_backfill: false },
  ],
  counts: { total: 39, available: 3, in_whitelist: 2, backfilled: 2, needs_backfill: 1 },
};

function renderModal(props) {
  const before = rendered.length;
  Y.etfCatalogModal(props);
  return rendered.slice(before);
}
function buttonIn(list, text) {
  return list.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf(text) >= 0; });
}

if (!Y.etfCatalog || typeof Y.etfCatalogModal !== "function") {
  fail("whitelist.js 应暴露精选 ETF 弹窗组件与勾选/回填规则（Y.etfCatalogModal / Y.etfCatalog）");
} else {
  if (JSON.stringify(Y.etfCatalog.defaultSelection(etfCatalogFixture)) !== JSON.stringify(["513100.SH"])) {
    fail("精选 ETF 弹窗应默认勾选「可导入且未在白名单」的 ETF");
  }
  if (JSON.stringify(Y.etfCatalog.backfillTargets(etfCatalogFixture)) !== JSON.stringify(["510880.SH"])) {
    fail("回填历史应只针对「已入白名单，且没有行情或行情落后于水位」的 ETF");
  }

  const modal = renderModal({ catalog: etfCatalogFixture, selected: ["513100.SH"] });
  const catalogTable = modal.find(function (r) { return r.name === "antd.Table" && r.props.rowSelection; });
  if (!catalogTable || catalogTable.props.dataSource !== etfCatalogFixture.items) {
    fail("精选 ETF 弹窗应渲染清单表格");
  }
  if (catalogTable) {
    const disabledFor = catalogTable.props.rowSelection.getCheckboxProps;
    const disabled = {};
    etfCatalogFixture.items.forEach(function (row) { disabled[row.symbol] = disabledFor(row).disabled; });
    const expected = { "513100.SH": false, "510880.SH": true, "510300.SH": true, "159920.SZ": true, "515080.SH": true };
    if (JSON.stringify(disabled) !== JSON.stringify(expected)) {
      fail("已在白名单 / 未同步元数据 / 不是 ETF 的行不可勾选，实际 " + JSON.stringify(disabled));
    }
  }
  const importButton = buttonIn(modal, "导入所选（1）");
  const backfillButton = buttonIn(modal, "回填历史（1）");
  if (!importButton || importButton.props.disabled !== false) fail("弹窗应提供「导入所选」按钮并显示勾选数");
  if (!backfillButton || backfillButton.props.disabled !== false) fail("弹窗应提供「回填历史」按钮并显示待回填数");
  const fresh = Object.assign({}, etfCatalogFixture, {
    counts: { total: 39, available: 0, in_whitelist: 2, backfilled: 2, needs_backfill: 0 },
    items: etfCatalogFixture.items.map(function (row) { return Object.assign({}, row, { needs_backfill: false }); }),
  });
  const idleBackfill = buttonIn(renderModal({ catalog: fresh, selected: [] }), "回填历史（0）");
  if (!idleBackfill || idleBackfill.props.disabled !== true) fail("没有待回填的 ETF 时「回填历史」应禁用");

  // 表格列的 render 在桩环境不会自动执行：直接调用「状态」列，检查每种状态的标签文案
  if (catalogTable) {
    const stateColumn = catalogTable.props.columns.find(function (c) { return c.key === "state"; });
    const rowOf = {};
    etfCatalogFixture.items.forEach(function (row) { rowOf[row.symbol] = row; });
    function stateTag(symbol) {
      const mark = rendered.length;
      stateColumn.render(undefined, rowOf[symbol]);
      return rendered.slice(mark).find(function (r) { return r.name === "antd.Tag"; });
    }
    const expectedTags = {
      "513100.SH": "可导入",
      "510880.SH": "已入白名单 · 待回填历史",
      "510300.SH": "已入白名单 · 历史到 2026-12-24",
      "159920.SZ": "未同步元数据",
      "515080.SH": "不是 ETF",
    };
    Object.keys(expectedTags).forEach(function (symbol) {
      const tag = stateTag(symbol);
      if (!tag || childrenText(tag) !== expectedTags[symbol]) {
        fail("精选 ETF 状态标签错误：" + symbol + " 应为「" + expectedTags[symbol] + "」");
      }
    });
    if (!stateTag("159920.SZ") || String(stateTag("159920.SZ").props.title).indexOf("元数据全量同步") < 0) {
      fail("未同步元数据的 ETF 悬停应提示先运行元数据同步");
    }
  }

  const unsynced = renderModal({
    catalog: Object.assign({}, etfCatalogFixture, { meta_synced: false }), selected: [],
  });
  if (!unsynced.some(function (r) { return r.name === "antd.Alert" && r.props.message === "元数据里还没有 ETF 名单"; })) {
    fail("元数据未同步时应提示先运行「元数据全量同步」");
  }

  const withInvalid = renderModal({
    catalog: etfCatalogFixture,
    selected: [],
    result: { added: ["513100.SH"], existed: [], invalid: [{ symbol: "159920.SZ", error: "不在元数据中" }] },
  });
  const invalidAlert = withInvalid.find(function (r) { return r.name === "antd.Alert" && r.props.type === "warning"; });
  if (!invalidAlert || String(invalidAlert.props.description).indexOf("159920.SZ：不在元数据中") < 0) {
    fail("无法导入的 ETF 应在结果里逐只列出原因，不得静默跳过");
  }
}

if (!buttonWith("精选ETF")) fail("白名单页应提供「精选ETF」入口");
if (!rendered.some(function (r) {
  return r.name === "antd.Table" && Array.isArray(r.props.columns) &&
    r.props.columns.some(function (c) { return c.dataIndex === "asset_type" && c.title === "类型"; }) &&
    r.props.columns.some(function (c) { return c.dataIndex === "rule_key"; });
})) {
  fail("白名单明细应增加「类型」列（ETF 无市值，需要解释市值为空）");
}
for (const needle of ["/whitelist/etf-catalog/import", 'task_type: "bars.range"', 'executor: "tushare.bars.range"']) {
  if (whitelistSrc.indexOf(needle) < 0) fail("whitelist.js 精选 ETF 应包含：" + needle);
}

// 价格精度：ETF 显示 3 位小数（1.234 / +0.012），股票仍 2 位；位数来自接口响应的 price_digits
const etfBars = [
  { bar_date: "2026-12-24", open: 1.234, high: 1.251, low: 1.23, close: 1.246, pre_close: 1.234,
    change: 0.012, pct_chg: 0.97, vol: 12300, amount: 15200 },
];
const etfParams = [{ dataIndex: 0, axisValue: "2026-12-24", seriesName: "MA5", value: 1.24, marker: "<m>" }];
if (Y.klineChart) {
  const chart = Y.klineChart;
  if (typeof chart.priceDigitsOf !== "function") fail("Y.klineChart 应暴露 priceDigitsOf（接口精度 → tooltip 位数）");
  const etfTooltip = chart.tooltipHTML(etfParams, etfBars, 3);
  if (etfTooltip.indexOf("开：1.234") < 0 || etfTooltip.indexOf("收：1.246") < 0 || etfTooltip.indexOf("+0.012") < 0) {
    fail("ETF 的 tooltip 应显示 3 位小数的价格与涨跌，实际 " + etfTooltip);
  }
  const stockTooltip = chart.tooltipHTML(etfParams, etfBars);
  if (stockTooltip.indexOf("开：1.23") < 0 || stockTooltip.indexOf("+0.01") < 0) {
    fail("股票的 tooltip 仍应显示 2 位小数，实际 " + stockTooltip);
  }
  const etfOption = chart.buildOption(etfBars, {}, [], "VOL", null, null, null, 3);
  if (String(etfOption.tooltip.formatter([{ dataIndex: 0, axisValue: "2026-12-24" }])).indexOf("收：1.246") < 0) {
    fail("K线图 tooltip formatter 应按传入的价格精度格式化");
  }
  if (klineSrc.indexOf("priceDigitsOf(kline)") < 0) fail("K线页应把接口响应的 price_digits 传给图表 tooltip");
}
if (typeof Y.fmt.priceDigits !== "function" || Y.fmt.priceDigits({ price_digits: 3 }) !== 3 ||
    Y.fmt.priceDigits({}) !== 2 || Y.fmt.priceDigits(null) !== 2) {
  fail("Y.fmt.priceDigits 应从接口响应读取价格精度（缺省 2 位）");
}
if (exploreSrc.indexOf("Y.fmt.priceDigits(data)") < 0) fail("explore.js 应按接口给的 price_digits 显示价格与涨跌");
if (Y.fmt.instrumentLabel({ market: "CN_A", symbol: "513100.SH", name: "纳指ETF", asset_type: "ETF" }) !==
    "CN_A 513100.SH 纳指ETF（ETF）") {
  fail("标的下拉项应对 ETF 追加类型标记");
}
if (Y.fmt.instrumentLabel({ market: "CN_A", symbol: "600519.SH", name: "贵州茅台", asset_type: "STOCK" }) !==
    "CN_A 600519.SH 贵州茅台") {
  fail("股票的标的下拉项不应追加类型标记");
}

// ---------------------------------------------------------------------
// 选股策略契约：路由与菜单、漏斗口径与图表、运行筛选表单、候选池下钻、任务详情结果
// ---------------------------------------------------------------------
function renderSlice(fn) {
  const mark = rendered.length;
  const tree = fn();
  return { tree: tree, items: rendered.slice(mark) };
}

// 一次性替换接口桩：override(pathname) 返回数据（或抛错模拟失败），undefined = 用原 fixture。
// Y.useApi 桩对字符串 loader 不经过 Y.api，所以两者都要包一层；calls 记录请求过的路径。
function renderWith(override, fn) {
  const originalUse = Y.useApi;
  const originalApi = Y.api;
  const calls = [];
  Y.api = function (pathname) {
    const text = String(pathname);
    calls.push(text);
    const data = override(text);
    return data === undefined ? originalApi(text) : data;
  };
  Y.useApi = function (loader) {
    let data = null;
    let error = null;
    try {
      if (typeof loader === "string") {
        calls.push(loader);
        data = override(loader);
        if (data === undefined) data = lookupFixture(loader);
      } else {
        data = loader(); // 页面自己的 loader：内部走上面带 override 的 Y.api
      }
    } catch (exc) {
      error = exc && exc.message ? exc.message : String(exc);
    }
    return { data: data, loading: false, error: error, reload: function () {} };
  };
  try {
    const view = renderSlice(fn);
    view.calls = calls;
    return view;
  } finally {
    Y.api = originalApi;
    Y.useApi = originalUse;
  }
}

// 嵌套组件在桩环境不会自动执行：按函数名从元素树里找出来，直接调用
function componentIn(tree, name) {
  return findElements(tree, function (n) { return typeof n.type === "function" && n.type.name === name; })[0];
}
function statIn(items, title) {
  const hit = items.find(function (r) { return r.name === "antd.Statistic" && r.props.title === title; });
  return hit ? hit.props.value : undefined;
}

const S = Y.strategyUi;
const C = Y.strategyChart;
if (!S || !C) {
  fail("components/strategy.js 应暴露 Y.strategyUi / Y.strategyChart");
} else {
  ["sc_overview", "sc_run", "sc_pool", "sc_hits", "sc_review"].forEach(function (key) {
    if (!Y.pages[key]) fail("策略页面未注册：Y.pages." + key);
  });
  const rulesFixture = FIXTURES.find(function (pair) { return pair[0] === "/strategy/rules"; })[1];
  const summaryFixture = FIXTURES.find(function (pair) { return pair[0] === "/strategy/summary"; })[1];
  const byId = {};
  rulesFixture.items.forEach(function (rule) { byId[rule.rule_id] = rule; });

  // --- 漏斗口径 ---
  const funnelRows = S.funnelRows(STRATEGY_FUNNEL);
  const shape = funnelRows.map(function (row) { return [row.layer, row.n, row.removed]; });
  if (JSON.stringify(shape) !== JSON.stringify([
    ["L0", 5586, 0], ["L1", 5389, 197], ["L2", 4291, 1098], ["L3", 705, 3586], ["L4", 475, 230],
  ])) {
    fail("funnelRows 应给出各层存活与本层剔除数，实际 " + JSON.stringify(shape));
  }
  if (S.fmtPct(funnelRows[4].keptPct) !== "67.4%" || S.fmtPct(funnelRows[4].sharePct) !== "8.5%" || S.fmtPct(null) !== "-") {
    fail("留存率 / 占全集的百分比口径错误：" + S.fmtPct(funnelRows[4].keptPct) + " / " + S.fmtPct(funnelRows[4].sharePct));
  }
  if (S.funnelRows([]).length !== 5 || S.funnelRows(undefined)[4].n !== 0 || S.layerCount(STRATEGY_FUNNEL, "L3") !== 705) {
    fail("漏斗为空或缺层时应按 0 计且不抛错");
  }

  // --- 命中计数键 "scope/outcome/状态" ---
  const counts = summaryFixture.hit_counts;
  if (S.hitTotal(counts, "universe", "REVIEW") !== 4275 || S.hitOpen(counts, "universe", "REVIEW") !== 4275 ||
      S.hitTotal(Object.assign({}, counts, { "universe/REVIEW/resolved": 5 }), "universe", "REVIEW") !== 4280 ||
      S.hitTotal(counts, "portfolio", "VETO") !== 0) {
    fail("hitTotal / hitOpen 应按 scope+outcome 汇总未处理与已复核");
  }
  if (S.wanToYi(2000000) !== "200" || S.wanToYi(500000) !== "50" || S.wanToYi(1234567) !== "123.46") {
    fail("wanToYi 应把万元换算成亿元展示");
  }

  // --- 待复核原因解析：detail 内部的「：」必须保留 ---
  const reasons = S.parseReasons("R-QUA-01：字段缺失：deduct_np_5y_min；R-GOV-01：字段缺失：audit_opinion");
  if (JSON.stringify(reasons) !== JSON.stringify([
    { rule_id: "R-QUA-01", detail: "字段缺失：deduct_np_5y_min" },
    { rule_id: "R-GOV-01", detail: "字段缺失：audit_opinion" },
  ]) || S.parseReasons("").length !== 0) {
    fail("parseReasons 应按「；」拆分并保留规则号与完整原因，实际 " + JSON.stringify(reasons));
  }

  // --- 规则可读判定式 ---
  const texts = {
    "R-ST-01": "is_st == 1",
    "R-LAW-01": "event_type 属于 [立案调查 / 行政处罚]",
    "R-DIV-01": "fcf_div_cover < 1.5",
    "R-SIZE-01": "total_mv < 2,000,000", // 阈值带千分位，与命中 detail 同一种写法
  };
  Object.keys(texts).forEach(function (id) {
    if (S.ruleText(byId[id]) !== texts[id]) fail("ruleText(" + id + ") 应为「" + texts[id] + "」，实际 " + S.ruleText(byId[id]));
  });
  if (S.ruleText({ metric_key: "roe_5y_mean", op: "MISSING" }) !== "roe_5y_mean 字段缺失") fail("ruleText 应支持缺失类规则");
  const options = S.ruleVersionOptions(rulesFixture);
  if (options.length !== 1 || options[0].value !== 1 || options[0].label !== "v1（5 条规则，生效 2026-12-28）") {
    fail("规则版本下拉应给出当前版本、规则条数与生效日，实际 " + JSON.stringify(options));
  }
  const unseeded = S.ruleVersionOptions({ version: 1, versions: [], items: rulesFixture.items });
  if (unseeded.length !== 1 || unseeded[0].value !== 1) fail("规则表尚未写入时也应能选到代码里的版本");

  // --- 运行筛选请求体 ---
  const payload = S.buildRunPayload({ as_of_date: fakeDayjs(), rule_version: 1, symbols: [" 600519.SH", "", "000001.SZ"] });
  if (JSON.stringify(payload) !== JSON.stringify({
    market: "CN_A", as_of_date: "2025-01-01", rule_version: 1, symbols: ["600519.SH", "000001.SZ"],
  })) {
    fail("buildRunPayload 应输出后端 /strategy/run 的请求体（日期 YYYY-MM-DD、去空白标的），实际 " + JSON.stringify(payload));
  }
  if (JSON.stringify(S.buildRunPayload({ as_of_date: null, rule_version: undefined, symbols: [] })) !== '{"market":"CN_A"}') {
    fail("空表单只应提交 market，其余由后端取默认值");
  }

  // --- 导出地址与被剔除明细过滤 ---
  if (S.exportUrl("run1", "L4") !== "/api/strategy/pool/export?run_id=run1&layer=L4" ||
      S.exportUrl(null, "L1") !== "/api/strategy/pool/export?layer=L1") {
    fail("exportUrl 应指向当前运行与当前层的 CSV 导出");
  }
  const excludedItems = FIXTURES.find(function (pair) { return pair[0] === "/strategy/pool/excluded"; })[1].items;
  if (S.filterExcluded(excludedItems, "平安").length !== 1 || S.filterExcluded(excludedItems, "301999").length !== 1 ||
      S.filterExcluded(excludedItems, "  ").length !== 2 || S.filterExcluded(null, "x").length !== 0) {
    fail("filterExcluded 应按代码 / 名称做不区分大小写的本地过滤");
  }

  // --- 漏斗图：单序列横向条形，有序色阶，无数值大小上色、无图例、无双轴 ---
  if (JSON.stringify(C.RAMP) !== JSON.stringify(["#84b9f3", "#519ced", "#257de0", "#1b64be", "#0f4a96"])) {
    fail("漏斗色阶应为已验证的单色相有序色阶（蓝 250/350/450/550/650）");
  }
  const option = C.buildOption(STRATEGY_FUNNEL);
  const bars = option.series && option.series[0];
  if (option.series.length !== 1 || !bars || bars.type !== "bar") fail("漏斗图应是单序列横向条形图");
  if (option.legend || Array.isArray(option.xAxis) || Array.isArray(option.yAxis)) fail("漏斗图不设图例，且只有一对坐标轴");
  if (JSON.stringify(option.yAxis.data) !== JSON.stringify(["L0 全集", "L1 硬排雷", "L2 规模流动性", "L3 质地分红", "L4 估值排序"]) ||
      option.yAxis.inverse !== true) {
    fail("漏斗图纵轴应按 L0→L4 排列且 L0 在最上");
  }
  if (bars && (JSON.stringify(bars.data.map(function (d) { return d.value; })) !== JSON.stringify([5586, 5389, 4291, 705, 475]) ||
               JSON.stringify(bars.data.map(function (d) { return d.itemStyle.color; })) !== JSON.stringify(C.RAMP))) {
    fail("漏斗条形的数值应取各层存活数，颜色按阶段取色阶（不随数值变化）");
  }
  if (bars && (bars.barMaxWidth > 24 || JSON.stringify(bars.itemStyle.borderRadius) !== "[0,4,4,0]")) {
    fail("漏斗条形应是 ≤24px 的细条，条端 4px 圆角、基线端直角");
  }
  if (option.animation !== false || option.xAxis.splitLine.lineStyle.type !== "solid") fail("漏斗图应关闭动画，网格线用实线细线");
  if (bars && (bars.label.show !== true || bars.label.position !== "right" || bars.label.formatter({ value: 4291 }) !== "4,291")) {
    fail("漏斗条端应直接标注存活数（千分位）");
  }
  // 命中区域大于图形本身：整行可悬停（最终池的条很短，只靠条形本身难以对准）
  if (option.tooltip.trigger !== "axis" || !option.tooltip.axisPointer || option.tooltip.axisPointer.type !== "shadow") {
    fail("漏斗图悬停目标应是整行（trigger: axis + shadow 指示器），实际 trigger=" + option.tooltip.trigger);
  }
  if (typeof option.tooltip.formatter !== "function") fail("漏斗图应提供悬停提示");
  const tip = option.tooltip.formatter([{ dataIndex: 2 }]);
  if (String(tip).indexOf("存活 4,291 只") < 0 || String(tip).indexOf("留存 79.6%") < 0 || String(tip).indexOf("1,098") < 0) {
    fail("漏斗悬停提示应给出存活数、留存率与本层剔除数，实际 " + tip);
  }
  const plain = JSON.stringify(option, function (key, value) { return typeof value === "function" ? "" : value; });
  if (plain.indexOf("#f5222d") >= 0 || plain.indexOf("#52c41a") >= 0) fail("策略图表不得使用涨跌色");
  if (!option.aria || String(option.aria.label.description).indexOf("L1 硬排雷 5,389 只") < 0) {
    fail("漏斗图应带读屏描述（逐层数字）");
  }

  // --- 图表组件生命周期：echarts 只在挂载后初始化，数据到了 setOption，卸载时 dispose ---
  (function () {
    const effects = [];
    const original = React.useEffect;
    React.useEffect = function (fn) { effects.push(fn); };
    let tree;
    try {
      tree = C.FunnelChart({ funnel: STRATEGY_FUNNEL });
    } finally {
      React.useEffect = original;
    }
    const box = findElements(tree, function (n) { return n.props && n.props.className === "chart-box"; })[0];
    if (!box) { fail("漏斗图组件应渲染常驻容器"); return; }
    const calls = [];
    const node = {};
    const instance = {
      setOption: function (opt, notMerge) { calls.push(["setOption", opt.series[0].data.length, notMerge]); },
      resize: function () { calls.push(["resize"]); },
      dispose: function () { calls.push(["dispose"]); },
    };
    const previous = sandbox.echarts;
    // echarts 脚本未加载时：挂载不抛错、不创建实例（页面其余部分照常可用）
    box.props.ref.current = node;
    try {
      const noEcharts = effects.map(function (fn) { return fn(); });
      noEcharts.forEach(function (fn) { if (fn) fn(); });
      if (calls.length) fail("没有 echarts 时不应创建图表实例");
    } catch (error) {
      fail("没有 echarts 时挂载不应抛错：" + (error && error.message));
    }
    sandbox.echarts = { init: function (target) { calls.push(["init", target === node]); return instance; } };
    try {
      box.props.ref.current = node; // React 在执行 effect 前把 DOM 节点写进 ref
      const cleanups = effects.map(function (fn) { return fn(); });
      cleanups.forEach(function (fn) { if (fn) fn(); });
    } finally {
      sandbox.echarts = previous;
      box.props.ref.current = null;
    }
    if (JSON.stringify(calls) !== JSON.stringify([["init", true], ["setOption", 5, true], ["dispose"]])) {
      fail("漏斗图生命周期应为 init → setOption(5 层) → dispose，实际 " + JSON.stringify(calls));
    }
  })();

  // --- 概览页 ---
  const overview = renderWith(function () { return undefined; }, function () { return Y.pages.sc_overview(); });
  if (statIn(overview.items, "最终池（L4）") !== "475") fail("策略概览「最终池」应读 summary.pool_size，实际 " + statIn(overview.items, "最终池（L4）"));
  if (statIn(overview.items, "待复核命中") !== "4,275") fail("策略概览「待复核命中」应读 summary.unresolved_hits");
  if (statIn(overview.items, "旁路指标") !== "0") fail("策略概览应展示旁路指标行数");
  if (!overview.items.some(function (r) {
    return r.name === "antd.Alert" && r.props.message === "告警模式：人工运行级" && String(r.props.description).indexOf("人工运行级") === 0;
  })) {
    fail("策略概览应说明告警模式，文案取后端 summary.alert_mode");
  }
  if (!overview.items.some(function (r) {
    return r.name === "antd.Alert" && r.props.message === "18 只大盘股没有日 K，筛选时无法判定流动性";
  })) {
    fail("白名单对照卡应读 diagnostics.large_cap_without_bars");
  }
  const largeCap = overview.items.find(function (r) { return r.name === "antd.Descriptions.Item" && r.props.label === "总市值 ≥ 200 亿"; });
  if (!largeCap || childrenText(largeCap).indexOf("823") < 0) fail("白名单对照卡应展示市值达标总数");
  const reviewItem = overview.items.find(function (r) { return r.name === "antd.Descriptions.Item" && r.props.label === "候选池 · 待复核"; });
  if (!reviewItem || childrenText(reviewItem).indexOf("4,275") < 0 || childrenText(reviewItem).indexOf("未处理 4,275") < 0) {
    fail("命中概况应给出待复核总数与未处理数");
  }
  const vetoItem = overview.items.find(function (r) { return r.name === "antd.Descriptions.Item" && r.props.label === "候选池 · 否决命中"; });
  if (!vetoItem || childrenText(vetoItem).indexOf("8,688") < 0) fail("命中概况应给出否决命中条数");
  const lastRunItem = overview.items.find(function (r) { return r.name === "antd.Descriptions.Item" && r.props.label === "最近运行"; });
  if (!lastRunItem || childrenText(lastRunItem).indexOf("2026-12-29 10:00:00") < 0) fail("命中概况应显示最近一次成功运行的时间");
  if (statIn(overview.items, "规则版本") !== "v1") fail("策略概览应显示当前规则版本");
  const holdingsCard = overview.items.find(function (r) { return r.name === "antd.Statistic" && r.props.title === "持仓 / 人工决策"; });
  if (!holdingsCard || holdingsCard.props.value !== "0 只 / 7 条") {
    fail("概览应把持仓与人工决策的数量合在一张卡里显示：" + JSON.stringify(holdingsCard && holdingsCard.props.value));
  }
  if (overview.items.filter(function (r) { return r.name === "antd.Statistic"; }).length !== 6) fail("概览统计卡应为 6 张（一行放得下）");
  if (!componentIn(overview.tree, "FunnelChart")) fail("策略概览应渲染漏斗图组件");
  const twinNode = componentIn(overview.tree, "FunnelTable");
  if (!twinNode) {
    fail("策略概览应渲染漏斗的表格孪生");
  } else {
    const table = renderSlice(function () { return twinNode.type(twinNode.props); }).items.find(function (r) { return r.name === "antd.Table"; });
    if (!table || !table.props.dataSource || table.props.dataSource.length !== 5 || table.props.pagination !== false) {
      fail("漏斗表格孪生应逐层列出全部 5 行");
    } else {
      const indexes = table.props.columns.map(function (c) { return c.dataIndex; });
      ["n", "removed", "sharePct"].forEach(function (key) {
        if (indexes.indexOf(key) < 0) fail("漏斗表格孪生缺列：" + key);
      });
      const removed = table.props.columns.find(function (c) { return c.dataIndex === "removed"; });
      const rows = table.props.dataSource;
      if (removed.render(rows[0].removed, rows[0]) !== "-" || removed.render(rows[1].removed, rows[1]) !== "197") {
        fail("「本层剔除」：L0 应为 -，L1 应为 197");
      }
    }
  }
  // 还没运行过：给出入口，不渲染空漏斗
  const emptySummary = Object.assign({}, summaryFixture, {
    latest_run_id: null, as_of_date: null, rule_version: null, last_success_at: null, funnel: [], pool_size: 0,
    runs: 0, rules: 0, hit_counts: {}, unresolved_hits: 0,
  });
  const emptyView = renderWith(function (p) { return p === "/strategy/summary" ? emptySummary : undefined; }, function () {
    return Y.pages.sc_overview();
  });
  if (!emptyView.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "还没有完成过选股筛选"; })) {
    fail("没有运行记录时概览应提示先运行筛选");
  }
  if (componentIn(emptyView.tree, "FunnelChart")) fail("没有运行记录时不应渲染漏斗图");
  if (!emptyView.items.some(function (r) { return r.name === "antd.Button" && r.props.type === "primary" && childrenText(r).indexOf("运行筛选") >= 0; })) {
    fail("没有运行记录时概览应提供「运行筛选」入口");
  }

  // --- 运行筛选页 ---
  const runView = renderSlice(function () { return Y.pages.sc_run(); });
  const fieldNames = runView.items.filter(function (r) { return r.name === "antd.Form.Item"; }).map(function (r) { return r.props.name; });
  if (JSON.stringify(fieldNames) !== JSON.stringify(["as_of_date", "rule_version", "symbols"])) {
    fail("运行筛选表单应为 筛选日 / 规则版本 / 调试标的 三项，实际 " + JSON.stringify(fieldNames));
  }
  const picker = runView.items.find(function (r) { return r.name === "antd.DatePicker"; });
  if (!picker || typeof picker.props.disabledDate !== "function") {
    fail("筛选日应限制在可选范围内（disabledDate）");
  } else {
    const disabledOn = function (text) { return picker.props.disabledDate({ format: function () { return text; } }); };
    // 默认筛选日 2026-12-29，市值快照日 2026-12-25
    if (disabledOn("2026-12-30") !== true || disabledOn("2026-12-24") !== true || disabledOn("2026-12-26") !== false) {
      fail("筛选日应只允许 [市值快照日, 最近已收盘交易日]");
    }
  }
  if (!runView.items.some(function (r) {
    return r.name === "antd.Select" && Array.isArray(r.props.options) && r.props.options.length &&
      String(r.props.options[0].label).indexOf("v1（5 条规则，生效 2026-12-28）") === 0;
  })) {
    fail("规则版本下拉应使用 ruleVersionOptions 的结果");
  }
  if (!runView.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("提交筛选任务") >= 0; })) {
    fail("运行筛选页应提供「提交筛选任务」按钮");
  }
  const history = runView.items.find(function (r) {
    return r.name === "antd.Table" && Array.isArray(r.props.dataSource) && r.props.dataSource.length && r.props.dataSource[0].run_id === STRATEGY_RUN;
  });
  if (!history) {
    fail("运行筛选页应有历史运行表");
  } else {
    const indexes = history.props.columns.map(function (c) { return c.dataIndex; });
    ["as_of_date", "rule_version", "created_at"].forEach(function (key) {
      if (indexes.indexOf(key) < 0) fail("历史运行表缺列：" + key);
    });
    const first = history.props.dataSource[0];
    const l1 = history.props.columns.find(function (c) { return c.key === "n-L1"; });
    const pool = history.props.columns.find(function (c) { return c.key === "pool"; });
    if (!l1 || l1.render(undefined, first) !== "5,389") fail("历史运行表应显示各层存活数");
    if (!pool || childrenText(pool.render(undefined, first)).indexOf("475") < 0) fail("历史运行表应显示最终池规模");
    const actions = history.props.columns.find(function (c) { return c.key === "actions"; });
    const actionButton = actions && actions.render(undefined, first);
    if (!actionButton || !findElements(actionButton, function (n) { return n.type && n.type[SMOKE_MARKER] === "antd.Button"; }).length) {
      fail("历史运行表每行应有进入候选池的操作");
    }
  }
  const ruleTable = runView.items.find(function (r) { return r.name === "antd.Table" && r.props.dataSource === rulesFixture.items; });
  if (!ruleTable) {
    fail("运行筛选页应有规则清单表");
  } else {
    const severity = ruleTable.props.columns.find(function (c) { return c.dataIndex === "severity"; });
    const missing = ruleTable.props.columns.find(function (c) { return c.dataIndex === "on_missing"; });
    const text = ruleTable.props.columns.find(function (c) { return c.key === "rule"; });
    const layer = ruleTable.props.columns.find(function (c) { return c.key === "layer"; });
    const tagOf = function (value, row) {
      const mark = rendered.length;
      severity.render(value, row);
      return rendered.slice(mark).find(function (r) { return r.name === "antd.Tag"; });
    };
    const veto = tagOf("VETO", byId["R-ST-01"]);
    const score = tagOf("SCORE", byId["S-VAL-01"]);
    if (!veto || veto.props.color !== "error" || childrenText(veto) !== "否决") fail("规则清单：否决规则应显示「否决」");
    if (!score || childrenText(score) !== "加分 +1") fail("规则清单：评分规则应显示加分值");
    if (missing.render("SKIP", byId["R-LAW-01"]) !== "跳过" || missing.render("REVIEW", byId["R-DIV-01"]) !== "转人工" ||
        missing.render("VETO", { op: "MISSING", on_missing: "VETO" }) !== "-") {
      fail("规则清单：应按中文展示「取不到值时」的处置");
    }
    const ruleCell = deepText(text.render(undefined, byId["R-ST-01"]));
    if (ruleCell.indexOf("is_st == 1") < 0 || ruleCell.indexOf("ST 标记") < 0) {
      fail("规则清单：应显示指标中文名与可读判定式，实际 " + JSON.stringify(ruleCell));
    }
    if (layer.render(undefined, byId["R-ST-01"]) !== "L1 硬排雷") fail("规则清单：层列应显示层名");
  }

  // --- 候选池页 ---
  const poolView = renderSlice(function () { return Y.pages.sc_pool({}); });
  const header = findElements(poolView.tree, function (n) { return n.type === Y.PageHeader; })[0];
  if (!header || String(header.props.subtitle).indexOf("筛选日 2026-12-29") !== 0 || String(header.props.subtitle).indexOf("规则 v1") < 0) {
    fail("候选池页副标题应显示筛选日、规则版本与运行号");
  }
  const survivors = poolView.items.find(function (r) {
    return r.name === "antd.Table" && Array.isArray(r.props.dataSource) && r.props.dataSource.length && r.props.dataSource[0].symbol === "600519.SH";
  });
  if (!survivors) {
    fail("候选池页应有当前层存活标的表");
  } else {
    const indexes = survivors.props.columns.map(function (c) { return c.dataIndex; });
    if (JSON.stringify(indexes) !== JSON.stringify(["symbol", "name", "score", "reason", "in_whitelist"])) {
      fail("候选池表列应为 代码/名称/得分/待复核原因/在白名单，实际 " + indexes.join(","));
    }
    if (!survivors.props.pagination || survivors.props.pagination.total !== 475 || survivors.props.pagination.pageSize !== 50) {
      fail("候选池表应按服务端分页（总数取 total）");
    }
    const reason = survivors.props.columns.find(function (c) { return c.dataIndex === "reason"; });
    const tagsOf = function (row) {
      const mark = rendered.length;
      reason.render(undefined, row);
      return rendered.slice(mark).filter(function (r) { return r.name === "antd.Tag"; }).map(childrenText);
    };
    if (JSON.stringify(tagsOf({ reason: "" })) !== "[]") fail("没有待复核原因的行不应渲染原因标签");
    if (JSON.stringify(tagsOf({ reason: "R-QUA-01：字段缺失：deduct_np_5y_min；R-GOV-01：字段缺失：audit_opinion" })) !==
        JSON.stringify(["R-QUA-01", "R-GOV-01"])) {
      fail("待复核原因应以规则号标签展示");
    }
    const nine = [];
    for (let i = 1; i <= 9; i++) nine.push("R-" + i + "：字段缺失：m" + i);
    if (JSON.stringify(tagsOf({ reason: nine.join("；") })) !== JSON.stringify(["R-1", "R-2", "R-3", "+6"])) {
      fail("待复核原因超过 3 条时应折叠为「+N」");
    }
    const whitelist = survivors.props.columns.find(function (c) { return c.dataIndex === "in_whitelist"; });
    if (whitelist.render(1, {}) !== "是" || whitelist.render(0, {}) !== "否") fail("「在白名单」列应显示 是/否");
    const expandable = survivors.props.expandable;
    if (!expandable || expandable.rowExpandable({ reason: "x" }) !== true || expandable.rowExpandable({ reason: "" }) !== false) {
      fail("有待复核原因的行应可展开看完整文案");
    }
    const detail = findElements(expandable.expandedRowRender({ reason: "R-QUA-01：字段缺失：deduct_np_5y_min" }), function (n) { return n.type === "li"; });
    if (detail.length !== 1) fail("展开行应逐条列出待复核原因");
  }
  const drilldown = poolView.items.find(function (r) { return r.name === "antd.Table" && typeof r.props.rowClassName === "function"; });
  if (!drilldown) {
    fail("候选池页应有可下钻的漏斗表");
  } else {
    const rows = drilldown.props.dataSource;
    if (drilldown.props.rowClassName(rows[4]).indexOf("row-active") < 0 || drilldown.props.rowClassName(rows[1]) !== "row-clickable") {
      fail("漏斗表应高亮当前层（默认 L4 最终池）");
    }
    const actions = drilldown.props.columns.find(function (c) { return c.key === "actions"; });
    const buttonsOf = function (row) {
      const mark = rendered.length;
      actions.render(undefined, row);
      return rendered.slice(mark).filter(function (r) { return r.name === "antd.Button"; }).map(childrenText).map(function (text) {
        return text.trim();
      });
    };
    // htm 先求值 ${} 里的嵌套模板再建外层元素，记录顺序不等于界面顺序：按集合比较
    const sameButtons = function (actual, expected) {
      return JSON.stringify(actual.slice().sort()) === JSON.stringify(expected.slice().sort());
    };
    if (!sameButtons(buttonsOf(rows[0]), ["查看存活"])) fail("L0 是全集，不应有「剔除明细」");
    if (!sameButtons(buttonsOf(rows[1]), ["查看存活", "剔除明细"])) {
      fail("L1–L4 应提供「剔除明细」入口，实际 " + JSON.stringify(buttonsOf(rows[1])));
    }
    // 某层一只都没剔除时，没有明细可看
    const flat = S.funnelRows([{ layer: "L0", n: 10 }, { layer: "L1", n: 10 }, { layer: "L2", n: 10 }, { layer: "L3", n: 10 }, { layer: "L4", n: 10 }]);
    if (!sameButtons(buttonsOf(flat[3]), ["查看存活"])) fail("本层没有剔除任何标的时不应给出「剔除明细」");
  }
  const exportButton = poolView.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("导出当前层 CSV") >= 0; });
  if (!exportButton || exportButton.props.disabled !== false) fail("候选池页应提供当前层的 CSV 导出");
  const runPicker = poolView.items.find(function (r) { return r.name === "antd.Select" && Array.isArray(r.props.options); });
  if (!runPicker || runPicker.props.options.length !== 2 || runPicker.props.value !== STRATEGY_RUN) fail("候选池页应可切换历史运行，默认最近一次");
  // 路由带运行号：#/sc/pool/<run_id> → 请求该运行
  const routed = renderWith(function () { return undefined; }, function () { return Y.pages.sc_pool({ params: { run_id: "run20261228b0000002" } }); });
  if (!routed.calls.some(function (p) { return p.indexOf("/strategy/pool?run_id=run20261228b0000002&layer=L4") === 0; })) {
    fail("带运行号进入候选池应请求该运行的快照，实际 " + JSON.stringify(routed.calls));
  }
  // 加载失败：给出原因，但保留切换运行与去运行的入口
  const broken = renderWith(function (p) {
    if (p.indexOf("/strategy/pool?") === 0) throw new Error("还没有完成过选股筛选：请先运行一次「选股策略筛选」");
    return undefined;
  }, function () { return Y.pages.sc_pool({}); });
  if (!broken.items.some(function (r) {
    return r.name === "antd.Alert" && r.props.message === "加载候选池失败" && String(r.props.description).indexOf("还没有完成过选股筛选") === 0;
  })) {
    fail("候选池加载失败应展示后端原因");
  }
  if (!broken.items.some(function (r) { return r.name === "antd.Select"; }) ||
      !broken.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("去运行筛选") >= 0; })) {
    fail("候选池加载失败时仍应保留运行切换与「去运行筛选」入口");
  }
  // 被剔除明细（抽屉内容）
  const excludedView = renderWith(function () { return undefined; }, function () {
    return S.poolComponents.ExcludedList({ runId: STRATEGY_RUN, layer: "L1" });
  });
  if (!excludedView.calls.some(function (p) { return p === "/strategy/pool/excluded?run_id=" + STRATEGY_RUN + "&layer=L1"; })) {
    fail("被剔除明细应按运行与层请求 /strategy/pool/excluded，实际 " + JSON.stringify(excludedView.calls));
  }
  if (!excludedView.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "共 2 只被 L1 硬排雷 剔除"; })) {
    fail("被剔除明细应说明该层共剔除多少只");
  }
  const excludedTable = excludedView.items.find(function (r) { return r.name === "antd.Table"; });
  if (!excludedTable || excludedTable.props.dataSource.length !== 2) {
    fail("被剔除明细应渲染标的表");
  } else {
    const reasonColumn = excludedTable.props.columns.find(function (c) { return c.dataIndex === "reasons"; });
    const firstExcluded = excludedTable.props.dataSource[0];
    const detailNode = componentIn(reasonColumn.render(firstExcluded.reasons, firstExcluded), "ReasonDetail");
    const lines = detailNode ? findElements(detailNode.type(detailNode.props), function (n) { return n.type === "li"; }) : [];
    if (lines.length !== 2) fail("被剔除明细应逐条列出同一标的命中的多条规则，实际 " + lines.length + " 条");
  }

  // --- 任务详情：选股筛选任务显示漏斗结果并可跳转候选池 ---
  const taskFixture = FIXTURES.find(function (pair) { return pair[0] === "/tasks/"; })[1];
  const screenResult = {
    run_id: STRATEGY_RUN, market: "CN_A", as_of_date: "2026-12-29", rule_version: 1, persisted: true,
    funnel: STRATEGY_FUNNEL, pool_size: 475, veto_count: 8688, veto_symbols: 5111, review_count: 4275, review_symbols: 475,
    portfolio_alerts: 0, metric_as_of: "2026-12-25", bar_as_of: "2026-12-25", no_bars_vetoed: 13, hits_written: {},
  };
  const screenTask = Object.assign({}, taskFixture, {
    task_type: "strategy.screen", task_type_label: "选股策略筛选", executor: "local.strategy.screen",
    lock_key: "strategy.screen:CN_A", result: screenResult,
  });
  const screenView = renderWith(function (p) { return p.indexOf("/tasks/") === 0 ? screenTask : undefined; }, function () {
    return Y.pages.task_detail({ params: { id: screenTask.id } });
  });
  const steps = screenView.items.find(function (r) { return r.name === "antd.Steps"; });
  if (!steps || JSON.stringify(steps.props.items.map(function (item) { return item.title; })) !==
      JSON.stringify(["创建", "排队", "逐层筛选", "持仓复跑", "完成"])) {
    fail("选股筛选任务的步骤条应使用筛选阶段名");
  }
  // 结果块在「概览」标签页里（Tabs 的 children 是 prop，findElements 不进 props，这里从 Tabs 取出该页的元素树）
  const overviewTabTree = function (view) {
    const tabs = view.items.find(function (r) { return r.name === "antd.Tabs"; });
    return tabs && tabs.props.items && tabs.props.items[0] ? tabs.props.items[0].children : null;
  };
  const resultNode = componentIn(overviewTabTree(screenView), "ScreenResult");
  if (!resultNode) {
    fail("选股筛选任务详情应渲染筛选结果块");
  } else {
    const result = renderSlice(function () { return resultNode.type(resultNode.props); });
    // 否决是「命中条数」（同层多规则全部留痕，8,688 > 被否决的标的数 5,111）：必须同时给出涉及的标的数
    const expected = {
      "最终池": "475", "否决命中": "8,688", "待复核命中": "4,275", "持仓清仓告警": "0", "因无日 K 被否决": "13",
    };
    Object.keys(expected).forEach(function (title) {
      if (statIn(result.items, title) !== expected[title]) fail("任务详情统计卡「" + title + "」应为 " + expected[title] + "，实际 " + statIn(result.items, title));
    });
    const notes = findElements(result.tree, function (n) { return n.type === "div" && n.props && n.props.className === "empty-note"; })
      .map(function (n) { return childrenText(n).trim(); });
    if (notes.indexOf("涉及 5,111 只标的") < 0 || notes.indexOf("涉及 475 只最终池标的") < 0) {
      fail("任务详情应说明否决 / 待复核命中涉及多少只标的，实际 " + JSON.stringify(notes));
    }
    if (!result.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("查看候选池") >= 0; })) {
      fail("筛选任务详情应提供「查看候选池」入口");
    }
    const funnelItems = result.items.filter(function (r) { return r.name === "antd.Descriptions.Item"; });
    if (funnelItems.length !== 5 || childrenText(funnelItems[2]).indexOf("4,291") < 0) fail("筛选任务详情应逐层显示存活数");
  }
  const debugTask = Object.assign({}, screenTask, { result: Object.assign({}, screenResult, { persisted: false }) });
  const debugView = renderWith(function (p) { return p.indexOf("/tasks/") === 0 ? debugTask : undefined; }, function () {
    return Y.pages.task_detail({ params: { id: debugTask.id } });
  });
  const debugNode = componentIn(overviewTabTree(debugView), "ScreenResult");
  const debugResult = debugNode ? renderSlice(function () { return debugNode.type(debugNode.props); }) : { items: [] };
  if (!debugResult.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "调试运行：未写入命中、候选池快照与水位"; }) ||
      debugResult.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("查看候选池") >= 0; })) {
    fail("调试运行应明确提示未落库，且不跳转候选池");
  }
  const plainView = renderWith(function () { return undefined; }, function () { return Y.pages.task_detail({ params: { id: taskFixture.id } }); });
  const plainSteps = plainView.items.find(function (r) { return r.name === "antd.Steps"; });
  if (!plainSteps || plainSteps.props.items[2].title !== "抓取中") fail("其它任务类型的步骤条不应受影响");
}

// --- 旁路指标接入：覆盖诊断、扫描按钮、估值前 N 名、接入任务详情 ---
{
  const coverage = FIXTURES.find(function (pair) { return pair[0] === "/strategy/metrics/coverage"; })[1];
  const withCoverage = function (changes) { return Object.assign({}, coverage, changes); };
  const settled = { pending_files: 0, pending_names: [] };

  // 覆盖诊断的表格行：状态与文案
  const rows = S.coverageRows(coverage);
  const shape = rows.map(function (row) { return [row.metric_key, row.state, row.poolText]; });
  if (JSON.stringify(shape) !== JSON.stringify([
    ["roe_5y_mean", "ok", "已覆盖"], ["audit_opinion", "warn", "5 只缺失"],
    ["event_type", "info", "有事件 3 只"], ["pe_pct_5y", "info", "475 只缺失"],
  ])) {
    fail("coverageRows 应给出每个指标的覆盖状态与文案，实际 " + JSON.stringify(shape));
  }
  if (rows[0].rowsText !== "1,200" || rows[0].symbolsText !== "1,200 只" || rows[0].latestText !== "2026-09-30" ||
      rows[3].symbolsText !== "-" || rows[3].latestText !== "-") {
    fail("coverageRows 应格式化行数 / 标的数 / 日期，缺数据显示 -");
  }
  if (rows[2].required || !rows[1].required) fail("只有「取不到值会否决或转人工」的指标才算必须有");
  const noPool = S.coverageRows(withCoverage({ pool_size: null }));
  if (noPool.some(function (row) { return row.state !== "na" || row.poolText !== "-"; })) fail("还没运行过筛选时覆盖行应为「待筛选」");
  if (S.coverageRows(null).length !== 0) fail("覆盖诊断为空时不应抛错");

  // 覆盖卡片的状态提示：目录 → 待接入文件 → 指标是否早于上次筛选 → 最终池的缺口
  [
    [withCoverage({ ingest_dir_exists: false }), true, "info", "接入目录还不存在", "data/research/ingest"],
    [coverage, true, "warning", "接入目录里有 2 个文件待接入", "roe.csv、events.json"],
    [withCoverage(Object.assign({}, settled, { metric_rows: 0 })), true, "info", "接入目录是空的，还没有任何旁路指标", ""],
    [withCoverage(Object.assign({}, settled, { stale: true })), true, "warning", "指标在上次筛选之后有更新", "重新运行筛选"],
    [withCoverage(settled), true, "info", "最终池里有 1 项指标尚未覆盖", "审计意见（5 只缺失）"],
    [withCoverage(Object.assign({}, settled, { items: coverage.items.filter(function (item) { return item.metric_key !== "audit_opinion"; }) })),
      true, "success", "取不到值会转人工的指标已覆盖最终池", ""],
    [withCoverage(settled), false, "info", "已接入 1,692 行旁路指标", "运行一次筛选后"],
  ].forEach(function (tuple) {
    const got = S.coverageStatus(tuple[0], tuple[1]);
    if (got.type !== tuple[2] || got.message !== tuple[3] || String(got.description).indexOf(tuple[4]) < 0) {
      fail("coverageStatus（" + tuple[3] + "）不符，实际 " + JSON.stringify(got));
    }
  });
  if (S.coverageStatus(null, false).type !== "info") fail("覆盖诊断为空时应给出初始提示");

  // 候选池列表请求：估值前 N 名只对 L4 有意义
  if (JSON.stringify(S.poolRequest(null, "L4", 1, 50, true)) !==
      JSON.stringify({ run_id: null, layer: "L4", page: 1, page_size: 50, top_n: 1 })) {
    fail("poolRequest 在 L4 打开开关时应带 top_n=1");
  }
  if (JSON.stringify(S.poolRequest("run1", "L2", 2, 50, true)) !== JSON.stringify({ run_id: "run1", layer: "L2", page: 2, page_size: 50 })) {
    fail("poolRequest 在其它层不应带 top_n");
  }
  if (JSON.stringify(S.poolRequest("run1", "L4", 1, 50, false)) !== JSON.stringify({ run_id: "run1", layer: "L4", page: 1, page_size: 50 })) {
    fail("poolRequest 在开关关闭时不应带 top_n");
  }

  // 概览页的覆盖卡片与「扫描接入目录」
  const overviewNow = renderWith(function () { return undefined; }, function () { return Y.pages.sc_overview(); });
  const cardNode = componentIn(overviewNow.tree, "CoverageCard");
  if (!cardNode) {
    fail("概览页应渲染旁路指标覆盖卡片");
  } else {
    if (!overviewNow.calls.some(function (p) { return p === "/strategy/metrics/coverage"; })) fail("概览页应读取 /strategy/metrics/coverage");
    const card = renderSlice(function () { return cardNode.type(cardNode.props); });
    const alert = card.items.find(function (r) { return r.name === "antd.Alert" && r.props.message === "接入目录里有 2 个文件待接入"; });
    if (!alert || alert.props.type !== "warning") fail("覆盖卡片应按 coverageStatus 提示待接入的文件");
    const table = card.items.find(function (r) { return r.name === "antd.Table"; });
    if (!table || table.props.dataSource.length !== 4 || table.props.pagination !== false) fail("覆盖卡片应逐项列出旁路指标");
    const poolColumn = table && table.props.columns.find(function (c) { return c.dataIndex === "poolText"; });
    const tagOf = function (row) {
      const mark = rendered.length;
      poolColumn.render(row.poolText, row);
      return rendered.slice(mark).find(function (r) { return r.name === "antd.Tag"; });
    };
    if (!poolColumn || tagOf(rows[0]).props.color !== "success" || tagOf(rows[1]).props.color !== "warning") {
      fail("覆盖卡片「最终池」列应按状态着色（已覆盖 / 缺失）");
    }
    const scan = card.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("扫描接入目录") >= 0; });
    if (!scan || typeof scan.props.onClick !== "function") fail("覆盖卡片应提供「扫描接入目录」按钮");
    // 点按钮 = 人工触发 strategy.ingest（POST /api/strategy/ingest），不是直接写库
    const posted = [];
    const realApi = Y.api;
    Y.api = function (pathname, options) { posted.push([pathname, options && options.method]); return Promise.resolve({ task_id: "ingest-task-1" }); };
    try {
      cardNode.props.onScan();
    } finally {
      Y.api = realApi;
    }
    if (JSON.stringify(posted) !== JSON.stringify([["/strategy/ingest", "POST"]])) fail("「扫描接入目录」应提交 POST /api/strategy/ingest，实际 " + JSON.stringify(posted));
  }
  const brokenCoverage = renderWith(function (p) {
    if (p === "/strategy/metrics/coverage") throw new Error("数据库异常");
    return undefined;
  }, function () { return Y.pages.sc_overview(); });
  if (!brokenCoverage.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "加载旁路指标覆盖失败"; })) {
    fail("覆盖诊断加载失败时概览页应给出原因，而不是整页报错");
  }
  // 没有待接入文件时，提示取决于「是否已有筛选结果」：有结果就指出最终池的缺口
  const settledView = renderWith(function (p) {
    return p === "/strategy/metrics/coverage" ? withCoverage(settled) : undefined;
  }, function () { return Y.pages.sc_overview(); });
  const settledCard = componentIn(settledView.tree, "CoverageCard");
  const settledItems = settledCard ? renderSlice(function () { return settledCard.type(settledCard.props); }).items : [];
  if (!settledItems.some(function (r) { return r.name === "antd.Alert" && r.props.message === "最终池里有 1 项指标尚未覆盖"; })) {
    fail("概览页应把「已有筛选结果」传给覆盖卡片，并提示最终池里缺哪些指标");
  }

  // 列表标题：打开开关时写明是截取
  if (S.poolTitle("L4", { total: 50, top_n: true, funnel: STRATEGY_FUNNEL }, true) !== "L4 估值排序 · 估值前 50 名（该层共 475 只）" ||
      S.poolTitle("L4", { total: 475, top_n: false, funnel: STRATEGY_FUNNEL }, false) !== "L4 估值排序 · 存活 475 只" ||
      S.poolTitle("L0", { total: 5586, top_n: false, funnel: STRATEGY_FUNNEL }, true) !== "L0 全集 · 存活 5,586 只") {
    fail("poolTitle：打开「估值前 N 名」时应写明「估值前 N 名（该层共 M 只）」，其余情况为「存活 N 只」");
  }
  const scPoolTitleSrc = readPage("sc_pool");
  if (scPoolTitleSrc.indexOf("title=${S.poolTitle(layer, data, topN)}") < 0) fail("sc_pool.js 的列表标题应使用 poolTitle");

  // 候选池 L4：估值前 N 名开关
  const poolNow = renderSlice(function () { return Y.pages.sc_pool({}); });
  const topSwitch = poolNow.items.find(function (r) { return r.name === "antd.Switch"; });
  if (!topSwitch || topSwitch.props.checkedChildren !== "估值前 50 名" || topSwitch.props.checked !== false ||
      typeof topSwitch.props.onChange !== "function") {
    fail("候选池 L4 应提供「估值前 N 名」开关（N 取接口返回的 pool_top_n）");
  }

  // 任务详情：旁路指标接入任务
  const plainTask = FIXTURES.find(function (pair) { return pair[0] === "/tasks/"; })[1];
  const tabTree = function (view) {
    const tabs = view.items.find(function (r) { return r.name === "antd.Tabs"; });
    return tabs && tabs.props.items && tabs.props.items[0] ? tabs.props.items[0].children : null;
  };
  const ingestResult = {
    market: "CN_A", ingest_dir: "data/research/ingest", directory_exists: true, files: 2, skipped: 1,
    rows: 240, inserted: 230, updated: 10, duplicates: 2,
    items: [
      { file: "roe.csv", rows: 200, inserted: 195, updated: 5, duplicates: 2, checksum: "a1" },
      { file: "events.json", rows: 40, inserted: 35, updated: 5, duplicates: 0, checksum: "b2" },
    ],
  };
  const ingestTask = Object.assign({}, plainTask, {
    task_type: "strategy.ingest", task_type_label: "旁路指标接入", executor: "local.strategy.ingest",
    lock_key: "strategy.ingest:CN_A", result: ingestResult,
  });
  const ingestView = renderWith(function (p) { return p.indexOf("/tasks/") === 0 ? ingestTask : undefined; }, function () {
    return Y.pages.task_detail({ params: { id: ingestTask.id } });
  });
  const ingestSteps = ingestView.items.find(function (r) { return r.name === "antd.Steps"; });
  if (!ingestSteps || JSON.stringify(ingestSteps.props.items.map(function (item) { return item.title; })) !==
      JSON.stringify(["创建", "排队", "扫描目录", "接入文件", "完成"])) {
    fail("旁路指标接入任务的步骤条应使用接入阶段名");
  }
  const ingestNode = componentIn(tabTree(ingestView), "IngestResult");
  if (!ingestNode) {
    fail("接入任务详情应渲染结果块");
  } else {
    const block = renderSlice(function () { return ingestNode.type(ingestNode.props); });
    const expected = { "接入文件": "2", "接入行数": "240", "新增": "230", "更新": "10", "批内重复": "2" };
    Object.keys(expected).forEach(function (title) {
      if (statIn(block.items, title) !== expected[title]) fail("接入任务统计卡「" + title + "」应为 " + expected[title] + "，实际 " + statIn(block.items, title));
    });
    const files = block.items.find(function (r) { return r.name === "antd.Table"; });
    if (!files || files.props.dataSource.length !== 2 || files.props.dataSource[1].file !== "events.json") fail("接入任务应列出每个文件的接入行数");
    const done = block.items.find(function (r) { return r.name === "antd.Alert" && r.props.message === "旁路指标已入库"; });
    const rerun = block.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("去运行筛选") >= 0; });
    if (!done || !rerun) fail("接入完成后应提醒重新运行筛选，并提供入口");
  }
  const emptyIngest = Object.assign({}, ingestTask, { result: Object.assign({}, ingestResult, { directory_exists: false, files: 0, items: [] }) });
  const emptyView = renderWith(function (p) { return p.indexOf("/tasks/") === 0 ? emptyIngest : undefined; }, function () {
    return Y.pages.task_detail({ params: { id: emptyIngest.id } });
  });
  const emptyNode = componentIn(tabTree(emptyView), "IngestResult");
  const emptyBlock = emptyNode ? renderSlice(function () { return emptyNode.type(emptyNode.props); }) : { items: [] };
  if (!emptyBlock.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "接入目录不存在，本次未接入数据"; }) ||
      emptyBlock.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("去运行筛选") >= 0; })) {
    fail("接入目录不存在时应说明「未接入数据」，且不提示重新筛选");
  }

  // 源码守卫
  const scOverviewSrc = readPage("sc_overview");
  if (scOverviewSrc.indexOf('Y.api("/strategy/ingest", { method: "POST" })') < 0) fail("sc_overview.js 的「扫描接入目录」应提交 POST /api/strategy/ingest");
  if (scOverviewSrc.indexOf("旁路指标尚未接入") >= 0) fail("sc_overview.js 不应写死「旁路指标尚未接入」：覆盖状态来自 /strategy/metrics/coverage");
  if (scOverviewSrc.indexOf("coverageRows") < 0 || scOverviewSrc.indexOf("coverageStatus") < 0) fail("sc_overview.js 的覆盖卡片应使用共享层的口径函数");
  const scPoolSrc = readPage("sc_pool");
  if (scPoolSrc.indexOf("S.poolRequest(runId, layer, page, PAGE_SIZE, topN)") < 0) fail("sc_pool.js 的列表请求应经 poolRequest 生成（含估值前 N 名开关）");
  const detailSrcIngest = readPage("task_detail");
  if (detailSrcIngest.indexOf('"strategy.ingest"') < 0 || detailSrcIngest.indexOf("IngestResult") < 0) {
    fail("task_detail.js 应为旁路指标接入任务显示结果块");
  }
}

// --- 人工决策闭环：共享层口径、命中队列、人工复核 ---
{
  const hitsFixture = FIXTURES.find(function (pair) { return pair[0] === "/strategy/hits"; })[1];
  const [single, multi, bare, holding] = hitsFixture.items;
  const stats = FIXTURES.find(function (pair) { return pair[0] === "/strategy/decisions/stats"; })[1];
  const positions = FIXTURES.find(function (pair) { return pair[0] === "/strategy/positions"; })[1].items;

  // 证据坐标：单值一条、多值事件逐条、内置字段没有
  const singleRows = S.evidenceRows(single.evidence_ref);
  if (singleRows.length !== 1 || singleRows[0].metric_id !== 7 || singleRows[0].doc_ref.doc_id !== "ann-2026-001") {
    fail("evidenceRows 应解析单值命中的一条证据：" + JSON.stringify(singleRows));
  }
  const multiRows = S.evidenceRows(multi.evidence_ref);
  if (multiRows.length !== 1 || multiRows[0].text !== "立案调查" || multiRows[0].doc_ref.page !== 7) {
    fail("evidenceRows 应把多值事件的证据逐条展开：" + JSON.stringify(multiRows));
  }
  if (S.evidenceRows(null).length !== 0 || S.evidenceRows("{bad").length !== 0 ||
      S.evidenceRows(bare.evidence_ref).length !== 0) fail("没有证据的命中不应编造证据行");
  if (S.evidenceRows('{"metric_id": 3}')[0].doc_ref !== null) fail("只有指标行号、没有原文坐标的证据应如实表示");
  if (S.docRefText(singleRows[0].doc_ref) !== "文档 ann-2026-001 · 第 3 页 · 二 · 第 120–168 字" || S.docRefText(null) !== "") {
    fail("docRefText 应把原文坐标写成一句话");
  }

  // 复核清单 v1
  const categories = new Set(S.CHECKLIST.map(function (item) { return item.category; }));
  if (S.CHECKLIST.length !== 9 || S.CHECKLIST_VER !== "checklist-v1") fail("复核清单 v1 应有九项");
  if (JSON.stringify(Array.from(categories)) !== JSON.stringify(["财务真实性", "治理", "公告", "估值", "失效条件"])) {
    fail("复核清单应覆盖设计稿的五类：" + JSON.stringify(Array.from(categories)));
  }
  if (S.CHECKLIST.some(function (item, index) { return item.id !== index + 1 || !item.text; })) fail("复核清单项应有连续的 id 与说明文字");
  if (!S.checklistComplete([1, 2, 3, 4, 5, 6, 7, 8, 9]) || S.checklistComplete([1, 2, 3, 4, 5, 6, 7, 8]) ||
      S.checklistComplete(undefined) || S.checklistComplete("1,2,3")) fail("checklistComplete 只在九项全部确认时为真");

  // 命中队列的三个分栏与查询
  if (S.HIT_TABS.map(function (tab) { return tab.key; }).join() !== "review,veto,portfolio" ||
      S.HIT_TABS[0].outcome !== "REVIEW" || S.HIT_TABS[2].outcome !== "") fail("命中队列分栏应为 候选池待复核 / 候选池否决 / 持仓告警");
  const rulesFixture = FIXTURES.find(function (pair) { return pair[0] === "/strategy/rules"; })[1];
  const reviewQuery = S.hitQuery("review", undefined, "0", 2, 50);
  if (JSON.stringify(reviewQuery) !== JSON.stringify({ scope: "universe", page: 2, page_size: 50, outcome: "REVIEW", resolved: 0 })) {
    fail("hitQuery 默认分栏应查候选池的未处理待复核：" + JSON.stringify(reviewQuery));
  }
  const holdingQuery = S.hitQuery("portfolio", "R-ST-01", "all", 1, 20);
  if (JSON.stringify(holdingQuery) !== JSON.stringify({ scope: "portfolio", page: 1, page_size: 20, rule_id: "R-ST-01" })) {
    fail("持仓告警分栏不限定处置，「全部」不带 resolved：" + JSON.stringify(holdingQuery));
  }
  if (S.hitQuery("review", undefined, "0", 1, 20, "600519.SH").symbols !== "600519.SH" ||
      S.hitQuery("review", undefined, "0", 1, 20, "").symbols !== undefined) {
    fail("按标的过滤应传 symbols，清空过滤后不带");
  }
  if (S.hitQuery("veto", "x", "1", 1, 50).resolved !== 1 || S.hitQuery("veto", "x", 1, 1, 50).resolved !== 1) {
    fail("「已复核」筛选应传 resolved=1（页面上的选择是字符串，数字也要认）");
  }
  if (S.hitQuery("veto", undefined, "all", 1, 50).resolved !== undefined) fail("「全部」不带 resolved");
  if (JSON.stringify(S.batchQuery("review", "R-DIV-01")) !== JSON.stringify({ rule_id: "R-DIV-01", scope: "universe", outcome: "REVIEW" }) ||
      JSON.stringify(S.batchQuery("portfolio", "R-ST-01")) !== JSON.stringify({ rule_id: "R-ST-01", scope: "portfolio" })) {
    fail("batchQuery 应限定在当前分栏范围内按规则处理");
  }
  const optionValues = function (tab) { return S.batchRuleOptions(rulesFixture, tab).map(function (o) { return o.value; }); };
  if (optionValues("review").join() !== "R-DIV-01") fail("批量复核在待复核栏只列转人工的规则");
  if (optionValues("veto").join() !== "R-ST-01,R-LAW-01,R-SIZE-01") fail("批量复核在否决栏只列否决规则，不含评分规则");
  if (optionValues("portfolio").join() !== "R-ST-01,R-LAW-01") fail("持仓只复跑 L1：批量复核只列 L1 规则，不含 L2–L4");
  if (S.batchRuleOptions(rulesFixture, "review")[0].label !== "R-DIV-01 自由现金流覆盖分红（转人工）") fail("规则选项应带指标中文名");
  if (S.batchResolveText("review", "R-DIV-01", 18) !==
      "把「R-DIV-01」在「候选池待复核」里的 18 条未处理命中全部标记为已复核？只改变复核状态，不改候选池与持仓；已复核的命中不会重复处理。") {
    fail("batchResolveText 应写明规则、分栏、条数与影响范围");
  }

  // 月度统计与行业分组：纯展示
  const statRows = S.decisionStatsRows(stats);
  if (statRows.length !== 2 || JSON.stringify(statRows[0]) !== JSON.stringify(
    { month: "2026-12", total: 4, linked: 2, hold: 2, add: 0, reduce: 1, exit: 0, reject: 1, defer: 0 })) {
    fail("decisionStatsRows 应按月份给出合计、六态与关联了命中的条数：" + JSON.stringify(statRows[0]));
  }
  if (S.decisionStatsRows(null).length !== 0) fail("没有统计时不应抛错");
  const groups = S.positionsByIndustry(positions);
  if (groups.length !== 2 || groups[0].industry !== "C27" || groups[0].count !== 2 || groups[1].industry !== "未分类") {
    fail("positionsByIndustry 应按行业代码分组，没有行业代码的归入「未分类」：" + JSON.stringify(groups));
  }
  if (S.positionsByIndustry([]).length !== 0) fail("没有持仓时没有分组");

  // 表单请求体
  const positionPayload = S.buildPositionPayload({ weight: 12.5, layer: "watch", industry_code: " C27 ", invalid_condition: "", note: undefined });
  if (JSON.stringify(positionPayload) !== JSON.stringify({ weight: 0.125, layer: "watch", industry_code: "C27" })) {
    fail("buildPositionPayload 应把百分比占比存成 0~1 的比例，空文本不带：" + JSON.stringify(positionPayload));
  }
  if (JSON.stringify(S.buildPositionPayload({ weight: 0 })) !== JSON.stringify({ weight: 0, layer: "core" }) ||
      S.buildPositionPayload({ weight: "33.33" }).weight !== 0.3333) fail("占比 0 也是有效值；层级缺省 core");
  const decisionPayload = S.buildDecisionPayload({
    symbol: " 600519.sh ", scope: "candidate", human_decision: "hold", reason: " 估值可接受 ",
    invalid_condition: "", checked: [1, 2, 3, 4, 5, 6, 7, 8, 9], hit_ids: [101, 0, "x", 101],
  });
  if (JSON.stringify(decisionPayload) !== JSON.stringify(
    { symbol: "600519.SH", scope: "candidate", human_decision: "hold", checklist_ver: "checklist-v1", hit_ids: [101], reason: "估值可接受" })) {
    fail("buildDecisionPayload 应输出后端请求体（清单确认齐全才带版本、命中去重去非法）：" + JSON.stringify(decisionPayload));
  }
  if (S.buildDecisionPayload({ checked: [1, 2] }).checklist_ver !== null) fail("复核清单没有逐项确认时不带清单版本");
  if (S.DECISION_LABEL.hold !== "继续持有" || S.DECISION_ORDER.length !== 6 || S.OUTCOME_LABEL.REVIEW !== "待复核" ||
      S.SCOPE_LABEL.portfolio !== "持仓" || S.LAYER_LABEL.watch !== "观察") fail("六态 / 范围 / 层级的中文口径");

  // ---- 命中队列页 ----
  const hitsView = renderWith(function () { return undefined; }, function () { return Y.pages.sc_hits(); });
  const expectedQuery = "/strategy/hits?scope=universe&page=1&page_size=20&outcome=REVIEW&resolved=0";
  if (hitsView.calls.indexOf(expectedQuery) < 0) fail("命中队列默认请求候选池的未处理待复核，实际 " + JSON.stringify(hitsView.calls));
  const tabs = hitsView.items.find(function (r) { return r.name === "antd.Tabs"; });
  if (!tabs || tabs.props.items.map(function (item) { return item.label; }).join() !== "候选池待复核,候选池否决,持仓告警") {
    fail("命中队列应按三个分栏展示");
  }
  const hitsTable = hitsView.items.find(function (r) { return r.name === "antd.Table"; });
  if (!hitsTable || !hitsTable.props.dataSource || hitsTable.props.dataSource[0] !== single) fail("命中队列应渲染命中表");
  if (hitsTable) {
    const indexes = hitsTable.props.columns.map(function (c) { return c.key || c.dataIndex; });
    if (JSON.stringify(indexes) !== JSON.stringify(["symbol", "rule_id", "outcome", "detail", "as_of_date", "resolved", "actions"])) {
      fail("命中表列应为 标的 / 规则 / 处置 / 原因 / 筛选日 / 复核 / 操作，实际 " + JSON.stringify(indexes));
    }
    // 每页 20 条：同一只标的的 9 条「字段缺失」排在一起，页不必太长
    if (hitsTable.props.pagination.pageSize !== 20 || hitsTable.props.pagination.total !== hitsFixture.total) {
      fail("命中队列每页 20 条，总数取接口返回的 total");
    }
    const outcome = hitsTable.props.columns.find(function (c) { return c.dataIndex === "outcome"; });
    const tagOf = function (row) {
      const mark = rendered.length;
      outcome.render(row.outcome, row);
      return rendered.slice(mark).find(function (r) { return r.name === "antd.Tag"; });
    };
    if (!tagOf(single) || tagOf(single).props.color !== "warning" || childrenText(tagOf(single)) !== "待复核") fail("待复核命中用提示色标签");
    if (childrenText(tagOf(bare)) !== "否决" || tagOf(bare).props.color !== "error") fail("否决命中用否决色标签");
    if (childrenText(tagOf(holding)) !== "否决告警") fail("持仓范围的命中应标明是告警");
    const resolvedColumn = hitsTable.props.columns.find(function (c) { return c.dataIndex === "resolved"; });
    if (resolvedColumn.render(0, single) !== "未处理" || resolvedColumn.render(1, multi).indexOf("已复核 2026-12-30 09:00:00") !== 0) {
      fail("复核列应区分未处理 / 已复核及时间");
    }
    const actions = hitsTable.props.columns.find(function (c) { return c.key === "actions"; });
    const labelOf = function (entry) { return deepText(entry).replace(/\s+/g, ""); };
    // htm 先求值嵌套模板，记录顺序与界面顺序相反：按文字找，不按下标
    const buttonsOf = function (row) {
      const mark = rendered.length;
      actions.render(undefined, row);
      return rendered.slice(mark).filter(function (r) { return r.name === "antd.Button"; });
    };
    const labelsOf = function (row) { return buttonsOf(row).map(labelOf).sort().join(); };
    if (labelsOf(single) !== "去复核,标记已复核") fail("未处理的命中应有「去复核」「标记已复核」两个操作，实际 " + labelsOf(single));
    if (labelsOf(multi) !== "去复核") fail("已复核的命中不再提供「标记已复核」，实际 " + labelsOf(multi));
    // 点「标记已复核」= POST /api/strategy/hits/{id}/resolve
    const posted = [];
    const realApi = Y.api;
    Y.api = function (pathname, options) { posted.push([pathname, options && options.method]); return Promise.resolve({ changed: true }); };
    try {
      buttonsOf(single).find(function (b) { return labelOf(b) === "标记已复核"; }).props.onClick();
    } finally {
      Y.api = realApi;
    }
    if (JSON.stringify(posted) !== JSON.stringify([["/strategy/hits/101/resolve", "POST"]])) {
      fail("单条复核应调用 POST /api/strategy/hits/{id}/resolve，实际 " + JSON.stringify(posted));
    }
    const expandable = hitsTable.props.expandable;
    if (expandable.rowExpandable(single) !== true || expandable.rowExpandable(bare) !== false) fail("有证据的命中才可展开");
    const evidenceNode = componentIn(expandable.expandedRowRender(single), "EvidenceDetail");
    if (!evidenceNode) { fail("展开行应渲染证据明细"); } else {
      const evidence = renderSlice(function () { return evidenceNode.type(evidenceNode.props); }).tree;
      const text = deepText(evidence);
      if (text.indexOf("指标行 7") < 0 || text.indexOf("文档 ann-2026-001 · 第 3 页 · 二 · 第 120–168 字") < 0 ||
          text.indexOf("原文：……被立案调查……") < 0) {
        fail("展开行应列出指标行号、原文坐标与引文，实际 " + text);
      }
    }
  }
  const batchNode = componentIn(hitsView.tree, "BatchResolve");
  if (!batchNode) {
    fail("命中队列应提供「按规则批量复核」");
  } else {
    const idle = renderSlice(function () { return batchNode.type(Object.assign({}, batchNode.props, { rule: undefined, pending: 0 })); });
    const idleButton = idle.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("标记为已复核") >= 0; });
    if (!idleButton || idleButton.props.disabled !== true || idle.items.some(function (r) { return r.name === "antd.Select" && r.props.options !== batchNode.props.ruleOptions; })) {
      fail("没选规则时批量复核按钮应禁用，规则下拉应是当前分栏可选的规则");
    }
    const ready = renderSlice(function () { return batchNode.type(Object.assign({}, batchNode.props, { rule: "R-DIV-01", pending: 18 })); });
    const readyButton = ready.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("标记为已复核") >= 0; });
    const readyNote = deepText(ready.tree);
    if (!readyButton || readyButton.props.disabled !== false || readyNote.indexOf("「R-DIV-01」在当前分栏里有 18 条未处理的命中") < 0) {
      fail("选了规则后应说明将处理多少条，并启用按钮");
    }
  }
  const hitsRoute = renderWith(function (p) {
    if (p.indexOf("/strategy/hits?") === 0) throw new Error("数据库异常");
    return undefined;
  }, function () { return Y.pages.sc_hits(); });
  if (!hitsRoute.items.some(function (r) { return r.name === "antd.Alert" && r.props.message === "加载命中队列失败"; })) {
    fail("命中队列加载失败时应给出原因");
  }

  // ---- 人工复核页 ----
  const reviewView = renderWith(function () { return undefined; }, function () { return Y.pages.sc_review({ params: { symbol: "600519.SH" } }); });
  ["/strategy/positions", "/strategy/decisions/stats", "/strategy/decisions?page_size=20"].forEach(function (path) {
    if (reviewView.calls.indexOf(path) < 0) fail("人工复核页应读取 " + path + "，实际 " + JSON.stringify(reviewView.calls));
  });
  const decisionNode = componentIn(reviewView.tree, "DecisionForm");
  if (!decisionNode) {
    fail("人工复核页应渲染「复核与决策」表单");
  } else {
    // 复核上下文由表单组件自己读取：调用组件时记录请求
    const decisionApi = renderWith(function () { return undefined; }, function () { return decisionNode.type(decisionNode.props); });
    const decision = { tree: decisionApi.tree, items: decisionApi.items };
    if (decisionApi.calls.indexOf("/strategy/review/600519.SH") < 0) {
      fail("复核表单应读取该标的的复核上下文，实际 " + JSON.stringify(decisionApi.calls));
    }
    const fields = decision.items.filter(function (r) { return r.name === "antd.Form.Item"; }).map(function (r) { return r.props.name; });
    if (JSON.stringify(fields) !== JSON.stringify(["scope", "human_decision", "reason", "invalid_condition"])) {
      fail("决策表单应为 范围 / 决策 / 理由 / 失效条件，实际 " + JSON.stringify(fields));
    }
    const reason = decision.items.find(function (r) { return r.name === "antd.Form.Item" && r.props.name === "reason"; });
    if (!reason || !reason.props.rules.some(function (rule) { return rule.required; })) fail("决策理由应必填");
    const scopes = decision.items.find(function (r) { return r.name === "antd.Select" && Array.isArray(r.props.options) && r.props.options[0].value === "candidate"; });
    if (!scopes || scopes.props.options.map(function (o) { return o.value; }).join() !== "candidate,portfolio") fail("范围应为 候选池 / 持仓");
    const decisions = decision.items.find(function (r) { return r.name === "antd.Select" && Array.isArray(r.props.options) && r.props.options[0].value === "hold"; });
    if (!decisions || decisions.props.options.map(function (o) { return o.label; }).join() !== "继续持有,加仓,减仓,清仓,不纳入,暂缓") {
      fail("决策应为六态中文名");
    }
    const checkboxes = decision.items.filter(function (r) { return r.name === "antd.Checkbox"; });
    if (checkboxes.length !== S.CHECKLIST.length + 2) fail("应渲染九项复核清单与两条可关联的命中");
    if (checkboxes.slice(0, S.CHECKLIST.length).some(function (r) { return r.props.checked !== false; })) fail("换标的或提交后清单应清空");
    const submitButton = decision.items.find(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("记录决策") >= 0; });
    if (!submitButton || submitButton.props.disabled !== true) fail("复核清单没有逐项确认时不能记录决策");
    const text = deepText(decision.tree);
    if (text.indexOf("复核清单已确认 0/9") < 0 || text.indexOf("checklist-v1") < 0) fail("应显示清单版本与确认进度");
    const context = FIXTURES.find(function (pair) { return pair[0] === "/strategy/review/"; })[1];
    const linkedBox = decision.items.filter(function (r) { return r.name === "antd.Checkbox"; }).slice(S.CHECKLIST.length);
    if (deepText(linkedBox[0].children.join ? { children: linkedBox[0].children } : linkedBox[0]).indexOf("文档 ann-2026-001 · 第 3 页") < 0) {
      fail("可关联的命中应带证据位置");
    }
    if (text.indexOf("R-GOV-01") < 0 || text.indexOf("字段缺失：fcf_div_cover") < 0) fail("应列出当期未处理的命中");
    const poolItem = decision.items.find(function (r) { return r.name === "antd.Descriptions.Item" && r.props.label === "在最近一次筛选的最终池"; });
    if (!poolItem || childrenText(poolItem) !== "是") fail("应显示该标的是否在最近一次最终池里");
  }
  const positionsNode = componentIn(reviewView.tree, "PositionsPanel");
  if (!positionsNode) fail("人工复核页应渲染「持仓填报」面板");
  // 持仓表单嵌在面板里：先渲染面板，再在它的元素树里找
  const panel = positionsNode ? renderSlice(function () { return positionsNode.type(positionsNode.props); }) : { tree: null, items: [] };
  const positionNode = componentIn(panel.tree, "PositionForm");
  if (!positionNode) {
    fail("人工复核页应渲染持仓表单");
  } else {
    const position = renderSlice(function () { return positionNode.type(positionNode.props); });
    const fields = position.items.filter(function (r) { return r.name === "antd.Form.Item"; }).map(function (r) { return r.props.name; });
    if (JSON.stringify(fields) !== JSON.stringify(["symbol", "weight", "layer", "industry_code", "invalid_condition", "note"])) {
      fail("持仓表单字段应为 标的 / 占比 / 层级 / 行业代码 / 失效条件 / 备注，实际 " + JSON.stringify(fields));
    }
    const weight = position.items.find(function (r) { return r.name === "antd.InputNumber"; });
    if (!weight || weight.props.min !== 0 || weight.props.max !== 100) fail("占比在界面上按百分比输入（0~100）");
    if (!position.items.some(function (r) { return r.name === "antd.Button" && childrenText(r).indexOf("保存持仓") >= 0; })) fail("应提供保存持仓按钮");
  }
  if (positionsNode) {
    const table = panel.items.find(function (r) { return r.name === "antd.Table"; });
    if (table && table.props.dataSource !== positions) fail("持仓表应列出全部持仓");
    if (table) {
      const weightColumn = table.props.columns.find(function (c) { return c.dataIndex === "weight"; });
      const layerColumn = table.props.columns.find(function (c) { return c.dataIndex === "layer"; });
      if (weightColumn.render(0.12, {}) !== "12.0%" || layerColumn.render("watch", {}) !== "观察") fail("持仓表应按百分比与中文层级展示");
      const actions = table.props.columns.find(function (c) { return c.key === "actions"; });
      const mark = rendered.length;
      actions.render(undefined, positions[0]);
      const labels = rendered.slice(mark).filter(function (r) { return r.name === "antd.Button"; }).map(childrenText);
      if (labels.join() !== "修改,删除") fail("持仓行应提供修改与删除");
    }
  }
  const industryNode = componentIn(reviewView.tree, "IndustryCard");
  if (!industryNode) { fail("人工复核页应有行业分布卡片"); } else {
    const industry = renderSlice(function () { return industryNode.type(industryNode.props); });
    const table = industry.items.find(function (r) { return r.name === "antd.Table"; });
    if (!table || table.props.dataSource[0].symbols.join() !== "600519.SH,000858.SZ") fail("行业分布应按行业代码列出持仓");
    if (deepText(industry.tree).indexOf("系统不做判定") < 0) fail("行业分布只做展示，应写明集中度由人工判断、系统不做判定");
  }
  const statsNode = componentIn(reviewView.tree, "DecisionStatsCard");
  if (statsNode) {
    const statsView = renderSlice(function () { return statsNode.type(statsNode.props); });
    const table = statsView.items.find(function (r) { return r.name === "antd.Table"; });
    if (!table || table.props.dataSource.length !== 2 || table.props.dataSource[0].total !== 4 || table.props.dataSource[0].hold !== 2) {
      fail("月度统计表应按月份给出决策条数与六态");
    }
    if (deepText(statsView.tree).indexOf(stats.note) < 0) fail("月度统计应注明仅统计人工填报");
  }
  const logNode = componentIn(reviewView.tree, "DecisionLog");
  if (logNode) {
    const log = renderSlice(function () { return logNode.type(logNode.props); });
    const table = log.items.find(function (r) { return r.name === "antd.Table"; });
    const decisionsFixture = FIXTURES.find(function (pair) { return pair[0] === "/strategy/decisions"; })[1].items;
    if (!table || table.props.dataSource !== decisionsFixture) fail("决策日志应列出最近决策");
    if (table && deepText(table.props.columns.find(function (c) { return c.dataIndex === "scope"; }).render("portfolio", {})) !== "持仓") {
      fail("决策日志的范围应显示中文");
    }
  }
  const otherSymbol = renderWith(function () { return undefined; }, function () { return Y.pages.sc_review({ params: { symbol: "601318.SH" } }); });
  const otherDecision = componentIn(otherSymbol.tree, "DecisionForm");
  const otherCalls = otherDecision ? renderWith(function () { return undefined; }, function () { return otherDecision.type(otherDecision.props); }).calls : [];
  if (otherCalls.indexOf("/strategy/review/601318.SH") < 0) fail("路由带标的时应读取该标的的复核上下文，实际 " + JSON.stringify(otherCalls));

  // 概览页：人工决策统计卡与月度决策表
  const overviewP2 = renderWith(function () { return undefined; }, function () { return Y.pages.sc_overview(); });
  const symbolFilter = hitsView.items.find(function (r) { return r.name === "antd.Input.Search" && String(r.props.placeholder).indexOf("按标的过滤") >= 0; });
  if (!symbolFilter || typeof symbolFilter.props.onSearch !== "function") fail("命中队列应提供按标的过滤");
  if (!componentIn(overviewP2.tree, "DecisionStatsCard")) fail("概览应渲染月度决策统计表");

  // 源码守卫：写操作只经后端接口，且清单未确认完不能提交
  const scReviewSrc = readPage("sc_review");
  for (const needle of [
    'Y.api("/strategy/positions/" + encodeURIComponent(values.symbol), {',
    'method: "PUT"', "S.buildPositionPayload(values)", 'method: "DELETE"', "S.buildDecisionPayload(", "scroll=${{ x: 620 }}",
    'Y.api("/strategy/decisions", {', "disabled=${!S.checklistComplete(checked)}",
  ]) {
    if (scReviewSrc.indexOf(needle) < 0) fail("sc_review.js 应包含：" + needle);
  }
  const scHitsSrc = readPage("sc_hits");
  for (const needle of ['go("#/sc/review/" + row.symbol)', "S.hitQuery(tab, ruleId, resolved, page, PAGE_SIZE, symbol)", "Y.confirm(", "S.batchResolveText(",
    'Y.api("/strategy/hits/resolve", { method: "POST", body: S.batchQuery(tab, batchRule) })',
    'Y.api("/strategy/hits/" + hit.id + "/resolve", { method: "POST" })']) {
    if (scHitsSrc.indexOf(needle) < 0) fail("sc_hits.js 应包含：" + needle);
  }
}

// --- 源码级守卫：路由菜单、脚本顺序、文案红线 ---
{
  const scPages = ["sc_overview", "sc_run", "sc_pool", "sc_hits", "sc_review"];
  const sources = scPages.map(function (name) { return [name + ".js", readPage(name)]; });
  sources.push(["components/strategy.js", fs.readFileSync(path.join(ROOT, "web/components/strategy.js"), "utf8")]);
  sources.forEach(function (pair) {
    const lower = pair[1].toLowerCase();
    // 策略是「人工运行级」：页面文案不得暗示持续监控；不展示涨跌色
    ["实时", "即时", "推送", "#f5222d", "#52c41a", "合规率"].forEach(function (word) {
      if (lower.indexOf(word.toLowerCase()) >= 0) fail("策略前端不得出现「" + word + "」：" + pair[0]);
    });
  });
  ["sc/overview", "sc/run", "sc/pool", "sc/hits", "sc/review"].forEach(function (key) {
    if (appSrc.indexOf('"' + key + '": { page: "sc_') < 0) fail("app.js 应注册路由 " + key);
    if (appSrc.indexOf('key: "' + key + '"') < 0) fail("app.js 菜单应包含 " + key);
  });
  if (appSrc.indexOf('path.indexOf("sc/review/") === 0') < 0) fail("app.js 应支持带标的的人工复核路由 #/sc/review/<symbol>");
  // 真实调用路由解析：带参数的路由必须取到参数本身，而不是前缀的最后一节（曾在真实浏览器里取成 "review" / "pool"）
  if (typeof Y.resolveRoute !== "function") {
    fail("app.js 应暴露 Y.resolveRoute 供冒烟断言路由解析");
  } else {
    const expected = [
      ["sc/pool/run20261229a0000001", "sc_pool", { run_id: "run20261229a0000001" }],
      ["sc/pool", "sc_pool", {}],
      ["sc/review/600519.SH", "sc_review", { symbol: "600519.SH" }],
      ["sc/review", "sc_review", {}],
      ["sc/hits", "sc_hits", {}],
      ["tasks/abc123", "task_detail", { id: "abc123" }],
      ["sc/overview", "sc_overview", {}],
      ["no-such-page", "overview", {}],
    ];
    expected.forEach(function (tuple) {
      const route = Y.resolveRoute(tuple[0]);
      if (!route || route.page !== tuple[1] || JSON.stringify(route.params) !== JSON.stringify(tuple[2])) {
        fail("路由 " + tuple[0] + " 应解析为 " + tuple[1] + " " + JSON.stringify(tuple[2]) + "，实际 " + JSON.stringify(route));
      }
    });
  }
  if (appSrc.indexOf("后续规划") >= 0 || appSrc.indexOf('info.key === "strategy"') >= 0) {
    fail("app.js 的「后续规划」占位应替换为选股策略菜单");
  }
  if (appSrc.indexOf('path.indexOf("sc/pool/") === 0') < 0) fail("app.js 应支持带运行号的候选池路由 #/sc/pool/<run_id>");
  if (appSrc.indexOf("params=${route.params} />") < 0 || appSrc.indexOf('route.page === "task_detail"') >= 0) {
    fail("app.js 应把路由参数传给所有页面（候选池需要 run_id）");
  }
  const order = ["./components/ui.js", "./components/strategy.js", "./pages/sc_overview.js", "./pages/sc_run.js", "./pages/sc_pool.js", "./pages/sc_hits.js", "./pages/sc_review.js", "YAFIP.start()"];
  let cursor = -1;
  order.forEach(function (needle) {
    const at = indexSrc.indexOf(needle);
    if (at < 0) { fail("index.html 应引入：" + needle); return; }
    if (at < cursor) fail("index.html 脚本顺序错误：" + needle + " 应在前一个之后");
    cursor = at;
  });
  const aboutSrc = readPage("about");
  if (aboutSrc.indexOf("选股策略") < 0 || aboutSrc.indexOf("策略 / 回测为后续规划") >= 0) {
    fail("about.js 应更新「范围 / 不做」的说明（选股策略已落地，回测仍为后续规划）");
  }
  const detailSrc2 = readPage("task_detail");
  if (detailSrc2.indexOf('window.location.hash = "#/sc/pool/" + result.run_id') < 0 || detailSrc2.indexOf('"strategy.screen"') < 0) {
    fail("task_detail.js 应为选股筛选任务提供候选池入口");
  }
  // 提交与导出必须走后端已有的接口，且带上当前运行 / 当前层
  const scRunSrc = readPage("sc_run");
  if (scRunSrc.indexOf('Y.api("/strategy/run", { method: "POST", body: payload })') < 0 ||
      scRunSrc.indexOf("const payload = S.buildRunPayload(values);") < 0) {
    fail("sc_run.js 应把 buildRunPayload 的请求体提交到 POST /api/strategy/run");
  }
  const scPoolSrc = readPage("sc_pool");
  if (scPoolSrc.indexOf("S.exportUrl(data.run_id, layer)") < 0) {
    fail("sc_pool.js 导出应带当前运行号与当前层");
  }
  if (fs.readFileSync(path.join(ROOT, "web/theme.css"), "utf8").indexOf(".chart-box") < 0) fail("theme.css 应定义图表容器 .chart-box");
}

if (failures) {
  process.exit(1);
}
console.log("frontend smoke ok: " + Object.keys(Y.pages).length + " pages + contract assertions");
