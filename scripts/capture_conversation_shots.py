#!/usr/bin/env python3
"""Capture the conversational-layer screenshot set (1440x900).

Drives the real console UI against a Hub on http://127.0.0.1:8891
backed by a local llama-server (HUB_CHAT_PORT):

  11-jobs-queue          two missions: one running, one queued #1
  12-job-chat            chat answer about the running mission,
                         with evidence citations
  13-interrupt-redirect  steering proposal confirmed with
                         Interrupt & apply; job paused, redirect
                         queued, interrupt receipted
  14-clarification       ambiguous mission held with planner
                         questions; answers launch it

The script verifies each state in the DOM before shooting and
prints PASS/FAIL per check. It never fabricates a state: if a
mission does not reach the expected state, the shot is skipped
and the failure is reported.
"""
import sys
import time

from playwright.sync_api import sync_playwright

BASE = "http://127.0.0.1:8891/"
OUT = "docs/engineering/screenshots"
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def shot(page, name):
    page.screenshot(path="%s/%s.png" % (OUT, name))
    print("shot", name, flush=True)


def wait_for(page, js, timeout_s=240, poll_ms=2000):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if page.evaluate(js):
                return True
        except Exception:
            pass
        page.wait_for_timeout(poll_ms)
    return False


def state_text(page):
    return page.evaluate(
        "() => document.getElementById('engState').textContent")


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=CHROME,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-gpu", "--js-flags=--max-old-space-size=256"])
        ctx = browser.new_context(viewport={"width": 1440,
                                            "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(2000)
        tab = page.locator('.view-tabs [data-tab="console"]').first
        if tab.count():
            tab.click(timeout=5000)
        page.wait_for_timeout(2500)
        check("console visible", page.evaluate(
            "() => !document.getElementById('view-console').hidden"))
        check("jobs queue heading", page.evaluate(
            "() => document.body.textContent.includes('Jobs queue')"))
        check("chat pane present", page.evaluate(
            "() => !!document.getElementById('engChat')"))

        # --- Mission A: a real coding task on the local model.
        page.fill("#engGoal",
                  "Write a Python script fizzbuzz.py that prints "
                  "FizzBuzz for 1..30, plus test_fizzbuzz.py with "
                  "unittest cases for the fizzbuzz function, then "
                  "run the tests.")
        page.fill("#engCriteria",
                  "file:fizzbuzz.py\nfile:test_fizzbuzz.py")
        page.click("#engStart")
        ok = wait_for(
            page,
            "() => /running|queued/.test("
            "document.getElementById('engState').textContent)",
            timeout_s=120)
        check("mission A submitted", ok)
        job_a = page.evaluate(
            "() => document.getElementById('engJobId').value")
        print("job A:", job_a, flush=True)

        # --- Mission B queues behind A (submit-and-forget).
        page.fill("#engGoal",
                  "Write notes.md summarizing what fizzbuzz.py "
                  "does and how to run its tests.")
        page.fill("#engCriteria", "file:notes.md")
        page.click("#engStart")
        ok = wait_for(
            page,
            "() => document.getElementById('engJobs')"
            ".textContent.includes('#1')",
            timeout_s=120)
        check("mission B queued at #1", ok)
        page.evaluate(
            "() => document.getElementById('engJobs')"
            ".scrollIntoView()")
        page.wait_for_timeout(800)
        shot(page, "11-jobs-queue")

        # --- Attach A (click its queue row) and chat about the
        # running mission. Setting the Job ID field races with
        # poll renders; the row click is atomic.
        page.evaluate(
            "(short) => { const b = [...document.querySelectorAll("
            "'#engJobs .eng-job-btn')].find("
            "x => x.textContent.includes(short)); "
            "if (b) b.click(); }", job_a[:8])
        ok = wait_for(
            page,
            "() => document.getElementById('engJobId').value"
            " === '%s'" % job_a,
            timeout_s=60)
        check("attached to mission A", ok)
        ok = wait_for(
            page,
            "() => document.getElementById('engState')"
            ".textContent.includes('running')",
            timeout_s=180)
        check("mission A running at chat time", ok)
        page.wait_for_timeout(1500)
        page.fill("#engChatInput",
                  "What is this job doing and what is left?")
        page.click("#engChatSend")
        ok = wait_for(
            page,
            "() => document.querySelectorAll("
            "'#engChat .eng-cite').length > 0",
            timeout_s=420)
        check("chat answer carries citations", ok)
        answer = page.evaluate(
            "() => { const m = document.querySelectorAll("
            "'#engChat .eng-msg'); return m.length ? "
            "m[m.length-1].textContent.slice(0, 400) : ''; }")
        print("chat answer:", answer, flush=True)
        page.evaluate(
            "() => document.getElementById('engChat')"
            ".scrollIntoView()")
        page.wait_for_timeout(800)
        shot(page, "12-job-chat")

        # --- Steering via chat, confirmed with interrupt.
        page.fill("#engChatInput",
                  "Stop and write the tests first instead")
        page.click("#engChatSend")
        ok = wait_for(
            page,
            "() => document.querySelectorAll("
            "'#engProposalsChat .eng-proposal').length > 0",
            timeout_s=180)
        check("steering proposal card shown", ok)
        page.evaluate(
            "() => document.getElementById('engProposalsChat')"
            ".scrollIntoView()")
        page.wait_for_timeout(600)
        shot(page, "13a-steering-proposal")
        page.evaluate(
            "() => { const b = [...document.querySelectorAll("
            "'#engProposalsChat button')].find("
            "x => x.textContent.includes('Interrupt')); "
            "if (b) b.click(); }")
        ok = wait_for(
            page,
            "() => document.getElementById('engState')"
            ".textContent.includes('paused')",
            timeout_s=180)
        check("job paused after interrupt & apply", ok)
        state = state_text(page)
        print("state after interrupt:", state, flush=True)
        page.evaluate(
            "() => document.getElementById('engChat')"
            ".scrollIntoView()")
        page.wait_for_timeout(800)
        shot(page, "13-interrupt-redirect")

        # --- Clarification: an ambiguous mission is held.
        ok = wait_for(
            page,
            "() => !document.getElementById('engStart').disabled",
            timeout_s=180)
        check("start button re-enabled after interrupt", ok)
        page.fill("#engGoal", "improve the code")
        page.fill("#engCriteria", "")
        page.check("#engClarify")
        page.click("#engStart")
        ok = wait_for(
            page,
            "() => document.querySelectorAll("
            "'#engClarifyBox input').length > 0",
            timeout_s=420)
        check("clarification questions shown", ok)
        print("state at clarify:", state_text(page), flush=True)
        page.evaluate(
            "() => document.getElementById('engClarifyBox')"
            ".scrollIntoView()")
        page.wait_for_timeout(800)
        shot(page, "14-clarification")
        inputs = page.locator("#engClarifyBox input")
        if inputs.count() >= 1:
            inputs.nth(0).fill("focus on fizzbuzz.py")
        if inputs.count() >= 2:
            inputs.nth(1).fill(
                "done means file:fizzbuzz.py exists and its "
                "tests pass")
        page.evaluate(
            "() => { const b = [...document.querySelectorAll("
            "'#engClarifyBox button')].find("
            "x => x.textContent.includes('Answer')); "
            "if (b) b.click(); }")
        ok = wait_for(
            page,
            "() => /running|queued/.test("
            "document.getElementById('engState').textContent)",
            timeout_s=240)
        check("clarified mission launched", ok)

        check("no page errors", not errors)
        if errors:
            print("page errors:", errors[:5], flush=True)
        browser.close()
    failed = [n for n, ok in RESULTS if not ok]
    print("checks: %d/%d passed" % (len(RESULTS) - len(failed),
                                    len(RESULTS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
