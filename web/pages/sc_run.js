(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;
  const dayjs = window.dayjs;
  const fs = Y.fmt;

  function go(hash) {
    window.location.hash = hash;
  }

  // 规则处置标签：否决 / 转人工 / 加分（文字即含义，颜色只做辅助）
  function SeverityTag(props) {
    const severity = props.severity;
    if (severity === "VETO") return html`<${antd.Tag} color="error">否决<//>`;
    if (severity === "REVIEW") return html`<${antd.Tag} color="warning">转人工<//>`;
    if (severity === "SCORE") return html`<${antd.Tag}>加分 +${props.scoreValue || 0}<//>`;
    return html`<${antd.Tag}>${severity || "-"}<//>`;
  }

  function ScreenRun() {
    const S = Y.strategyUi;
    const [form] = antd.Form.useForm();
    const [submitting, setSubmitting] = React.useState(false);
    const summary = Y.useApi("/strategy/summary", []);
    const rules = Y.useApi("/strategy/rules", []);
    const runs = Y.useApi("/strategy/runs?limit=50", []);

    // 筛选任务结束后刷新运行历史（任务可能在别的页面提交，事件是全局的）
    React.useEffect(
      function () {
        const onTask = function (event) {
          const payload = event.detail;
          if (
            payload &&
            payload.type === "task" &&
            payload.task_type === "strategy.screen" &&
            ["SUCCESS", "FAILED", "KILLED"].indexOf(payload.status) >= 0
          ) {
            runs.reload();
          }
        };
        window.addEventListener("yafip-task", onTask);
        return function () {
          window.removeEventListener("yafip-task", onTask);
        };
      },
      [runs.reload]
    );

    const info = summary.data || {};
    const diag = info.diagnostics || {};
    // 筛选日可选范围：不晚于最近已收盘交易日，不早于市值快照日（市值覆盖写、没有历史）
    const maxDate = info.default_as_of || null;
    const minDate = diag.metric_as_of || null;
    const ruleData = rules.data || {};
    const versionOptions = S.ruleVersionOptions(ruleData);
    const initialValues = React.useMemo(
      function () {
        return {
          as_of_date: maxDate ? dayjs(maxDate) : undefined,
          rule_version: ruleData.version,
        };
      },
      [maxDate, ruleData.version]
    );

    // 概览与规则是异步到的：表单先挂载（无默认值），数据到了再回填——否则筛选日一直是空的
    React.useEffect(
      function () {
        if (maxDate || ruleData.version) {
          form.setFieldsValue({
            as_of_date: maxDate ? dayjs(maxDate) : undefined,
            rule_version: ruleData.version,
          });
        }
      },
      [maxDate, ruleData.version]
    );

    function disabledDate(current) {
      const text = current.format("YYYY-MM-DD");
      return (!!maxDate && text > maxDate) || (!!minDate && text < minDate);
    }

    async function submit() {
      let values;
      try {
        values = await form.validateFields();
      } catch (error) {
        return; // 必填校验失败：表单已就地提示
      }
      const payload = S.buildRunPayload(values);
      setSubmitting(true);
      try {
        const data = await Y.api("/strategy/run", { method: "POST", body: payload });
        const debug = (payload.symbols || []).length > 0;
        antd.Modal.success({
          title: debug ? "调试任务已提交" : "筛选任务已提交",
          content: html`<div>
            <p>任务 ID：<span className="mono">${data.task_id}</span></p>
            <p style=${{ color: "#6b7280" }}>
              ${debug
                ? "调试运行只对这 " + payload.symbols.length + " 个标的执行规则，结果只进任务记录，不写命中、候选池快照与水位。"
                : "筛选日 " + payload.as_of_date + "，规则 v" + payload.rule_version + "；完成后在「候选池」查看逐层结果。"}
            </p>
          </div>`,
          okText: "查看任务",
          onOk: function () {
            go("#/tasks/" + data.task_id);
          },
        });
      } catch (error) {
        // 8001 / 8002：后端给的是中文原因（如「筛选日早于市值快照日」）
        Y.notifyError(error);
      } finally {
        setSubmitting(false);
      }
    }

    function countColumn(layer) {
      const meta = S.layerInfo(layer);
      return {
        title: meta.layer + " " + meta.name + "后",
        key: "n-" + layer,
        align: "right",
        render: function (value, row) {
          return fs.num(S.layerCount(row.funnel, layer));
        },
      };
    }

    const runColumns = [
      {
        title: "运行",
        dataIndex: "run_id",
        width: 130,
        render: function (value) {
          return html`<span className="mono" title=${value}>${fs.shortId(value)}</span>`;
        },
      },
      { title: "筛选日", dataIndex: "as_of_date", width: 110 },
      { title: "规则", dataIndex: "rule_version", width: 70, render: function (value) { return "v" + value; } },
      countColumn("L1"),
      countColumn("L2"),
      countColumn("L3"),
      {
        title: "最终池",
        key: "pool",
        align: "right",
        render: function (value, row) {
          return html`<strong>${fs.num(row.pool_size)}</strong>`;
        },
      },
      { title: "创建时间", dataIndex: "created_at", width: 160, render: fs.time },
      {
        title: "操作",
        key: "actions",
        width: 100,
        render: function (value, row) {
          return html`<${antd.Button} type="link" size="small" onClick=${function () { go("#/sc/pool/" + row.run_id); }}>
            候选池
          <//>`;
        },
      },
    ];

    const ruleColumns = [
      {
        title: "层",
        key: "layer",
        width: 120,
        render: function (value, row) {
          return S.layerInfo(row.layer).title;
        },
      },
      {
        title: "规则",
        dataIndex: "rule_id",
        width: 110,
        render: function (value) {
          return html`<span className="mono">${value}</span>`;
        },
      },
      {
        title: "指标与判定（命中即处置）",
        key: "rule",
        render: function (value, row) {
          // 中文名在前、指标键与判定式在后：读规则清单不需要先懂指标键
          return html`<div>
            <div>${row.metric_label || row.metric_key}</div>
            <div className="mono" style=${{ color: "#6b7280", fontSize: 12 }}>${S.ruleText(row)}</div>
          <//>`;
        },
      },
      {
        title: "处置",
        dataIndex: "severity",
        width: 110,
        render: function (value, row) {
          return SeverityTag({ severity: value, scoreValue: row.score_value });
        },
      },
      {
        title: "取不到值时",
        dataIndex: "on_missing",
        width: 110,
        render: function (value, row) {
          return row.op === "MISSING" ? "-" : S.MISSING_LABEL[value] || value;
        },
      },
      { title: "说明", dataIndex: "note" },
    ];

    return html`
      <div>
        <${Y.PageHeader}
          title="运行筛选"
          subtitle="提交「选股策略筛选」任务：全部人工触发，没有定时任务；L1–L4 由规则计算，L5 人工复核由你完成"
        />

        <${antd.Alert}
          type="info"
          showIcon
          style=${{ marginBottom: 16 }}
          message="筛选是只读计算"
          description="读取股票元数据、市值、日 K 与旁路指标，生成候选池快照与命中记录；不改白名单、不下单、不改持仓。"
        />

        ${summary.error
          ? html`<${antd.Alert} type="error" showIcon style=${{ marginBottom: 16 }} message="无法确定默认筛选日" description=${summary.error} />`
          : null}

        <${antd.Card} title="筛选参数" style=${{ marginBottom: 16 }}>
          <${antd.Form} form=${form} layout="vertical" className="tight" initialValues=${initialValues}>
            <${antd.Row} gutter=${16}>
              <${antd.Col} xs=${24} lg=${8}>
                <${antd.Form.Item}
                  label="筛选日"
                  name="as_of_date"
                  rules=${[{ required: true, message: "请选择筛选日" }]}
                  extra="默认取最近已收盘的交易日；不能早于市值快照日（市值是覆盖写，没有历史，早于它无法复现）。"
                >
                  <${antd.DatePicker} style=${{ width: "100%" }} disabledDate=${disabledDate} />
                <//>
              <//>
              <${antd.Col} xs=${24} lg=${8}>
                <${antd.Form.Item}
                  label="规则版本"
                  name="rule_version"
                  extra="规则只随代码升级：改阈值 = 升版本，旧版本原样保留，可随时复现。"
                >
                  <${antd.Select} style=${{ width: "100%" }} options=${versionOptions} />
                <//>
              <//>
              <${antd.Col} xs=${24} lg=${8}>
                <${antd.Form.Item}
                  label="调试标的（可选）"
                  name="symbols"
                  extra="填写后是调试运行：只对这些标的执行规则，结果只进任务记录，不写命中、候选池快照与水位。"
                >
                  <${antd.Select}
                    mode="tags"
                    tokenSeparators=${[",", " "]}
                    open=${false}
                    placeholder="输入代码后回车（如 600519.SH）"
                  />
                <//>
              <//>
            <//>
            <${antd.Space}>
              <${antd.Button} type="primary" loading=${submitting} onClick=${submit}>提交筛选任务<//>
              <${antd.Button}
                onClick=${function () {
                  form.resetFields();
                }}
              >
                重置
              <//>
            <//>
          <//>
        <//>

        <${antd.Card}
          size="small"
          title="历史运行"
          style=${{ marginBottom: 16 }}
          extra=${html`<${antd.Button} type="link" size="small" onClick=${runs.reload}>刷新<//>`}
        >
          <${antd.Table}
            rowKey="run_id"
            size="small"
            pagination=${false}
            dataSource=${(runs.data && runs.data.items) || []}
            columns=${runColumns}
            locale=${{ emptyText: "还没有完成过筛选：填好上面的参数后提交" }}
          />
        <//>

        <${antd.Card} size="small" title=${"规则清单 " + (ruleData.version ? "v" + ruleData.version : "")}>
          ${ruleData.seeded
            ? null
            : html`<${antd.Alert}
                type="info"
                showIcon
                style=${{ marginBottom: 12 }}
                message="规则表尚未写入"
                description="下面是代码里的默认规则；第一次运行筛选时自动写入规则表，之后只插入、不原地修改。"
              />`}
          <${antd.Table}
            rowKey="rule_id"
            size="small"
            pagination=${false}
            dataSource=${ruleData.items || []}
            columns=${ruleColumns}
          />
        <//>
      </div>
    `;
  }

  Y.pages.sc_run = ScreenRun;
})();
