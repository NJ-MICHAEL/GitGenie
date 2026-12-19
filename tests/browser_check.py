"""Run in CI with Chromium. The local fixture never contacts GitHub."""
from pathlib import Path
import os
import tempfile
import threading
from playwright.sync_api import sync_playwright, expect

with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(DATA_DIR=tmp, DESK_CONFIG_DIR=tmp, GITHUB_USER="")
    import app
    app.setup.check_github = lambda user, token: None
    app.worker = lambda: None
    app.bootstrap()
    password = "test-dashboard-password"
    with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server, sync_playwright() as pw:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:" + str(server.server_port)
        browser = pw.chromium.launch()
        page = browser.new_page(http_credentials={"username": "admin", "password": password})
        page.goto(url)
        expect(page.locator("#repos")).to_be_hidden()
        page.fill("#code", "bad")
        page.fill("#user", "example")
        page.fill("#token", "mock_github_token")
        page.click("button[type=submit]")
        page.fill("#repos", "demo/project")
        page.click("button[type=submit]")
        page.fill("#password", password)
        page.fill("#confirm", password)
        page.click("button[type=submit]")
        expect(page.locator("#error")).to_contain_text("setup code")
        page.fill("#code", app.setup.CODE)
        page.click("button[type=submit]")
        expect(page.locator("#repos")).to_have_value("demo/project")
        page.click("button[type=submit]")
        page.click("button[type=submit]")
        expect(page.locator(".inbox>h2")).to_have_text("Open issues")
        for width in (375, 1280):
            page.set_viewport_size({"width": width, "height": 850})
            for key in ("unread", "closed", "all", "repos", "activity", "releases", "submitted", "incoming", "pulls", "open"):
                page.click(f'nav a[href$="={key}"]')
                expect(page.locator("nav [aria-current]")).to_have_attribute("href", f"/?{'view' if key in ('repos','activity','releases','submitted','incoming','pulls') else 'state'}={key}")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
        server.shutdown()
