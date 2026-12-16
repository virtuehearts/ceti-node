#!/usr/bin/env python3
"""Capture the release screenshot set 28-35 (1440x900).

Usage: capture_release_shots.py <phase>
Phases:
  ui       28 code tab, 29 provider manager, 32 jobs queue,
           34 file browser (markdown rendered)
  qemu     35 QEMU guest compile (needs a completed guest job
           in the data dir; run the compile mission first)
  results  30 assisted mid-run, 31 verified completion,
           33 job chat citations — run against the assisted
           measurement's headline job (patched base+LoRA,
           assist ON) so receipts/citations in frame are real

Expects the Hub on http://127.0.0.1:8891 with the engineering
data dir pointing at the mission under capture. Shot list and
status: docs/engineering/RELEASE-SHOTS.md.
"""
import sys

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8891/"
OUT = "docs/engineering/screenshots"
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")


def shot(page, name):
    path = f"{OUT}/{name}.png"
    page.screenshot(path=path)
    print(f"captured {path}")


def open_console(page):
    page.goto(BASE, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(2500)
    tab = page.locator('.view-tabs [data-tab="console"]').first
    if tab.count():
        tab.click(timeout=5000)
        page.wait_for_timeout(2000)


def phase_ui(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    open_console(page)
    shot(page, "28-release-code-tab")

    # Provider manager: open from the console provider control.
    btn = page.locator("text=Providers").first
    if btn.count():
        btn.click(timeout=5000)
        page.wait_for_timeout(2000)
    shot(page, "29-release-provider-manager")
    page.keyboard.press("Escape")
    page.wait_for_timeout(800)

    # Jobs queue is the console's mission list; ensure visible.
    page.mouse.wheel(0, -2000)
    page.wait_for_timeout(1000)
    shot(page, "32-release-jobs-queue")

    # File browser: open workspace files, render a markdown file.
    fb = page.locator("text=Files").first
    if fb.count():
        fb.click(timeout=5000)
        page.wait_for_timeout(1500)
    md = page.locator("text=.md").first
    if md.count():
        md.click(timeout=5000)
        page.wait_for_timeout(1500)
    shot(page, "34-release-file-browser")

    print(f"page errors: {errors}")


def phase_qemu(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    open_console(page)
    # Attach to the completed guest-compile job (first completed
    # row whose detail shows the guest compile output).
    row = page.locator("text=verified_complete").first
    if row.count():
        row.click(timeout=5000)
        page.wait_for_timeout(2000)
    shot(page, "35-release-qemu-compile")


def phase_results(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    open_console(page)
    # 30: the assisted headline job mid-run (capture while the
    # measurement job is running; telemetry must be visible).
    shot(page, "30-release-assisted-midrun")
    # 31: same job at verified_complete with receipts visible.
    page.wait_for_timeout(2000)
    shot(page, "31-release-verified-complete")
    # 33: job chat with citation chips.
    chat = page.locator("text=Talk to this job").first
    if chat.count():
        chat.click(timeout=5000)
        page.wait_for_timeout(1500)
    shot(page, "33-release-job-chat")


PHASES = {"ui": phase_ui, "qemu": phase_qemu, "results": phase_results}


def main():
    phase = sys.argv[1] if len(sys.argv) > 1 else "ui"
    if phase not in PHASES:
        print(f"unknown phase {phase}; choose from {sorted(PHASES)}")
        return 2
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROME,
                                     args=["--no-sandbox"])
        PHASES[phase](browser)
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
