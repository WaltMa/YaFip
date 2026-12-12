"""derived.rebuild 任务 handler。

辅助任务，参照 quality.scan 直连提交（不注册到 ExecutorRegistry，避免出现在数据抓取表单）。
计算与写入在 data/derived/service.py；这里只保留任务标识与 handler 装配。
"""

TASK_TYPE = "derived.rebuild"
EXECUTOR = "local.derived.rebuild"
HANDLER = "data.derived_rebuild"


def make_rebuild_handler(service):
    def rebuild(ctx, params: dict) -> dict:
        return service.rebuild(ctx, params)

    return rebuild
