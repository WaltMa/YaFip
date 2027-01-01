(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const fs = Y.fmt;

  function go(hash) {
    window.location.hash = hash;
  }

  // 漏斗图的表格孪生：不悬停也能读到每一层的数字
  function FunnelTable(props) {
    const columns = [
      { title: "层", dataIndex: "title" },
      { title: "存活", dataIndex: "n", align: "right", render: fs.num },
      {
        title: "本层剔除",
        dataIndex: "removed",
        align: "right",
        render: function (value, row) {
          return row.layer === "L0" ? "-" : fs.num(value); // L0 是全集，没有「上一层」
        },
      },
      { title: "占全集", dataIndex: "sharePct", align: "right", render: Y.strategyUi.fmtPct },
    ];
    return html`<${antd.Table} rowKey="layer" size="small" pagination=${false} dataSource=${props.rows} columns=${columns} />`;
  }

  // 旁路指标覆盖：数据从哪来、缺什么、要不要重新筛选。只读诊断 + 一个「扫描接入目录」按钮，不做自动处理
  function CoverageCard(props) {
    const S = Y.strategyUi;
    const coverage = props.coverage;
    const status = S.coverageStatus(coverage, props.hasRun);
    const columns = [
      {
        title: "指标",
        dataIndex: "label",
        render: function (value, row) {
          return html`<span title=${row.metric_key}>${value || row.metric_key}<//>`;
        },
      },
      { title: "行数", dataIndex: "rowsText", align: "right", width: 90 },
      { title: "已覆盖标的", dataIndex: "symbolsText", align: "right", width: 110 },
      { title: "最新日期", dataIndex: "latestText", width: 110 },
      {
        title: "最终池",
        dataIndex: "poolText",
        width: 130,
        render: function (value, row) {
          return html`<${antd.Tag} color=${S.COVERAGE_STATE[row.state].color}>${value}<//>`;
        },
      },
    ];
    return html`
      <${antd.Card}
        size="small"
        title="旁路指标覆盖"
        style=${{ marginBottom: 16 }}
        extra=${html`<${antd.Button} size="small" loading=${props.scanning} onClick=${props.onScan}>扫描接入目录<//>`}
      >
        <${antd.Alert} type=${status.type} showIcon style=${{ marginBottom: 12 }} message=${status.message} description=${status.description} />
        <${antd.Table} rowKey="metric_key" size="small" pagination=${false} dataSource=${S.coverageRows(coverage)} columns=${columns} />
        <div className="empty-note">
          数据由旁路管道产出到接入目录（${(coverage && coverage.ingest_dir) || "-"}），系统只做校验与入库，不联网取数；
          置信度不足的抽取只会转人工，不会否决。「最终池」一列按最近一次筛选的口径统计，重新筛选后更新。
        </div>
      <//>
    `;
  }

  function ScreenOverview() {
    const S = Y.strategyUi;
    const React = window.React;
    const { data, error } = Y.useApi("/strategy/summary", [], 15000);
    const coverage = Y.useApi("/strategy/metrics/coverage", [], 15000);
    const decisionStats = Y.useApi("/strategy/decisions/stats", [], 15000);
    const [scanning, setScanning] = React.useState(false);
    const chart = Y.strategyChart;

    // 人工触发 strategy.ingest：扫描接入目录，逐文件整批入库（整批成败）
    async function scan() {
      setScanning(true);
      try {
        const data = await Y.api("/strategy/ingest", { method: "POST" });
        antd.Modal.success({
          title: "接入任务已提交",
          content: html`<div>
            <p>任务 ID：<span className="mono">${data.task_id}</span></p>
            <p style=${{ color: "#6b7280" }}>
              任务会扫描接入目录，逐个文件整批入库；某个文件里有不合法的行时，该文件一行都不写入，
              任务会指出是第几行、什么问题。接入完成后需要重新运行筛选。
            </p>
          </div>`,
          okText: "查看任务",
          onOk: function () {
            go("#/tasks/" + data.task_id);
          },
        });
      } catch (err) {
        Y.notifyError(err);
      } finally {
        setScanning(false);
      }
    }

    if (error) {
      return html`<${antd.Alert} type="error" showIcon message="加载选股概览失败" description=${error} />`;
    }
    const s = data || {};
    const diag = s.diagnostics || {};
    const counts = s.hit_counts || {};
    const hasRun = !!s.latest_run_id;
    const rows = S.funnelRows(s.funnel);
    const withoutBars = Number(diag.large_cap_without_bars) || 0;
    const ruleVersion = s.rule_version ? "v" + s.rule_version : "v1";

    return html`
      <div>
        <${Y.PageHeader}
          title="选股策略"
          subtitle="A 股高安全资产池：六层漏斗的 L1–L4 由规则计算，L5 人工复核由你完成；只给建议，不涉及交易"
          extra=${html`<${antd.Space}>
            <${antd.Button} disabled=${!hasRun} onClick=${function () { go("#/sc/pool/" + s.latest_run_id); }}>查看候选池<//>
            <${antd.Button} type="primary" onClick=${function () { go("#/sc/run"); }}>运行筛选<//>
          <//>`}
        />

        <${antd.Alert}
          type="info"
          showIcon
          style=${{ marginBottom: 16 }}
          message="告警模式：人工运行级"
          description=${(s.alert_mode || "") + (s.alert_mode ? "。" : "") + "持仓复跑同理：只在筛选任务运行时检测，不运行就不检测。"}
        />

        ${hasRun
          ? null
          : html`<${antd.Alert}
              type="warning"
              showIcon
              style=${{ marginBottom: 16 }}
              message="还没有完成过选股筛选"
              description=${"候选池、漏斗与命中都由筛选任务生成（只读计算，不改白名单）。默认筛选日 " + (s.default_as_of || "-") + "；下方对照卡可以先看数据覆盖情况。"}
              action=${html`<${antd.Button} type="primary" onClick=${function () { go("#/sc/run"); }}>运行筛选<//>`}
            />`}

        <div className="stat-grid">
          <${antd.Card} size="small">
            <${antd.Statistic} title="最终池（L4）" value=${hasRun ? fs.num(s.pool_size) : "-"} />
            <div className="empty-note">${hasRun ? "筛选日 " + s.as_of_date : "尚未运行筛选"}</div>
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="规则版本" value=${ruleVersion} />
            <div className="empty-note">${s.rules ? s.rules + " 条规则，只随代码升级" : "首次运行筛选时写入规则表"}</div>
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="待复核命中" value=${fs.num(s.unresolved_hits || 0)} />
            <div className="empty-note">只为走到最终池的标的留痕</div>
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="运行次数" value=${s.runs || 0} />
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="旁路指标" value=${fs.num(s.metric_rows || 0)} suffix="行" />
          <//>
          <${antd.Card} size="small">
            <${antd.Statistic} title="持仓 / 人工决策" value=${(s.positions || 0) + " 只 / " + fs.num(s.decisions || 0) + " 条"} />
            <div className="empty-note">都只由你填报，系统不自动处置</div>
          <//>
        </div>

        ${hasRun
          ? html`<${antd.Card}
              size="small"
              title="漏斗：各层规则执行后的存活数"
              style=${{ marginBottom: 16 }}
              extra=${html`<${antd.Button} type="link" size="small" onClick=${function () { go("#/sc/pool/" + s.latest_run_id); }}>逐层查看候选池<//>`}
            >
              <${antd.Row} gutter=${16}>
                <${antd.Col} xs=${24} xl=${14}>
                  <${chart.FunnelChart} funnel=${s.funnel} />
                <//>
                <${antd.Col} xs=${24} xl=${10}>
                  <${FunnelTable} rows=${rows} />
                <//>
              <//>
            <//>`
          : null}

        <${antd.Row} gutter=${16}>
          <${antd.Col} xs=${24} xl=${10}>
            <${antd.Card} size="small" title="命中概况" style=${{ marginBottom: 16 }}>
              ${hasRun
                ? html`<${antd.Descriptions} column=${1} size="small">
                    <${antd.Descriptions.Item} label="筛选日">${s.as_of_date}<//>
                    <${antd.Descriptions.Item} label="最近运行">${s.last_success_at ? fs.time(s.last_success_at) : "-"}<//>
                    <${antd.Descriptions.Item} label="候选池 · 否决命中">${fs.num(S.hitTotal(counts, "universe", "VETO"))} 条<//>
                    <${antd.Descriptions.Item} label="候选池 · 待复核">
                      ${fs.num(S.hitTotal(counts, "universe", "REVIEW")) + " 条（未处理 " + fs.num(S.hitOpen(counts, "universe", "REVIEW")) + "）"}
                    <//>
                    <${antd.Descriptions.Item} label="持仓 · 清仓告警">
                      ${fs.num(S.hitTotal(counts, "portfolio", "VETO")) + " 条（未处理 " + fs.num(S.hitOpen(counts, "portfolio", "VETO")) + "）"}
                    <//>
                    <${antd.Descriptions.Item} label="持仓 · 待复核">${fs.num(S.hitTotal(counts, "portfolio", "REVIEW"))} 条<//>
                  <//>
                  <div className="empty-note">
                    按命中条数统计：同一标的命中多条规则时计多条。各层剔除了多少只标的，见上方漏斗表的「本层剔除」。
                  </div>`
                : html`<${Y.EmptyNote}>运行筛选后才有命中记录<//>`}
            <//>
          <//>
          <${antd.Col} xs=${24} xl=${14}>
            <${antd.Card} size="small" title="白名单与市值对照（只读诊断）" style=${{ marginBottom: 16 }}>
              <${antd.Descriptions} column=${{ xs: 1, md: 2 }} size="small">
                <${antd.Descriptions.Item} label=${"总市值 ≥ " + S.wanToYi(diag.threshold_wan) + " 亿"}>
                  ${fs.num(diag.large_cap_total)} 只
                <//>
                <${antd.Descriptions.Item} label="其中已在白名单">${fs.num(diag.large_cap_in_whitelist)} 只<//>
                <${antd.Descriptions.Item} label="其中没有日 K">${fs.num(diag.large_cap_without_bars)} 只<//>
                <${antd.Descriptions.Item} label="市值快照日">${diag.metric_as_of || "-"}<//>
              <//>
              <${antd.Alert}
                type=${withoutBars ? "warning" : "success"}
                showIcon
                message=${withoutBars
                  ? withoutBars + " 只大盘股没有日 K，筛选时无法判定流动性"
                  : "市值达标的大盘股都有日 K，流动性规则可全部判定"}
                description="白名单是日 K 的抓取范围，不是候选池的入选条件。不在白名单的大盘股没有行情，会被流动性规则按「无日 K 数据」否决——这是数据未覆盖，不是流动性问题。要让它们可判定：更新白名单 → 日K增量 → 重新筛选。本页不修改白名单。"
                action=${html`<${antd.Space}>
                  <${antd.Button} size="small" onClick=${function () { go("#/data/whitelist"); }}>白名单管理<//>
                  <${antd.Button} size="small" onClick=${function () { go("#/data/fetch"); }}>任务提交<//>
                <//>`}
              />
            <//>
          <//>
        <//>

        ${coverage.error
          ? html`<${antd.Alert} type="error" showIcon style=${{ marginBottom: 16 }} message="加载旁路指标覆盖失败" description=${coverage.error} />`
          : html`<${CoverageCard} coverage=${coverage.data} hasRun=${hasRun} scanning=${scanning} onScan=${scan} />`}

        ${decisionStats.error
          ? html`<${antd.Alert} type="error" showIcon style=${{ marginBottom: 16 }} message="加载决策统计失败" description=${decisionStats.error} />`
          : html`<${S.decisionStatsCard}
              stats=${decisionStats.data}
              title="人工决策（按复核月份）"
              extra=${html`<${antd.Button} type="link" size="small" onClick=${function () { go("#/sc/review"); }}>去人工复核<//>`}
            />`}

        <div className="empty-note">
          候选池是按规则得到的只读研究结论，不构成投资建议；买卖与否由你在 L5 人工复核时决定。
        </div>
      </div>
    `;
  }

  Y.pages.sc_overview = ScreenOverview;
  // 供冒烟直接渲染（Y.pages 只放路由页面）
  Y.strategyUi.coverageCard = CoverageCard;
})();
