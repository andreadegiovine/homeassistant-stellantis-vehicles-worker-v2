"""Exercise the worker route with a fake browser; no login or dependencies needed."""
import ast
import asyncio
from pathlib import Path
import time
import unittest
import uuid


def load_fetch(browser):
    tree = ast.parse(Path(__file__).with_name('main.py').read_text())
    fetch = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'fetch')
    fetch.decorator_list = []
    fetch.args.args[0].annotation = None

    async def trace_step(stage, operation, process_id):
        return await operation

    ns = dict(asyncio=asyncio, time=time, uuid=uuid, browser=browser,
              browser_lock=asyncio.Lock(), force_debug=False,
              trace_step=trace_step,
              http_response=lambda message, process_id, status=400: (status, message))
    for name in ('log_start_process', 'log_start_context', 'log_end_context', 'log_process'):
        ns[name] = lambda *args: None
    exec(compile(ast.Module(body=[fetch], type_ignores=[]), 'worker_route', 'exec'), ns)
    return ns['fetch']


class Request:
    async def json(self):
        return dict(url='https://id-dcr.peugeot.com/test', email='synthetic',
                    password='synthetic', timeout_page=80, timeout_input=80)


class Browser:
    def __init__(self, mode):
        self.mode = mode
        self.callback = None
        self.task = None
        self.delivered = False
        self.closed = False

    async def new_context(self, **kwargs):
        return self

    async def new_page(self):
        return self

    def on(self, name, callback):
        self.callback = callback

    async def goto(self, *args, **kwargs):
        pass

    async def wait_for_selector(self, *args, **kwargs):
        pass

    async def type(self, *args, **kwargs):
        pass

    async def wait_for_load_state(self, *args, **kwargs):
        pass

    async def deliver(self):
        class CallbackRequest:
            url = 'mymap://oauth2redirect/de?code=synthetic-code&scope=test'
        await self.callback(CallbackRequest())
        self.delivered = True

    async def click(self, selector):
        if 'cvs_from' not in selector:
            return
        if self.mode == 'early':
            await self.deliver()
        elif self.mode == 'delayed':
            async def later():
                await asyncio.sleep(0.02)
                await self.deliver()
            self.task = asyncio.create_task(later())

    async def close(self):
        if self.mode != 'missing':
            assert self.delivered, 'Browser closed before callback arrived'
        self.closed = True


class CodeWaitTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, mode):
        browser = Browser(mode)
        started = time.monotonic()
        result = await load_fetch(browser)(Request())
        elapsed = time.monotonic() - started
        if browser.task:
            await browser.task
        self.assertTrue(browser.closed)
        return result, elapsed

    async def test_delayed_callback_keeps_context_open(self):
        result, elapsed = await self.run_case('delayed')
        self.assertEqual(result, (200, 'synthetic-code'))
        self.assertGreaterEqual(elapsed, 0.02)

    async def test_callback_before_wait_is_not_lost(self):
        result, _ = await self.run_case('early')
        self.assertEqual(result, (200, 'synthetic-code'))

    async def test_missing_callback_times_out_and_closes_context(self):
        result, elapsed = await self.run_case('missing')
        self.assertEqual(result[0], 400)
        self.assertIn('TimeoutError', result[1])
        self.assertGreaterEqual(elapsed, 0.08)

    async def test_previous_success_does_not_unblock_next_request(self):
        await self.run_case('early')
        result, elapsed = await self.run_case('missing')
        self.assertEqual(result[0], 400)
        self.assertGreaterEqual(elapsed, 0.08)


if __name__ == '__main__':
    unittest.main()
