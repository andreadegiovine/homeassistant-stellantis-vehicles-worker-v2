import ast
import asyncio
from pathlib import Path
import time
import unittest
import uuid
from urllib.parse import parse_qs, urlparse


def load_fetch(browser):
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    fetch = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "fetch"
    )
    fetch.decorator_list = []
    fetch.args.args[0].annotation = None

    async def trace_step(stage, operation, process_id):
        return await operation

    def log_process(*args):
        return None

    namespace = {
        "asyncio": asyncio,
        "time": time,
        "uuid": uuid,
        "parse_qs": parse_qs,
        "urlparse": urlparse,
        "browser": browser,
        "browser_lock": asyncio.Lock(),
        "DEFAULT_TIMEOUT_PAGE": 50000,
        "DEFAULT_TIMEOUT_INPUT": 50000,
        "trace_step": trace_step,
        "log_process": log_process,
        "log_start_process": log_process,
        "log_start_context": log_process,
        "log_end_context": log_process,
        "log_end_process": log_process,
        "http_response": lambda message, process_id, status=400: (status, message),
        "safe_url": lambda url: url,
        "safe_error_message": lambda error: str(error),
        "is_login_url": lambda url: url.startswith("https://idpcvs.peugeot.com/"),
    }
    exec(compile(ast.Module(body=[fetch], type_ignores=[]), "worker_route", "exec"), namespace)
    return namespace["fetch"]

def load_healthcheck(browser_lock):
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    healthcheck = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "healthcheck"
    )
    healthcheck.decorator_list = []
    namespace = {
        "asyncio": asyncio,
        "uuid": uuid,
        "browser_lock": browser_lock,
        "browser": None,
        "playwright": None,
        "log_start_process": lambda *args: None,
        "log_process": lambda *args: None,
        "log_end_process": lambda *args: None,
    }
    exec(
        compile(ast.Module(body=[healthcheck], type_ignores=[]), "healthcheck", "exec"),
        namespace,
    )
    return namespace["healthcheck"]


class Request:
    async def json(self):
        return {
            "url": "https://idpcvs.peugeot.com/test",
            "email": "synthetic",
            "password": "synthetic",
            "timeout_page": 80,
            "timeout_input": 50000,
        }


class Browser:
    def __init__(self, mode):
        self.mode = mode
        self.callbacks = {}
        self.task = None
        self.delivered = False
        self.closed = False
        self.fill_timeouts = []

    async def new_context(self, **kwargs):
        return self

    async def new_page(self):
        return self

    def on(self, name, callback):
        self.callbacks[name] = callback

    async def goto(self, *args, **kwargs):
        return None

    async def wait_for_selector(self, *args, **kwargs):
        return None

    def locator(self, selector):
        return Locator(self, selector)

    async def wait_for_load_state(self, *args, **kwargs):
        return None

    async def deliver(self):
        class CallbackRequest:
            url = "mymap://oauth2redirect/de?code=synthetic-code"
            resource_type = "other"
            method = "GET"
            failure = "net::ERR_ABORTED"

        await self.callbacks["requestfailed"](CallbackRequest())
        self.delivered = True

    async def click(self, selector, **kwargs):
        if "cvs_from" not in selector:
            return None
        if self.mode == "early":
            await self.deliver()
        elif self.mode == "delayed":
            async def later():
                await asyncio.sleep(0.02)
                await self.deliver()

            self.task = asyncio.create_task(later())
        return None

    async def close(self):
        if self.mode in {"early", "delayed"}:
            assert self.delivered
        self.closed = True


class Locator:
    def __init__(self, browser, selector):
        self.browser = browser
        self.selector = selector

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def evaluate(self, script):
        return {
            "tag": "INPUT",
            "name": "username" if "username" in self.selector else "password",
            "type": "text" if "username" in self.selector else "password",
            "visible": True,
            "disabled": False,
            "readOnly": False,
            "ariaDisabled": None,
        }

    async def fill(self, value, timeout):
        self.browser.fill_timeouts.append(timeout)
        if self.browser.mode == "fill-timeout" and "username" in self.selector:
            raise TimeoutError("synthetic action timeout")


class OAuthCodeWaitTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, mode):
        browser = Browser(mode)
        result = await load_fetch(browser)(Request())
        if browser.task:
            await browser.task
        self.assertTrue(browser.closed)
        return result

    async def test_callback_arriving_before_wait_is_not_lost(self):
        self.assertEqual(await self.run_case("early"), (200, "synthetic-code"))

    async def test_delayed_callback_keeps_context_open(self):
        self.assertEqual(await self.run_case("delayed"), (200, "synthetic-code"))

    async def test_missing_callback_times_out_and_closes_context(self):
        result = await self.run_case("missing")
        self.assertEqual(result[0], 400)
        self.assertIn("TimeoutError", result[1])

    async def test_stalled_input_action_has_a_bounded_timeout(self):
        browser = Browser("fill-timeout")
        result = await load_fetch(browser)(Request())
        self.assertEqual(result[0], 400)
        self.assertIn("synthetic action timeout", result[1])
        self.assertEqual(browser.fill_timeouts, [10000])
        self.assertTrue(browser.closed)

    async def test_previous_callback_does_not_unblock_next_request(self):
        await self.run_case("early")
        result = await self.run_case("missing")
        self.assertEqual(result[0], 400)
        self.assertIn("TimeoutError", result[1])

    async def test_healthcheck_returns_while_auth_holds_browser_lock(self):
        browser_lock = asyncio.Lock()
        await browser_lock.acquire()
        try:
            result = await asyncio.wait_for(load_healthcheck(browser_lock)(), 0.1)
        finally:
            browser_lock.release()
        self.assertEqual(result, {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
