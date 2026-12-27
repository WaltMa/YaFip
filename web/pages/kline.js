(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;
  const dayjs = window.dayjs;
  const icons = Y.icons;

  // ---------------------------------------------------------------------
  // 颜色与默认参数（涨红跌绿；浅色主题下均线不用白线）
  // ---------------------------------------------------------------------
  const COLORS = { up: "#f5222d", down: "#52c41a" };
  const MA_COLORS = {
    5: "#1677ff", 10: "#faad14", 15: "#eb2f96", 20: "#722ed1",
    30: "#fa541c", 60: "#52c41a", 120: "#2f54eb", 250: "#13c2c2",
  };
  const EXTRA_COLORS = ["#fa541c", "#2f54eb", "#a0d911", "#eb2f96", "#08979c"];
  const BOLL_COLORS = ["#fa8c16", "#1677ff", "#fa8c16"];
  const SUB_COLORS = ["#1677ff", "#fa541c", "#13c2c2"];
  const MA_DEFAULTS = [5, 10, 15, 20, 30, 60, 120, 250];
  const PERIOD_OPTIONS = [
    { label: "日", value: "D" },
    { label: "周", value: "W" },
    { label: "月", value: "M" },
    { label: "季", value: "Q" },
    { label: "年", value: "Y" },
  ];
  const ADJ_OPTIONS = [
    { label: "原始", value: "raw" },
    { label: "前复权", value: "qfq" },
    { label: "后复权", value: "hfq" },
  ];
  const SUB_OPTIONS = [
    { label: "成交量", value: "VOL" },
    { label: "MACD", value: "MACD" },
    { label: "KDJ", value: "KDJ" },
    { label: "RSI", value: "RSI" },
  ];
  // 副图参数约束与后端 indicators.BUILTIN_INDICATORS 保持一致
  const SUB_PARAM_SCHEMA = {
    VOL_MA: { N: { min: 2, max: 250, default: 5 } },
    MACD: {
      fast: { min: 2, max: 100, default: 12 },
      slow: { min: 2, max: 200, default: 26 },
      signal: { min: 2, max: 100, default: 9 },
    },
    KDJ: { N: { min: 2, max: 250, default: 9 }, M1: { min: 1, max: 100, default: 3 }, M2: { min: 1, max: 100, default: 3 } },
    RSI: { N1: { min: 2, max: 250, default: 6 }, N2: { min: 2, max: 250, default: 12 }, N3: { min: 2, max: 250, default: 24 } },
  };

  function defaultSubParams() {
    const result = {};
    Object.keys(SUB_PARAM_SCHEMA).forEach(function (kind) {
      const schema = SUB_PARAM_SCHEMA[kind];
      result[kind] = {};
      Object.keys(schema).forEach(function (name) { result[kind][name] = schema[name].default; });
    });
    return result;
  }

  function defaultMain() {
    return MA_DEFAULTS.map(function (n) {
      return { id: "ma" + n, kind: "MA", params: { N: n }, visible: true };
    });
  }

  function maColor(n) {
    return MA_COLORS[n] || EXTRA_COLORS[n % EXTRA_COLORS.length];
  }

  function instanceLabel(instance) {
    const params = instance.params || {};
    if (instance.kind === "MA") return "MA" + (params.N === undefined ? "" : params.N);
    if (instance.kind === "BOLL") {
      return "BOLL(" + (params.N === undefined ? 20 : params.N) + "," + (params.K === undefined ? 2 : params.K) + ")";
    }
    return instance.name || instance.kind;
  }

  // 发给后端的指标实例（与 indicator_series 的键一一对应）
  function indicatorRequest(main, subKind, subParams, volMaVisible) {
    const list = (main || [])
      .filter(function (instance) { return instance.visible !== false; })
      .map(function (instance) {
        return { id: instance.id, kind: instance.kind, params: instance.params, def_id: instance.def_id };
      });
    const params = subParams || {};
    if (volMaVisible !== false) list.push({ id: "vol_ma", kind: "VOL_MA", params: params.VOL_MA || { N: 5 } });
    if (subKind && subKind !== "VOL") {
      // 自定义指标的定义 id 以 ind_ 开头（后端 DefinitionStore 生成）：副图按 CUSTOM + def_id 请求
      if (String(subKind).indexOf("ind_") === 0) {
        list.push({ id: "sub", kind: "CUSTOM", def_id: subKind });
      } else {
        list.push({ id: "sub", kind: subKind, params: params[subKind] || undefined });
      }
    }
    return list;
  }

  function line(name, values, color, grid) {
    return {
      name: name,
      type: "line",
      xAxisIndex: grid || 0,
      yAxisIndex: grid || 0,
      data: values,
      showSymbol: false,
      lineStyle: { width: 1, color: color },
      itemStyle: { color: color },
    };
  }

  // ---------------------------------------------------------------------
  // tooltip 数值格式化（纯函数，冒烟测试断言）
  // ---------------------------------------------------------------------
  function trimZeros(text) {
    return text.indexOf(".") >= 0 ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
  }

  function formatNum(value, digits) {
    const num = Number(value);
    if (value === null || value === undefined || isNaN(num)) return "-";
    return digits > 2 ? trimZeros(num.toFixed(digits)) : num.toFixed(digits);
  }

  function formatVol(value) {
    const num = Number(value);
    if (value === null || value === undefined || isNaN(num)) return "-";
    const abs = Math.abs(num);
    if (abs >= 1e8) return trimZeros((num / 1e8).toFixed(2)) + "亿";
    if (abs >= 1e4) return trimZeros((num / 1e4).toFixed(2)) + "万";
    return trimZeros(num.toFixed(2));
  }

  function formatPct(value) {
    const num = Number(value);
    if (value === null || value === undefined || isNaN(num)) return "-";
    return (num > 0 ? "+" : "") + num.toFixed(2) + "%";
  }

  // 价格显示小数位：接口响应随带 price_digits（ETF 为 3，如 1.234 / +0.012），缺省 2 位
  function priceDigitsOf(payload) {
    return Y.fmt.priceDigits(payload);
  }

  function formatChange(value, digits) {
    const num = Number(value);
    if (value === null || value === undefined || isNaN(num)) return "-";
    const places = digits === 3 ? 3 : 2;
    return (num > 0 ? "+" : "") + num.toFixed(places);
  }

  // axis 触发的 tooltip：日期 + 开高低收/涨跌/量额 + 各指标线（按系列颜色）
  function tooltipHTML(params, items, digits) {
    if (!Array.isArray(params) || !params.length) return "";
    const item = (items || [])[params[0].dataIndex] || {};
    const places = digits === 3 ? 3 : 2;
    const parts = ['<div style="font-weight:600">' + (item.bar_date || params[0].axisValue || "") + "</div>"];
    parts.push(
      '<div style="margin-top:4px">开：' + formatNum(item.open, places) + "　高：" + formatNum(item.high, places) +
        "　低：" + formatNum(item.low, places) + "　收：" + formatNum(item.close, places) + "</div>"
    );
    parts.push("<div>涨跌：" + formatChange(item.change, places) + "（" + formatPct(item.pct_chg) + "）</div>");
    parts.push("<div>成交量：" + formatVol(item.vol) + "　成交额：" + formatVol(item.amount) + "</div>");
    params.forEach(function (param) {
      if (param.seriesType === "candlestick" || param.seriesName === "成交量") return;
      const value = param.value && typeof param.value === "object" ? param.value.value : param.value;
      const isVolume = param.seriesName === "VOL MA";
      parts.push(
        '<div style="margin-top:2px">' + param.marker + " " + param.seriesName + "：" +
          (isVolume ? formatVol(value) : formatNum(value, 4)) + "</div>"
      );
    });
    return parts.join("");
  }

  // ---------------------------------------------------------------------
  // 图表配置：主图（K 线 + 均线/布林带）+ 成交量 + 可切换的副图指标
  // ---------------------------------------------------------------------
  function buildOption(items, series, main, subKind, subColors, volMaColor, subLabel, priceDigits) {
    const rows = items || [];
    const data = series || {};
    const palette = subColors && subColors.length ? subColors : SUB_COLORS;
    const dates = rows.map(function (item) { return item.bar_date; });
    const output = [
      {
        name: "K线",
        type: "candlestick",
        data: rows.map(function (item) { return [item.open, item.close, item.low, item.high]; }),
        itemStyle: {
          color: COLORS.up,
          color0: COLORS.down,
          borderColor: COLORS.up,
          borderColor0: COLORS.down,
        },
      },
    ];
    (main || []).forEach(function (instance) {
      if (instance.visible === false) return;
      const values = data[instance.id];
      if (!values) return;
      if (instance.kind === "BOLL" && !Array.isArray(values)) {
        ["upper", "mid", "lower"].forEach(function (name, index) {
          output.push(line("BOLL " + name, values[name], BOLL_COLORS[index]));
        });
        return;
      }
      output.push(line(instanceLabel(instance), Array.isArray(values) ? values : [], instance.color || maColor(instance.params && instance.params.N)));
    });

    const withIndicator = !!subKind && subKind !== "VOL";
    const grids = [
      { left: 64, right: 16, top: 36, height: withIndicator ? "50%" : "58%" },
      { left: 64, right: 16, top: withIndicator ? "70%" : "76%", height: "12%" },
    ];
    const xAxes = [
      { type: "category", data: dates, boundaryGap: false, axisLine: { onZero: false } },
      { type: "category", gridIndex: 1, data: dates, axisLabel: { show: false } },
    ];
    const yAxes = [{ scale: true }, { gridIndex: 1, scale: true, axisLabel: { show: false } }];

    output.push({
      name: "成交量",
      type: "bar",
      xAxisIndex: 1,
      yAxisIndex: 1,
      data: rows.map(function (item) {
        return { value: item.vol, itemStyle: { color: item.close >= item.open ? COLORS.up : COLORS.down } };
      }),
    });
    if (data.vol_ma) output.push(line("VOL MA", data.vol_ma, volMaColor || "#1677ff", 1));

    if (withIndicator) {
      grids.push({ left: 64, right: 16, top: "84%", height: "12%" });
      xAxes.push({ type: "category", gridIndex: 2, data: dates, axisLabel: { show: false } });
      yAxes.push({ gridIndex: 2, scale: true });
      const values = data.sub || {};
      if (subKind === "MACD") {
        output.push({
          name: "MACD",
          type: "bar",
          xAxisIndex: 2,
          yAxisIndex: 2,
          data: (values.hist || []).map(function (value) {
            return { value: value, itemStyle: { color: value >= 0 ? COLORS.up : COLORS.down } };
          }),
        });
        output.push(line("DIF", values.dif, palette[0], 2));
        output.push(line("DEA", values.dea, palette[1], 2));
      } else if (subKind === "KDJ") {
        [["K", "k"], ["D", "d"], ["J", "j"]].forEach(function (pair, index) {
          output.push(line(pair[0], values[pair[1]], palette[index], 2));
        });
      } else if (subKind === "RSI") {
        [["RSI1", "rsi1"], ["RSI2", "rsi2"], ["RSI3", "rsi3"]].forEach(function (pair, index) {
          output.push(line(pair[0], values[pair[1]], palette[index], 2));
        });
      } else {
        // 自定义副图指标：单输出 DSL 序列画单线（线名取定义名）
        output.push(line(subLabel || "自定义指标", Array.isArray(values) ? values : [], palette[0], 2));
      }
    }
    const xAxisIndex = xAxes.map(function (_item, index) { return index; });
    return {
      animation: false,
      legend: { top: 0 },
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "cross" },
        formatter: function (params) { return tooltipHTML(params, rows, priceDigits); },
      },
      axisPointer: { link: [{ xAxisIndex: "all" }] },
      grid: grids,
      xAxis: xAxes,
      yAxis: yAxes,
      dataZoom: [
        { type: "inside", xAxisIndex: xAxisIndex, start: 60, end: 100 },
        { type: "slider", xAxisIndex: xAxisIndex, top: withIndicator ? "96%" : "92%", start: 60, end: 100 },
      ],
      series: output,
    };
  }

  Y.klineChart = {
    COLORS: COLORS,
    MA_COLORS: MA_COLORS,
    MA_DEFAULTS: MA_DEFAULTS,
    PERIOD_OPTIONS: PERIOD_OPTIONS,
    ADJ_OPTIONS: ADJ_OPTIONS,
    SUB_OPTIONS: SUB_OPTIONS,
    SUB_PARAM_SCHEMA: SUB_PARAM_SCHEMA,
    defaultMain: defaultMain,
    defaultSubParams: defaultSubParams,
    indicatorRequest: indicatorRequest,
    buildOption: buildOption,
    formatNum: formatNum,
    formatVol: formatVol,
    formatPct: formatPct,
    formatChange: formatChange,
    priceDigitsOf: priceDigitsOf,
    tooltipHTML: tooltipHTML,
  };

  function Kline() {
    const [market, setMarket] = React.useState("CN_A");
    const [symbol, setSymbol] = React.useState(null);
    const [options, setOptions] = React.useState([]);
    const [period, setPeriod] = React.useState("D");
    const [adjMode, setAdjMode] = React.useState("qfq");
    const [range, setRange] = React.useState([dayjs().subtract(1, "year"), dayjs()]);
    const [main, setMain] = React.useState(defaultMain);
    const [subKind, setSubKind] = React.useState("VOL");
    const [subParams, setSubParams] = React.useState(defaultSubParams);
    const [subVisible, setSubVisible] = React.useState(true);
    const [subColor, setSubColor] = React.useState(SUB_COLORS[0]);
    const [volMaColor, setVolMaColor] = React.useState("#1677ff");
    const [volMaVisible, setVolMaVisible] = React.useState(true);
    const [drawerOpen, setDrawerOpen] = React.useState(false);
    const [kline, setKline] = React.useState(null);
    const [error, setError] = React.useState(null);
    const [loading, setLoading] = React.useState(false);
    const [definitions, setDefinitions] = React.useState([]);
    const [profiles, setProfiles] = React.useState([]);
    const [templateName, setTemplateName] = React.useState("");
    const [customName, setCustomName] = React.useState("");
    const [customExpr, setCustomExpr] = React.useState("");
    const [customPanel, setCustomPanel] = React.useState("main");
    const [dryRun, setDryRun] = React.useState(null);
    const chartRef = React.useRef(null);
    const instanceRef = React.useRef(null);
    const appliedProfilesRef = React.useRef({});
    const seq = React.useRef(0);
    const canAdj = market === "CN_A";
    // 副图停用等价于「只看成交量」：请求与图表都不带指标实例
    const effectiveSub = subVisible ? subKind : "VOL";
    // 副图自定义指标：subKind 为定义 id（ind_ 前缀）时按 CUSTOM 处理；
    // 供请求、图表配置与抽屉显示使用，必须先于各 useEffect 声明
    const subKindIsCustom = !!subKind && String(subKind).indexOf("ind_") === 0;
    const subLabel = subKindIsCustom
      ? ((definitions.find(function (item) { return item.id === subKind; }) || {}).name || "自定义指标")
      : null;
    const customSubOptions = definitions
      .filter(function (item) { return !item.builtin && item.panel === "sub" && item.enabled !== 0; })
      .map(function (item) { return { value: item.id, label: item.name }; });
    const status = Y.useApi("/derived/state" + Y.qs({ market: market }), [market]);
    const notBuilt = !!error && error.indexOf("尚未构建") >= 0;

    // 港美股没有复权因子：切到非 A 股市场时强制回原始价
    React.useEffect(
      function () {
        if (!canAdj && adjMode !== "raw") setAdjMode("raw");
      },
      [canAdj, adjMode]
    );

    React.useEffect(
      function () {
        // 带 include_disabled：抽屉的管理列表需要看到已停用项（可选下拉自行按 enabled 过滤）
        Y.api("/derived/indicators" + Y.qs({ include_disabled: 1 }))
          .then(function (data) { setDefinitions((data && data.items) || []); })
          .catch(function () {});
        Y.api("/derived/profiles" + Y.qs({ market: market }))
          .then(function (data) { setProfiles((data && data.items) || []); })
          .catch(function () {});
      },
      [market]
    );

    // 默认模板：同一会话内每个「市场+周期」组合首次进入时自动套用；
    // 之后手动调整不被覆盖，返回该组合也不重复套用
    React.useEffect(
      function () {
        const key = market + "|" + period;
        if (appliedProfilesRef.current[key]) return;
        const profile = (profiles || []).find(function (item) {
          return item.is_default && item.period === period && (!item.market || item.market === market);
        });
        if (!profile) return;
        appliedProfilesRef.current[key] = true;
        applyProfile(profile.id);
      },
      [market, period, profiles]
    );

    // 重建任务结束后刷新派生层状态
    React.useEffect(
      function () {
        const onTask = function (event) {
          const payload = event.detail;
          if (payload && payload.type === "task" && payload.task_type === "derived.rebuild" &&
              ["SUCCESS", "FAILED", "KILLED"].indexOf(payload.status) >= 0) {
            status.reload();
          }
        };
        window.addEventListener("yafip-task", onTask);
        return function () { window.removeEventListener("yafip-task", onTask); };
      },
      [status.reload]
    );

    React.useEffect(
      function () {
        if (!symbol) {
          setKline(null);
          return;
        }
        const dates = Y.fmt.range(range);
        const ticket = ++seq.current;
        setLoading(true);
        setError(null);
        Y.api(
          "/derived/kline" +
            Y.qs({
              market: market,
              symbol: symbol,
              period: period,
              adj_mode: adjMode,
              start: dates.start,
              end: dates.end,
              indicators: JSON.stringify(indicatorRequest(main, effectiveSub, subParams, volMaVisible)),
            })
        )
          .then(function (data) {
            if (ticket === seq.current) setKline(data);
          })
          .catch(function (err) {
            if (ticket !== seq.current) return;
            setKline(null);
            setError(err && err.message ? err.message : String(err));
          })
          .finally(function () {
            if (ticket === seq.current) setLoading(false);
          });
      },
      [market, symbol, period, adjMode, range, main, effectiveSub, subParams, volMaVisible]
    );

    // 图表容器只在「已选标的且已构建」时渲染；依赖跟随容器挂载条件，
    // 否则首次挂载时 chartRef 为 null，echarts 实例永远建不起来，K 线区域一片空白。
    React.useEffect(
      function () {
        const echarts = window.echarts;
        const node = chartRef.current;
        if (!echarts || !node) return undefined;
        if (!instanceRef.current) instanceRef.current = echarts.init(node);
        const resize = function () { if (instanceRef.current) instanceRef.current.resize(); };
        window.addEventListener("resize", resize);
        // 容器自身尺寸变化（如侧栏折叠）也要重排；无 ResizeObserver 的环境退化为仅 window.resize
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
      [symbol, notBuilt]
    );

    React.useEffect(
      function () {
        if (instanceRef.current && kline) {
          instanceRef.current.setOption(
            buildOption(
              kline.items || [], kline.indicator_series || {}, main, effectiveSub,
              [subColor].concat(SUB_COLORS.slice(1)), volMaColor, subLabel, priceDigitsOf(kline)
            ),
            true
          );
        }
      },
      [kline, main, effectiveSub, subColor, volMaColor, subLabel]
    );

    async function search(keyword) {
      if (!keyword) return;
      try {
        const data = await Y.api("/data/instruments" + Y.qs({ market: market, page_size: 20, keyword: keyword }));
        setOptions(
          (data.items || []).map(function (item) {
            return { value: item.symbol, label: Y.fmt.instrumentLabel(item) };
          })
        );
      } catch (err) {
        /* 搜索失败静默 */
      }
    }

    function rebuild() {
      antd.Modal.confirm({
        title: "重建派生数据",
        content:
          "将按当前原始行情全量重建 " + market + " 的派生数据（日/周/月/季/年五个周期）。" +
          "重建期间请勿提交其他写操作，进度可在任务详情中查看。",
        okText: "开始重建",
        cancelText: "取消",
        onOk: async function () {
          try {
            const data = await Y.api("/derived/rebuild", { method: "POST", body: { scope: "market", market: market } });
            antd.message.success("重建任务已提交");
            window.location.hash = "#/tasks/" + data.task_id;
          } catch (err) {
            Y.notifyError(err);
          }
        },
      });
    }

    function exportCsv() {
      const dates = Y.fmt.range(range);
      window.open(
        "/api/derived/export" +
          Y.qs({
            market: market,
            symbols: symbol,
            period: period,
            adj_mode: adjMode,
            start: dates.start,
            end: dates.end,
            indicators: JSON.stringify(indicatorRequest(main, effectiveSub, subParams, volMaVisible)),
          }),
        "_blank"
      );
    }

    function updateMain(id, patch) {
      // InputNumber 清空时 onChange 收到 null：保留上一个有效周期，避免把 N:null 发给后端
      if (patch && patch.params && patch.params.N === null) return;
      setMain(
        main.map(function (instance) {
          return instance.id === id ? Object.assign({}, instance, patch) : instance;
        })
      );
    }

    function updateSubParam(kind, name, value) {
      if (value === null || value === undefined) return;
      setSubParams(
        Object.assign({}, subParams, {
          [kind]: Object.assign({}, subParams[kind] || {}, { [name]: value }),
        })
      );
    }

    function addMain(kind, defId, definitionList) {
      const used = {};
      main.forEach(function (instance) { used[instance.id] = true; });
      let instance;
      if (kind === "MA") {
        // 默认 8 条都在用时不能退回 id=ma20（会与已有实例重复导致后端 400），
        // 在合法窗口 5–250 内找第一个未使用的周期。
        let n = MA_DEFAULTS.find(function (value) { return !used["ma" + value]; });
        if (n === undefined) {
          for (let candidate = 5; candidate <= 250; candidate += 1) {
            if (!used["ma" + candidate]) { n = candidate; break; }
          }
        }
        if (n === undefined) {
          antd.message.info("均线数量已达上限（5–250）");
          return;
        }
        instance = { id: "ma" + n, kind: "MA", params: { N: n }, visible: true };
      } else if (kind === "BOLL") {
        if (used.boll) return;
        instance = { id: "boll", kind: "BOLL", params: { N: 20, K: 2 }, visible: true };
      } else {
        const definition = (definitionList || definitions).find(function (item) { return item.id === defId; });
        if (!definition) return;
        const customId = "c_" + definition.id;
        if (used[customId]) {
          antd.message.info("该自定义指标已在主图中");
          return;
        }
        instance = { id: customId, kind: "CUSTOM", def_id: definition.id, name: definition.name, visible: true };
      }
      setMain(main.concat([instance]));
    }

    function applyProfile(id) {
      const profile = profiles.find(function (item) { return item.id === id; });
      if (!profile) return;
      setMain((profile.main_json && profile.main_json.length ? profile.main_json : defaultMain()).map(function (instance) {
        return Object.assign({ visible: true }, instance);
      }));
      // 模板里的副图实例携带参数、可见性与颜色；兼容只有 kind 的旧模板
      const subInstances = Array.isArray(profile.sub_json) ? profile.sub_json : [];
      const subItem = subInstances.find(function (item) {
        if (!item) return false;
        if (item.kind === "CUSTOM" && item.def_id) return true;
        return SUB_OPTIONS.some(function (option) { return option.value === item.kind; });
      });
      const volItem = subInstances.find(function (item) { return item && item.kind === "VOL_MA"; });
      if (subItem) {
        setSubKind(subItem.kind === "CUSTOM" ? subItem.def_id : subItem.kind);
        if (subItem.kind !== "VOL" && subItem.kind !== "CUSTOM" && subItem.params) {
          setSubParams(function (previous) {
            return Object.assign({}, previous, { [subItem.kind]: subItem.params });
          });
        }
        if (typeof subItem.visible === "boolean") setSubVisible(subItem.visible);
        if (subItem.color) setSubColor(subItem.color);
      }
      if (volItem) {
        if (typeof volItem.visible === "boolean") setVolMaVisible(volItem.visible);
        if (volItem.color) setVolMaColor(volItem.color);
        if (volItem.params) {
          setSubParams(function (previous) {
            return Object.assign({}, previous, { VOL_MA: volItem.params });
          });
        }
      }
      if (profile.period) setPeriod(profile.period);
      if (profile.adj_mode && (profile.adj_mode === "raw" || canAdj)) setAdjMode(profile.adj_mode);
    }

    async function saveProfile() {
      try {
        const data = await Y.api("/derived/profiles", {
          method: "POST",
          body: {
            name: templateName || "K线模板",
            market: market,
            period: period,
            adj_mode: adjMode,
            main_json: main,
            sub_json: [
              subKindIsCustom
                ? { id: "sub", kind: "CUSTOM", def_id: subKind, visible: subVisible, color: subColor }
                : { id: "sub", kind: subKind, params: subParams[subKind] || {}, visible: subVisible, color: subColor },
              { id: "vol_ma", kind: "VOL_MA", params: subParams.VOL_MA, color: volMaColor, visible: volMaVisible },
            ],
            is_default: true,
          },
        });
        setProfiles(profiles.filter(function (item) { return item.id !== data.id; }).concat([data]));
        setTemplateName("");
        antd.message.success("看盘模板已保存为该周期的默认模板");
      } catch (err) {
        Y.notifyError(err);
      }
    }

    async function runDryRun() {
      try {
        const data = await Y.api("/derived/indicators/dry-run", {
          method: "POST",
          body: { expr: customExpr, panel: customPanel },
        });
        setDryRun({ ok: true, text: "表达式可用，最近样本值：" + data.sample[data.sample.length - 1] });
      } catch (err) {
        setDryRun({ ok: false, text: err && err.message ? err.message : String(err) });
      }
    }

    async function saveCustom() {
      try {
        const data = await Y.api("/derived/indicators", {
          method: "POST",
          body: { name: customName, expr: customExpr, panel: customPanel },
        });
        setDefinitions(definitions.concat([data]));
        setCustomName("");
        setCustomExpr("");
        setDryRun(null);
        // state 更新是异步的，显式传入含新定义的列表，否则这里找不到刚保存的定义
        if (customPanel === "main") addMain("CUSTOM", data.id, definitions.concat([data]));
        antd.message.success("自定义指标已保存");
      } catch (err) {
        Y.notifyError(err);
      }
    }

    async function toggleCustom(id, value) {
      try {
        const data = await Y.api("/derived/indicators/" + id, { method: "PUT", body: { enabled: value } });
        setDefinitions(definitions.map(function (item) { return item.id === id ? data : item; }));
        antd.message.success(value ? "指标已启用" : "指标已停用");
      } catch (err) {
        Y.notifyError(err);
      }
    }

    function removeCustom(id) {
      antd.Modal.confirm({
        title: "删除自定义指标",
        content: "删除为软删除（停用），指标不再出现在可选列表；已保存模板中的引用会显示为不可用。",
        okText: "删除",
        cancelText: "取消",
        onOk: async function () {
          try {
            await Y.api("/derived/indicators/" + id, { method: "DELETE" });
            setDefinitions(definitions.map(function (item) { return item.id === id ? Object.assign({}, item, { enabled: 0 }) : item; }));
            setMain(main.filter(function (item) { return item.def_id !== id; }));
            if (subKind === id) setSubKind("VOL");
            antd.message.success("指标已删除");
          } catch (err) {
            Y.notifyError(err);
          }
        },
      });
    }

    const statusData = status.data;
    const periodProfiles = profiles.filter(function (item) {
      return item.period === period && (!item.market || item.market === market);
    });
    const customOptions = definitions
      .filter(function (item) { return !item.builtin && item.panel === "main" && item.enabled !== 0; })
      .map(function (item) { return { value: item.id, label: item.name }; });
    const customDefs = definitions.filter(function (item) { return !item.builtin; });
    const items = (kline && kline.items) || [];
    const lastPartial = items.length ? items[items.length - 1].is_partial === 1 : false;

    return html`
      <div>
        <${Y.PageHeader}
          title="K线分析"
          subtitle="前复权 K 线与实时指标（指标口径对标富途）；派生数据由重建任务生成，日 K 增量后需手动重建"
          extra=${html`
            <${antd.Space}>
              <${antd.Button} onClick=${rebuild} icon=${React.createElement(icons.ReloadOutlined)}>重建派生数据<//>
              <${antd.Button} onClick=${exportCsv} disabled=${!symbol} icon=${React.createElement(icons.DownloadOutlined)}>导出 CSV<//>
            <//>
          `}
        />

        ${statusData && !statusData.built
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="warning"
              showIcon
              message="派生数据尚未构建"
              description="请先点击「重建派生数据」，任务完成后即可查看 K 线与指标。"
            />`
          : statusData && statusData.stale
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="warning"
              showIcon
              message="派生数据已过期"
              description=${"有 " + (statusData.periods && statusData.periods.D ? statusData.periods.D.stale : 0) +
                " 只标的的原始行情或构建口径（指标/指纹算法升级）在上次重建后有变化，请重新执行「重建派生数据」。"}
            />`
          : statusData
          ? html`<${antd.Tag} color="green">派生数据正常（构建于 ${Y.fmt.time(statusData.periods && statusData.periods.D ? statusData.periods.D.last_built_at : "")}）<//>`
          : null}
        ${notBuilt
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="warning"
              showIcon
              message="该标的的派生数据尚未构建"
              description="重建任务只覆盖重建时已有行情的标的；新抓取的标的需要重新执行「重建派生数据」。"
              action=${html`<${antd.Button} size="small" onClick=${rebuild}>重建派生数据<//>`}
            />`
          : null}
        ${error && !notBuilt
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="error"
              showIcon
              message="K 线加载失败"
              description=${error}
            />`
          : null}
        ${kline && kline.stale
          ? html`<${antd.Alert} style=${{ marginBottom: 12 }} type="warning" showIcon message="原始行情已更新，图中的派生数据可能不是最新，请重建后再看。" />`
          : null}
        ${kline && kline.indicator_errors && kline.indicator_errors.length
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="warning"
              showIcon
              message="部分指标未显示"
              description=${kline.indicator_errors.map(function (item) { return item.message; }).join("；")}
            />`
          : null}

        <${antd.Card} style=${{ marginBottom: 12 }}>
          <${antd.Space} wrap>
            <${antd.Select}
              style=${{ width: 100 }}
              value=${market}
              onChange=${function (value) { setMarket(value); setSymbol(null); setOptions([]); }}
              options=${[
                { value: "CN_A", label: "A股" },
                { value: "HK", label: "港股" },
                { value: "US", label: "美股" },
              ]}
            />
            <${antd.Select}
              showSearch
              value=${symbol}
              placeholder="输入代码或名称搜索，如 600519"
              style=${{ width: 300 }}
              filterOption=${false}
              onSearch=${search}
              onChange=${setSymbol}
              options=${options}
              notFoundContent="输入关键字搜索"
            />
            <${antd.Segmented} value=${period} onChange=${setPeriod} options=${PERIOD_OPTIONS} />
            <${antd.Segmented}
              value=${adjMode}
              onChange=${setAdjMode}
              options=${canAdj ? ADJ_OPTIONS : [{ label: "原始", value: "raw" }]}
            />
            <${antd.DatePicker.RangePicker} value=${range} onChange=${setRange} />
            <${antd.Segmented} value=${subKind} onChange=${setSubKind} options=${SUB_OPTIONS} />
            <${antd.Select}
              style=${{ width: 160 }}
              placeholder="自定义副图"
              value=${subKindIsCustom ? subKind : null}
              onChange=${function (value) { setSubKind(value || "VOL"); }}
              allowClear
              options=${customSubOptions}
              notFoundContent="暂无副图自定义指标"
            />
            <${antd.Button} icon=${React.createElement(icons.SlidersOutlined)} onClick=${function () { setDrawerOpen(true); }}>
              指标设置
            <//>
            <${antd.Select}
              style=${{ width: 160 }}
              placeholder="看盘模板"
              value=${null}
              onChange=${applyProfile}
              options=${periodProfiles.map(function (item) {
                return { value: item.id, label: (item.is_default ? "★ " : "") + item.name };
              })}
            />
          <//>
        <//>

        <${antd.Card}
          extra=${html`<${antd.Tag}>指标自 ${kline ? kline.indicator_start : "2005-01-01"} 起显示<//>`}
        >
          ${!symbol
            ? html`<${Y.EmptyNote}>请先搜索并选择一只标的<//>`
            : notBuilt
            ? html`<${Y.EmptyNote}>该标的还没有派生数据<//>`
            : html`
                <div ref=${chartRef} style=${{ height: 600, opacity: loading ? 0.5 : 1 }}></div>
                ${lastPartial
                  ? html`<${antd.Alert}
                      style=${{ marginTop: 8 }}
                      type="info"
                      showIcon
                      message="最后一根 K 线是未结束的残周期"
                      description="当前周期尚未走完，周期的高低收与指标值会随后续行情变化。"
                    />`
                  : null}
                ${period === "Y" || period === "Q"
                  ? html`<${antd.Alert}
                      style=${{ marginTop: 8 }}
                      type="info"
                      showIcon
                      message="该周期历史不足"
                      description="年线、季线的 K 线数量很少，长周期指标（如 MA250）没有取值属正常。"
                    />`
                  : null}
              `}
        <//>

        <${antd.Drawer}
          title="指标设置与看盘模板"
          width=${460}
          open=${drawerOpen}
          onClose=${function () { setDrawerOpen(false); }}
        >
          <${antd.Typography.Title} level=${5}>主图指标<//>
          ${main.map(function (instance) {
              return html`
                <div key=${instance.id} style=${{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
                  <${antd.Switch}
                    size="small"
                    checked=${instance.visible !== false}
                    onChange=${function (value) { updateMain(instance.id, { visible: value }); }}
                  />
                  <span style=${{ width: 96 }}>${instanceLabel(instance)}</span>
                  ${instance.kind === "MA"
                    ? html`<${antd.InputNumber}
                        size="small"
                        min=${5}
                        max=${250}
                        precision=${0}
                        value=${instance.params && instance.params.N}
                        onChange=${function (value) { updateMain(instance.id, { params: { N: value } }); }}
                      />`
                    : null}
                  ${instance.kind === "BOLL"
                    ? html`<span style=${{ fontSize: 12, color: "#6b7280" }}>
                        N=${instance.params && instance.params.N !== undefined ? instance.params.N : 20}
                        K=${instance.params && instance.params.K !== undefined ? instance.params.K : 2}
                      </span>`
                    : null}
                  <input
                    type="color"
                    value=${instance.color || (instance.kind === "MA" ? maColor(instance.params && instance.params.N) : EXTRA_COLORS[0])}
                    onChange=${function (event) { updateMain(instance.id, { color: event.target.value }); }}
                  />
                  <${antd.Button}
                    size="small"
                    type="link"
                    danger
                    onClick=${function () { setMain(main.filter(function (item) { return item.id !== instance.id; })); }}
                  >
                    删除
                  <//>
                </div>
              `;
            })}
          <${antd.Space} style=${{ marginBottom: 16 }}>
            <${antd.Button} size="small" icon=${React.createElement(icons.PlusOutlined)} onClick=${function () { addMain("MA"); }}>
              添加均线
            <//>
            <${antd.Button} size="small" icon=${React.createElement(icons.PlusOutlined)} onClick=${function () { addMain("BOLL"); }}>
              添加 BOLL
            <//>
            <${antd.Select}
              size="small"
              style=${{ width: 160 }}
              placeholder="添加自定义指标"
              value=${null}
              onChange=${function (value) { addMain("CUSTOM", value); }}
              options=${customOptions}
            />
          <//>

          <${antd.Typography.Title} level=${5}>副图指标实例<//>
          <div style=${{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
            <${antd.Switch} size="small" checked=${volMaVisible} onChange=${setVolMaVisible} />
            <span style=${{ width: 96 }}>VOL_MA</span>
            <${antd.InputNumber}
              size="small"
              min=${2}
              max=${250}
              precision=${0}
              style=${{ width: 90 }}
              value=${subParams.VOL_MA && subParams.VOL_MA.N}
              onChange=${function (value) { updateSubParam("VOL_MA", "N", value); }}
            />
            <input
              type="color"
              value=${volMaColor}
              onChange=${function (event) { setVolMaColor(event.target.value); }}
            />
            <span style=${{ fontSize: 12, color: "#6b7280" }}>成交量均线（成交量副图）</span>
          </div>
          ${subKind !== "VOL"
            ? html`
                <div style=${{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", marginBottom: 16 }}>
                  <${antd.Switch} size="small" checked=${subVisible} onChange=${setSubVisible} />
                  <span style=${{ width: 96 }}>${subKindIsCustom ? subLabel : subKind}</span>
                  ${Object.keys(SUB_PARAM_SCHEMA[subKind] || {}).map(function (name) {
                    const meta = SUB_PARAM_SCHEMA[subKind][name];
                    return html`
                      <span key=${name} style=${{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                        <span style=${{ fontSize: 12, color: "#6b7280" }}>${name}</span>
                        <${antd.InputNumber}
                          size="small"
                          min=${meta.min}
                          max=${meta.max}
                          precision=${0}
                          style=${{ width: 78 }}
                          value=${(subParams[subKind] || {})[name]}
                          onChange=${function (value) { updateSubParam(subKind, name, value); }}
                        />
                      </span>
                    `;
                  })}
                  ${subKind === "MACD" && (subParams.MACD.fast || 0) >= (subParams.MACD.slow || 0)
                    ? html`<span style=${{ fontSize: 12, color: "#f5222d" }}>快线周期应小于慢线周期</span>`
                    : null}
                  <input
                    type="color"
                    value=${subColor}
                    onChange=${function (event) { setSubColor(event.target.value); }}
                  />
                </div>
              `
            : null}

          <${antd.Typography.Title} level=${5}>看盘模板（按周期独立保存）<//>
          <${antd.Space} style=${{ marginBottom: 16 }}>
            <${antd.Input}
              style=${{ width: 200 }}
              placeholder="模板名称"
              value=${templateName}
              onChange=${function (event) { setTemplateName(event.target.value); }}
            />
            <${antd.Button} icon=${React.createElement(icons.SaveOutlined)} onClick=${saveProfile}>保存为模板<//>
          <//>

          <${antd.Typography.Title} level=${5}>自定义指标<//>
          <${antd.Space} direction="vertical" style=${{ width: "100%", marginBottom: 8 }}>
            <${antd.Input} placeholder="名称，如 乖离率" value=${customName} onChange=${function (event) { setCustomName(event.target.value); }} />
            <${antd.Input} placeholder="表达式，如 CLOSE/MA(CLOSE,20)-1" value=${customExpr} onChange=${function (event) { setCustomExpr(event.target.value); }} />
            <${antd.Segmented}
              value=${customPanel}
              onChange=${setCustomPanel}
              options=${[{ label: "主图", value: "main" }, { label: "副图", value: "sub" }]}
            />
            <${antd.Space}>
              <${antd.Button} onClick=${runDryRun}>校验表达式<//>
              <${antd.Button} type="primary" onClick=${saveCustom}>保存指标<//>
            <//>
            ${dryRun
              ? html`<${antd.Alert} type=${dryRun.ok ? "success" : "error"} showIcon message=${dryRun.text} />`
              : null}
          <//>
          <${antd.Typography.Title} level=${5}>自定义指标管理<//>
          ${customDefs.length === 0
            ? html`<${antd.Typography.Paragraph} type="secondary">暂无自定义指标<//>`
            : customDefs.map(function (item) {
                return html`
                  <div key=${item.id} style=${{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
                    <${antd.Switch}
                      size="small"
                      checked=${item.enabled !== 0}
                      onChange=${function (value) { toggleCustom(item.id, value); }}
                    />
                    <span style=${{ width: 96, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>${item.name}</span>
                    <${antd.Tag} style=${{ margin: 0 }}>${item.panel === "main" ? "主图" : "副图"}<//>
                    <span style=${{ flex: 1, fontSize: 12, color: "#6b7280", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>${item.expr}</span>
                    <${antd.Button} size="small" type="link" danger onClick=${function () { removeCustom(item.id); }}>删除<//>
                  </div>
                `;
              })}
          <${antd.Typography.Paragraph} type="secondary">
            支持函数：REF / MA / EMA / SMA / STD / HHV / LLV / CROSS / ABS / MAX / MIN，字段：CLOSE / OPEN / HIGH / LOW / VOL / AMOUNT / DI。
          <//>
        <//>
      </div>
    `;
  }

  Y.pages.data_kline = Kline;
})();
