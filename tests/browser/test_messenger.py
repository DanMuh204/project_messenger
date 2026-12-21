"""Real browser acceptance; run against the disposable Compose stack.

RUN_BROWSER_TESTS=1 pytest -q tests/browser/test_messenger.py
"""

import os
from uuid import uuid4
import pytest
from playwright.sync_api import expect, sync_playwright

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.getenv("RUN_BROWSER_TESTS") != "1", reason="RUN_BROWSER_TESTS is not enabled"
    ),
]
BASE = os.getenv("MESSENGER_URL", "http://127.0.0.1:8000")
PASSWORD = "browser acceptance password 123"


def register(page, username):
    with page.expect_response(lambda r: r.url.endswith("/auth/refresh")):
        page.goto(BASE)
    page.locator("#auth-toggle").click()
    page.locator("#username").fill(username)
    page.locator("#password").fill(PASSWORD)
    page.locator("#auth-submit").click()
    expect(page.locator("#current-user")).to_have_text(username)
    expect(page.locator("#connection-status")).to_have_text("Подключено", timeout=30000)


def send(page, text):
    page.locator("#message-text").fill(text)
    page.locator("#send-button").click()
    expect(page.locator("#message-text")).to_have_value("")


def test_two_profiles_recovery_retry_reload_and_logout(tmp_path):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        a_ctx, b_ctx = browser.new_context(), browser.new_context()
        errors = []
        # Track sockets for fault injection; application tokens remain private to its module.
        b_ctx.add_init_script("""window.testSockets=[]; const Native=window.WebSocket;
            window.WebSocket=class extends Native {constructor(...args){super(...args);window.testSockets.push(this);}};""")
        a, b = a_ctx.new_page(), b_ctx.new_page()
        for page in (a, b):
            page.on("pageerror", lambda error: errors.append(str(error)))
        aname, bname = "browser_a_" + uuid4().hex[:10], "browser_b_" + uuid4().hex[:10]
        try:
            register(a, aname)
            register(b, bname)
            a.locator("#peer-name").fill(bname)
            a.locator("#new-dialog-form button").click()
            expect(a.locator("#conversation-title")).to_have_text(bname)
            text = '<img src=x onerror="window.injected=true"> literal text'
            send(a, text)
            b.locator("#dialogs button").filter(has_text=aname).click()
            expect(b.locator(".message .text")).to_have_text([text])
            assert b.evaluate("window.injected") is None
            assert b.locator("#messages img").count() == 0
            dialog = a.locator("#dialogs button.active").get_attribute("data-dialog-id")
            path = BASE + f"/dialogs/{dialog}/messages"
            # Lose the HTTP response after the backend commits. Retry must reuse the ID.
            attempts = []

            def lose_once(route):
                if route.request.method != "POST":
                    route.continue_()
                    return
                attempts.append(route.request.post_data_json)
                response = route.fetch()
                if len(attempts) == 1:
                    route.abort("failed")
                else:
                    route.fulfill(response=response)

            a.route(path, lose_once)
            a.locator("#message-text").fill("retry exactly once")
            a.locator("#send-button").click()
            expect(a.locator("#chat-feedback")).to_contain_text(
                "Отправка не подтверждена"
            )
            a.locator("#send-button").click()
            expect(a.locator("#message-text")).to_have_value("")
            assert (
                len(attempts) == 2
                and attempts[0]["client_message_id"] == attempts[1]["client_message_id"]
            )
            a.unroute(path, lose_once)
            expect(b.locator(".message")).to_have_count(2)
            # A second tab of B opens the same dialog and must receive each message once.
            b2 = b_ctx.new_page()
            b2.goto(BASE)
            expect(b2.locator("#connection-status")).to_have_text(
                "Подключено", timeout=30000
            )
            b2.locator("#dialogs button").filter(has_text=aname).click()
            send(a, "both tabs")
            expect(b.locator(".message")).to_have_count(3)
            expect(b2.locator(".message")).to_have_count(3)
            b2.close()
            # More than two HTTP pages arrive while B is disconnected.
            b_ctx.set_offline(True)
            b.evaluate("window.testSockets.forEach(ws=>ws.close())")
            response = a_ctx.request.post(
                BASE + "/auth/refresh",
                data={},
                headers={"Origin": BASE, "X-CSRF-Protection": "1"},
            )
            assert response.ok
            headers = {"Authorization": "Bearer " + response.json()["access_token"]}
            ids = []
            for index in range(250):
                response = a_ctx.request.post(
                    path,
                    data={
                        "text": f"offline {index}",
                        "client_message_id": str(uuid4()),
                    },
                    headers=headers,
                )
                assert response.status == 201
                ids.append(response.json()["message_id"])
            b_ctx.set_offline(False)
            expect(b.locator("#connection-status")).to_have_text(
                "Подключено", timeout=60000
            )
            expect(b.locator(".message")).to_have_count(253, timeout=60000)
            rows = b.locator(".message").evaluate_all(
                "(nodes)=>nodes.map(n=>({id:n.dataset.messageId,seq:Number(n.dataset.seq)}))"
            )
            assert [r["seq"] for r in rows] == list(range(1, 254))
            assert set(ids).issubset({r["id"] for r in rows})
            assert len({r["id"] for r in rows}) == 253
            assert (
                b.evaluate("window.testSockets.filter(ws=>ws.readyState===1).length")
                == 1
            )
            # Refresh cookie restores the session; older history does not break the cursor.
            b.reload()
            expect(b.locator("#connection-status")).to_have_text(
                "Подключено", timeout=30000
            )
            b.locator("#dialogs button").filter(has_text=aname).click()
            expect(b.locator(".message")).to_have_count(20)
            b.locator("#load-older").click()
            expect(b.locator(".message")).to_have_count(40)
            assert b.evaluate("Object.keys(localStorage).length") == 0
            b.screenshot(path=str(tmp_path / "messenger.png"), full_page=True)
            b.locator("#logout").click()
            expect(b.locator("#auth-form")).to_be_visible()
            b.reload()
            expect(b.locator("#auth-form")).to_be_visible()
            assert not errors, errors
        finally:
            a_ctx.close()
            b_ctx.close()
            browser.close()
