#!/usr/bin/env python3
"""Finish the clarification evidence against the live Hub job.

Attaches to the waiting_clarification job from the main capture
run, fills answers, waits through poll cycles (answers must
survive re-renders), re-shoots 14-clarification, submits, and
verifies the mission launches.
"""
import sys

sys.path.insert(0, "scripts")
from capture_conversation_shots import (BASE, CHROME, check, shot,
                                        state_text, wait_for)
from playwright.sync_api import sync_playwright

JOB_C = "00e9eae2c2594ae58ff738ed24e660ba"


def main():
    failures = []
    errors = []

    def chk(name, ok):
        if not check(name, ok):
            failures.append(name)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=CHROME,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-gpu"])
        page = browser.new_page(viewport={"width": 1440,
                                          "height": 900})
        page.on("pageerror",
                lambda e: errors.append(str(e)))
        page.goto(BASE, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2000)
        page.evaluate("() => showTab('console')")
        page.wait_for_timeout(2500)
        ok = wait_for(
            page,
            "() => document.querySelectorAll("
            "'#engJobs .eng-job-btn').length > 0",
            timeout_s=120)
        chk("queue rows visible", ok)
        page.evaluate(
            "(short) => { const b = [...document.querySelectorAll("
            "'#engJobs .eng-job-btn')].find("
            "x => x.textContent.includes(short)); "
            "if (b) b.click(); }", JOB_C[:8])
        ok = wait_for(
            page,
            "() => document.querySelectorAll("
            "'#engClarifyBox input').length > 0",
            timeout_s=120)
        chk("clarification questions shown", ok)
        inputs = page.locator("#engClarifyBox input")
        inputs.nth(0).fill("focus on fizzbuzz.py")
        inputs.nth(1).fill(
            "done means file:fizzbuzz.py exists and its "
            "tests pass")
        # Poll renders must not wipe typed answers.
        page.wait_for_timeout(6000)
        kept = page.evaluate(
            "() => document.getElementById('engClarify-q1')"
            ".value")
        chk("typed answer survives poll renders",
            kept == "focus on fizzbuzz.py")
        page.evaluate(
            "() => document.getElementById('engClarifyBox')"
            ".scrollIntoView()")
        page.wait_for_timeout(800)
        shot(page, "14-clarification")
        page.evaluate(
            "() => { const b = [...document.querySelectorAll("
            "'#engClarifyBox button')].find("
            "x => x.textContent.includes('Answer')); "
            "if (b) b.click(); }")
        ok = wait_for(
            page,
            "() => /running|queued/.test("
            "document.getElementById('engState').textContent)",
            timeout_s=300)
        chk("clarified mission launched", ok)
        print("state after answer:", state_text(page),
              flush=True)
        page.wait_for_timeout(1500)
        shot(page, "14b-clarification-launched")
        browser.close()
    chk("no page errors", not errors)
    print("checks done; failures:", failures, flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
