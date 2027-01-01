(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;

  const MARKETS = [
    { value: "CN_A", label: "A股" },
    { value: "HK", label: "港股" },
    { value: "US", label: "美股" },
  ];

  // 精选 ETF 历史回填：起点给早于任何 ETF 上市日的日期，后端按各自上市日收窄、逐只取全历史
  const ETF_BACKFILL_START = "2003-12-01";
  const ETF_CATEGORY_COLORS = {
    "跨境指数": "geekblue",
    "红利": "volcano",
    "A股宽基": "blue",
    "扩展·黄金": "gold",
    "扩展·行业主题": "purple",
    "扩展·债券商品": "cyan",
  };

  // 本机日期（ISO）：offsetDays 为相对今天的偏移
  function localDate(offsetDays) {
    const now = new Date();
    now.setDate(now.getDate() + offsetDays);
    const pad = function (value) { return (value < 10 ? "0" : "") + value; };
    return now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" + pad(now.getDate());
  }

  // 精选 ETF 弹窗：默认勾选全部「可导入且未在白名单」的
  function defaultEtfSelection(catalog) {
    return ((catalog && catalog.items) || [])
      .filter(function (item) { return item.state === "available" && !item.in_whitelist; })
      .map(function (item) { return item.symbol; });
  }

  // 需要回填历史的 ETF：已在白名单，且没有行情或行情止于水位之前（增量只从水位往后抓）
  function etfBackfillTargets(catalog) {
    return ((catalog && catalog.items) || [])
      .filter(function (item) { return item.needs_backfill; })
      .map(function (item) { return item.symbol; });
  }

  function etfStateTag(row) {
    if (row.state === "missing") {
      return html`<${antd.Tag} title=${row.hint || ""}>未同步元数据<//>`;
    }
    if (row.state === "not_etf") {
      return html`<${antd.Tag} color="red" title=${row.hint || ""}>不是 ETF<//>`;
    }
    if (row.in_whitelist && row.needs_backfill) {
      return html`<${antd.Tag} color="orange">已入白名单 · 待回填历史<//>`;
    }
    if (row.in_whitelist) {
      return html`<${antd.Tag} color="green">已入白名单 · 历史到 ${row.bars ? row.bars.last_date : "-"}<//>`;
    }
    return html`<${antd.Tag} color="blue">可导入<//>`;
  }

  const ETF_COLUMNS = [
    {
      title: "分类",
      dataIndex: "category",
      width: 120,
      render: (v) => html`<${antd.Tag} color=${ETF_CATEGORY_COLORS[v] || "default"}>${v}<//>`,
    },
    {
      title: "主题 / 标的",
      dataIndex: "theme",
      width: 260,
      render: function (v, row) {
        return html`<div>
          <div style=${{ fontWeight: 600 }}>${v}</div>
          <div className="mono" style=${{ fontSize: 12 }}>${row.symbol}${row.name ? " " + row.name : ""}</div>
        <//>`;
      },
    },
    { title: "跟踪基准", dataIndex: "benchmark", render: (v) => v || "-" },
    { title: "状态", key: "state", width: 190, render: function (_v, row) { return etfStateTag(row); } },
  ];

  // 精选 ETF 弹窗（展示组件）：状态由白名单页持有；单独成组件便于冒烟测试直接渲染模板
  // props: catalog / loading / selected / result / busy / onClose / onSelect / onImport / onBackfill / onDismissResult
  function EtfCatalogModal(props) {
    const catalog = props.catalog;
    const items = (catalog && catalog.items) || [];
    const selected = props.selected || [];
    const result = props.result;
    const invalid = (result && result.invalid) || [];
    const targets = etfBackfillTargets(catalog);
    return html`
      <${antd.Modal} title="精选 ETF" open=${true} width=${900} footer=${null} onCancel=${props.onClose}>
        ${catalog && !catalog.meta_synced
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type="warning"
              showIcon
              message="元数据里还没有 ETF 名单"
              description="请先到「任务提交」运行「元数据全量同步」（会同时同步股票与全部场内 ETF），完成后再回来导入。清单之外的任何 ETF 也可以用「新增标的」按代码或名称搜索加入。"
            />`
          : null}
        ${result
          ? html`<${antd.Alert}
              style=${{ marginBottom: 12 }}
              type=${invalid.length ? "warning" : "success"}
              showIcon
              closable
              onClose=${props.onDismissResult}
              message=${"已新增 " + (result.added || []).length + " 只" +
                ((result.existed || []).length ? "，已在白名单 " + result.existed.length + " 只" : "") +
                (invalid.length ? "，无法导入 " + invalid.length + " 只" : "")}
              description=${invalid.map(function (item) { return item.symbol + "：" + item.error; }).join("；")}
            />`
          : null}
        <div className="empty-note" style=${{ marginBottom: 8 }}>
          ${catalog
            ? "共 " + catalog.counts.total + " 只 · 可导入 " + catalog.counts.available +
              " · 已在白名单 " + catalog.counts.in_whitelist +
              " · 历史待回填 " + catalog.counts.needs_backfill +
              (catalog.watermark ? "（日K水位 " + catalog.watermark + "）" : "")
            : (props.loading ? "加载中..." : "")}
          　清单只收规模/流动性好的代表标的；货币 ETF、LOF、REITs 不收。
        </div>
        <${antd.Table}
          rowKey="symbol"
          size="small"
          loading=${!!props.loading}
          dataSource=${items}
          columns=${ETF_COLUMNS}
          pagination=${false}
          scroll=${{ y: 380 }}
          rowSelection=${{
            selectedRowKeys: selected,
            onChange: props.onSelect,
            getCheckboxProps: function (row) {
              // 已在白名单、不在元数据里、或不是 ETF 的行不可勾选
              return { disabled: row.in_whitelist || row.state !== "available" };
            },
          }}
        />
        <div style=${{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap", marginTop: 12 }}>
          <span className="empty-note">
            导入后日常「日K增量同步」会自动带上 ETF；新加入的 ETF 需回填一次历史才有 K 线（回填后请运行「派生数据重建」）。
          </span>
          <${antd.Space}>
            <${antd.Button} onClick=${props.onClose}>关闭<//>
            <${antd.Button}
              onClick=${props.onBackfill}
              disabled=${!targets.length}
              title=${!targets.length ? "已入白名单的 ETF 历史都是最新的" : "逐只取全历史，不改水位"}
            >
              回填历史（${targets.length}）
            <//>
            <${antd.Button} type="primary" loading=${!!props.busy} disabled=${!selected.length} onClick=${props.onImport}>
              导入所选（${selected.length}）
            <//>
          <//>
        </div>
      <//>
    `;
  }

  function Whitelist() {
    const [market, setMarket] = React.useState("CN_A");
    const summary = Y.useApi(
      function () { return Y.api("/whitelist/config" + Y.qs({ market: market })); },
      [market],
      15000
    );
    const [ruleForm] = antd.Form.useForm();
    const [memberForm] = antd.Form.useForm();
    const [saving, setSaving] = React.useState(false);
    const [running, setRunning] = React.useState(false);

    const [page, setPage] = React.useState(1);
    const [pageSize, setPageSize] = React.useState(20);
    const [keyword, setKeyword] = React.useState("");
    const [memberData, setMemberData] = React.useState({ items: [], total: 0 });
    const [memberLoading, setMemberLoading] = React.useState(false);
    const [memberModal, setMemberModal] = React.useState(null);
    const [memberSaving, setMemberSaving] = React.useState(false);
    const [symbolOptions, setSymbolOptions] = React.useState([]);
    const [symbolSearching, setSymbolSearching] = React.useState(false);
    const symbolTimer = React.useRef(null);
    const modalMarket = antd.Form.useWatch("market", memberForm);

    // 精选 ETF 弹窗：清单（含每只的状态）、勾选、导入结果
    const [etfOpen, setEtfOpen] = React.useState(false);
    const [etfCatalog, setEtfCatalog] = React.useState(null);
    const [etfLoading, setEtfLoading] = React.useState(false);
    const [etfSelected, setEtfSelected] = React.useState([]);
    const [etfBusy, setEtfBusy] = React.useState(false);
    const [etfResult, setEtfResult] = React.useState(null);

    const cfg = summary.data || {};

    React.useEffect(
      function () {
        if (!summary.data) return;
        ruleForm.setFieldsValue({ value: summary.data.threshold_yi });
      },
      [summary.data]
    );

    function resetSymbolSearch() {
      if (symbolTimer.current) {
        clearTimeout(symbolTimer.current);
        symbolTimer.current = null;
      }
      setSymbolOptions([]);
      setSymbolSearching(false);
    }

    async function fetchSymbolOptions(nextMarket, keyword) {
      const text = String(keyword || "").trim();
      if (!nextMarket || !text) {
        setSymbolOptions([]);
        return;
      }
      try {
        setSymbolSearching(true);
        const data = await Y.api(
          "/data/instruments" +
            Y.qs({ market: nextMarket, keyword: text, page_size: 20 })
        );
        setSymbolOptions(
          (data.items || []).map(function (item) {
            return { value: item.symbol, label: Y.fmt.instrumentLabel(item) };
          })
        );
      } catch (error) {
        setSymbolOptions([]);
      } finally {
        setSymbolSearching(false);
      }
    }

    function onSymbolSearch(keyword) {
      const nextMarket = modalMarket || market;
      if (symbolTimer.current) clearTimeout(symbolTimer.current);
      symbolTimer.current = setTimeout(function () {
        fetchSymbolOptions(nextMarket, keyword);
      }, 250);
    }

    // 弹窗内切换市场时，清空旧候选和已选标的，避免跨市场误提交
    React.useEffect(
      function () {
        if (!memberModal || memberModal.mode !== "add") return;
        memberForm.setFieldsValue({ symbol: undefined });
        resetSymbolSearch();
      },
      [modalMarket]
    );

    async function loadMembers(nextPage, nextKeyword, nextPageSize) {
      const size = nextPageSize || pageSize;
      setMemberLoading(true);
      try {
        const data = await Y.api(
          "/whitelist/members" +
            Y.qs({
              market: market,
              page_number: nextPage,
              page_size: size,
              keyword: nextKeyword || "",
            })
        );
        setMemberData(data);
      } catch (error) {
        Y.notifyError(error);
      } finally {
        setMemberLoading(false);
      }
    }

    React.useEffect(
      function () {
        setPage(1);
        loadMembers(1, "");
      },
      [market]
    );

    async function saveRule() {
      try {
        const values = await ruleForm.validateFields();
        setSaving(true);
        // 规则键沿用 threshold：按亿元输入，内部转万元
        const threshold_wan = Number(values.value) * 10000;
        await Y.api("/whitelist/config", {
          method: "PUT",
          body: { threshold_wan: threshold_wan },
        });
        antd.message.success("白名单门槛已保存");
        summary.reload();
      } catch (error) {
        if (error && error.errorFields) return;
        Y.notifyError(error);
      } finally {
        setSaving(false);
      }
    }

    function updateWhitelist() {
      if (market !== "CN_A") {
        antd.message.info("港美股无市值数据源，白名单需手工维护");
        return;
      }
      // 输入框为空时回退到已加载的配置门槛（默认 200 亿），不能再用旧的 50 亿兜底：
      // 白名单只进不出，误按低门槛提交会把大量标永久加入。
      const fieldValue = ruleForm.getFieldValue && ruleForm.getFieldValue("value");
      const thresholdYi = fieldValue === undefined || fieldValue === null || fieldValue === ""
        ? cfg.threshold_yi
        : fieldValue;
      if (thresholdYi === undefined || thresholdYi === null || !Number.isFinite(Number(thresholdYi))) {
        antd.message.warning("门槛尚未加载，请稍后重试或先保存门槛");
        return;
      }
      const threshold_wan = Number(thresholdYi) * 10000;
      Y.confirm(
        "更新白名单",
        "将读取「" + market + "」最新市值指标（total_mv），按门槛 > " + Y.fmt.num(threshold_wan) +
          " 万元只进不出更新明细；不删除任何条目。确认运行？",
        async function () {
          try {
            setRunning(true);
            const data = await Y.api("/tasks", {
              method: "POST",
              body: {
                task_type: "whitelist.update",
                executor: "tushare.whitelist.update",
                market: market,
                params: { metric: "total_mv", op: ">", value: threshold_wan },
              },
            });
            antd.Modal.success({
              title: "白名单任务已提交",
              content: "任务 ID：" + data.task_id + "。规则只新增/更新，不删除条目；删除只能人工。",
              okText: "查看任务",
              onOk: function () {
                window.location.hash = "#/tasks/" + data.task_id;
              },
            });
            setTimeout(function () {
              summary.reload();
              loadMembers(page, keyword);
            }, 4000);
          } catch (error) {
            Y.notifyError(error);
          } finally {
            setRunning(false);
          }
        }
      );
    }

    function search() {
      setPage(1);
      loadMembers(1, keyword);
    }

    function resetSearch() {
      setKeyword("");
      setPage(1);
      loadMembers(1, "");
    }

    function openAddMember() {
      resetSymbolSearch();
      setMemberModal({ mode: "add" });
      memberForm.resetFields();
      memberForm.setFieldsValue({ market: market, symbol: "", reason: "" });
    }

    function openEditMember(row) {
      resetSymbolSearch();
      setMemberModal({ mode: "edit", row: row });
      memberForm.setFieldsValue({ market: row.market, symbol: row.symbol, reason: row.reason || "" });
    }

    async function saveMember() {
      if (!memberModal) return;
      try {
        const values = await memberForm.validateFields();
        setMemberSaving(true);
        if (memberModal.mode === "edit") {
          await Y.api(
            "/whitelist/members/" + encodeURIComponent(memberModal.row.symbol) + Y.qs({ market: values.market }),
            { method: "PUT", body: { market: values.market, reason: values.reason || "" } }
          );
        } else {
          await Y.api("/whitelist/members", {
            method: "POST",
            body: { market: values.market, symbol: values.symbol, reason: values.reason || "" },
          });
        }
        antd.message.success(memberModal.mode === "edit" ? "标的已更新" : "标的已新增");
        setMemberModal(null);
        resetSymbolSearch();
        summary.reload();
        loadMembers(memberModal.mode === "add" ? 1 : page, keyword);
      } catch (error) {
        if (error && error.errorFields) return;
        Y.notifyError(error);
      } finally {
        setMemberSaving(false);
      }
    }

    function removeMember(row) {
      Y.confirm(
        "删除标的（只进不出）",
        "将从「" + row.market + "」白名单删除 " + row.symbol + "（" + (row.name || "-") +
          "），并写入审计日志。规则任务不会重新加入它；如需再入名单请手工新增。确认删除？",
        async function () {
          try {
            await Y.api(
              "/whitelist/members/" + encodeURIComponent(row.symbol) + Y.qs({ market: row.market }),
              { method: "DELETE" }
            );
            antd.message.success("已删除（已记审计）");
            const nextPage = (memberData.items || []).length === 1 && page > 1 ? page - 1 : page;
            setPage(nextPage);
            summary.reload();
            loadMembers(nextPage, keyword);
          } catch (error) {
            Y.notifyError(error);
          }
        }
      );
    }

    // ---- 精选 ETF：导入白名单 + 回填历史 ----------------------------------
    async function loadEtfCatalog() {
      setEtfLoading(true);
      try {
        const data = await Y.api("/whitelist/etf-catalog" + Y.qs({ market: market }));
        setEtfCatalog(data);
        setEtfSelected(defaultEtfSelection(data));
      } catch (error) {
        Y.notifyError(error);
      } finally {
        setEtfLoading(false);
      }
    }

    async function openEtfCatalog() {
      setEtfResult(null);
      setEtfCatalog(null);
      setEtfSelected([]);
      setEtfOpen(true);
      await loadEtfCatalog();
    }

    async function importEtf() {
      if (!etfSelected.length) return;
      setEtfBusy(true);
      try {
        // 逐只走手工新增的门禁与审计；无法导入的（不在元数据里等）在结果里明确列出
        const data = await Y.api("/whitelist/etf-catalog/import", {
          method: "POST",
          body: { market: market, symbols: etfSelected },
        });
        setEtfResult(data);
        await loadEtfCatalog();
        summary.reload();
        setPage(1);
        loadMembers(1, keyword);
      } catch (error) {
        Y.notifyError(error);
      } finally {
        setEtfBusy(false);
      }
    }

    function backfillEtf() {
      const symbols = etfBackfillTargets(etfCatalog);
      if (!symbols.length) return;
      Y.confirm(
        "回填 ETF 历史",
        "将对 " + symbols.length + " 只已入白名单的 ETF 逐只取全历史（起点自动收窄到各自上市日，截止到昨日）：" +
          "按「日K指定区间同步」提交，不改水位、不动股票数据。" +
          "入库以交易日为单元、耗时与年数成正比（全历史约 1 万个单元）：默认节流设置下约 1 小时，可在任务页看进度；" +
          "着急的话先到「系统设置」把「单任务 CPU 占空比」和「全局 CPU 预算占比」临时调到 1.0（约十几分钟），完成后调回。确认提交？",
        async function () {
          try {
            const data = await Y.api("/tasks", {
              method: "POST",
              body: {
                task_type: "bars.range",
                executor: "tushare.bars.range",
                market: market,
                // 截止到昨日：今天的行情收盘后才发布，带上今天会让最后一天判「未发布」
                params: { start: ETF_BACKFILL_START, end: localDate(-1), symbols: symbols },
              },
            });
            setEtfOpen(false);
            antd.Modal.success({
              title: "回填任务已提交",
              content: "任务 ID：" + data.task_id + "。完成后运行一次「派生数据重建」，K 线页即可看到 ETF。",
              okText: "查看任务",
              onOk: function () {
                window.location.hash = "#/tasks/" + data.task_id;
              },
            });
          } catch (error) {
            Y.notifyError(error);
          }
        }
      );
    }

    const columns = [
      { title: "市场", dataIndex: "market", width: 70 },
      { title: "标的", dataIndex: "symbol", width: 130, render: (v) => html`<span className="mono">${v}</span>` },
      { title: "名称", dataIndex: "name", width: 140, render: (v) => v || "-" },
      {
        title: "类型",
        dataIndex: "asset_type",
        width: 70,
        // ETF 无市值：这一列解释了为什么它的「市值」为空
        render: (v) => (v === "ETF" ? html`<${antd.Tag} color="geekblue">ETF<//>` : v === "STOCK" ? "股票" : v || "-"),
      },
      { title: "规则", dataIndex: "rule_key", width: 170, render: (v) => v || "手工" },
      { title: "市值（亿元）", dataIndex: "metric_yi", width: 120, render: (v) => (v === null || v === undefined ? "-" : Number(v).toFixed(2)) },
      { title: "市值日期", dataIndex: "as_of_date", width: 110, render: (v) => v || "-" },
      { title: "来源", dataIndex: "source", width: 80, render: (v) => html`<${Y.SourceTag} source=${v} />` },
      { title: "说明", dataIndex: "reason", render: (v) => v || "-" },
      {
        title: "操作",
        width: 110,
        render: function (_value, row) {
          return html`<${antd.Space} size="small">
            <${antd.Button} size="small" type="link" onClick=${function () { openEditMember(row); }}>编辑<//>
            <${antd.Button} size="small" type="link" danger onClick=${function () { removeMember(row); }}>删除<//>
          <//>`;
        },
      },
    ];

    return html`
      <div>
        <${Y.PageHeader}
          title="白名单管理"
          subtitle="日 K 存储范围（只进不出）；规则任务按市值指标读表更新，删除只能人工"
          extra=${html`<${antd.Space}>
            <${antd.Select}
              style=${{ width: 120 }}
              value=${market}
              onChange=${function (value) { setMarket(value); }}
              options=${MARKETS}
            />
            <${antd.Button}
              type="primary"
              loading=${running}
              disabled=${market !== "CN_A"}
              title=${market !== "CN_A" ? "港美股无市值数据源，白名单需手工维护" : ""}
              onClick=${updateWhitelist}
            >
              更新白名单
            <//>
            <${antd.Button}
              onClick=${function () {
                summary.reload();
                loadMembers(page, keyword);
              }}
            >
              刷新
            <//>
          <//>`}
        />

        <${antd.Alert}
          type="warning"
          showIcon
          style=${{ marginBottom: 16 }}
          message="白名单只进不出：规则任务仅新增/更新，不删除条目；删除只有人工一条路径并记审计"
          description="用当前市值决定历史入库范围会带来幸存者偏差；白名单仅用于存储范围，未来回测必须按当时市值做 point-in-time 重筛。"
        />

        <div className="stat-grid">
          <${antd.Card} size="small">
            <${antd.Statistic} title="明细 / 标的" value=${Y.fmt.num(cfg.members || 0)} />
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="门槛" value=${cfg.threshold_yi !== undefined ? Number(cfg.threshold_yi).toFixed(2) + " 亿" : "-"} />
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="市值日期" value=${cfg.as_of_date || "-"} valueStyle=${{ fontSize: 16 }} />
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="最近计算" value=${cfg.computed_at ? Y.fmt.time(cfg.computed_at) : "-"} valueStyle=${{ fontSize: 14 }} />
          <//>
        </div>

        <${antd.Card} title="规则与门槛" style=${{ marginBottom: 16 }}>
          <${antd.Form} form=${ruleForm} layout="inline" className="tight">
            <${antd.Form.Item} label="口径">
              <${antd.Tag} color="blue">${cfg.metric_label || "最新交易日总市值（万元）"}<//>
            <//>
            <${antd.Form.Item} label="门槛（亿元）" name="value" rules=${[{ required: true, message: "请输入门槛" }]}>
              <${antd.InputNumber} min=${0.01} step=${10} style=${{ width: 140 }} />
            <//>
            <${antd.Button} type="primary" loading=${saving} onClick=${saveRule}>保存门槛<//>
          <//>
          <div className="empty-note">市值来自 instrument_metric（先运行「任务提交 → 元数据全量同步」）；无指标时白名单任务会提示先同步元数据。更新白名单前请先保存门槛。</div>
        <//>

        <${antd.Card} title="白名单明细">
          <div style=${{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap", marginBottom: 12 }}>
            <${antd.Space} wrap>
              <${antd.Input}
                placeholder="标的 / 名称"
                value=${keyword}
                onChange=${function (event) { setKeyword(event.target.value); }}
                onPressEnter=${search}
                allowClear
                style=${{ width: 220 }}
              />
              <${antd.Button} onClick=${search}>查询<//>
              <${antd.Button} onClick=${resetSearch}>重置<//>
            <//>
            <${antd.Space} style=${{ marginLeft: "auto" }}>
              <${antd.Button}
                disabled=${market !== "CN_A"}
                title=${market !== "CN_A" ? "精选 ETF 清单仅适用于 A 股" : "从内置的精选清单一键导入 ETF，并回填历史"}
                onClick=${openEtfCatalog}
              >
                精选ETF
              <//>
              <${antd.Button} type="primary" onClick=${openAddMember}>新增标的<//>
            <//>
          </div>
          <${antd.Table}
            rowKey=${function (row) { return row.market + ":" + row.symbol; }}
            size="middle"
            loading=${memberLoading}
            dataSource=${memberData.items || []}
            columns=${columns}
            scroll=${{ x: 1080 }}
            pagination=${{
              current: page,
              pageSize: pageSize,
              total: memberData.total || 0,
              showSizeChanger: true,
              onChange: function (nextPage, nextSize) {
                const size = nextSize || pageSize;
                // 切换每页条数时回到第一页，避免落在越界/跳转后的页码上
                const targetPage = size !== pageSize ? 1 : nextPage;
                setPageSize(size);
                setPage(targetPage);
                loadMembers(targetPage, keyword, size);
              },
            }}
          />
        <//>

        <${antd.Modal}
          title=${memberModal ? (memberModal.mode === "edit" ? "编辑标的" : "新增标的") : "标的"}
          open=${!!memberModal}
          onCancel=${function () { setMemberModal(null); resetSymbolSearch(); }}
          onOk=${saveMember}
          confirmLoading=${memberSaving}
          okText="保存"
          cancelText="取消"
          width=${520}
        >
          <${antd.Form} form=${memberForm} layout="vertical" className="tight">
            <${antd.Form.Item} label="市场" name="market" rules=${[{ required: true, message: "请选择市场" }]}>
              <${antd.Select} options=${MARKETS} disabled=${!!memberModal && memberModal.mode === "edit"} />
            <//>
            <${antd.Form.Item}
              label="标的"
              name="symbol"
              rules=${[{ required: true, message: "请输入标的" }]}
              extra=${!!memberModal && memberModal.mode === "edit"
                ? "编辑不可修改标的"
                : "输入代码或名称搜索（如 纳指、红利 可搜到 ETF）；也可直接手工输入，如 600519.SH / 513100.SH"}
            >
              ${!!memberModal && memberModal.mode === "edit"
                ? html`<${antd.Input} placeholder="600519.SH" disabled />`
                : html`<${antd.AutoComplete}
                    options=${symbolOptions}
                    onSearch=${onSymbolSearch}
                    placeholder="输入代码或名称搜索，如 600519"
                    notFoundContent=${symbolSearching ? "搜索中..." : "输入关键字搜索"}
                    allowClear
                  />`}
            <//>
            <${antd.Form.Item} label="说明" name="reason">
              <${antd.Input} placeholder="可选，例如：手动维护" />
            <//>
          <//>
        <//>

        ${etfOpen
          ? html`<${EtfCatalogModal}
              catalog=${etfCatalog}
              loading=${etfLoading}
              selected=${etfSelected}
              result=${etfResult}
              busy=${etfBusy}
              onClose=${function () { setEtfOpen(false); }}
              onSelect=${setEtfSelected}
              onImport=${importEtf}
              onBackfill=${backfillEtf}
              onDismissResult=${function () { setEtfResult(null); }}
            />`
          : null}
      </div>
    `;
  }

  // 供冒烟测试直接渲染弹窗模板与断言勾选/回填规则
  Y.etfCatalogModal = EtfCatalogModal;
  Y.etfCatalog = { defaultSelection: defaultEtfSelection, backfillTargets: etfBackfillTargets };
  Y.pages.data_whitelist = Whitelist;
})();
