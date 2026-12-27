import time
import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from playwright.async_api import async_playwright
from urllib.parse import parse_qs, quote, urlparse
import uuid

app = FastAPI()

ALLOWED_LOGIN_HOSTS = {
    "idpcvs.peugeot.com",
    "idpcvs.citroen.com",
    "idpcvs.driveds.com",
    "idpcvs.opel.com",
    "idpcvs.vauxhall.co.uk",
}

def configured_timeout(name, default):
    try:
        timeout = int(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"{name} must be an integer number of milliseconds") from None
    if timeout <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return timeout

DEFAULT_TIMEOUT_PAGE = configured_timeout("TIMEOUT_PAGE", 50000)
DEFAULT_TIMEOUT_INPUT = configured_timeout("TIMEOUT_INPUT", 90000)
DEFAULT_TIMEOUT_POST_SUBMIT = configured_timeout("TIMEOUT_POST_SUBMIT", 180000)
FAILED_CONTEXT_CLOSE_TIMEOUT = 15
BROWSER_SHUTDOWN_TIMEOUT = 5
BROWSER_START_TIMEOUT = 30
FILL_RETRY_DELAY = 5
FILL_RETRY_COUNT = 3

browser_process_id = None
process_starts = {}
browser_start = None
context_starts = {}
manual_progress_channels = {}
manual_progress_processes = {}

ok_count = 0
ko_count = 0

playwright = None
browser = None
browser_lock = asyncio.Lock()

@app.get("/manual")
async def manual_test_page():
    return FileResponse(
        Path(__file__).with_name("manual.html"),
        media_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            ),
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )

@app.get("/manual/brands.json")
async def manual_brand_options():
    return FileResponse(
        Path(__file__).with_name("manual-brands.json"),
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )

def log_process(message, process_id, force=False):
    if force:
        print(f"[{process_id}] {message}", flush=True)
        channel = manual_progress_processes.get(process_id)
        if channel is not None:
            try:
                channel.put_nowait({
                    "type": "log",
                    "message": f"[{process_id}] {message}",
                })
            except asyncio.QueueFull:
                pass

def log_start_process(process_id):
    process_starts[process_id] = time.perf_counter()
    log_process("Process start", process_id, True)

def log_end_process(process_id):
    started = process_starts.pop(process_id, None)
    if started is not None:
        log_process(f"Process end: {time.perf_counter() - started:.2f}s", process_id, True)
        log_process(f"Totals OK: {ok_count}", process_id, True)
        log_process(f"Totals KO: {ko_count}", process_id, True)
        channel = manual_progress_processes.get(process_id)
        if channel is not None:
            try:
                channel.put_nowait({"type": "done"})
            except asyncio.QueueFull:
                channel.get_nowait()
                channel.put_nowait({"type": "done"})

def log_start_browser():
    global browser_process_id, browser_start
    browser_process_id = uuid.uuid4().hex[:8]
    browser_start = time.perf_counter()
    log_process("Browser start", browser_process_id, True)

def log_end_browser():
    global browser_process_id
    if browser_start:
        log_process(f"Browser end: {time.perf_counter() - browser_start:.2f}s", browser_process_id, True)

def log_start_context(process_id, debug=False):
    context_starts[process_id] = time.perf_counter()
    log_process("Context start", process_id, debug)

def log_end_context(process_id, debug=False):
    started = context_starts.pop(process_id, None)
    if started is not None:
        log_process(f"Context end: {time.perf_counter() - started:.2f}s", process_id, debug)

def safe_url(url):
    try:
        parsed = urlparse(url)
        if parsed.hostname:
            host = parsed.hostname
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return f"{parsed.scheme}://{host}{parsed.path}"
        if parsed.scheme:
            return f"{parsed.scheme}:{parsed.path}"
    except (TypeError, ValueError):
        pass
    return "<invalid-url>"

def is_login_url(url):
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname in ALLOWED_LOGIN_HOSTS
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
        )
    except (AttributeError, TypeError, ValueError):
        return False

def safe_error_message(error):
    message = str(error)
    return re.sub(
        r"""(?i)\b(?:https?|mym)://[^\s"'<>]+""",
        lambda match: safe_url(match.group(0).rstrip(".,;)")),
        message,
    )

async def trace_step(stage, operation, process_id):
    started = time.perf_counter()
    log_process(f"Step started: {stage}", process_id, True)
    try:
        result = await operation
    except Exception as error:
        log_process(
            f"Step failed: {stage} elapsed={time.perf_counter() - started:.2f}s "
            f"type={type(error).__name__}",
            process_id,
            True,
        )
        raise
    log_process(
        f"Step completed: {stage} elapsed={time.perf_counter() - started:.2f}s",
        process_id,
        True,
    )
    return result

async def start_browser():
    global playwright, browser
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--disable-notifications",
            "--disable-default-apps",
            "--mute-audio",
            "--no-first-run",
            "--no-zygote"
        ],
    )
    log_start_browser()

async def restart_browser(process_id, after_browser_close=None):
    global playwright, browser

    old_browser = browser
    old_playwright = playwright
    browser = None
    playwright = None

    if old_browser:
        try:
            await asyncio.wait_for(old_browser.close(), timeout=BROWSER_SHUTDOWN_TIMEOUT)
        except Exception as error:
            log_process(
                f"Browser close before restart failed type={type(error).__name__}: "
                f"{safe_error_message(error)}",
                process_id,
                True,
            )

    if after_browser_close is not None:
        try:
            await after_browser_close()
        except Exception as error:
            log_process(
                f"Browser recovery recording finalization failed "
                f"type={type(error).__name__}: {safe_error_message(error)}",
                process_id,
                True,
            )

    if old_playwright:
        try:
            await asyncio.wait_for(old_playwright.stop(), timeout=BROWSER_SHUTDOWN_TIMEOUT)
        except Exception as error:
            log_process(
                f"Playwright stop before restart failed type={type(error).__name__}: "
                f"{safe_error_message(error)}",
                process_id,
                True,
            )

    await asyncio.wait_for(start_browser(), timeout=BROWSER_START_TIMEOUT)
    log_process("Browser restart completed", process_id, True)

def video_http_response(content, error, process_id, status=400, code=None):
    global ok_count, ko_count

    if status == 200:
        ok_count += 1
        log_process("OAuth code captured (value redacted)", process_id, True)
    else:
        ko_count += 1
        log_process(f"Response: {error}", process_id, True)
    log_process(
        f"HTTP response status={status} with authentication recording",
        process_id,
        True,
    )
    log_end_process(process_id)
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST",
        "Access-Control-Allow-Headers": "Content-Type",
        "Content-Disposition": 'attachment; filename="stellantis-auth-recording.webm"',
    }
    if code:
        headers["X-Worker-Code"] = quote(code, safe="")
    if error:
        headers["X-Worker-Error"] = quote(error[:500], safe="")
    return Response(
        content=content,
        status_code=status,
        media_type="video/webm",
        headers=headers,
    )

@app.on_event("startup")
async def startup():
    for name, value in (
        ("TIMEOUT_PAGE", DEFAULT_TIMEOUT_PAGE),
        ("TIMEOUT_INPUT", DEFAULT_TIMEOUT_INPUT),
    ):
        if name in os.environ:
            log_process(f"Timeout configured from environment: {name}={value}ms", "startup", True)
    async with browser_lock:
        await start_browser()

@app.on_event("shutdown")
async def shutdown():
    global playwright, browser
    if browser:
        await browser.close()
    if playwright:
        await playwright.stop()
    log_end_browser()

def http_response(message, process_id, status=400):
    global ok_count, ko_count

    if status == 200:
        ok_count += 1
        body = {"code": message}
    else:
        ko_count += 1
        body = {"message": f"{message} [{process_id}]", "code": status}
        log_process(f"Response: {message}", process_id, True)

    log_process(f"HTTP response status={status}", process_id, True)
    log_end_process(process_id)

    return JSONResponse(
        status_code=status,
        content=body,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "Content-Type",
        }
    )

@app.post("/")
async def fetch(request: Request):
    process_id = uuid.uuid4().hex[:8]

    progress_id = getattr(getattr(request, "state", None), "progress_id", None)
    progress_channel = manual_progress_channels.get(progress_id)
    if progress_channel is not None:
        manual_progress_processes[process_id] = progress_channel

    log_start_process(process_id)
    request_path = getattr(getattr(request, "url", None), "path", "/")
    log_process(f"HTTP request received method=POST path={request_path}", process_id, True)
    context = None
    page = None
    captured_code = None
    code_captured = asyncio.Event()
    step = "parse request"
    debug = False
    record_video = False
    video_temp_dir = None
    recovery_video_content = None

    async def finalize_recording():
        if page is None or page.video is None:
            return None
        try:
            video_path = await trace_step(
                "finalize authentication recording",
                asyncio.wait_for(
                    page.video.path(),
                    timeout=FAILED_CONTEXT_CLOSE_TIMEOUT,
                ),
                process_id,
            )
            video_read_started = time.perf_counter()
            video_content = Path(video_path).read_bytes()
            if not video_content:
                raise ValueError("recorded video is empty")
            log_process(
                f"Authentication recording read elapsed="
                f"{time.perf_counter() - video_read_started:.2f}s "
                f"bytes={len(video_content)}",
                process_id,
                True,
            )
            return video_content
        except Exception as video_error:
            log_process(
                f"Authentication recording unavailable type={type(video_error).__name__}: "
                f"{safe_error_message(video_error)}",
                process_id,
                True,
            )
            return None

    try:
        payload = await trace_step(step, request.json(), process_id)
        url = payload.get("url")
        email = payload.get("email")
        password = payload.get("password")
        timeout_page = payload.get("timeout_page", DEFAULT_TIMEOUT_PAGE)
        timeout_input = payload.get("timeout_input", DEFAULT_TIMEOUT_INPUT)
        debug = bool(payload.get("debug", False))
        record_video = bool(payload.get("record_video")) and getattr(
            getattr(request, "state", None),
            "allow_video",
            False,
        )
        log_process(
            f"Auth timeouts page_ms={timeout_page} input_ms={timeout_input} "
            f"post_submit_ms={DEFAULT_TIMEOUT_POST_SUBMIT}",
            process_id,
            True,
        )

        if not url or not email or not password:
            return http_response("Missing required params", process_id)

        if not is_login_url(url):
            log_process(f"Rejected login URL: {safe_url(url)}", process_id, True)
            return http_response("URL not allowed", process_id)

        step = "create browser context"
        lock_started = time.perf_counter()
        log_process("Waiting for browser lock", process_id, True)
        async with browser_lock:
            log_process(
                f"Browser lock acquired elapsed={time.perf_counter() - lock_started:.2f}s",
                process_id,
                True,
            )
            log_start_context(process_id, debug)

            context_options = {
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "viewport": {"width": 1280, "height": 720},
                "java_script_enabled": True,
                "bypass_csp": True,
            }
            if record_video:
                video_temp_dir = tempfile.TemporaryDirectory(prefix="stellantis-auth-video-")
                context_options["record_video_dir"] = video_temp_dir.name
                context_options["record_video_size"] = {"width": 1280, "height": 720}
                log_process("Authentication video recording enabled for manual test", process_id, True)

            context = await trace_step(step, browser.new_context(**context_options), process_id)

            step = "create page"
            page = await trace_step(step, context.new_page(), process_id)

            #await page.route("**/*", lambda route, request: (
                #route.abort()
                #if request.resource_type in {"image", "media", "font", "stylesheet"}
                #or any(x in request.url for x in [
                #    "google-analytics",
                #    "googletagmanager",
                #    "doubleclick",
                #    "facebook",
                #    "hotjar",
                #    "clarity",
                #    "segment",
                #    "mixpanel"
                #])
                #else route.continue_()
            #))

            async def on_request_failed(req):
                nonlocal captured_code
                if req.resource_type in {"document", "xhr", "fetch"} or req.url.startswith("mym"):
                    log_process(
                        f"Browser request failed type={req.resource_type} method={req.method} "
                        f"url={safe_url(req.url)} failure={req.failure or 'unknown'}",
                        process_id,
                        True,
                    )
                if req.url.startswith("mym"):
                    try:
                        code = parse_qs(urlparse(req.url).query).get("code", [None])[0]
                        if code:
                            captured_code = code
                            code_captured.set()
                            log_process("OAuth code captured (value redacted)", process_id, True)
                    except Exception as e:
                        log_process(
                            f"OAuth callback parse error: {type(e).__name__}: {safe_error_message(e)}",
                            process_id,
                            True,
                        )

            def on_response(response):
                request = response.request
                if response.status >= 400 and request.resource_type in {"document", "xhr", "fetch"}:
                    log_process(
                        f"Browser HTTP error status={response.status} type={request.resource_type} "
                        f"method={request.method} url={safe_url(response.url)}",
                        process_id,
                        True,
                    )

            def on_request(req):
                if req.is_navigation_request() and req.frame == page.main_frame:
                    log_process(
                        f"Browser navigation method={req.method} url={safe_url(req.url)}",
                        process_id,
                        True,
                    )

            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)
            page.on("request", on_request)

            action_timeout = min(timeout_input, 20000)
            step = "navigate to login page"
            log_process(f"Navigating to login: {safe_url(url)}", process_id, debug)
            await trace_step(
                step,
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_page),
                process_id,
            )

            SELECTORS = {
                "email": '#gigya-login-form input[name="username"]',
                "password": '#gigya-login-form input[name="password"]',
                "submit": '#gigya-login-form input[type="submit"]',
                "authorize": '#cvs_from input[type="submit"], #consentbutton',
            }

            async def diagnose_login_fields():
                field_script = """elements => elements.map(element => {
                    const style = getComputedStyle(element);
                    return {
                        id: element.id || null,
                        name: element.getAttribute("name"),
                        type: element.getAttribute("type") || "text",
                        placeholder: element.getAttribute("placeholder"),
                        autocomplete: element.getAttribute("autocomplete"),
                        visible: element.getClientRects().length > 0 &&
                            style.visibility !== "hidden" && style.display !== "none",
                        disabled: Boolean(element.disabled),
                        readOnly: Boolean(element.readOnly)
                    };
                })"""
                alert_script = r"""elements => elements
                    .filter(element => element.getClientRects().length > 0 &&
                        getComputedStyle(element).visibility !== "hidden" &&
                        getComputedStyle(element).display !== "none")
                    .slice(0, 10)
                    .map(element => ({
                        tag: element.tagName,
                        role: element.getAttribute("role"),
                        className: typeof element.className === "string"
                            ? element.className.slice(0, 120) : "",
                        errorCode: element.getAttribute("data-error-code"),
                        text: (element.innerText || element.textContent || "")
                            .replace(/\s+/g, " ").trim().slice(0, 240)
                    }))"""
                loader_script = """elements => elements
                    .filter(element => element.getClientRects().length > 0 &&
                        getComputedStyle(element).visibility !== "hidden" &&
                        getComputedStyle(element).display !== "none")
                    .slice(0, 10)
                    .map(element => ({
                        tag: element.tagName,
                        role: element.getAttribute("role"),
                        className: typeof element.className === "string"
                            ? element.className.slice(0, 120) : "",
                        ariaBusy: element.getAttribute("aria-busy")
                    }))"""

                def redact_auth_value(value):
                    value = re.sub(r"\s+", " ", value).strip()
                    for secret, flags in ((email, re.IGNORECASE), (password, 0)):
                        if isinstance(secret, str) and secret:
                            value = re.sub(
                                re.escape(secret),
                                "[redacted]",
                                value,
                                flags=flags,
                            )
                    return safe_error_message(value)

                for index, frame in enumerate(page.frames[:5]):
                    try:
                        fields = await asyncio.wait_for(
                            frame.locator("input").evaluate_all(field_script),
                            timeout=1000,
                        )
                        alerts = await asyncio.wait_for(
                            frame.locator(
                                '[role="alert"],[aria-live="assertive"],'
                                ".gigya-error-msg,.gigya-error-code,"
                                ".error-message,.alert-danger"
                            ).evaluate_all(alert_script),
                            timeout=1000,
                        )
                        loaders = await asyncio.wait_for(
                            frame.locator(
                                '[role="progressbar"],[aria-busy="true"],'
                                ".gigya-loader,.spinner,.loading,.loader"
                            ).evaluate_all(loader_script),
                            timeout=1000,
                        )
                        title = await asyncio.wait_for(frame.title(), timeout=1000)
                    except Exception as diagnostic_error:
                        log_process(
                            f"Login DOM diagnostic failed frame={index} "
                            f"type={type(diagnostic_error).__name__}",
                            process_id,
                            True,
                        )
                        continue
                    visible_fields = [field for field in fields if field["visible"]][:20]
                    visible_alerts = [
                        {**alert, "text": redact_auth_value(alert["text"])}
                        for alert in alerts
                    ]
                    log_process(
                        f"Auth DOM diagnostic frame={index} url={safe_url(frame.url)} "
                        f"title={redact_auth_value(title)} visible_inputs={visible_fields} "
                        f"visible_alerts={visible_alerts} visible_loaders={loaders}",
                        process_id,
                        True,
                    )

            async def wait_for_login_field(stage, selector):
                try:
                    return await trace_step(
                        stage,
                        page.wait_for_selector(selector, timeout=timeout_input),
                        process_id,
                    )
                except Exception:
                    await diagnose_login_fields()
                    raise

            async def fill_login_field(stage, selector, value):
                for attempt in range(FILL_RETRY_COUNT + 1):
                    try:
                        await trace_step(
                            stage if attempt == 0 else f"retry {stage} attempt={attempt}",
                            page.locator(selector).fill(value, timeout=action_timeout),
                            process_id,
                        )
                        return
                    except Exception as fill_error:
                        if attempt == FILL_RETRY_COUNT:
                            await diagnose_login_fields()
                            raise
                        retry_number = attempt + 1
                        log_process(
                            f"{stage} failed type={type(fill_error).__name__}; "
                            f"retry {retry_number}/{FILL_RETRY_COUNT} "
                            f"after {FILL_RETRY_DELAY}s",
                            process_id,
                            True,
                        )
                        await asyncio.sleep(FILL_RETRY_DELAY)

            step = "wait for login form"
            log_process("Waiting for login form...", process_id, debug)
            await wait_for_login_field("wait for email field", SELECTORS["email"])

            step = "fill credentials"
            log_process("Filling credentials...", process_id, debug)
            await fill_login_field(
                "fill email field",
                SELECTORS["email"],
                email,
            )

            await wait_for_login_field("wait for password field", SELECTORS["password"])
            await fill_login_field(
                "fill password field",
                SELECTORS["password"],
                password,
            )

            step = "submit login form"
            log_process("Submitting login form...", process_id, debug)
            await trace_step(
                step,
                page.click(SELECTORS["submit"], timeout=action_timeout),
                process_id,
            )
            post_submit_deadline = (
                time.perf_counter() + DEFAULT_TIMEOUT_POST_SUBMIT / 1000
            )

            step = "wait for login redirect"
            log_process("Waiting for redirects...", process_id, debug)
            await trace_step(
                step,
                page.wait_for_load_state("domcontentloaded", timeout=timeout_page),
                process_id,
            )

            async def wait_for_consent_or_code(timeout_ms):
                if code_captured.is_set():
                    return "code"
                consent_wait = asyncio.create_task(
                    page.wait_for_selector(SELECTORS["authorize"], timeout=0)
                )
                code_wait = asyncio.create_task(code_captured.wait())
                tasks = (consent_wait, code_wait)
                try:
                    done, _ = await asyncio.wait(
                        tasks,
                        timeout=timeout_ms / 1000,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if code_wait in done and code_wait.result():
                        return "code"
                    if consent_wait in done:
                        await consent_wait
                        return "consent"
                    return "timeout"
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

            try:
                remaining_auth_ms = max(
                    0,
                    int((post_submit_deadline - time.perf_counter()) * 1000),
                )
                consent_timeout = remaining_auth_ms
                step = "wait for consent form or OAuth code"
                log_process("Waiting for confirm form...", process_id, debug)
                consent_result = await trace_step(
                    step,
                    wait_for_consent_or_code(consent_timeout),
                    process_id,
                )
                if consent_result == "consent":
                    step = "submit consent form"
                    log_process("Submitting confirm form...", process_id, debug)
                    await trace_step(
                        step,
                        page.click(SELECTORS["authorize"], timeout=action_timeout),
                        process_id,
                    )
                    log_process(
                        "Consent form submitted; waiting for OAuth callback",
                        process_id,
                        True,
                    )
                elif consent_result == "code":
                    log_process(
                        "OAuth code captured before consent form appeared",
                        process_id,
                        True,
                    )
                else:
                    log_process(
                        f"Consent selector not found within {consent_timeout}ms "
                        f"current_url={safe_url(page.url)}; continuing to code capture",
                        process_id,
                        True,
                    )
            except Exception as e:
                log_process(
                    f"Consent form unavailable type={type(e).__name__} "
                    f"current_url={safe_url(page.url)}; continuing to code capture",
                    process_id,
                    True,
                )

            step = "wait for OAuth code"
            log_process("Waiting for code capture...", process_id, debug)
            if not code_captured.is_set():
                remaining_code_timeout = max(0, post_submit_deadline - time.perf_counter())
                await trace_step(
                    step,
                    asyncio.wait_for(code_captured.wait(), timeout=remaining_code_timeout),
                    process_id,
                )

            await trace_step(
                "close browser context",
                asyncio.wait_for(
                    context.close(),
                    timeout=FAILED_CONTEXT_CLOSE_TIMEOUT,
                ),
                process_id,
            )
            log_end_context(process_id, debug)

            if record_video:
                video_content = await finalize_recording()
                if video_content:
                    return video_http_response(
                        video_content,
                        None if captured_code else "Code not found",
                        process_id,
                        status=200 if captured_code else 400,
                        code=captured_code,
                    )

            if captured_code:
                return http_response(captured_code, process_id, 200)

            return http_response("Code not found", process_id)

    except Exception as e:
        detail = safe_error_message(e)
        if step == "wait for OAuth code" and page is not None:
            try:
                await diagnose_login_fields()
            except Exception as diagnostic_error:
                log_process(
                    f"Final auth DOM diagnostic failed type={type(diagnostic_error).__name__}",
                    process_id,
                    True,
                )
        log_process(
            f"Error at step={step} type={type(e).__name__}"
            + (f" detail={detail}" if detail else ""),
            process_id,
            True,
        )
        if context:
            try:
                await trace_step(
                    "close browser context after failure",
                    asyncio.wait_for(
                        context.close(),
                        timeout=FAILED_CONTEXT_CLOSE_TIMEOUT,
                    ),
                    process_id,
                )
            except asyncio.TimeoutError:
                log_process(
                    f"Failure context close timed out after "
                    f"{FAILED_CONTEXT_CLOSE_TIMEOUT}s; restarting browser",
                    process_id,
                    True,
                )
                async def finalize_video_before_driver_shutdown():
                    nonlocal recovery_video_content
                    if record_video:
                        recovery_video_content = await finalize_recording()

                try:
                    async with browser_lock:
                        await restart_browser(
                            process_id,
                            after_browser_close=finalize_video_before_driver_shutdown,
                        )
                except Exception as restart_error:
                    log_process(
                        f"Browser restart after context close timeout failed "
                        f"type={type(restart_error).__name__}: "
                        f"{safe_error_message(restart_error)}",
                        process_id,
                        True,
                    )
            except Exception as close_error:
                log_process(
                    f"Failure cleanup context close failed type={type(close_error).__name__}: "
                    f"{safe_error_message(close_error)}",
                    process_id,
                    True,
                )
            log_end_context(process_id, debug)

        if recovery_video_content:
            return video_http_response(
                recovery_video_content,
                None if captured_code else detail or type(e).__name__,
                process_id,
                status=200 if captured_code else 400,
                code=captured_code,
            )

        if record_video and page is not None:
            video_content = await finalize_recording()
            if video_content:
                return video_http_response(
                    video_content,
                    None if captured_code else detail or type(e).__name__,
                    process_id,
                    status=200 if captured_code else 400,
                    code=captured_code,
                )

        if captured_code:
            return http_response(captured_code, process_id, 200)

        return http_response(detail or type(e).__name__, process_id)
    finally:
        manual_progress_processes.pop(process_id, None)
        if video_temp_dir is not None:
            video_temp_dir.cleanup()

@app.post("/manual/test")
async def manual_auth_test(request: Request):
    request.state.allow_video = True
    progress_id = request.headers.get("X-Manual-Progress-ID")
    if progress_id:
        try:
            parsed_id = uuid.UUID(progress_id)
        except (AttributeError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid progress stream ID") from None
        if parsed_id.version != 4 or str(parsed_id) != progress_id.lower():
            raise HTTPException(status_code=400, detail="Invalid progress stream ID")
        request.state.progress_id = str(parsed_id)
    return await fetch(request)

@app.get("/manual/events/{progress_id}")
async def manual_progress_events(progress_id: str, request: Request):
    try:
        parsed_id = uuid.UUID(progress_id)
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid progress stream ID") from None
    if parsed_id.version != 4 or str(parsed_id) != progress_id.lower():
        raise HTTPException(status_code=400, detail="Invalid progress stream ID")

    stream_id = str(parsed_id)
    channel = asyncio.Queue(maxsize=256)
    manual_progress_channels[stream_id] = channel

    async def stream_events():
        try:
            yield 'data: {"type":"ready"}\n\n'
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(channel.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
                if event.get("type") == "done":
                    break
        finally:
            if manual_progress_channels.get(stream_id) is channel:
                manual_progress_channels.pop(stream_id, None)

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )

@app.get("/")
@app.get("/health")
async def healthcheck():
    global playwright, browser

    if browser_lock.locked():
        return {"status": "ok"}

    async with browser_lock:
        try:
            if browser and browser.is_connected():
                return {"status": "ok"}
        except Exception as error:
            process_id = uuid.uuid4().hex[:8]
            log_process(
                f"Browser connection check failed type={type(error).__name__}; restarting",
                process_id,
                True,
            )

        process_id = uuid.uuid4().hex[:8]
        log_start_process(process_id)
        log_process("HTTP request received method=GET path=/health", process_id, True)
        log_process("Browser disconnected; restarting", process_id, True)
        try:
            if browser:
                await browser.close()
        except Exception as error:
            log_process(
                f"Browser close before restart failed type={type(error).__name__}: "
                f"{safe_error_message(error)}",
                process_id,
                True,
            )
        try:
            if playwright:
                await playwright.stop()
        except Exception as error:
            log_process(
                f"Playwright stop before restart failed type={type(error).__name__}: "
                f"{safe_error_message(error)}",
                process_id,
                True,
            )

        await start_browser()
        log_end_process(process_id)

    return {"status": "ok"}
