"""SSE 广播真实行为测试（此前仅用假 CaptureSSE 替身，自身零行为断言）。"""
from __future__ import annotations

import asyncio

from yafip.core.sse import SSEBroker


def test_publish_without_bound_loop_is_noop():
    """未绑定事件循环时发布是安全空操作（测试线程/启动前路径）。"""
    broker = SSEBroker()
    broker.publish({"type": "task", "task_id": "t1"})
    assert broker.subscriber_count == 0


def test_stream_connected_publish_and_task_id_filter():
    """订阅首帧、线程安全投递、task_id 过滤、退订清理。"""
    async def scenario():
        broker = SSEBroker()
        broker.bind_loop(asyncio.get_running_loop())
        gen = broker.stream(task_id="t1", heartbeat_sec=30)

        assert await gen.__anext__() == {"type": "connected", "task_id": "t1"}
        assert broker.subscriber_count == 1

        broker.publish({"type": "task", "task_id": "t2", "progress": 90})
        broker.publish({"type": "task", "task_id": "t1", "progress": 50})
        event = await asyncio.wait_for(gen.__anext__(), timeout=1)
        assert event["task_id"] == "t1", "必须过滤掉其他任务的事件"
        assert event["progress"] == 50

        await gen.aclose()
        assert broker.subscriber_count == 0, "退订后不得残留订阅者"

    asyncio.run(scenario())


def test_stream_all_receives_every_task_event():
    """不传 task_id 的订阅端接收所有任务事件。"""
    async def scenario():
        broker = SSEBroker()
        broker.bind_loop(asyncio.get_running_loop())
        gen = broker.stream(heartbeat_sec=30)
        assert await gen.__anext__() == {"type": "connected", "task_id": None}

        broker.publish({"type": "task", "task_id": "a", "progress": 10})
        broker.publish({"type": "task", "task_id": "b", "progress": 20})
        received = [
            await asyncio.wait_for(gen.__anext__(), timeout=1) for _ in range(2)
        ]
        assert [event["task_id"] for event in received] == ["a", "b"]
        await gen.aclose()

    asyncio.run(scenario())


def test_offer_drops_oldest_and_keeps_latest_on_full_queue():
    """慢客户端队列满时丢最旧一条、保留最新进度。"""
    queue: asyncio.Queue = asyncio.Queue(maxsize=2)
    queue.put_nowait({"n": 1})
    queue.put_nowait({"n": 2})

    SSEBroker._offer(queue, {"n": 3})

    assert queue.qsize() == 2
    assert queue.get_nowait() == {"n": 2}
    assert queue.get_nowait() == {"n": 3}


def test_stream_yields_heartbeat_on_idle_timeout():
    """空闲超时产出心跳帧，避免长连接被代理断开。"""
    async def scenario():
        broker = SSEBroker()
        gen = broker.stream(heartbeat_sec=1)
        assert (await gen.__anext__())["type"] == "connected"
        assert await asyncio.wait_for(gen.__anext__(), timeout=2) == {"type": "heartbeat"}
        await gen.aclose()

    asyncio.run(scenario())
