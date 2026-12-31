"""研究域任务 handler 与任务标识。

辅助任务，参照 quality.scan / derived.rebuild 直连提交（不注册到 ExecutorRegistry，
避免出现在数据抓取表单）；全部由界面人工触发（I-09），计算与写入在 strategy/service.py。

- strategy.screen：选股筛选（概览 / 运行筛选 / 候选池页）；
- strategy.ingest：旁路指标接入（扫描接入目录，逐文件整批入库）。
"""

TASK_TYPE_SCREEN = "strategy.screen"
EXECUTOR_SCREEN = "local.strategy.screen"
HANDLER_SCREEN = "data.strategy_screen"

TASK_TYPE_INGEST = "strategy.ingest"
EXECUTOR_INGEST = "local.strategy.ingest"
HANDLER_INGEST = "data.strategy_ingest"


def make_screen_handler(service):
    def screen(ctx, params: dict) -> dict:
        return service.screen(ctx, params)

    return screen


def make_ingest_handler(service):
    def ingest(ctx, params: dict) -> dict:
        return service.ingest(ctx, params)

    return ingest
