(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;
  const fs = Y.fmt;

  const PAGE_SIZE = 50;
  // 待复核原因单元格只露前几条规则号；完整原因展开行看
  const REASON_PREVIEW = 3;

  function go(hash) {
    window.location.hash = hash;
  }

  // 候选池行的待复核原因：条数多时（旁路未接入时每只 9 条）不铺满表格
  function ReasonTags(props) {
    const items = Y.strategyUi.parseReasons(props.reason);
    if (!items.length) return html`<span style=${{ color: "#6b7280" }}>-</span>`;
    const rest = items.length - REASON_PREVIEW;
    return html`<${antd.Space} size=${4} wrap>
      ${items.slice(0, REASON_PREVIEW).map(function (item) {
        return html`<${antd.Tag} key=${item.rule_id} color="warning">${item.rule_id}<//>`;
      })}
      ${rest > 0 ? html`<${antd.Tag}>+${rest}<//>` : null}
    <//>`;
  }

  function ReasonDetail(props) {
    const items = Y.strategyUi.parseReasons(props.reason);
    return html`<ul style=${{ margin: 0, paddingLeft: 20, lineHeight: 1.9 }}>
      ${items.map(function (item, index) {
        return html`<li key=${index}>
          <span className="mono">${item.rule_id}</span>：${item.detail}
        </li>`;
      })}
    </ul>`;
  }

  // 被某层剔除的标的与原因（抽屉内容）：服务端一次给全量，这里本地过滤
  function ExcludedList(props) {
    const S = Y.strategyUi;
    const meta = S.layerInfo(props.layer);
    const [keyword, setKeyword] = React.useState("");
    const { data, error } = Y.useApi(
      "/strategy/pool/excluded" + Y.qs({ run_id: props.runId, layer: props.layer }),
      [props.runId, props.layer]
    );
    if (error) {
      return html`<${antd.Alert} type="error" showIcon message="加载被剔除明细失败" description=${error} />`;
    }
    const all = (data && data.items) || [];
    const items = S.filterExcluded(all, keyword);
    const columns = [
      {
        title: "代码",
        dataIndex: "symbol",
        width: 120,
        render: function (value) {
          return html`<span className="mono">${value}</span>`;
        },
      },
      { title: "名称", dataIndex: "name", width: 140 },
      {
        title: "否决原因",
        dataIndex: "reasons",
        render: function (value) {
          return html`<${ReasonDetail} reason=${value} />`;
        },
      },
    ];
    return html`<div>
      <${antd.Input.Search}
        placeholder="按代码 / 名称过滤"
        allowClear
        style=${{ marginBottom: 12 }}
        onSearch=${function (value) {
          setKeyword(value);
        }}
      />
      <${antd.Alert}
        type="info"
        showIcon
        style=${{ marginBottom: 12 }}
        message=${"共 " + fs.num(all.length) + " 只被 " + meta.title + " 剔除" +
          (keyword ? "，过滤后 " + fs.num(items.length) + " 只" : "")}
        description="同一标的命中多条规则时全部列出；原因文案与规则清单一致。"
      />
      <${antd.Table}
        rowKey="symbol"
        size="small"
        dataSource=${items}
        columns=${columns}
        pagination=${{ pageSize: 20, showSizeChanger: false }}
        locale=${{ emptyText: "没有匹配的标的" }}
      />
    </div>`;
  }

  function ScreenPool(props) {
    const S = Y.strategyUi;
    const requested = (props.params && props.params.run_id) || null;
    const [runId, setRunId] = React.useState(requested);
    const [layer, setLayer] = React.useState("L4");
    const [page, setPage] = React.useState(1);
    const [excludedLayer, setExcludedLayer] = React.useState(null);
    const [topN, setTopN] = React.useState(false); // L4：只看估值得分前 N 名（strategy.pool_top_n，仅影响列表）
    const runs = Y.useApi("/strategy/runs?limit=50", []);
    const pool = Y.useApi(
      function () {
        return Y.api("/strategy/pool" + Y.qs(S.poolRequest(runId, layer, page, PAGE_SIZE, topN)));
      },
      [runId, layer, page, topN]
    );

    // 路由带运行号（#/sc/pool/<run_id>）时跟随路由切换；同一组件实例被复用，不能只靠初始 state
    React.useEffect(
      function () {
        setRunId(requested);
        setPage(1);
      },
      [requested]
    );

    const runItems = (runs.data && runs.data.items) || [];
    const currentRunId = runId || (runItems[0] ? runItems[0].run_id : null);
    const data = pool.data;
    const info = S.layerInfo(layer);
    const rows = S.funnelRows(data ? data.funnel : []);
    const total = data ? Number(data.total) || 0 : 0;

    function selectLayer(value) {
      setLayer(value);
      setPage(1); // 层变了，页码回到第一页
    }

    const runOptions = runItems.map(function (item) {
      return {
        value: item.run_id,
        label: "筛选日 " + item.as_of_date + " · v" + item.rule_version + " · 最终池 " + fs.num(item.pool_size),
      };
    });

    const funnelColumns = [
      {
        title: "层",
        dataIndex: "title",
        render: function (value, row) {
          return row.layer === "L4" ? html`<strong>${value}（最终池）</strong>` : value;
        },
      },
      { title: "规则内容", dataIndex: "rules" },
      { title: "存活", dataIndex: "n", align: "right", render: fs.num },
      {
        title: "本层剔除",
        dataIndex: "removed",
        align: "right",
        render: function (value, row) {
          return row.layer === "L0" ? "-" : fs.num(value); // L0 是全集，没有「上一层」
        },
      },
      {
        title: "操作",
        key: "actions",
        width: 200,
        render: function (value, row) {
          return html`<${antd.Space} size=${4}>
            <${antd.Button} type="link" size="small" onClick=${function () { selectLayer(row.layer); }}>查看存活<//>
            ${row.layer === "L0" || !row.removed
              ? null
              : html`<${antd.Button}
                  type="link"
                  size="small"
                  onClick=${function () {
                    selectLayer(row.layer);
                    setExcludedLayer(row.layer);
                  }}
                >
                  剔除明细
                <//>`}
          <//>`;
        },
      },
    ];

    const poolColumns = [
      {
        title: "代码",
        dataIndex: "symbol",
        width: 130,
        render: function (value) {
          return html`<span className="mono">${value}</span>`;
        },
      },
      { title: "名称", dataIndex: "name", width: 160 },
      { title: "得分", dataIndex: "score", width: 80, align: "right", render: function (value) { return fs.num(Number(value) || 0); } },
      {
        title: "待复核原因",
        dataIndex: "reason",
        render: function (value, row) {
          return ReasonTags({ reason: row.reason });
        },
      },
      {
        title: "在白名单",
        dataIndex: "in_whitelist",
        width: 100,
        render: function (value) {
          return value ? "是" : "否";
        },
      },
    ];

    const subtitle = data
      ? "筛选日 " + data.as_of_date + " · 规则 v" + data.rule_version + " · 运行 " + fs.shortId(data.run_id)
      : "最近一次筛选的逐层结果：按层查看存活标的、被剔除的标的与原因";

    return html`
      <div>
        <${Y.PageHeader}
          title="候选池"
          subtitle=${subtitle}
          extra=${html`<${antd.Space}>
            <${antd.Select}
              style=${{ width: 340 }}
              value=${currentRunId || undefined}
              options=${runOptions}
              placeholder="还没有完成过筛选"
              onChange=${function (value) {
                setRunId(value);
                setPage(1);
              }}
            />
            <${antd.Button} type="primary" onClick=${function () { go("#/sc/run"); }}>运行筛选<//>
          <//>`}
        />

        ${pool.error
          ? html`<${antd.Alert}
              type="error"
              showIcon
              message="加载候选池失败"
              description=${pool.error}
              action=${html`<${antd.Button} type="primary" onClick=${function () { go("#/sc/run"); }}>去运行筛选<//>`}
            />`
          : html`<div>
              <${antd.Card} size="small" title="漏斗：点一行切换下方列表" style=${{ marginBottom: 16 }}>
                <${antd.Table}
                  rowKey="layer"
                  size="small"
                  pagination=${false}
                  dataSource=${rows}
                  columns=${funnelColumns}
                  rowClassName=${function (row) {
                    return row.layer === layer ? "row-active row-clickable" : "row-clickable";
                  }}
                  onRow=${function (row) {
                    return {
                      onClick: function () {
                        selectLayer(row.layer);
                      },
                    };
                  }}
                />
              <//>

              <${antd.Card}
                size="small"
                title=${S.poolTitle(layer, data, topN)}
                extra=${html`<${antd.Space}>
                  ${layer === "L4" && data && data.pool_top_n
                    ? html`<${antd.Switch}
                        title=${"只看 L4 得分前 " + data.pool_top_n + " 名（可在系统配置 strategy.pool_top_n 调整）；只影响这份列表"}
                        checked=${topN}
                        checkedChildren=${"估值前 " + data.pool_top_n + " 名"}
                        unCheckedChildren="估值前 N 名"
                        onChange=${function (checked) {
                          setTopN(checked);
                          setPage(1);
                        }}
                      />`
                    : null}
                  <${antd.Button}
                    disabled=${!total}
                    onClick=${function () {
                      window.open(S.exportUrl(data.run_id, layer), "_blank"); // 与 K 线导出同一做法：新标签页下载
                    }}
                  >
                    导出当前层 CSV
                  <//>
                <//>`}
              >
                <${antd.Table}
                  rowKey="symbol"
                  size="small"
                  tableLayout="fixed"
                  loading=${pool.loading}
                  dataSource=${(data && data.items) || []}
                  columns=${poolColumns}
                  pagination=${{
                    current: page,
                    pageSize: PAGE_SIZE,
                    total: total,
                    showSizeChanger: false,
                    showTotal: function (value) {
                      return "共 " + fs.num(value) + " 只";
                    },
                    onChange: function (next) {
                      setPage(next);
                    },
                  }}
                  expandable=${{
                    rowExpandable: function (row) {
                      return !!row.reason;
                    },
                    expandedRowRender: function (row) {
                      return ReasonDetail({ reason: row.reason });
                    },
                  }}
                  locale=${{ emptyText: "这一层没有存活标的" }}
                />
                <div className="empty-note">
                  列表按得分倒序（得分只来自 L4 估值排序的加分，L0–L3 恒为 0；L4 可切换为只看估值前 N 名）。待复核原因展开行看完整文案；
                  「在白名单」只是参考列——白名单是日 K 的抓取范围，不是入选条件。
                </div>
              <//>
            </div>`}

        ${excludedLayer
          ? html`<${antd.Drawer}
              width=${760}
              open=${true}
              title=${"被 " + S.layerInfo(excludedLayer).title + " 剔除的标的"}
              onClose=${function () {
                setExcludedLayer(null);
              }}
            >
              <${ExcludedList} runId=${currentRunId} layer=${excludedLayer} />
            <//>`
          : null}
      </div>
    `;
  }

  Y.pages.sc_pool = ScreenPool;
  // 供冒烟直接渲染（Y.pages 只放路由页面）
  Y.strategyUi.poolComponents = { ReasonTags: ReasonTags, ReasonDetail: ReasonDetail, ExcludedList: ExcludedList };
})();
