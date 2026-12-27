/*
 * 前端冒烟测试：加载真实 app.js/components/ui.js + 全部页面，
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

// ---------------------------------------------------------------------
// 后端形状 fixture + 同步 API 桩（真实 Y.api 走 fetch，无 DOM 环境不可用）
// ---------------------------------------------------------------------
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
// 任务列表的类型筛选：7 个类型全部是中文选项（名称与后端中文名表逐项一致由 test_api_executors 守卫）
const typeFilter = rendered.find(function (r) {
  return r.name === "antd.Select" && r.props.placeholder === "任务类型";
});
const filterOptions = (typeFilter && typeFilter.props.options) || [];
if (filterOptions.length !== 7 || filterOptions.some(function (o) { return !/[^\x00-\x7f]/.test(o.label); })) {
  fail("任务列表「任务类型」筛选应为 7 个中文选项，实际 " + JSON.stringify(filterOptions));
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

if (failures) {
  process.exit(1);
}
console.log("frontend smoke ok: " + Object.keys(Y.pages).length + " pages + contract assertions");
