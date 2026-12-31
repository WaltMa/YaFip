(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;
  const fs = Y.fmt;

  const DECISION_SCOPE_LABEL = { candidate: "候选池", portfolio: "持仓" };

  function go(hash) {
    window.location.hash = hash;
  }

  async function searchSymbols(keyword) {
    if (!keyword) return [];
    try {
      const data = await Y.api("/data/instruments" + Y.qs({ market: "CN_A", page_size: 20, keyword: keyword }));
      return (data.items || []).map(function (item) {
        return { value: item.symbol, label: Y.fmt.instrumentLabel(item) };
      });
    } catch (err) {
      return []; // 搜索失败不打断页面
    }
  }

  // ---------------------------------------------------------------------
  // 月度决策统计：纯展示统计，只统计人工填报
  // ---------------------------------------------------------------------
  function DecisionStatsCard(props) {
    const S = Y.strategyUi;
    const stats = props.stats || {};
    const columns = [{ title: "月份", dataIndex: "month", width: 90 },
      { title: "决策条数", dataIndex: "total", align: "right", width: 96, render: fs.num }].concat(
      S.DECISION_ORDER.map(function (key) {
        return { title: S.DECISION_LABEL[key], dataIndex: key, align: "right", width: 84,
          render: function (value) { return fs.num(value || 0); } };
      }),
      [{ title: "关联了命中的", dataIndex: "linked", align: "right", width: 116, render: fs.num }]
    );
    return html`<${antd.Card}
      size="small"
      title=${props.title || "人工决策（按复核月份）"}
      style=${{ marginBottom: 16 }}
    >
      ${S.decisionStatsRows(stats).length
        ? html`<${antd.Table} rowKey="month" size="small" pagination=${false}
            dataSource=${S.decisionStatsRows(stats)} columns=${columns} scroll=${{ x: 780 }} />`
        : html`<${Y.EmptyNote}>还没有记录过人工决策<//>`}
      <div className="empty-note">${stats.note || "仅统计人工填报的决策，不代表实际成交"}；只是对你记录的决策的汇总，系统不据此做任何判定。</div>
    <//>`;
  }

  // ---------------------------------------------------------------------
  // 持仓填报
  // ---------------------------------------------------------------------
  function PositionForm(props) {
    const S = Y.strategyUi;
    const [form] = antd.Form.useForm();
    const [options, setOptions] = React.useState([]);
    const [saving, setSaving] = React.useState(false);

    // 点了表格里的「修改」：把这只持仓回填到表单
    React.useEffect(
      function () {
        const draft = props.draft;
        if (!draft) return;
        setOptions([{ value: draft.symbol, label: draft.symbol + (draft.name ? " " + draft.name : "") }]);
        form.setFieldsValue({
          symbol: draft.symbol,
          weight: Number((draft.weight * 100).toFixed(4)),
          layer: draft.layer,
          industry_code: draft.industry_code,
          invalid_condition: draft.invalid_condition,
          note: draft.note,
        });
      },
      [props.draft]
    );

    async function submit() {
      let values;
      try {
        values = await form.validateFields();
      } catch (err) {
        return; // 必填校验失败：表单已就地提示
      }
      setSaving(true);
      try {
        await Y.api("/strategy/positions/" + encodeURIComponent(values.symbol), {
          method: "PUT",
          body: S.buildPositionPayload(values),
        });
        antd.message.success("持仓已保存；重新运行筛选后才会更新持仓告警");
        form.resetFields();
        if (props.onSaved) props.onSaved();
      } catch (err) {
        Y.notifyError(err);
      } finally {
        setSaving(false);
      }
    }

    return html`<${antd.Form} form=${form} layout="vertical" className="tight" initialValues=${{ layer: "core" }}>
      <${antd.Row} gutter=${16}>
        <${antd.Col} xs=${24} lg=${8}>
          <${antd.Form.Item}
            label="标的"
            name="symbol"
            rules=${[{ required: true, message: "请选择标的" }]}
            extra="输入代码或名称搜索；必须是元数据里的 A 股股票"
          >
            <${antd.Select} showSearch filterOption=${false} onSearch=${searchSymbols} options=${options} placeholder="如 600519 或 茅台" />
          <//>
        <//>
        <${antd.Col} xs=${12} lg=${8}>
          <${antd.Form.Item}
            label="占总资产比例（%）"
            name="weight"
            rules=${[{ required: true, message: "请填写占比" },
                     { type: "number", min: 0, max: 100, message: "占比应在 0 到 100 之间" }]}
          >
            <${antd.InputNumber} style=${{ width: "100%" }} min=${0} max=${100} step=${0.1} addonAfter="%" />
          <//>
        <//>
        <${antd.Col} xs=${12} lg=${8}>
          <${antd.Form.Item} label="层级" name="layer" extra="核心 / 观察：由你定义的含义，系统不据此判定">
            <${antd.Select} options=${[{ value: "core", label: "核心" }, { value: "watch", label: "观察" }]} />
          <//>
        <//>
        <${antd.Col} xs=${24} lg=${8}>
          <${antd.Form.Item} label="行业代码" name="industry_code" extra="留空时取旁路指标里的行业代码">
            <${antd.Input} maxLength=${32} placeholder="如 C27" />
          <//>
        <//>
        <${antd.Col} xs=${24} lg=${8}>
          <${antd.Form.Item} label="失效条件" name="invalid_condition" extra="什么情况下应当卖出；清仓前应已想清楚">
            <${antd.Input} maxLength=${200} placeholder="如：扣非转亏即清仓" />
          <//>
        <//>
        <${antd.Col} xs=${24} lg=${8}>
          <${antd.Form.Item} label="备注" name="note">
            <${antd.Input} maxLength=${200} />
          <//>
        <//>
      <//>
      <${antd.Space}>
        <${antd.Button} type="primary" loading=${saving} onClick=${submit}>保存持仓<//>
        ${props.draft
          ? html`<${antd.Button} onClick=${function () { props.onCancelDraft(); form.resetFields(); }}>取消修改<//>`
          : null}
      <//>
    <//>`;
  }

  function PositionsPanel(props) {
    const S = Y.strategyUi;
    const positions = props.positions;
    const [draft, setDraft] = React.useState(null);
    const items = (positions.data && positions.data.items) || [];

    function remove(position) {
      Y.confirm("删除持仓", "删除 " + position.symbol + "（" + (position.name || "") + "）的持仓记录？下次运行筛选后，它的持仓告警会随之清空。", async function () {
        try {
          await Y.api("/strategy/positions/" + encodeURIComponent(position.symbol), { method: "DELETE" });
          antd.message.success("已删除持仓");
          setDraft(null);
          positions.reload();
        } catch (err) {
          Y.notifyError(err);
        }
      });
    }

    const columns = [
      {
        title: "代码",
        dataIndex: "symbol",
        width: 130,
        render: function (value) { return html`<span className="mono">${value}</span>`; },
      },
      { title: "名称", dataIndex: "name", width: 120 },
      { title: "占比", dataIndex: "weight", width: 90, align: "right", render: function (value) { return fs.pct(Number(value) * 100); } },
      {
        title: "层级",
        dataIndex: "layer",
        width: 70,
        render: function (value) { return S.LAYER_LABEL[value] || value; },
      },
      { title: "行业", dataIndex: "industry_code", width: 80, render: function (value) { return value || "-"; } },
      { title: "失效条件", dataIndex: "invalid_condition", ellipsis: true, render: function (value) { return value || "-"; } },
      {
        title: "操作",
        key: "actions",
        width: 130,
        render: function (value, row) {
          return html`<${antd.Space} size=${4}>
            <${antd.Button} type="link" size="small" onClick=${function () { setDraft(row); }}>修改<//>
            <${antd.Button} type="link" size="small" danger onClick=${function () { remove(row); }}>删除<//>
          <//>`;
        },
      },
    ];

    return html`<${antd.Card} size="small" title="持仓填报" style=${{ marginBottom: 16 }}>
      <${PositionForm} draft=${draft} onSaved=${function () { setDraft(null); positions.reload(); }} onCancelDraft=${function () { setDraft(null); }} />
      <${antd.Table}
        rowKey="symbol"
        size="small"
        pagination=${false}
        loading=${positions.loading}
        dataSource=${items}
        columns=${columns}
        scroll=${{ x: 620 }}  /* 栏宽有限：整张表可横向滚动，操作列不会被挤出可视区 */
        locale=${{ emptyText: "还没有填报持仓" }}
      />
      <div className="empty-note">
        持仓只由你填报，筛选只读它：持仓标的会用 L1 规则复跑并产生告警，筛选从不改动这里的记录。
        「是否超限」「可持有 / 观察 / 退出」的判断由你完成，系统不自动计算。
      </div>
    <//>`;
  }

  // 行业分布：只做分组展示，集中度由你按自己的口径判断
  function IndustryCard(props) {
    const groups = Y.strategyUi.positionsByIndustry(props.items);
    return html`<${antd.Card} size="small" title="持仓的行业分布" style=${{ marginBottom: 16 }}>
      ${groups.length
        ? html`<${antd.Table} rowKey="industry" size="small" pagination=${false} dataSource=${groups} columns=${[
            { title: "行业代码", dataIndex: "industry", width: 110 },
            { title: "持仓只数", dataIndex: "count", width: 100, align: "right", render: fs.num },
            { title: "标的", dataIndex: "symbols", render: function (value) { return value.join("、"); } },
          ]} />`
        : html`<${Y.EmptyNote}>没有持仓<//>`}
      <div className="empty-note">
        行业代码取自旁路指标（或你填报的值）。集中度按你自己的口径评估（例如同行业 3 只约等于 1 笔暴露），
        把结论写进决策的理由里；这里只做分组展示，系统不做判定。
      </div>
    <//>`;
  }

  // ---------------------------------------------------------------------
  // 复核与决策
  // ---------------------------------------------------------------------
  function DecisionForm(props) {
    const S = Y.strategyUi;
    const symbol = props.symbol;
    const context = Y.useApi(
      function () {
        if (!symbol) return null;
        return Y.api("/strategy/review/" + encodeURIComponent(symbol));
      },
      [symbol]
    );
    const [form] = antd.Form.useForm();
    const [checked, setChecked] = React.useState([]);
    const [linked, setLinked] = React.useState([]);
    const [submitting, setSubmitting] = React.useState(false);

    // 换了标的：清掉上一只留下的勾选
    React.useEffect(
      function () {
        setChecked([]);
        setLinked([]);
      },
      [symbol]
    );

    const info = context.data;
    const openHits = (info && info.open_hits) || [];
    const categories = [];
    S.CHECKLIST.forEach(function (item) {
      if (categories.indexOf(item.category) < 0) categories.push(item.category);
    });

    async function submit() {
      let values;
      try {
        values = await form.validateFields();
      } catch (err) {
        return;
      }
      if (!S.checklistComplete(checked)) {
        antd.message.warning("复核清单还有 " + (S.CHECKLIST.length - checked.length) + " 项没有确认");
        return;
      }
      setSubmitting(true);
      try {
        const result = await Y.api("/strategy/decisions", {
          method: "POST",
          body: S.buildDecisionPayload(Object.assign({}, values, { symbol: symbol, checked: checked, hit_ids: linked })),
        });
        antd.message.success(
          "已记录决策：" + result.decision_label +
            (result.hit_ids.length ? "，关联的 " + result.hit_ids.length + " 条命中已复核" : "")
        );
        form.resetFields();
        setChecked([]);
        setLinked([]);
        context.reload();
        if (props.onDecided) props.onDecided();
      } catch (err) {
        Y.notifyError(err);
      } finally {
        setSubmitting(false);
      }
    }

    function toggle(list, id) {
      return list.indexOf(id) >= 0 ? list.filter(function (item) { return item !== id; }) : list.concat(id);
    }

    return html`<${antd.Card}
      size="small"
      title=${"复核与决策" + (symbol ? "：" + symbol : "")}
      style=${{ marginBottom: 16 }}
    >
      ${!symbol
        ? html`<${Y.EmptyNote}>在上方选择或输入一只标的<//>`
        : context.error
        ? html`<${antd.Alert} type="error" showIcon message="加载复核信息失败" description=${context.error} />`
        : html`<div>
            <${antd.Descriptions} size="small" column=${3}>
              <${antd.Descriptions.Item} label="在最近一次筛选的最终池">
                ${info ? (info.in_pool === null || info.in_pool === undefined ? "尚未筛选" : info.in_pool ? "是" : "否") : "-"}
              <//>
              <${antd.Descriptions.Item} label="持仓">
                ${info ? (info.position
                  ? fs.pct(Number(info.position.weight) * 100) + " · " + (S.LAYER_LABEL[info.position.layer] || info.position.layer)
                  : "未填报")
                  : "-"}
              <//>
              <${antd.Descriptions.Item} label="当期未处理命中">${info ? fs.num(openHits.length) + " 条" : "-"}<//>
            <//>

            <${antd.Form} form=${form} layout="vertical" className="tight" initialValues=${{ scope: "candidate" }}>
              <${antd.Row} gutter=${16}>
                <${antd.Col} xs=${24} lg=${12}>
                  <${antd.Form.Item} label="范围" name="scope" rules=${[{ required: true, message: "请选择范围" }]}>
                    <${antd.Select} options=${[
                      { value: "candidate", label: "候选池（想纳入或已在池里）" },
                      { value: "portfolio", label: "持仓（已持有）" },
                    ]} />
                  <//>
                <//>
                <${antd.Col} xs=${24} lg=${12}>
                  <${antd.Form.Item} label="决策" name="human_decision" rules=${[{ required: true, message: "请选择决策" }]}>
                    <${antd.Select} options=${S.DECISION_ORDER.map(function (key) {
                      return { value: key, label: S.DECISION_LABEL[key] };
                    })} />
                  <//>
                <//>
                <${antd.Col} xs=${24}>
                  <${antd.Form.Item}
                    label="理由"
                    name="reason"
                    rules=${[{ required: true, message: "请写明决策依据" }]}
                    extra="写明依据，包括你对行业集中度的结论"
                  >
                    <${antd.Input.TextArea} rows=${2} maxLength=${500} />
                  <//>
                <//>
                <${antd.Col} xs=${24}>
                  <${antd.Form.Item} label="失效条件" name="invalid_condition" extra="与持仓填报保持一致；有变化时以这次为准">
                    <${antd.Input} maxLength=${200} placeholder="如：扣非转亏即清仓" />
                  <//>
                <//>
              <//>
            <//>

            <div className="empty-note">复核清单（${S.CHECKLIST_VER}）：逐项确认后才能记录决策</div>
            ${categories.map(function (category) {
              const items = S.CHECKLIST.filter(function (item) { return item.category === category; });
              return html`<div key=${category} style=${{ marginBottom: 8 }}>
                <div style=${{ color: "#6b7280", fontSize: 12 }}>${category}</div>
                <${antd.Space} direction="vertical" size=${0}>
                  ${items.map(function (item) {
                    return html`<${antd.Checkbox}
                      key=${item.id}
                      checked=${checked.indexOf(item.id) >= 0}
                      onChange=${function () { setChecked(toggle(checked, item.id)); }}
                    >
                      ${item.text}
                    <//>`;
                  })}
                <//>
              <//>`;
            })}

            <div className="empty-note">
              关联命中：勾选的命中会随这条决策一起标记为已复核（当前未处理 ${fs.num(openHits.length)} 条）
            </div>
            ${openHits.length
              ? html`<${antd.Space} direction="vertical" size=${4} style=${{ marginBottom: 12 }}>
                  ${openHits.map(function (hit) {
                    const evidences = Y.strategyUi.evidenceRows(hit.evidence_ref).map(function (row) {
                      return row.doc_ref ? Y.strategyUi.docRefText(row.doc_ref) : "";
                    }).filter(Boolean).join("；");
                    return html`<${antd.Checkbox}
                      key=${hit.id}
                      checked=${linked.indexOf(hit.id) >= 0}
                      onChange=${function () { setLinked(toggle(linked, hit.id)); }}
                    >
                      ${S.SCOPE_LABEL[hit.scope] || hit.scope} ·
                      <span className="mono">${hit.rule_id}</span>：${hit.detail}${evidences ? "（" + evidences + "）" : ""}
                    <//>`;
                  })}
                <//>`
              : null}

            <${antd.Space} align="center">
              <${antd.Button}
                type="primary"
                loading=${submitting}
                disabled=${!S.checklistComplete(checked)}
                onClick=${submit}
              >
                记录决策
              <//>
              <span style=${{ color: "#6b7280" }}>
                复核清单已确认 ${checked.length}/${S.CHECKLIST.length}
                ${S.checklistComplete(checked) ? "" : "：全部确认后才能记录"}
              </span>
            <//>
            <div className="empty-note">
              决策只留痕：系统不据此改持仓、不改候选池，也不对决策做任何判定。单票占比是否超限、三态如何取舍，由你判断。
            </div>
          </div>`}
    <//>`;
  }

  // ---------------------------------------------------------------------
  // 决策日志
  // ---------------------------------------------------------------------
  function DecisionLog(props) {
    const columns = [
      { title: "复核日期", dataIndex: "review_date", width: 100 },
      {
        title: "标的",
        dataIndex: "symbol",
        width: 180,
        render: function (value, row) {
          return html`<div><span className="mono">${value}</span><div style=${{ color: "#6b7280", fontSize: 12 }}>${row.name || ""}</div><//>`;
        },
      },
      { title: "范围", dataIndex: "scope", width: 80, render: function (value) { return DECISION_SCOPE_LABEL[value] || value; } },
      { title: "决策", dataIndex: "decision_label", width: 90 },
      { title: "理由", dataIndex: "reason", ellipsis: true, render: function (value) { return value || "-"; } },
      { title: "失效条件", dataIndex: "invalid_condition", ellipsis: true, render: function (value) { return value || "-"; } },
      { title: "关联命中", dataIndex: "hit_ids", width: 90, align: "right", render: function (value) { return fs.num((value || []).length); } },
      { title: "记录时间", dataIndex: "created_at", width: 150, render: fs.time },
    ];
    return html`<${antd.Card}
      size="small"
      title="决策日志"
      extra=${html`<${antd.Button} type="link" size="small" onClick=${props.reload}>刷新<//>`}
    >
      <${antd.Table}
        rowKey="id"
        size="small"
        pagination=${false}
        dataSource=${(props.decisions && props.decisions.items) || []}
        columns=${columns}
        locale=${{ emptyText: "还没有记录过决策" }}
      />
      <div className="empty-note">最近 ${props.limit} 条，新的在前。决策记录只追加，不修改、不删除。</div>
    <//>`;
  }

  // ---------------------------------------------------------------------
  // 页面
  // ---------------------------------------------------------------------
  function ScreenReview(props) {
    const requested = (props.params && props.params.symbol) || null;
    const [symbol, setSymbol] = React.useState(requested);
    const [options, setOptions] = React.useState([]);
    const [logVersion, setLogVersion] = React.useState(0);
    // 路由带标的（#/sc/review/<symbol>）时跟随路由切换
    React.useEffect(
      function () {
        setSymbol(requested);
      },
      [requested]
    );
    const positions = Y.useApi("/strategy/positions", []);
    const stats = Y.useApi("/strategy/decisions/stats", []);
    const LOG_LIMIT = 20;
    const decisions = Y.useApi("/strategy/decisions?page_size=" + LOG_LIMIT, [logVersion]);

    return html`
      <div>
        <${Y.PageHeader}
          title="人工复核"
          subtitle="命中 → 逐项确认复核清单 → 记录决策；持仓填报与决策都只由你操作，系统只留痕，不自动处置"
          extra=${html`<${antd.Space}>
            <${antd.Select}
              showSearch
              filterOption=${false}
              style=${{ width: 300 }}
              placeholder="输入代码或名称，选择要复核的标的"
              options=${options}
              value=${symbol || undefined}
              onSearch=${async function (keyword) { setOptions(await searchSymbols(keyword)); }}
              onChange=${function (value) { go(value ? "#/sc/review/" + value : "#/sc/review"); }}
            />
            <${antd.Button} onClick=${function () { go("#/sc/hits"); }}>命中队列<//>
          <//>`}
        />

        <${antd.Row} gutter=${16}>
          <${antd.Col} xs=${24} xl=${14}>
            <${DecisionForm} symbol=${symbol} onDecided=${function () { setLogVersion(logVersion + 1); stats.reload(); }} />
          <//>
          <${antd.Col} xs=${24} xl=${10}>
            <${PositionsPanel} positions=${positions} />
            <${IndustryCard} items=${(positions.data && positions.data.items) || []} />
          <//>
        <//>

        <${antd.Row} gutter=${16}>
          <${antd.Col} xs=${24}>
            <${DecisionStatsCard} stats=${stats.data} />
          <//>
          <${antd.Col} xs=${24}>
            <${DecisionLog} decisions=${decisions.data} limit=${LOG_LIMIT} reload=${decisions.reload} />
          <//>
        <//>
      </div>
    `;
  }

  Y.pages.sc_review = ScreenReview;
  // 供概览页与冒烟直接使用
  Y.strategyUi.decisionStatsCard = DecisionStatsCard;
  Y.strategyUi.reviewComponents = {
    DecisionStatsCard: DecisionStatsCard,
    PositionForm: PositionForm,
    PositionsPanel: PositionsPanel,
    IndustryCard: IndustryCard,
    DecisionForm: DecisionForm,
    DecisionLog: DecisionLog,
  };
})();
