#!/usr/bin/env python3
"""Exercise real dashboard auth focus while short timers are delayed.

Uses a local static server and fixture auth-state endpoints, not real accounts.
The browser rejects every non-loopback request. Delaying 30 ms callbacks makes
late focus stealing deterministic without slowing or bypassing the real forms.
"""
from __future__ import annotations

import argparse
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

from browser_launch import add_arguments, launch_args

ROOT = Path(__file__).resolve().parent.parent
HOLD_TIMERS = """() => {
  window.setInterval = () => 0;
  const realSetTimeout = window.setTimeout;
  const held = [];
  window.setTimeout = (fn, delay, ...args) => {
    if (delay === 30 && typeof fn === 'function') {
      held.push(() => fn(...args));
      return 0;
    }
    return realSetTimeout(fn, delay, ...args);
  };
  window.__releaseFocusTestTimers = () => {
    const pending = held.splice(0);
    for (const callback of pending) callback();
  };
}"""


class FixtureHandler(SimpleHTTPRequestHandler):
    setup_required = False

    def log_message(self, _format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path in ("/api/setup/status", "/api/auth/me"):
            payload = ({"setup_required": self.setup_required} if self.path.endswith("status") else
                       {"auth_required": True, "user": None, "token": False})
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()


def open_gate(browser: Any, base: str, setup: bool = False) -> tuple[Any, Any, list[str]]:
    FixtureHandler.setup_required = setup
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    context.add_init_script(script=f"({HOLD_TIMERS})();")
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: route.continue_()
               if route.request.url.startswith(base + "/") else route.abort())
    page.goto(base + "/", wait_until="load")
    page.locator("#authGate").wait_for(state="visible", timeout=20000)
    page.locator("#setupOwnerForm" if setup else "#authLoginForm").wait_for(state="visible")
    return context, page, errors


def require_focus(page: Any, expected: str, label: str) -> None:
    actual = page.evaluate("document.activeElement && document.activeElement.id")
    if actual != expected:
        raise AssertionError(f"{label}: expected focus on {expected}, got {actual!r}")
    print("PASS " + label, flush=True)


def release(page: Any) -> None:
    page.evaluate("window.__releaseFocusTestTimers()")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    handler = partial(FixtureHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**cast(Any, launch_args(args.channel, args.executable)))
            try:
                context, page, errors = open_gate(browser, base)
                release(page)
                require_focus(page, "authUser", "idle login initially focuses username")
                assert not errors, errors
                context.close()

                context, page, errors = open_gate(browser, base)
                page.locator("#authUser").fill("fixture-user")
                page.locator("#authPass").focus()
                release(page)
                require_focus(page, "authPass", "delayed login focus cannot steal password focus")
                page.keyboard.insert_text("fixture-password")
                assert page.locator("#authUser").input_value() == "fixture-user"
                assert page.locator("#authPass").input_value() == "fixture-password"
                assert not errors, errors
                context.close()

                context, page, errors = open_gate(browser, base)
                page.locator("#authToRegister").click()
                release(page)
                require_focus(page, "authCode", "register mode initially focuses the invite code")
                page.locator("#authBackBtn").click()
                release(page)
                require_focus(page, "authUser", "return to login focuses username")
                assert not errors, errors
                context.close()

                context, page, errors = open_gate(browser, base)
                page.locator("#authToRegister").click()
                page.locator("#authNewUser").focus()
                release(page)
                require_focus(page, "authNewUser", "delayed register focus cannot steal typed focus")
                assert not errors, errors
                context.close()

                context, page, errors = open_gate(browser, base, setup=True)
                page.locator("#setupUser").focus()
                release(page)
                require_focus(page, "setupUser", "delayed setup focus cannot steal typed focus")
                assert not errors, errors
                context.close()

                context, page, errors = open_gate(browser, base, setup=True)
                release(page)
                require_focus(page, "setupToken", "idle setup initially focuses the token")
                assert not errors, errors
                context.close()
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
