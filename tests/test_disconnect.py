import asyncio
import json
import unittest
from typing import Any, cast
from unittest.mock import patch

from llm_proxy_lanes.core import Scheduler
import llm_proxy_lanes.app as app_module


class SchedulerDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_queued_ticket_is_removed(self):
        scheduler = Scheduler()
        # Keep the only slot occupied so the ticket remains queued.
        scheduler.busy_slots = scheduler.slot_total
        scheduler.running[1] = 1

        task = asyncio.create_task(scheduler.submit(2))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(len(scheduler.queues[2]), 0)
        self.assertEqual(scheduler.busy_slots, scheduler.slot_total)
        self.assertEqual(scheduler.running[2], 0)

    async def test_cancel_after_admission_releases_reservation(self):
        scheduler = Scheduler()
        runner = asyncio.create_task(scheduler.run())
        real_event = asyncio.Event

        class ControlledEvent:
            def __init__(self):
                self._event = real_event()

            def set(self):
                self._event.set()

            async def wait(self):
                await self._event.wait()
                # Keep the waiter pending after admission so cancellation
                # exercises the scheduler-won race.
                await real_event().wait()

        task = None
        try:
            with patch("llm_proxy_lanes.core.asyncio.Event", ControlledEvent):
                task = asyncio.create_task(scheduler.submit(1))
                for _ in range(100):
                    if scheduler.admitted[1]:
                        break
                    await asyncio.sleep(0)
                else:
                    self.fail("ticket was not admitted")
                self.assertEqual(scheduler.busy_slots, 1)

                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(scheduler.busy_slots, 0)
                self.assertEqual(scheduler.running[1], 0)
        finally:
            if task is not None and not task.done():
                task.cancel()
            if scheduler.busy_slots:
                await scheduler.finish(1)
            runner.cancel()
            await asyncio.gather(
                *(t for t in (task, runner) if t is not None),
                return_exceptions=True)


class FakeScheduler:
    def __init__(self):
        self.finished = []
        self.records = []

    async def submit(self, lane):
        return 0.0

    async def finish(self, lane):
        self.finished.append(lane)

    def record(self, entry):
        self.records.append(entry)


class FakeRequest:
    method = "POST"
    headers = {"content-type": "application/json"}

    async def body(self):
        return json.dumps({
            "model": "test",
            "messages": [],
            "stream": False,
        }).encode()

    async def is_disconnected(self):
        return False


class DisconnectedRequest(FakeRequest):
    async def is_disconnected(self):
        return True


class FakeClient:
    instance = None

    def __init__(self, *args, **kwargs):
        self.closed = False
        self.started = asyncio.Event()
        FakeClient.instance = self

    def build_request(self, *args, **kwargs):
        return object()

    async def send(self, *args, **kwargs):
        self.started.set()
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


class FakeResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self):
        self.closed = False

    async def aiter_raw(self):
        yield b'{"ok":true}'

    async def aclose(self):
        self.closed = True


class FakeResponseClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.response = FakeResponse()

    async def send(self, *args, **kwargs):
        self.started.set()
        return self.response


class ProxyDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_upstream_send_releases_slot(self):
        scheduler = FakeScheduler()
        FakeClient.instance = None
        with patch.object(app_module, "sched", scheduler), patch.object(
                app_module.httpx, "AsyncClient", FakeClient):
            task = asyncio.create_task(
                app_module.proxy(cast(Any, FakeRequest()), "1/v1/chat/completions"))
            for _ in range(100):
                client = FakeClient.instance
                if client is not None and client.started.is_set():
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("upstream request did not start")

            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            self.assertEqual(scheduler.finished, [1])
            self.assertTrue(client.closed)

    async def test_disconnect_while_queued_removes_ticket(self):
        scheduler = Scheduler()
        scheduler.busy_slots = scheduler.slot_total
        scheduler.running[1] = 1
        with patch.object(app_module, "sched", scheduler):
            result = await app_module._submit_with_disconnect(
                cast(Any, DisconnectedRequest()), 2)

        self.assertIsNone(result)
        self.assertEqual(len(scheduler.queues[2]), 0)
        self.assertEqual(scheduler.busy_slots, scheduler.slot_total)

    async def test_normal_completion_releases_slot_once(self):
        scheduler = FakeScheduler()
        FakeClient.instance = None
        with patch.object(app_module, "sched", scheduler), patch.object(
                app_module.httpx, "AsyncClient", FakeResponseClient):
            response = await app_module.proxy(
                cast(Any, FakeRequest()), "1/v1/chat/completions")
            client = FakeClient.instance
            assert client is not None
            chunks = [chunk async for chunk in response.body_iterator]

            self.assertEqual(chunks, [b'{"ok":true}'])
            self.assertEqual(scheduler.finished, [1])
            self.assertEqual(len(scheduler.records), 1)
            self.assertTrue(client.closed)
            self.assertTrue(client.response.closed)


if __name__ == "__main__":
    unittest.main()
