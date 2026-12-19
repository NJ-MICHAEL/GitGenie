"""Exercise a clean GitGenie instance with Chromium and simulated GitHub access."""
import os
import tempfile
import threading
from playwright.sync_api import sync_playwright, expect


def exercise(url, code, pw):
    password = "test-dashboard-password"
    browser = pw.chromium.launch()
    page = browser.new_page()
    page.goto(url)
    if os.getenv("GITGENIE_TEST_LAN") == "true":
        expect(page.locator('[role="note"]')).to_contain_text("LAN HTTP is unencrypted")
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
    page.fill("#code", code)
    page.click("button[type=submit]")
    expect(page.locator("#repos")).to_have_value("demo/project")
    page.click("button[type=submit]")
    page.click("button[type=submit]")
    expect(page.locator("h2")).to_have_text("Sign in")
    page.fill("#password", password)
    page.click("button[type=submit]")
    try:
        expect(page.locator(".inbox>h2")).to_have_text("Open issues")
    except AssertionError:
        print("Login diagnostic:", page.url, page.locator('[role="alert"]').all_text_contents(),
              [(c["name"], c["secure"]) for c in page.context.cookies()])
        raise
    expected_cookie = "gitgenie-lan" if os.getenv("GITGENIE_TEST_LAN") == "true" else "gitgenie-loopback"
    assert any(c["name"] == expected_cookie and not c["secure"] and c["httpOnly"] for c in page.context.cookies())
    for width in (375, 1280):
        page.set_viewport_size({"width": width, "height": 850})
        for key in ("unread", "closed", "all", "repos", "activity", "releases", "submitted", "incoming", "pulls", "open"):
            page.click(f'nav a[href$="={key}"]')
            expect(page.locator("nav [aria-current]")).to_have_attribute("href", f"/?{'view' if key in ('repos','activity','releases','submitted','incoming','pulls') else 'state'}={key}")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click('a[href="/settings"]')
    expect(page.locator("#repos")).to_have_value("demo/project")
    page.fill("#repos", "demo/other")
    page.fill("#excluded", "demo/ignore")
    page.select_option("#interval", "1800")
    page.fill("#current-password", password)
    page.click("button[type=submit]")
    expect(page.locator('[role="status"]')).to_have_text("Settings saved.")
    expect(page.locator("#repos")).to_have_value("demo/other")
    expect(page.locator("#token")).to_have_value("")
    page.fill("#new-password", "different-dashboard-password")
    page.fill("#confirm", "different-dashboard-password")
    page.fill("#current-password", password)
    page.click("button[type=submit]")
    expect(page.locator("h2")).to_have_text("Sign in")
    page.fill("#password", "different-dashboard-password")
    page.click("button[type=submit]")
    expect(page.locator(".inbox>h2")).to_have_text("Open issues")
    page.click('form[action="/logout"] button')
    expect(page.locator("h2")).to_have_text("Sign in")
    page.goto(url + "/settings")
    expect(page.locator("h2")).to_have_text("Sign in")
    browser.close()

if os.getenv("GITGENIE_TEST_URL"):
    with sync_playwright() as pw:
        exercise(os.environ["GITGENIE_TEST_URL"], os.environ["GITGENIE_TEST_CODE"], pw)
else:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(DATA_DIR=tmp, DESK_CONFIG_DIR=tmp, GITHUB_USER="")
        import app
        app.setup.check_github = lambda user, token: None
        app.worker = lambda: None
        app.bootstrap()
        with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server, sync_playwright() as pw:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            exercise("http://127.0.0.1:" + str(server.server_port), app.setup.CODE, pw)
            server.shutdown()
