(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;
  const fs = Y.fmt;

  // 每页 20 条：同一只标的的 9 条「字段缺失」排在一起，页不必太长
  const PAGE_SIZE = 20;
  const RESOLVED_OPTIONS = [
    { value: "0", label: "未处理" },
    { value: "1", label: "已复核" },
    { value: "all", label: "全部" },
  ];

  function go(hash) {
    window.location.hash = hash;
  }

  // 证据坐标：一条命中的全部证据逐条列出，让抽取结果可以回溯到原文
  function EvidenceDetail(props) {
    const S = Y.strategyUi;
    const rows = S.evidenceRows(props.evidenceRef);
    return html`<div>
      ${rows.length
        ? rows.map(function (row, index) {
            return html`<div key=${index} style=${{ lineHeight: 1.9 }}>
              <span className="mono">指标行 ${row.metric_id === undefined || row.metric_id === null ? "-" : row.metric_id}</span>
              ${row.text ? "（" + row.text + "）" : null}
              ${row.doc_ref ? "：" + S.docRefText(row.doc_ref) : null}
              ${row.doc_ref && row.doc_ref.quote
                ? html`<div style=${{ color: "#6b7280" }}>原文：${row.doc_ref.quote}</div>`
                : null}
            </div>`;
          })
        : html`<span style=${{ color: "#6b7280" }}>内置字段，没有外部证据</span>`}
    </div>`;
  }

  // 按规则批量复核：只处理当前分栏里、某条规则的未处理命中
  function BatchResolve(props) {
    const S = Y.strategyUi;
    return html`<${antd.Card} size="small" title="按规则批量复核" style=${{ marginBottom: 16 }}>
      <${antd.Space} wrap>
        <${antd.Select}
          style=${{ width: 360 }}
          placeholder=${props.ruleOptions.length ? "选择要处理的规则" : "当前分栏没有可以批量处理的规则"}
          options=${props.ruleOptions}
          value=${props.rule}
          disabled=${!props.ruleOptions.length}
          onChange=${props.onRule}
        />
        <${antd.Button} danger disabled=${!props.rule} loading=${props.busy} onClick=${props.onSubmit}>
          标记为已复核
        <//>
      <//>
      <div className="empty-note">
        ${props.rule
          ? "「" + props.rule + "」在当前分栏里有 " + fs.num(props.pending) + " 条未处理的命中。批量复核只改变复核状态，不改候选池与持仓。"
          : "例如可以把「字段缺失」类的待复核命中一次处理掉；只处理未处理的命中，并且限定在当前分栏的范围内。"}
      </div>
    <//>`;
  }

  function ScreenHits() {
    const S = Y.strategyUi;
    const [tab, setTab] = React.useState(S.HIT_TABS[0].key);
    const [ruleId, setRuleId] = React.useState(undefined);
    const [resolved, setResolved] = React.useState("0");
    const [symbol, setSymbol] = React.useState(undefined);
    const [page, setPage] = React.useState(1);
    const [batchRule, setBatchRule] = React.useState(undefined);
    const [busy, setBusy] = React.useState(false);
    const rules = Y.useApi("/strategy/rules", []);
    const hits = Y.useApi(
      function () {
        return Y.api("/strategy/hits" + Y.qs(S.hitQuery(tab, ruleId, resolved, page, PAGE_SIZE, symbol)));
      },
      [tab, ruleId, resolved, symbol, page]
    );
    // 批量复核的条数预览：没选规则时不发请求
    const preview = Y.useApi(
      function () {
        if (!batchRule) return null;
        return Y.api("/strategy/hits" + Y.qs(Object.assign({}, S.batchQuery(tab, batchRule), { resolved: 0, page: 1, page_size: 1 })));
      },
      [tab, batchRule]
    );

    const current = S.hitTab(tab);
    const ruleOptions = S.batchRuleOptions(rules.data, tab);
    const data = hits.data;
    const total = data ? Number(data.total) || 0 : 0;

    function switchTab(key) {
      setTab(key);
      setRuleId(undefined);
      setResolved("0");
      setSymbol(undefined);
      setPage(1);
      setBatchRule(undefined);
    }

    async function resolveOne(hit) {
      setBusy(true);
      try {
        const result = await Y.api("/strategy/hits/" + hit.id + "/resolve", { method: "POST" });
        antd.message.success(result.changed ? "已标记为已复核" : "这条命中此前已经复核过");
        hits.reload();
      } catch (err) {
        Y.notifyError(err);
      } finally {
        setBusy(false);
      }
    }

    function resolveBatch() {
      if (!batchRule) {
        antd.message.warning("请先选择要处理的规则");
        return;
      }
      Y.confirm(
        "批量复核",
        S.batchResolveText(tab, batchRule, preview.data ? preview.data.total : 0),
        async function () {
          try {
            const result = await Y.api("/strategy/hits/resolve", { method: "POST", body: S.batchQuery(tab, batchRule) });
            antd.message.success("已复核 " + fs.num(result.resolved) + " 条");
            hits.reload();
            preview.reload();
          } catch (err) {
            Y.notifyError(err);
          }
        }
      );
    }

    const columns = [
      {
        title: "标的",
        dataIndex: "symbol",
        width: 180,
        render: function (value, row) {
          return html`<div>
            <span className="mono">${value}</span>
            <div style=${{ color: "#6b7280", fontSize: 12 }}>${row.name || ""}</div>
          <//>`;
        },
      },
      {
        title: "规则",
        dataIndex: "rule_id",
        width: 220,
        render: function (value, row) {
          const note = row.rule_note || "";
          return html`<div title=${note}>
            <span className="mono">${value}</span>
            <div style=${{ color: "#6b7280", fontSize: 12 }}>${note.length > 18 ? note.slice(0, 18) + "…" : note}</div>
          <//>`;
        },
      },
      {
        title: "处置",
        dataIndex: "outcome",
        width: 90,
        render: function (value, row) {
          return html`<${antd.Tag} color=${value === "VETO" ? "error" : "warning"}>
            ${(S.OUTCOME_LABEL[value] || value) + (row.scope === "portfolio" ? "告警" : "")}
          <//>`;
        },
      },
      { title: "原因", dataIndex: "detail", ellipsis: true },
      { title: "筛选日", dataIndex: "as_of_date", width: 110 },
      {
        title: "复核",
        dataIndex: "resolved",
        width: 170,
        render: function (value, row) {
          return value ? "已复核 " + fs.time(row.resolved_at) : "未处理";
        },
      },
      {
        title: "操作",
        key: "actions",
        width: 180,
        render: function (value, row) {
          return html`<${antd.Space} size=${4}>
            <${antd.Button} type="link" size="small" onClick=${function () { go("#/sc/review/" + row.symbol); }}>去复核<//>
            ${row.resolved
              ? null
              : html`<${antd.Button} type="link" size="small" disabled=${busy} onClick=${function () { resolveOne(row); }}>
                  标记已复核
                <//>`}
          <//>`;
        },
      },
    ];

    const filterOptions = ((rules.data && rules.data.items) || []).map(function (rule) {
      return { value: rule.rule_id, label: rule.rule_id + " " + (rule.metric_label || rule.metric_key) };
    });

    return html`
      <div>
        <${Y.PageHeader}
          title="命中队列"
          subtitle="规则判定留痕：否决是剔除结论，待复核才需要你判断；筛选和持仓复跑都由你运行时才检测"
          extra=${html`<${antd.Button} onClick=${function () { go("#/sc/review"); }}>人工复核<//>`}
        />

        ${hits.error
          ? html`<${antd.Alert} type="error" showIcon message="加载命中队列失败" description=${hits.error} />`
          : html`<div>
              <${antd.Tabs}
                activeKey=${tab}
                onChange=${switchTab}
                items=${S.HIT_TABS.map(function (item) {
                  return { key: item.key, label: item.label };
                })}
              />
              <${antd.Alert} type="info" showIcon style=${{ marginBottom: 12 }} message=${current.label} description=${current.hint} />

              <${antd.Space} style=${{ marginBottom: 12 }} wrap>
                <${antd.Select}
                  allowClear
                  style=${{ width: 280 }}
                  placeholder="全部规则"
                  options=${filterOptions}
                  value=${ruleId}
                  onChange=${function (value) {
                    setRuleId(value || undefined);
                    setPage(1);
                  }}
                />
                <${antd.Select}
                  style=${{ width: 120 }}
                  options=${RESOLVED_OPTIONS}
                  value=${resolved}
                  onChange=${function (value) {
                    setResolved(value);
                    setPage(1);
                  }}
                />
                <${antd.Input.Search}
                  allowClear
                  style=${{ width: 200 }}
                  placeholder="按标的过滤，如 600519.SH"
                  enterButton="过滤"
                  defaultValue=${symbol}
                  key=${tab}
                  onSearch=${function (value) {
                    setSymbol(String(value || "").trim().toUpperCase() || undefined);
                    setPage(1);
                  }}
                />
                <span style=${{ color: "#6b7280" }}>共 ${fs.num(total)} 条</span>
              <//>

              <${antd.Card} size="small" style=${{ marginBottom: 16 }}>
                <${antd.Table}
                  rowKey="id"
                  size="small"
                  loading=${hits.loading}
                  dataSource=${(data && data.items) || []}
                  columns=${columns}
                  pagination=${{
                    current: page,
                    pageSize: PAGE_SIZE,
                    total: total,
                    showSizeChanger: false,
                    onChange: setPage,
                  }}
                  expandable=${{
                    rowExpandable: function (row) { return !!row.evidence_ref; },
                    expandedRowRender: function (row) {
                      return html`<${EvidenceDetail} evidenceRef=${row.evidence_ref} />`;
                    },
                  }}
                  locale=${{ emptyText: "没有符合条件的命中" }}
                />
                <div className="empty-note">
                  展开一行看这条命中的证据：外部指标的行号，以及大模型抽取结果在公告里的位置。
                  命中随筛选运行产生；同一条命中被再次运行复现时，已复核的状态会保留。
                </div>
              <//>

              <${BatchResolve}
                ruleOptions=${ruleOptions}
                rule=${batchRule}
                busy=${busy}
                pending=${preview.data ? preview.data.total : 0}
                onRule=${setBatchRule}
                onSubmit=${resolveBatch}
              />
            <//>`}
      </div>
    `;
  }

  Y.pages.sc_hits = ScreenHits;
  // 供冒烟直接渲染（Y.pages 只放路由页面）
  Y.strategyUi.hitsComponents = { EvidenceDetail: EvidenceDetail, BatchResolve: BatchResolve };
})();
