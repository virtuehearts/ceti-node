#!/usr/bin/env python3
"""Capture the Phase A.1 console screenshot set (1440x900).

Usage: capture_screenshots.py <phase>
Phases:
  menu     top-menu verification (Chat default, code right of
           Chat, last-tab persistence) + screenshots 09/10
  ui       console view, provider manager, budgets, criteria review
  planned  mission submitted with task graph planned
  midrun   mission mid-execution (tool events + terminal)
  final    mission final state (verification + receipts + telemetry)
  tests    rendered full-suite summary capture

Expects the Hub on http://127.0.0.1:8891 with the engineering
data dir pointing at the mission under capture.
"""
import sys
import time

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8891/"
OUT = "docs/engineering/screenshots"
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")


def open_console(page):
    page.goto(BASE, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2500)
    # The Hub opens on Chat; click the code tab (right of Chat).
    tab = page.locator('.view-tabs [data-tab="console"]').first
    if tab.count():
        try:
            tab.click(timeout=3000)
            page.wait_for_timeout(1500)
        except Exception:
            pass


def _view_state(page):
    return page.evaluate(
        "() => ({"
        " chat: !document.getElementById('view-chat').hidden,"
        " console: !document.getElementById('view-console').hidden,"
        " tabs: [...document.querySelectorAll("
        "   '.view-tabs .view-tab')].map(b => b.dataset.tab),"
        " labels: [...document.querySelectorAll("
        "   '.view-tabs .view-tab')].map(b => b.textContent.trim()),"
        " saved: localStorage.getItem('ceti_last_tab')"
        "})")


def phase_menu(browser):
    """Verify the top menu: Chat default, code right of Chat,
    last-tab persistence, fresh-load fallback to Chat."""
    ctx = browser.new_context(
        viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    results = []

    def check(name, cond):
        results.append((name, bool(cond)))
        print(("PASS " if cond else "FAIL ") + name)

    page.goto(BASE, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2500)
    st = _view_state(page)
    check("fresh load lands on Chat", st["chat"] and not st["console"])
    check("menu order CHAT,CODE,SYSTEM,NODE,DEBUG,RESEARCH",
          st["tabs"] == ["chat", "console", "system", "node",
                         "debug", "research"])
    check("code label is 'code'", st["labels"][1] == "code")
    shot(page, "09-chat-default-menu")

    page.locator('.view-tabs [data-tab="console"]').first.click(
        timeout=5000)
    page.wait_for_timeout(2000)
    st = _view_state(page)
    check("clicking CODE opens the console",
          st["console"] and not st["chat"])
    check("last tab persisted as console", st["saved"] == "console")
    shot(page, "10-code-view")

    page.reload(wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2500)
    st = _view_state(page)
    check("reload resumes CODE (last tab)",
          st["console"] and not st["chat"])

    page.evaluate("localStorage.removeItem('ceti_last_tab')")
    page.reload(wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2500)
    st = _view_state(page)
    check("cleared storage lands on Chat",
          st["chat"] and not st["console"])

    print("page errors:", errors)
    failed = [n for n, ok in results if not ok]
    ctx.close()
    if failed:
        raise SystemExit("menu verification FAILED: %s" % failed)
    print("menu verification: all %d checks passed" % len(results))


def shot(page, name):
    path = "%s/%s.png" % (OUT, name)
    page.screenshot(path=path)
    print("wrote", path)


def phase_ui(page):
    open_console(page)
    shot(page, "01-console-default")
    # Provider manager: scroll right panel to PROVIDERS.
    page.evaluate(
        "document.getElementById('engProviders')"
        "?.scrollIntoView({block:'start'})")
    page.wait_for_timeout(1200)
    shot(page, "02-provider-manager")
    # Budgets / presets.
    page.evaluate(
        "document.getElementById('engBudgetPreset')"
        ".scrollIntoView({block:'center'})")
    page.wait_for_timeout(800)
    shot(page, "03-budgets-presets")
    # Auto-proposed criteria review.
    goal = page.locator("#engGoal")
    if goal.count():
        goal.fill("Fix the failing tests in the shop application "
                  "and produce a verified report")
    btn = page.locator("#engPropose")
    if btn.count():
        btn.click(timeout=5000)
        page.wait_for_timeout(2500)
    page.evaluate(
        "document.getElementById('engProposals')"
        "?.scrollIntoView({block:'center'})")
    page.wait_for_timeout(800)
    shot(page, "04-criteria-review")


def load_first_mission(page):
    open_console(page)
    mission = page.locator("#engJobs > *").first
    if mission.count():
        try:
            mission.click(timeout=5000)
        except Exception:
            pass
    page.wait_for_timeout(3000)


def phase_planned(page):
    load_first_mission(page)
    shot(page, "05-mission-planned")


def phase_midrun(page):
    load_first_mission(page)
    page.evaluate(
        "document.getElementById('engTasks')"
        "?.scrollIntoView({block:'start'})")
    page.wait_for_timeout(1500)
    shot(page, "06-mission-midrun")


def phase_final(page):
    load_first_mission(page)
    page.wait_for_timeout(2000)
    shot(page, "07-mission-final")


def phase_tests(page, text_path):
    with open(text_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    page.set_content(
        "<html><body style='background:#0b0d10;color:#d3d9df;"
        "font-family:monospace;font-size:13px;padding:16px'>"
        "<h3 style='color:#17cfff'>CETI-node full test suite</h3>"
        "<pre>%s</pre></body></html>"
        % text.replace("&", "&amp;").replace("<", "&lt;"))
    page.wait_for_timeout(600)
    shot(page, "08-test-suite")


def main():
    phase = sys.argv[1]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=CHROME, args=["--no-sandbox"])
        if phase == "menu":
            phase_menu(browser)
            browser.close()
            return
        page = browser.new_page(
            viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        if phase == "ui":
            phase_ui(page)
        elif phase == "planned":
            phase_planned(page)
        elif phase == "midrun":
            phase_midrun(page)
        elif phase == "final":
            phase_final(page)
        elif phase == "tests":
            phase_tests(page, sys.argv[2])
        else:
            raise SystemExit("unknown phase %s" % phase)
        print("page errors:", errors)
        browser.close()


if __name__ == "__main__":
    main()
