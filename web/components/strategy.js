/*
 * 选股策略子系统的共享层：漏斗口径、展示用纯函数、漏斗图。
 * 页面（pages/sc_*.js）只做编排；可断言的口径全部放在 Y.strategyUi / Y.strategyChart，供冒烟直接验证。
 */
(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const React = window.React;
  const fs = Y.fmt;

  // ---------------------------------------------------------------------
  // 漏斗各层（快照层，与后端 SNAPSHOT_LAYERS 一致）。L5 人工复核不是快照层，不进漏斗计数。
  // ---------------------------------------------------------------------
  const LAYERS = [
    { layer: "L0", name: "全集", title: "L0 全集", rules: "A 股当前上市的股票（不含 ETF）" },
    { layer: "L1", name: "硬排雷", title: "L1 硬排雷", rules: "ST、上市年限、法务、治理：一票否决" },
    { layer: "L2", name: "规模流动性", title: "L2 规模流动性", rules: "总市值、成交额门槛：一票否决" },
    { layer: "L3", name: "质地分红", title: "L3 质地分红", rules: "盈利、现金流、负债：否决或转人工" },
    { layer: "L4", name: "估值排序", title: "L4 估值排序", rules: "只排序加分，不做准入" },
  ];
  const BY_LAYER = {};
  LAYERS.forEach(function (item) {
    BY_LAYER[item.layer] = item;
  });

  function layerInfo(layer) {
    return BY_LAYER[layer] || { layer: layer || "", name: layer || "", title: layer || "", rules: "" };
  }

  const SEVERITY_LABEL = { VETO: "否决", REVIEW: "转人工", SCORE: "加分" };
  const MISSING_LABEL = { VETO: "否决", REVIEW: "转人工", SKIP: "跳过" };

  // ---------------------------------------------------------------------
  // 漏斗计数
  // ---------------------------------------------------------------------
  /** funnel = [{layer, n}]（后端 funnels 顺序即 L0…L4）→ 补上「本层剔除 / 留存率 / 占全集」的展示行。 */
  function funnelRows(funnel) {
    const counts = {};
    (Array.isArray(funnel) ? funnel : []).forEach(function (item) {
      if (item && item.layer) counts[item.layer] = Number(item.n) || 0;
    });
    const total = counts.L0 || 0;
    let previous = null;
    return LAYERS.map(function (meta) {
      const n = counts[meta.layer] || 0;
      const row = Object.assign({}, meta, {
        n: n,
        removed: previous === null ? 0 : Math.max(0, previous - n),
        keptPct: previous === null ? null : previous > 0 ? (n / previous) * 100 : 0,
        sharePct: total > 0 ? (n / total) * 100 : null,
      });
      previous = n;
      return row;
    });
  }

  function fmtPct(value) {
    return value === null || value === undefined ? "-" : Number(value).toFixed(1) + "%";
  }

  /** 从 funnel 里取某一层的存活数（缺层按 0）。 */
  function layerCount(funnel, layer) {
    const row = (Array.isArray(funnel) ? funnel : []).find(function (item) {
      return item && item.layer === layer;
    });
    return row ? Number(row.n) || 0 : 0;
  }

  /** 命中计数键形如 "universe/REVIEW/open"：一条规则的命中只有未处理 / 已复核两种状态，合计即该类命中数。 */
  function hitTotal(counts, scope, outcome) {
    const prefix = scope + "/" + outcome + "/";
    const source = counts || {};
    return (Number(source[prefix + "open"]) || 0) + (Number(source[prefix + "resolved"]) || 0);
  }

  function hitOpen(counts, scope, outcome) {
    return Number((counts || {})[scope + "/" + outcome + "/open"]) || 0;
  }

  /** 市值单位是万元（后端原样透传），界面按亿元展示。 */
  function wanToYi(wan) {
    const value = Number(wan);
    if (!isFinite(value)) return "-";
    const yi = value / 10000;
    return String(Math.round(yi * 100) / 100);
  }

  // ---------------------------------------------------------------------
  // 候选池行上的待复核原因："R-QUA-01：字段缺失：deduct_np_5y_min；R-GOV-01：…" → [{rule_id, detail}]
  // ---------------------------------------------------------------------
  function parseReasons(reason) {
    if (!reason) return [];
    return String(reason)
      .split("；")
      .filter(Boolean)
      .map(function (item) {
        const index = item.indexOf("：");
        return index > 0
          ? { rule_id: item.slice(0, index), detail: item.slice(index + 1) }
          : { rule_id: "", detail: item };
      });
  }

  /** 规则的可读判定式（与命中 detail 同一种写法：指标键 + 受限算子 + 阈值）。 */
  function ruleText(rule) {
    if (!rule) return "";
    const key = rule.metric_key || "";
    if (rule.op === "MISSING") return key + " 字段缺失";
    if (rule.op === "IN" || rule.op === "NOT_IN") {
      return key + (rule.op === "IN" ? " 属于 " : " 不属于 ") + "[" + (rule.enum_values || []).join(" / ") + "]";
    }
    return key + " " + (rule.op || "") + " " + fs.num(rule.threshold);
  }

  /** 规则版本下拉：当前版本带规则条数与生效日（规则只随代码升级，历史版本仅用于复现）。 */
  function ruleVersionOptions(ruleData) {
    const data = ruleData || {};
    const items = Array.isArray(data.items) ? data.items : [];
    const listed = data.versions && data.versions.length ? data.versions : data.version ? [data.version] : [];
    const effective = items[0] ? items[0].effective_from : null;
    return listed
      .slice()
      .sort(function (a, b) { return b - a; })
      .map(function (version) {
        const label =
          version === data.version
            ? "v" + version + "（" + items.length + " 条规则" + (effective ? "，生效 " + effective : "") + "）"
            : "v" + version;
        return { value: version, label: label };
      });
  }

  // ---------------------------------------------------------------------
  // 运行筛选表单 → POST /api/strategy/run 的请求体
  // ---------------------------------------------------------------------
  function buildRunPayload(values) {
    const input = values || {};
    const payload = { market: "CN_A" };
    if (input.as_of_date) {
      // DatePicker 给的是 dayjs 对象；统一成后端要求的 YYYY-MM-DD
      payload.as_of_date =
        typeof input.as_of_date.format === "function"
          ? input.as_of_date.format("YYYY-MM-DD")
          : String(input.as_of_date);
    }
    if (input.rule_version !== undefined && input.rule_version !== null && input.rule_version !== "") {
      payload.rule_version = input.rule_version;
    }
    const symbols = (Array.isArray(input.symbols) ? input.symbols : [])
      .map(function (item) { return String(item).trim(); })
      .filter(Boolean);
    if (symbols.length) payload.symbols = symbols; // 非空 = 调试运行（不落库）
    return payload;
  }

  // ---------------------------------------------------------------------
  // 候选池导出与被剔除明细
  // ---------------------------------------------------------------------
  function exportUrl(runId, layer) {
    return "/api/strategy/pool/export" + Y.qs({ run_id: runId, layer: layer });
  }

  function filterExcluded(items, keyword) {
    const list = Array.isArray(items) ? items : [];
    const needle = String(keyword || "").trim().toLowerCase();
    if (!needle) return list;
    return list.filter(function (item) {
      return (
        String((item && item.symbol) || "").toLowerCase().indexOf(needle) >= 0 ||
        String((item && item.name) || "").toLowerCase().indexOf(needle) >= 0
      );
    });
  }

  /** 候选池列表的查询参数；topN 只对 L4（估值排序层）有意义，其余层不带。 */
  function poolRequest(runId, layer, page, pageSize, topN) {
    const params = { run_id: runId, layer: layer, page: page, page_size: pageSize };
    if (topN && layer === "L4") params.top_n = 1;
    return params;
  }

  // ---------------------------------------------------------------------
  // 旁路指标覆盖诊断（概览页的覆盖卡片）
  // ---------------------------------------------------------------------
  const COVERAGE_STATE = {
    ok: { text: "已覆盖", color: "success" },
    warn: { text: "缺失", color: "warning" },
    info: { text: "参考", color: "default" },
    na: { text: "待筛选", color: "default" },
  };

  /** 候选池列表卡的标题。打开「估值前 N 名」时写明这是截取，避免被读成该层只剩这么多标的。 */
  function poolTitle(layer, data, topN) {
    const title = layerInfo(layer).title;
    const total = data ? Number(data.total) || 0 : 0;
    if (topN && data && data.top_n) {
      return title + " · 估值前 " + fs.num(total) + " 名（该层共 " + fs.num(layerCount(data.funnel, layer)) + " 只）";
    }
    return title + " · 存活 " + fs.num(total) + " 只";
  }

  /** 覆盖诊断的表格行：在后端各项上补展示文案与状态。 */
  function coverageRows(coverage) {
    const hasPool = !!(coverage && typeof coverage.pool_size === "number");
    return ((coverage && coverage.items) || []).map(function (item) {
      // 取不到值时会否决或转人工的指标才算「必须有」；评分类缺了只是不得分，事件类缺了就是没有事件
      const required = item.on_missing_default !== "SKIP" && !item.multi;
      const missing = hasPool ? Number(item.pool_missing) || 0 : null;
      const state = !hasPool ? "na" : item.multi ? "info" : missing === 0 ? "ok" : required ? "warn" : "info";
      let poolText = "-";
      if (hasPool && item.multi) poolText = item.pool_covered ? "有事件 " + fs.num(item.pool_covered) + " 只" : "无事件";
      else if (hasPool) poolText = missing === 0 ? "已覆盖" : fs.num(missing) + " 只缺失";
      return Object.assign({}, item, {
        required: required,
        state: state,
        rowsText: fs.num(item.rows),
        symbolsText: item.rows ? fs.num(item.symbols) + " 只" : "-",
        latestText: item.latest_as_of || "-",
        poolText: poolText,
      });
    });
  }

  /** 覆盖卡片的状态提示（type 对应 antd.Alert 的 type）；只描述现状与下一步，不做任何自动处理。 */
  function coverageStatus(coverage, hasRun) {
    const c = coverage || {};
    if (!c.ingest_dir_exists) {
      return {
        type: "info",
        message: "接入目录还不存在",
        description:
          "把旁路管道产出的指标文件（CSV 或 JSON）放到 " + (c.ingest_dir || "") +
          "，再点「扫描接入目录」。财报、治理、估值等数据接入之前，依赖它们的规则一律转人工。",
      };
    }
    const pending = Number(c.pending_files) || 0;
    if (pending > 0) {
      const names = c.pending_names || [];
      return {
        type: "warning",
        message: "接入目录里有 " + fs.num(pending) + " 个文件待接入",
        description:
          "点「扫描接入目录」处理" + (names.length ? "：" + names.join("、") + (pending > names.length ? " 等" : "") : "") +
          "。某个文件里有不合法的行时，该文件整批不入库，任务会指出是第几行、什么问题。",
      };
    }
    if (!c.metric_rows) {
      return {
        type: "info",
        message: "接入目录是空的，还没有任何旁路指标",
        description: "旁路管道产出文件后放进来，再点「扫描接入目录」。",
      };
    }
    if (hasRun && c.stale) {
      return {
        type: "warning",
        message: "指标在上次筛选之后有更新",
        description: "重新运行筛选后，新接入的指标才会影响候选池与待复核。",
      };
    }
    if (hasRun) {
      const gaps = coverageRows(c).filter(function (row) { return row.required && row.state === "warn"; });
      if (!gaps.length) {
        return {
          type: "success",
          message: "取不到值会转人工的指标已覆盖最终池",
          description: "待复核里不再有「字段缺失」；剩下的待复核来自真实的指标取值（如分红覆盖不足）或置信度不足的抽取。",
        };
      }
      return {
        type: "info",
        message: "最终池里有 " + gaps.length + " 项指标尚未覆盖",
        description:
          gaps.map(function (row) { return row.label + "（" + row.poolText + "）"; }).join("、") +
          "。缺这些数据的标的，对应规则按「取不到值」转人工。",
      };
    }
    return {
      type: "info",
      message: "已接入 " + fs.num(c.metric_rows) + " 行旁路指标",
      description: "运行一次筛选后，这里会列出最终池里各指标的覆盖情况。",
    };
  }

  // ---------------------------------------------------------------------
  // 命中队列与人工处置
  // ---------------------------------------------------------------------
  const SCOPE_LABEL = { universe: "候选池", portfolio: "持仓" };
  const OUTCOME_LABEL = { VETO: "否决", REVIEW: "待复核" };
  const DECISION_LABEL = { hold: "继续持有", add: "加仓", reduce: "减仓", exit: "清仓", reject: "不纳入", defer: "暂缓" };
  const DECISION_ORDER = ["hold", "add", "reduce", "exit", "reject", "defer"];
  const LAYER_LABEL = { core: "核心", watch: "观察" };

  // 人工复核清单 v1：五类九项。内容是前端的静态配置，不建表；全部逐项确认后才允许提交决策。
  // 清单只帮你把该看的事项过一遍，判断仍由你来做——系统不对决策做任何合规判定。
  const CHECKLIST_VER = "checklist-v1";
  const CHECKLIST = [
    { category: "财务真实性", text: "利润主要来自主营：扣非净利为正，扣非与净利的比例正常" },
    { category: "财务真实性", text: "利润有现金支撑：经营现金流与净利润匹配" },
    { category: "财务真实性", text: "负债与分红可持续：资产负债率可控，现金流能覆盖分红" },
    { category: "治理", text: "审计意见为标准无保留，审计机构没有异常变更" },
    { category: "治理", text: "股权质押比例低，商誉占净资产的比例小" },
    { category: "公告", text: "近期没有立案调查、处罚、资金占用、违规担保等公告" },
    { category: "公告", text: "近期没有主营重大不利变更、业绩大幅下修、扣非转亏" },
    { category: "估值", text: "估值处于可接受区间（在理由里写明依据）" },
    { category: "失效条件", text: "已经写下失效条件，并且当前没有触发" },
  ].map(function (item, index) { return Object.assign({ id: index + 1 }, item); });

  /** 复核清单是否逐项确认完毕。checked 是已勾选项的 id 列表。 */
  function checklistComplete(checked) {
    const done = Array.isArray(checked) ? checked : [];
    return CHECKLIST.every(function (item) { return done.indexOf(item.id) >= 0; });
  }

  /** 命中的证据坐标 → 逐条展示行：{metric_id, text?, doc_ref?}。
   * 多值事件的一条命中带多条证据；单值指标是一条；内置字段没有证据。 */
  function evidenceRows(evidenceRef) {
    let payload = evidenceRef;
    if (typeof payload === "string" && payload.trim()) {
      try { payload = JSON.parse(payload); } catch (err) { return []; }
    }
    if (!payload || typeof payload !== "object") return [];
    if (payload.doc_ref === undefined) {
      return payload.metric_id === undefined || payload.metric_id === null ? [] : [{ metric_id: payload.metric_id, doc_ref: null }];
    }
    const refs = Array.isArray(payload.doc_ref) ? payload.doc_ref : [payload.doc_ref];
    return refs.map(function (item) {
      if (item && typeof item === "object" && "doc_ref" in item) return item;
      return { metric_id: payload.metric_id, doc_ref: item };
    });
  }

  /** 原文坐标的一句话描述：公告文档、页码、章节、字区间。 */
  function docRefText(ref) {
    if (!ref || typeof ref !== "object") return "";
    const parts = [];
    if (ref.doc_id) parts.push("文档 " + ref.doc_id);
    if (ref.page !== undefined && ref.page !== null && ref.page !== "") parts.push("第 " + ref.page + " 页");
    if (ref.section) parts.push(ref.section);
    if (Array.isArray(ref.char_span) && ref.char_span.length === 2) parts.push("第 " + ref.char_span[0] + "–" + ref.char_span[1] + " 字");
    return parts.join(" · ");
  }

  // 命中队列的三个分栏；默认看最需要人工处理的「候选池待复核」
  const HIT_TABS = [
    { key: "review", label: "候选池待复核", scope: "universe", outcome: "REVIEW",
      hint: "走到最终池的标的上、需要你判断的命中。" },
    { key: "veto", label: "候选池否决", scope: "universe", outcome: "VETO",
      hint: "被规则剔除出候选池的标的及原因，只读留痕，不占人工复核。" },
    { key: "portfolio", label: "持仓告警", scope: "portfolio", outcome: "",
      hint: "持仓标的用 L1 规则复跑的结果：否决是清仓告警，其余由你判断；筛选不改持仓。" },
  ];

  function hitTab(key) {
    return HIT_TABS.find(function (item) { return item.key === key; }) || HIT_TABS[0];
  }

  /** 命中队列的查询参数；空值不带（后端按默认处理）。
   * resolved 是页面上「未处理 / 已复核 / 全部」的选择：0 / "0" / 1 / "1" 会带上筛选，其余按全部。 */
  function hitQuery(tabKey, ruleId, resolved, page, pageSize, symbol) {
    const tab = hitTab(tabKey);
    const params = { scope: tab.scope, page: page, page_size: pageSize };
    if (tab.outcome) params.outcome = tab.outcome;
    if (ruleId) params.rule_id = ruleId;
    if (symbol) params.symbols = symbol;  // 只看某一只标的：候选池与持仓两个范围的命中都会列出
    if (resolved === 0 || resolved === 1 || resolved === "0" || resolved === "1") params.resolved = Number(resolved);
    return params;
  }

  /** 「按规则批量复核」的请求体：只作用于当前分栏范围内该规则的未处理命中。 */
  function batchQuery(tabKey, ruleId) {
    const tab = hitTab(tabKey);
    const params = { rule_id: ruleId, scope: tab.scope };
    if (tab.outcome) params.outcome = tab.outcome;
    return params;
  }

  /** 批量复核可选的规则：候选池待复核只列转人工的规则，否决栏只列否决规则，持仓告警只列 L1 规则。 */
  function batchRuleOptions(rulesData, tabKey) {
    const tab = hitTab(tabKey);
    const items = (rulesData && rulesData.items) || [];
    return items
      .filter(function (rule) {
        if (tab.scope === "portfolio") return rule.layer === "L1";
        return tab.outcome === "VETO" ? rule.severity === "VETO" : rule.severity === "REVIEW";
      })
      .map(function (rule) {
        return {
          value: rule.rule_id,
          label: rule.rule_id + " " + (rule.metric_label || rule.metric_key) + "（" +
            (rule.severity === "VETO" ? "否决" : "转人工") + "）",
        };
      });
  }

  /** 批量复核确认框的说明：写明规则、分栏与将处理的条数，以及它只改变复核状态。 */
  function batchResolveText(tabKey, ruleId, pending) {
    return "把「" + ruleId + "」在「" + hitTab(tabKey).label + "」里的 " + fs.num(pending) +
      " 条未处理命中全部标记为已复核？只改变复核状态，不改候选池与持仓；已复核的命中不会重复处理。";
  }

  /** 月度决策统计 → 表格行：月份、合计、六态各多少、其中关联了命中的条数。纯展示统计。 */
  function decisionStatsRows(stats) {
    return ((stats && stats.months) || []).map(function (month) {
      const row = { month: month.month, total: month.total, linked: month.linked };
      DECISION_ORDER.forEach(function (key) {
        row[key] = (month.by_decision && month.by_decision[key]) || 0;
      });
      return row;
    });
  }

  /** 持仓按行业代码分组（只做展示）：集中度按你自己的口径判断，系统不做判定。 */
  function positionsByIndustry(items) {
    const groups = {};
    (Array.isArray(items) ? items : []).forEach(function (item) {
      const key = item && item.industry_code ? String(item.industry_code) : "未分类";
      (groups[key] = groups[key] || []).push(item.symbol);
    });
    return Object.keys(groups)
      .map(function (key) { return { industry: key, count: groups[key].length, symbols: groups[key] }; })
      .sort(function (a, b) { return b.count - a.count || (a.industry < b.industry ? -1 : 1); });
  }

  /** 持仓表单 → PUT /api/strategy/positions/{symbol} 的请求体。占比在界面上按百分比输入，存成 0~1 的比例。 */
  function buildPositionPayload(values) {
    const input = values || {};
    const payload = { weight: Math.round(Number(input.weight) * 10000) / 1000000, layer: input.layer || "core" };
    ["industry_code", "invalid_condition", "note"].forEach(function (key) {
      if (input[key] !== undefined && input[key] !== null && String(input[key]).trim() !== "") {
        payload[key] = String(input[key]).trim();
      }
    });
    return payload;
  }

  /** 决策表单 → POST /api/strategy/decisions 的请求体。复核清单没有逐项确认时不带清单版本。 */
  function buildDecisionPayload(values) {
    const input = values || {};
    const payload = {
      symbol: String(input.symbol || "").trim().toUpperCase(),
      scope: input.scope,
      human_decision: input.human_decision,
      checklist_ver: checklistComplete(input.checked) ? CHECKLIST_VER : null,
      hit_ids: (Array.isArray(input.hit_ids) ? input.hit_ids : [])
        .filter(function (id) { return typeof id === "number" && id > 0; })
        .filter(function (id, index, list) { return list.indexOf(id) === index; }),
    };
    ["reason", "invalid_condition"].forEach(function (key) {
      if (input[key] !== undefined && input[key] !== null && String(input[key]).trim() !== "") {
        payload[key] = String(input[key]).trim();
      }
    });
    return payload;
  }

  Y.strategyUi = {
    LAYERS: LAYERS,
    SEVERITY_LABEL: SEVERITY_LABEL,
    MISSING_LABEL: MISSING_LABEL,
    COVERAGE_STATE: COVERAGE_STATE,
    layerInfo: layerInfo,
    funnelRows: funnelRows,
    layerCount: layerCount,
    fmtPct: fmtPct,
    hitTotal: hitTotal,
    hitOpen: hitOpen,
    wanToYi: wanToYi,
    parseReasons: parseReasons,
    ruleText: ruleText,
    ruleVersionOptions: ruleVersionOptions,
    buildRunPayload: buildRunPayload,
    exportUrl: exportUrl,
    filterExcluded: filterExcluded,
    poolRequest: poolRequest,
    poolTitle: poolTitle,
    coverageRows: coverageRows,
    coverageStatus: coverageStatus,
    SCOPE_LABEL: SCOPE_LABEL,
    OUTCOME_LABEL: OUTCOME_LABEL,
    DECISION_LABEL: DECISION_LABEL,
    DECISION_ORDER: DECISION_ORDER,
    LAYER_LABEL: LAYER_LABEL,
    CHECKLIST_VER: CHECKLIST_VER,
    CHECKLIST: CHECKLIST,
    HIT_TABS: HIT_TABS,
    hitTab: hitTab,
    hitQuery: hitQuery,
    batchQuery: batchQuery,
    batchRuleOptions: batchRuleOptions,
    batchResolveText: batchResolveText,
    checklistComplete: checklistComplete,
    evidenceRows: evidenceRows,
    docRefText: docRefText,
    decisionStatsRows: decisionStatsRows,
    positionsByIndustry: positionsByIndustry,
    buildPositionPayload: buildPositionPayload,
    buildDecisionPayload: buildDecisionPayload,
  };

  // =====================================================================
  // 漏斗图：横向条形（各层规则执行后的存活数）
  //
  // 形态：漏斗阶段是有序类别 → 单色相有序色阶（由浅到深），不按数值大小上色；
  //       单序列不设图例，数值直接标在条端；表格孪生见 sc_overview / sc_pool。
  // 交互：整行即悬停目标（trigger: axis），悬停提示给出留存率与规则内容。
  // =====================================================================
  // 文字与网格用文字/中性色，不用序列色（序列色只出现在条形本身）
  const INK = { primary: "#191919", secondary: "#666666", grid: "#e7e7e7", axis: "#c2c2c2", hover: "rgba(0,0,0,0.04)" };
  const FONT =
    "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif";
  // 有序色阶：蓝色 250/350/450/550/650 五档。已用配色校验脚本按 --ordinal 在 #ffffff 表面通过全部检查
  // （明度单调、相邻档差 ≥ 0.06、最浅档对比度 2.06:1、单一色相）；应用只有浅色表面，无深色模式。
  const RAMP = ["#84b9f3", "#519ced", "#257de0", "#1b64be", "#0f4a96"];
  const CHART_HEIGHT = 300;

  function escapeHtml(text) {
    return String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  /** 悬停提示：数值为主、说明为辅。内容只来自本文件的常量与格式化后的数字。 */
  function tooltipHTML(row) {
    if (!row) return "";
    let kept = "";
    if (row.keptPct !== null) {
      kept = '<div style="color:' + INK.secondary + '">留存 ' + row.keptPct.toFixed(1) + "%（剔除 " + fs.num(row.removed) + " 只）</div>";
    }
    const rules = row.rules
      ? '<div style="color:' + INK.secondary + '">规则：' + escapeHtml(row.rules) + "</div>"
      : "";
    return (
      '<div style="font-size:12px;line-height:1.8;min-width:160px">' +
      '<div style="color:' + INK.secondary + '">' + escapeHtml(row.title) + "</div>" +
      '<div style="font-size:14px;font-weight:600;color:' + INK.primary + '">存活 ' + fs.num(row.n) + " 只</div>" +
      kept +
      rules +
      "</div>"
    );
  }

  /** 读屏描述：把每一层的数字念出来（图表的表格孪生另见页面）。 */
  function describe(rows) {
    return (
      "漏斗图，各层规则执行后的存活数：" +
      rows
        .map(function (row) { return row.title + " " + fs.num(row.n) + " 只"; })
        .join("；")
    );
  }

  /** 纯函数：funnel → ECharts option。 */
  function buildOption(funnel) {
    const rows = funnelRows(funnel);
    const count = function (params) {
      return fs.num(params && params.value);
    };
    return {
      animation: false,
      textStyle: { fontFamily: FONT },
      aria: { enabled: true, label: { description: describe(rows) } },
      grid: { left: 8, right: 48, top: 8, bottom: 4, containLabel: true },
      tooltip: {
        trigger: "axis",
        backgroundColor: "#ffffff",
        borderColor: INK.grid,
        padding: 0,
        textStyle: { color: INK.primary, fontSize: 12 },
        extraCssText: "box-shadow:0 6px 16px rgba(0,0,0,0.12);border-radius:8px;padding:8px 12px;",
        axisPointer: { type: "shadow", shadowStyle: { color: INK.hover } },
        formatter: function (params) {
          const first = Array.isArray(params) ? params[0] : params;
          return tooltipHTML(rows[first ? first.dataIndex : 0]);
        },
      },
      xAxis: {
        type: "value",
        min: 0,
        splitLine: { lineStyle: { color: INK.grid, width: 1, type: "solid" } },
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: INK.secondary, fontSize: 11, formatter: fs.num },
      },
      yAxis: {
        type: "category",
        inverse: true, // L0 在最上，顺着漏斗往下读
        data: rows.map(function (row) { return row.title; }),
        axisLine: { lineStyle: { color: INK.axis } },
        axisTick: { show: false },
        axisLabel: { color: INK.secondary, fontSize: 12 },
      },
      series: [
        {
          type: "bar",
          barMaxWidth: 24, // 细条：条间留白交给带宽，不把整格填满
          itemStyle: { borderRadius: [0, 4, 4, 0] }, // 条端 4px 圆角，基线端保持直角
          emphasis: { itemStyle: { opacity: 0.8 } }, // 悬停时条形略变浅
          label: { show: true, position: "right", color: INK.primary, fontSize: 12, formatter: count },
          data: rows.map(function (row, index) {
            return { value: row.n, itemStyle: { color: RAMP[index] } };
          }),
        },
      ],
    };
  }

  /** 漏斗图组件：容器常驻，echarts 实例只在挂载后创建、卸载时销毁。 */
  function FunnelChart(props) {
    const boxRef = React.useRef(null);
    const instanceRef = React.useRef(null);

    React.useEffect(
      function () {
        const echarts = window.echarts; // 只在 effect 内取：不依赖脚本加载顺序，也不在无 DOM 的环境里执行
        const node = boxRef.current;
        if (!echarts || !node) return undefined;
        instanceRef.current = echarts.init(node);
        const resize = function () {
          if (instanceRef.current) instanceRef.current.resize();
        };
        window.addEventListener("resize", resize);
        // 容器自身尺寸变化（侧栏折叠、窗口缩放）也要重排；无 ResizeObserver 的环境只听 window.resize
        let observer = null;
        if (typeof window.ResizeObserver === "function") {
          observer = new ResizeObserver(resize);
          observer.observe(node);
        }
        return function () {
          window.removeEventListener("resize", resize);
          if (observer) observer.disconnect();
          if (instanceRef.current) {
            instanceRef.current.dispose();
            instanceRef.current = null;
          }
        };
      },
      []
    );

    React.useEffect(
      function () {
        if (instanceRef.current && props.funnel) {
          instanceRef.current.setOption(buildOption(props.funnel), true);
        }
      },
      [props.funnel]
    );

    return html`<div className="chart-box" ref=${boxRef} role="img" aria-label="漏斗图：各层规则执行后的存活数" />`;
  }

  Y.strategyChart = {
    RAMP: RAMP,
    INK: INK,
    CHART_HEIGHT: CHART_HEIGHT,
    buildOption: buildOption,
    tooltipHTML: tooltipHTML,
    FunnelChart: FunnelChart,
  };
})();
