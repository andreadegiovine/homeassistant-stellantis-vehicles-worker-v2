import ast
import asyncio
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
import uuid
from urllib.parse import parse_qs, urlparse
from types import SimpleNamespace


def load_progress_logging(progress_processes):
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    names = {"log_process", "log_start_process", "log_end_process"}
    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    namespace = {
        "asyncio": asyncio,
        "time": time,
        "manual_progress_processes": progress_processes,
        "process_starts": {},
        "ok_count": 0,
        "ko_count": 0,
        "print": lambda *args, **kwargs: None,
    }
    exec(
        compile(ast.Module(body=functions, type_ignores=[]), "progress_logging", "exec"),
        namespace,
    )
    return namespace


def load_manual_progress_events():
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    endpoint = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "manual_progress_events"
    )
    endpoint.decorator_list = []
    channels = {}
    namespace = {
        "asyncio": asyncio,
        "json": json,
        "uuid": uuid,
        "Request": object,
        "HTTPException": Exception,
        "StreamingResponse": TestStreamingResponse,
        "manual_progress_channels": channels,
    }
    exec(
        compile(ast.Module(body=[endpoint], type_ignores=[]), "manual_progress_events", "exec"),
        namespace,
    )
    return namespace["manual_progress_events"], channels


def load_fetch(browser, progress_channel=None, post_submit_timeout=80):
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    fetch = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "fetch"
    )
    fetch.decorator_list = []
    fetch.args.args[0].annotation = None

    async def trace_step(stage, operation, process_id):
        return await operation

    progress_processes = {}
    progress_channels = (
        {"test-progress": progress_channel} if progress_channel is not None else {}
    )
    logging = load_progress_logging(progress_processes)

    def http_response(message, process_id, status=400):
        logging["log_process"](f"HTTP response status={status}", process_id, True)
        logging["log_end_process"](process_id)
        return status, message

    def video_http_response(content, error, process_id, status=400, code=None):
        logging["log_process"](
            f"HTTP response status={status} with authentication recording",
            process_id,
            True,
        )
        logging["log_end_process"](process_id)
        return "video", content, error, status, code

    restart_calls = []
    wait_for_timeouts = []
    logged_messages = []

    async def test_wait_for(awaitable, timeout):
        wait_for_timeouts.append(timeout)
        test_timeout = min(timeout, 0.001) if timeout > 1 else timeout
        return await asyncio.wait_for(awaitable, test_timeout)

    async def test_wait(tasks, timeout=None, return_when=asyncio.ALL_COMPLETED):
        if timeout is not None:
            wait_for_timeouts.append(timeout * 1000)
            timeout = min(timeout, 0.05) if timeout > 0.05 else timeout
        return await asyncio.wait(tasks, timeout=timeout, return_when=return_when)

    test_asyncio = SimpleNamespace(**vars(asyncio))
    test_asyncio.wait_for = test_wait_for
    test_asyncio.wait = test_wait

    def log_process(message, *args):
        logged_messages.append(message)
        logging["log_process"](message, *args)

    async def restart_browser(process_id, after_browser_close=None):
        restart_calls.append(process_id)
        if after_browser_close is not None:
            await after_browser_close()

    namespace = {
        "asyncio": test_asyncio,
        "time": time,
        "uuid": uuid,
        "tempfile": tempfile,
        "Path": Path,
        "re": re,
        "parse_qs": parse_qs,
        "urlparse": urlparse,
        "quote": lambda value, safe="": value,
        "browser": browser,
        "browser_lock": asyncio.Lock(),
        "manual_progress_channels": progress_channels,
        "manual_progress_processes": progress_processes,
        "FAILED_CONTEXT_CLOSE_TIMEOUT": 0.01,
        "FILL_RETRY_DELAY": 0.001,
        "FILL_RETRY_COUNT": 3,
        "DEFAULT_TIMEOUT_PAGE": 50000,
        "DEFAULT_TIMEOUT_INPUT": 90000,
        "DEFAULT_TIMEOUT_POST_SUBMIT": post_submit_timeout,
        "trace_step": trace_step,
        "restart_browser": restart_browser,
        "log_process": log_process,
        "log_start_process": logging["log_start_process"],
        "log_start_context": lambda *args: None,
        "log_end_context": lambda *args: None,
        "log_end_process": logging["log_end_process"],
        "http_response": http_response,
        "video_http_response": video_http_response,
        "safe_url": lambda url: url,
        "safe_error_message": lambda error: str(error),
        "is_login_url": lambda url: url.startswith("https://idpcvs.peugeot.com/"),
    }
    exec(compile(ast.Module(body=[fetch], type_ignores=[]), "worker_route", "exec"), namespace)
    fetch = namespace["fetch"]
    fetch.restart_calls = restart_calls
    fetch.wait_for_timeouts = wait_for_timeouts
    fetch.logged_messages = logged_messages
    return fetch

def load_healthcheck(browser_lock, browser=None, playwright=None, start_browser=None):
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    healthcheck = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "healthcheck"
    )
    healthcheck.decorator_list = []

    async def no_op_start_browser():
        return None

    namespace = {
        "asyncio": asyncio,
        "uuid": uuid,
        "browser_lock": browser_lock,
        "browser": browser,
        "playwright": playwright,
        "start_browser": start_browser or no_op_start_browser,
        "log_start_process": lambda *args: None,
        "log_process": lambda *args: None,
        "log_end_process": lambda *args: None,
        "safe_error_message": lambda error: str(error),
    }
    exec(
        compile(ast.Module(body=[healthcheck], type_ignores=[]), "healthcheck", "exec"),
        namespace,
    )
    return namespace["healthcheck"]


class HealthBrowser:
    def __init__(self, connected):
        self.connected = connected
        self.context_creations = 0
        self.closed = False

    def is_connected(self):
        return self.connected

    async def new_context(self):
        self.context_creations += 1
        return None

    async def close(self):
        self.closed = True


class HealthPlaywright:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


def load_video_http_response():
    tree = ast.parse(Path(__file__).with_name("main.py").read_text())
    helper = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "video_http_response"
    )
    namespace = {
        "Response": TestResponse,
        "ok_count": 0,
        "ko_count": 0,
        "quote": lambda value, safe="": value,
        "log_process": lambda *args: None,
        "log_end_process": lambda *args: None,
    }
    exec(compile(ast.Module(body=[helper], type_ignores=[]), "video_response", "exec"), namespace)
    return namespace["video_http_response"]


class TestResponse:
    def __init__(self, content, status_code, media_type, headers):
        self.body = content
        self.status_code = status_code
        self.media_type = media_type
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.headers["content-type"] = media_type


class TestStreamingResponse:
    def __init__(self, content, media_type, headers):
        self.content = content
        self.media_type = media_type
        self.headers = headers


class Request:
    def __init__(
        self,
        record_video=False,
        allow_video=False,
        timeout_input=None,
        progress_id=None,
        email="synthetic",
        password="synthetic",
    ):
        self.record_video = record_video
        self.state = SimpleNamespace(
            allow_video=allow_video,
            progress_id=progress_id,
        )
        self.timeout_input = timeout_input
        self.email = email
        self.password = password

    async def json(self):
        payload = {
            "url": "https://idpcvs.peugeot.com/test",
            "email": self.email,
            "password": self.password,
            "timeout_page": 80,
            "record_video": self.record_video,
        }
        if self.timeout_input is not None:
            payload["timeout_input"] = self.timeout_input
        return payload


class Video:
    def __init__(self, path, hang=False):
        self.file_path = path
        self.hang = hang

    async def path(self):
        if self.hang:
            await asyncio.Event().wait()
        return str(self.file_path)


class Browser:
    def __init__(self, mode):
        self.mode = mode
        self.url = "https://idpcvs.peugeot.com/test"
        self.callbacks = {}
        self.task = None
        self.delivered = False
        self.closed = False
        self.fill_timeouts = []
        self.fill_attempts = []
        self.consent_waits = 0
        self.consent_wait_cancelled = False
        self.video = None
        self.video_path = None
        self.login_selector_timeouts = []
        self.input_events = []
        self.frames = [self]
        self.diagnostic_calls = 0
        self.consent_selectors = []
        self.diagnostic_fields = [{
            "id": "login-email",
            "name": "email",
            "type": "email",
            "placeholder": "Email",
            "autocomplete": "username",
            "visible": True,
            "disabled": False,
            "readOnly": False,
        }]
        self.diagnostic_alerts = []
        self.diagnostic_loaders = []

    async def new_context(self, **kwargs):
        if "record_video_dir" in kwargs:
            self.video_path = Path(kwargs["record_video_dir"]) / "test.webm"
            self.video_path.write_bytes(b"synthetic-video")
            self.video = Video(self.video_path, hang=self.mode == "hang-video-finalize")
        return self

    async def new_page(self):
        return self

    def on(self, name, callback):
        self.callbacks[name] = callback

    async def goto(self, *args, **kwargs):
        return None

    async def wait_for_selector(self, *args, **kwargs):
        if "gigya-login-form" in args[0]:
            self.login_selector_timeouts.append(kwargs.get("timeout"))
            field = "email" if "username" in args[0] else "password"
            self.input_events.append(("wait", field))
            if self.mode == "slow-password" and field == "password":
                await asyncio.sleep(0.02)
        if self.mode == "login-selector-timeout" and "username" in args[0]:
            raise TimeoutError("synthetic email selector timeout")
        if "consentbutton" in args[0] or "cvs_from" in args[0]:
            self.consent_selectors.append(args[0])
            self.consent_waits += 1
            if self.mode in {"late-consent", "late-consent-button"}:
                await asyncio.sleep(0.02)
            elif self.mode in {"code-before-consent", "missing"}:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if self.mode == "code-before-consent":
                        self.consent_wait_cancelled = True
                    raise
        return None

    def locator(self, selector):
        return Locator(self, selector)

    async def wait_for_load_state(self, *args, **kwargs):
        return None

    async def title(self):
        return "Synthetic login"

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
            if self.mode == "code-before-consent" and "gigya-login-form" in selector:
                await self.deliver()
            return None
        if self.mode in {
            "early",
            "late-consent",
            "late-consent-button",
            "slow-password",
            "fill-retry",
        }:
            await self.deliver()
        elif self.mode == "delayed":
            async def later():
                await asyncio.sleep(0.02)
                await self.deliver()

            self.task = asyncio.create_task(later())
        return None

    async def close(self):
        if self.mode == "hang-close":
            await asyncio.Event().wait()
        if self.mode in {"early", "delayed", "late-consent", "slow-password", "code-before-consent"}:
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

    async def evaluate_all(self, script):
        self.browser.diagnostic_calls += 1
        if self.selector == "input":
            return self.browser.diagnostic_fields
        if '[role="alert"]' in self.selector:
            return self.browser.diagnostic_alerts
        if '[role="progressbar"]' in self.selector:
            return self.browser.diagnostic_loaders
        return []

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
        field = "email" if "username" in self.selector else "password"
        self.browser.input_events.append(
            ("fill", field)
        )
        self.browser.fill_attempts.append(field)
        if (
            self.browser.mode == "fill-retry"
            and field == "email"
            and self.browser.fill_attempts.count("email") == 1
        ):
            raise TimeoutError("synthetic transient fill timeout")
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

    async def test_default_login_input_timeout_is_90_seconds(self):
        browser = Browser("early")
        result = await load_fetch(browser)(Request())
        self.assertEqual(result, (200, "synthetic-code"))
        self.assertEqual(browser.login_selector_timeouts, [90000, 90000])

    async def test_email_is_filled_before_waiting_for_password_field(self):
        browser = Browser("slow-password")
        result = await load_fetch(browser)(Request())
        self.assertEqual(result, (200, "synthetic-code"))
        self.assertLess(
            browser.input_events.index(("fill", "email")),
            browser.input_events.index(("wait", "password")),
        )

    async def test_transient_email_fill_failure_retries_after_delay(self):
        browser = Browser("fill-retry")
        result = await load_fetch(browser)(Request())

        self.assertEqual(result, (200, "synthetic-code"))
        self.assertEqual(browser.fill_attempts.count("email"), 2)
        self.assertEqual(browser.fill_attempts.count("password"), 1)

    async def test_manual_progress_streams_logs_and_completion(self):
        queue = asyncio.Queue()
        browser = Browser("early")
        result = await load_fetch(browser, queue)(Request(progress_id="test-progress"))
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())

        self.assertEqual(result, (200, "synthetic-code"))
        log_messages = [event["message"] for event in events if event["type"] == "log"]
        self.assertTrue(any("Process start" in message for message in log_messages))
        self.assertTrue(any("HTTP response status=200" in message for message in log_messages))
        self.assertEqual(events[-1], {"type": "done"})

    async def test_manual_progress_endpoint_streams_and_cleans_up(self):
        endpoint, channels = load_manual_progress_events()
        progress_id = str(uuid.uuid4())

        class ConnectedRequest:
            async def is_disconnected(self):
                return False

        response = await endpoint(progress_id, ConnectedRequest())
        channel = channels[progress_id]
        iterator = response.content
        self.assertEqual(await iterator.__anext__(), 'data: {"type":"ready"}\n\n')

        channel.put_nowait({"type": "log", "message": "step started"})
        self.assertEqual(
            await iterator.__anext__(),
            'data: {"type":"log","message":"step started"}\n\n',
        )
        channel.put_nowait({"type": "done"})
        self.assertEqual(
            await iterator.__anext__(),
            'data: {"type":"done"}\n\n',
        )
        await iterator.aclose()
        self.assertNotIn(progress_id, channels)

    async def test_delayed_callback_keeps_context_open(self):
        self.assertEqual(await self.run_case("delayed"), (200, "synthetic-code"))

    async def test_delayed_consent_form_is_waited_for(self):
        self.assertEqual(await self.run_case("late-consent"), (200, "synthetic-code"))

    async def test_late_vauxhall_consent_button_is_waited_for_and_submitted(self):
        browser = Browser("late-consent-button")
        fetch = load_fetch(browser, post_submit_timeout=180)
        result = await fetch(Request(timeout_input=80))

        self.assertEqual(result, (200, "synthetic-code"))
        self.assertEqual(browser.consent_waits, 1)
        self.assertTrue(
            any("#consentbutton" in selector for selector in browser.consent_selectors)
        )
        self.assertTrue(
            any("Consent form submitted" in message for message in fetch.logged_messages)
        )

    async def test_code_callback_skips_optional_consent_wait(self):
        browser = Browser("code-before-consent")
        result = await load_fetch(browser)(Request())
        self.assertEqual(result, (200, "synthetic-code"))
        self.assertEqual(browser.consent_waits, 0)
        self.assertFalse(browser.consent_wait_cancelled)
        self.assertTrue(browser.closed)

    async def test_missing_callback_times_out_and_closes_context(self):
        result = await self.run_case("missing")
        self.assertEqual(result[0], 400)
        self.assertIn("TimeoutError", result[1])

    async def test_oauth_code_wait_uses_extended_post_submit_timeout(self):
        browser = Browser("missing")
        fetch = load_fetch(browser, post_submit_timeout=180000)
        result = await fetch(Request(timeout_input=80))

        self.assertEqual(result[0], 400)
        self.assertTrue(any(timeout > 170 for timeout in fetch.wait_for_timeouts))
        self.assertTrue(
            any("post_submit_ms=180000" in message for message in fetch.logged_messages)
        )

    async def test_extended_post_submit_timeout_includes_consent_submit(self):
        browser = Browser("consent-no-code")
        fetch = load_fetch(browser, post_submit_timeout=180000)
        result = await fetch(Request(timeout_input=80))

        self.assertEqual(result[0], 400)
        self.assertEqual(browser.consent_waits, 1)
        self.assertTrue(any(timeout > 170 for timeout in fetch.wait_for_timeouts))

    async def test_hung_failure_cleanup_restarts_browser_instead_of_waiting_forever(self):
        browser = Browser("hang-close")
        fetch = load_fetch(browser)
        result = await fetch(Request())
        self.assertEqual(result[0], 400)
        self.assertEqual(len(fetch.restart_calls), 1)

    async def test_hung_context_cleanup_finalizes_recording_before_restart(self):
        browser = Browser("hang-close")
        result = await load_fetch(browser)(
            Request(record_video=True, allow_video=True)
        )

        self.assertEqual(
            result,
            ("video", b"synthetic-video", "TimeoutError", 400, None),
        )
        self.assertFalse(browser.video_path.exists())

    async def test_hung_failure_video_finalization_returns_worker_error(self):
        browser = Browser("hang-video-finalize")
        result = await load_fetch(browser)(Request(record_video=True, allow_video=True))
        self.assertEqual(result[0], 400)
        self.assertIn("TimeoutError", result[1])
        self.assertTrue(browser.closed)

    async def test_opt_in_manual_failure_returns_and_cleans_up_video(self):
        browser = Browser("missing")
        result = await load_fetch(browser)(Request(record_video=True, allow_video=True))
        self.assertEqual(result, ("video", b"synthetic-video", "TimeoutError", 400, None))
        self.assertTrue(browser.closed)
        self.assertFalse(browser.video_path.exists())

    async def test_opt_in_success_returns_oauth_code_and_recording(self):
        browser = Browser("early")
        result = await load_fetch(browser)(Request(record_video=True, allow_video=True))

        self.assertEqual(result, ("video", b"synthetic-video", None, 200, "synthetic-code"))
        self.assertTrue(browser.closed)
        self.assertFalse(browser.video_path.exists())

    async def test_video_recording_is_not_enabled_for_regular_auth_requests(self):
        browser = Browser("missing")
        result = await load_fetch(browser)(Request(record_video=True))
        self.assertEqual(result[0], 400)
        self.assertIsNone(browser.video_path)

    async def test_failure_video_response_is_downloadable_webm(self):
        response = load_video_http_response()(b"synthetic-video", "TimeoutError", "test")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.media_type, "video/webm")
        self.assertEqual(response.body, b"synthetic-video")
        self.assertEqual(response.headers["content-disposition"], 'attachment; filename="stellantis-auth-recording.webm"')
        self.assertEqual(response.headers["x-worker-error"], "TimeoutError")

    async def test_success_recording_response_includes_oauth_code_header(self):
        response = load_video_http_response()(
            b"synthetic-video",
            None,
            "test",
            status=200,
            code="synthetic-code",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-worker-code"], "synthetic-code")
        self.assertNotIn("x-worker-error", response.headers)

    async def test_stalled_input_action_has_a_bounded_timeout(self):
        browser = Browser("fill-timeout")
        logs = asyncio.Queue()
        result = await load_fetch(browser, logs)(
            Request(progress_id="test-progress")
        )
        self.assertEqual(result[0], 400)
        self.assertIn("synthetic action timeout", result[1])
        self.assertEqual(browser.fill_timeouts, [20000] * 4)
        self.assertEqual(browser.fill_attempts.count("email"), 4)
        self.assertEqual(browser.diagnostic_calls, 3)
        self.assertTrue(browser.closed)
        log_messages = []
        while not logs.empty():
            event = logs.get_nowait()
            if event["type"] == "log":
                log_messages.append(event["message"])
        for retry in range(1, 4):
            self.assertTrue(
                any(f"retry {retry}/3 after 0.001s" in message for message in log_messages)
            )

    async def test_login_selector_timeout_collects_value_free_input_diagnostics(self):
        browser = Browser("login-selector-timeout")
        result = await load_fetch(browser)(Request())
        self.assertEqual(result[0], 400)
        self.assertIn("synthetic email selector timeout", result[1])
        self.assertEqual(browser.diagnostic_calls, 3)
        self.assertTrue(browser.closed)

    async def test_oauth_timeout_logs_provider_alert_without_credentials(self):
        browser = Browser("missing")
        browser.diagnostic_alerts = [{
            "tag": "DIV",
            "role": "alert",
            "className": "gigya-error-msg",
            "errorCode": "invalid_credentials",
            "text": "Login failed for user@example.test with secret-password",
        }]
        logs = asyncio.Queue()
        request = Request(
            progress_id="test-progress",
            email="user@example.test",
            password="secret-password",
        )
        result = await load_fetch(browser, logs)(request)

        self.assertEqual(result[0], 400)
        messages = []
        while not logs.empty():
            event = logs.get_nowait()
            if event["type"] == "log":
                messages.append(event["message"])
        joined_logs = "\n".join(messages)
        self.assertIn("invalid_credentials", joined_logs)
        self.assertIn("[redacted]", joined_logs)
        self.assertNotIn("user@example.test", joined_logs)
        self.assertNotIn("secret-password", joined_logs)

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

    async def test_healthcheck_uses_connection_status_without_creating_context(self):
        browser = HealthBrowser(connected=True)
        result = await load_healthcheck(asyncio.Lock(), browser=browser)()
        self.assertEqual(result, {"status": "ok"})
        self.assertEqual(browser.context_creations, 0)

    async def test_healthcheck_restarts_disconnected_browser(self):
        browser = HealthBrowser(connected=False)
        playwright = HealthPlaywright()
        starts = []

        async def start_browser():
            starts.append(True)

        result = await load_healthcheck(
            asyncio.Lock(),
            browser=browser,
            playwright=playwright,
            start_browser=start_browser,
        )()
        self.assertEqual(result, {"status": "ok"})
        self.assertTrue(browser.closed)
        self.assertTrue(playwright.stopped)
        self.assertEqual(starts, [True])


if __name__ == "__main__":
    unittest.main()
