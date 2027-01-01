(function () {
  "use strict";
  const Y = window.YAFIP;
  const html = Y.html;
  const antd = Y.antd;
  const React = window.React;

  // 选股筛选任务的结果：漏斗计数 + 跳转候选池（其余任务类型的结果走通用统计卡与 JSON）
  function ScreenResult(props) {
    const S = Y.strategyUi;
    const result = props.result;
    const rows = S.funnelRows(result.funnel);
    return html`<div>
      <div className="stat-grid">
        <${antd.Card} size="small">
          <${antd.Statistic} title="最终池" value=${Y.fmt.num(result.pool_size)} />
          <div className="empty-note">筛选日 ${result.as_of_date}</div>
        <//>
        <${antd.Card} size="small">
          <${antd.Statistic} title="否决命中" value=${Y.fmt.num(result.veto_count)} />
          <div className="empty-note">
            ${result.veto_symbols !== undefined && result.veto_symbols !== null
              ? "涉及 " + Y.fmt.num(result.veto_symbols) + " 只标的"
              : "同一标的命中多条规则各计一条"}
          </div>
        <//>
        <${antd.Card} size="small">
          <${antd.Statistic} title="待复核命中" value=${Y.fmt.num(result.review_count)} />
          <div className="empty-note">涉及 ${Y.fmt.num(result.review_symbols)} 只最终池标的</div>
        <//>
        <${antd.Card} size="small"><${antd.Statistic} title="持仓清仓告警" value=${Y.fmt.num(result.portfolio_alerts)} /><//>
        <${antd.Card} size="small"><${antd.Statistic} title="因无日 K 被否决" value=${Y.fmt.num(result.no_bars_vetoed)} /><//>
      </div>
      <${antd.Descriptions} bordered size="small" column=${5} style=${{ marginBottom: 16 }}>
        ${rows.map(function (row) {
          return html`<${antd.Descriptions.Item} key=${row.layer} label=${row.title}>${Y.fmt.num(row.n)} 只<//>`;
        })}
      <//>
      ${result.persisted === false
        ? html`<${antd.Alert}
            type="warning"
            showIcon
            style=${{ marginBottom: 16 }}
            message="调试运行：未写入命中、候选池快照与水位"
            description="带调试标的的运行只把剔除样例放进下方的结果 JSON，不影响已有候选池。"
          />`
        : html`<${antd.Alert}
            type="info"
            showIcon
            style=${{ marginBottom: 16 }}
            message="筛选结果已写入候选池快照"
            description="候选池是只读研究结论；待复核原因、被剔除明细与 CSV 导出都在候选池页。"
            action=${html`<${antd.Button}
              type="primary"
              onClick=${function () { window.location.hash = "#/sc/pool/" + result.run_id; }}
            >
              查看候选池
            <//>`}
          />`}
    </div>`;
  }

  // 旁路指标接入任务的结果：接入目录状态、各文件的行数，以及「重新筛选后才生效」的提醒
  function IngestResult(props) {
    const result = props.result;
    const items = result.items || [];
    const note = !result.directory_exists
      ? { type: "info", message: "接入目录不存在，本次未接入数据", description: "目录 " + result.ingest_dir + " 还不存在。把旁路管道产出的指标文件（CSV 或 JSON）放进去后重新运行即可，这不是故障。" }
      : !result.files
        ? { type: "info", message: "没有待接入的文件", description: "接入目录里的文件此前都已接入，或者目录是空的。文件内容变化后，下次运行会自动重新接入。" }
        : null;
    const columns = [
      { title: "文件", dataIndex: "file" },
      { title: "接入行数", dataIndex: "rows", align: "right", render: Y.fmt.num },
      { title: "新增", dataIndex: "inserted", align: "right", render: Y.fmt.num },
      { title: "更新", dataIndex: "updated", align: "right", render: Y.fmt.num },
      { title: "批内重复", dataIndex: "duplicates", align: "right", render: Y.fmt.num },
    ];
    return html`<div>
      <div className="stat-grid">
        <${antd.Card} size="small"><${antd.Statistic} title="接入文件" value=${Y.fmt.num(result.files || 0)} /><//>
        <${antd.Card} size="small"><${antd.Statistic} title="接入行数" value=${Y.fmt.num(result.rows || 0)} /><//>
        <${antd.Card} size="small"><${antd.Statistic} title="新增" value=${Y.fmt.num(result.inserted || 0)} /><//>
        <${antd.Card} size="small"><${antd.Statistic} title="更新" value=${Y.fmt.num(result.updated || 0)} /><//>
        <${antd.Card} size="small"><${antd.Statistic} title="批内重复" value=${Y.fmt.num(result.duplicates || 0)} /><//>
      <//>
      ${note
        ? html`<${antd.Alert} type=${note.type} showIcon style=${{ marginBottom: 16 }} message=${note.message} description=${note.description} />`
        : html`<${antd.Alert}
            type="success"
            showIcon
            style=${{ marginBottom: 16 }}
            message="旁路指标已入库"
            description="新接入的指标要在重新运行选股筛选之后，才会影响候选池与待复核。"
            action=${html`<${antd.Button} type="primary" onClick=${function () { window.location.hash = "#/sc/run"; }}>去运行筛选<//>`}
          />`}
      ${items.length
        ? html`<${antd.Table} rowKey="file" size="small" pagination=${items.length > 10 ? { pageSize: 10 } : false}
            dataSource=${items} columns=${columns} style=${{ marginBottom: 16 }} />`
        : null}
    </div>`;
  }

  function TaskDetail(props) {
    const id = props.params && props.params.id;
    const task = Y.useApi("/tasks/" + id, [id], 3000);
    const record = task.data;

    React.useEffect(
      function () {
        const onTask = function (event) {
          if (event.detail && event.detail.task_id === id) task.reload();
        };
        window.addEventListener("yafip-task", onTask);
        return () => window.removeEventListener("yafip-task", onTask);
      },
      [id, task.reload]
    );

    async function kill() {
      Y.confirm("杀死任务", "请求停止；已入库单元不回滚，将在当前交易单元结束后退出。", async function () {
        try {
          await Y.api("/tasks/" + id + "/kill", { method: "POST" });
          antd.message.warning("已请求停止");
          task.reload();
        } catch (error) {
          Y.notifyError(error);
        }
      });
    }

    async function retry() {
      try {
        const data = await Y.api("/tasks/" + id + "/retry", { method: "POST" });
        antd.message.success("已重跑");
        window.location.hash = "#/tasks/" + data.task_id;
      } catch (error) {
        Y.notifyError(error);
      }
    }

    function remove() {
      Y.confirm("删除任务", "删除任务记录与日志（不删除已入库数据），不可恢复。", async function () {
        try {
          await Y.api("/tasks/" + id, { method: "DELETE" });
          antd.message.success("已删除");
          window.location.hash = "#/tasks";
        } catch (error) {
          Y.notifyError(error);
        }
      });
    }

    if (task.error) {
      return html`<${antd.Alert} type="error" showIcon message="加载任务失败" description=${task.error} />`;
    }
    if (!record) return html`<${antd.Spin} size="large" />`;

    const active = ["PENDING", "RUNNING", "STOPPING"].indexOf(record.status) >= 0;
    const step = record.status === "PENDING" ? 1 : record.status === "SUCCESS" ? 4 : active ? 2 : 2;
    const result = record.result;
    const failedUnits = (result && result.failed_units) || [];
    const isScreen = record.task_type === "strategy.screen";
    const isIngest = record.task_type === "strategy.ingest";
    // 步骤条是按任务类型近似映射的阶段名（真实阶段以进度条下方的阶段文案与日志为准）
    const stepTitles = isScreen
      ? ["创建", "排队", "逐层筛选", "持仓复跑", "完成"]
      : isIngest
      ? ["创建", "排队", "扫描目录", "接入文件", "完成"]
      : ["创建", "排队", "抓取中", "复权计算", "完成"];

    const resultColumns = [
      { title: "交易日", dataIndex: "trade_date", width: 130 },
      { title: "错误", dataIndex: "error" },
    ];

    return html`
      <div>
        <${Y.PageHeader}
          title=${"任务 " + Y.fmt.shortId(record.id)}
          subtitle=${(record.task_type_label || record.task_type) + " · " + (record.executor || "-") + " · " + (record.market || "跨市场") + " · " + record.source}
          extra=${html`<${antd.Space}>
            <${antd.Button} onClick=${function () { window.location.hash = "#/tasks"; }}>返回列表<//>
            ${active
              ? html`<${antd.Button} danger onClick=${kill}>杀死<//>`
              : html`<${antd.Button} type="primary" onClick=${retry}>重跑<//>`}
            ${!active ? html`<${antd.Button} danger onClick=${remove}>删除<//>` : null}
          <//>`}
        />

        ${record.error
          ? html`<${antd.Alert}
              type="error"
              showIcon
              style=${{ marginBottom: 16 }}
              message="任务失败"
              description=${html`<pre className="code-block" style=${{ maxHeight: 240 }}>${record.error}</pre>`}
            />`
          : null}

        <${antd.Card} style=${{ marginBottom: 16 }}>
          <div style=${{ display: "flex", alignItems: "center", gap: 16, marginBottom: 12 }}>
            <${Y.TaskStatusTag} status=${record.status} />
            <${antd.Tag}>${record.stage || "-"}</${antd.Tag}>
            ${record.message ? html`<span style=${{ color: "#6b7280" }}>${record.message}</span>` : null}
          </div>
          <${antd.Progress}
            percent=${Math.round(Number(record.progress || 0))}
            status=${record.status === "FAILED" ? "exception" : record.status === "SUCCESS" ? "success" : record.status === "KILLED" ? "normal" : "active"}
            strokeColor=${record.status === "KILLED" ? "#FA8C16" : undefined}
          />
          <${antd.Steps}
            style=${{ marginTop: 20 }}
            size="small"
            current=${step}
            items=${stepTitles.map(function (title) { return { title: title }; })}
          />
        <//>

        <${antd.Tabs}
          items=${[
            {
              key: "overview",
              label: "概览",
              children: html`<div>
                <${antd.Descriptions} bordered column=${{ xs: 1, md: 2 }} size="small" style=${{ marginBottom: 16 }}>
                  <${antd.Descriptions.Item} label="任务 ID"><span className="mono">${record.id}</span><//>
                  <${antd.Descriptions.Item} label="状态">${record.status}<//>
                  <${antd.Descriptions.Item} label="任务类型">
                    ${record.task_type_label || record.task_type}
                    <span className="mono" style=${{ color: "#6b7280", marginLeft: 8 }} title="类型代码">${record.task_type}<//>
                  <//>
                  <${antd.Descriptions.Item} label="执行器">${record.executor}<//>
                  <${antd.Descriptions.Item} label="市场">${record.market || "跨市场"}<//>
                  <${antd.Descriptions.Item} label="来源">${record.source}<//>
                  <${antd.Descriptions.Item} label="锁">${record.lock_key}<//>
                  <${antd.Descriptions.Item} label="重跑自">${record.retry_of || "-"}<//>
                  <${antd.Descriptions.Item} label="创建">${Y.fmt.time(record.created_at)}<//>
                  <${antd.Descriptions.Item} label="开始">${Y.fmt.time(record.started_at)}<//>
                  <${antd.Descriptions.Item} label="结束">${Y.fmt.time(record.finished_at)}<//>
                  <${antd.Descriptions.Item} label="进度">${Math.round(record.progress)}%<//>
                <//>

                ${result
                  ? html`<div>
                      ${isScreen ? html`<${ScreenResult} result=${result} />` : null}
                      ${isIngest ? html`<${IngestResult} result=${result} />` : null}
                      <div className="stat-grid">
                        ${result.dates_total !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="交易日" value=${result.dates_total} /><//>`
                          : null}
                        ${result.dates_done !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="完成" value=${result.dates_done} /><//>`
                          : null}
                        ${result.dates_reused !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="复用" value=${result.dates_reused} /><//>`
                          : null}
                        ${result.dates_failed !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="失败" value=${result.dates_failed} valueStyle=${{ color: result.dates_failed ? "#cf1322" : undefined }} /><//>`
                          : null}
                        ${result.rows_daily !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="日K写入" value=${result.rows_daily} formatter=${Y.fmt.num} /><//>`
                          : null}
                        ${result.filtered_rows !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="白名单过滤" value=${result.filtered_rows} formatter=${Y.fmt.num} /><//>`
                          : null}
                        ${result.hit_count !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="白名单入选" value=${result.hit_count} /><//>`
                          : null}
                        ${result.elapsed_sec !== undefined
                          ? html`<${antd.Card} size="small"><${antd.Statistic} title="耗时(秒)" value=${result.elapsed_sec} /><//>`
                          : null}
                      </div>
                      ${failedUnits.length
                        ? html`<${antd.Card} size="small" title="失败单元" style=${{ marginBottom: 16 }}>
                            <${antd.Table} rowKey="trade_date" size="small" pagination=${{ pageSize: 10 }} dataSource=${failedUnits} columns=${resultColumns} />
                          <//>`
                        : null}
                      ${(record.staging_batches || []).length
                        ? html`<${antd.Card} size="small" title="Staging 批次" style=${{ marginBottom: 16 }}>
                            <${antd.Table}
                              rowKey="batch_id"
                              size="small"
                              pagination=${false}
                              dataSource=${record.staging_batches}
                              columns=${[
                                { title: "批次", dataIndex: "batch_id", width: 130, render: (v) => html`<span className="mono">${Y.fmt.shortId(v)}</span>` },
                                { title: "市场", dataIndex: "market", width: 80 },
                                { title: "数据集", dataIndex: "dataset", width: 80 },
                                { title: "行数", dataIndex: "rows", width: 90, render: (v) => Y.fmt.num(v) },
                                { title: "状态", dataIndex: "status", width: 100 },
                                { title: "校验时间", dataIndex: "validated_at", width: 150, render: (v) => Y.fmt.time(v) },
                                { title: "提交时间", dataIndex: "applied_at", width: 150, render: (v) => Y.fmt.time(v) },
                                { title: "错误", dataIndex: "error", ellipsis: true },
                              ]}
                            />
                          <//>`
                        : null}
                      <${antd.Card} size="small" title="结果 JSON">
                        <${Y.JsonViewer} value=${result} />
                      <//>
                    </div>`
                  : html`<${Y.EmptyNote}>任务尚未产生结果<//>`}
              </div>`,
            },
            {
              key: "logs",
              label: "实时日志",
              children: html`<${Y.LogViewer} taskId=${record.id} live=${active} />`,
            },
            {
              key: "params",
              label: "参数快照",
              children: html`<${Y.JsonViewer} value=${record.params} />`,
            },
          ]}
        />
      </div>
    `;
  }

  Y.pages.task_detail = TaskDetail;
})();
