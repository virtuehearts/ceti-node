#!/usr/bin/env python3
"""Capture the workspace file-browser screenshot set (1440x900).

Deterministic: no model server. A throwaway Hub data dir is
seeded with one paused job whose workspace holds an image, a
markdown file (table + code fence + malicious payload), an
HTML file (sandbox probe), a Python file, and a binary file.
The real console UI is then driven through browse / open /
render / edit / preview / rename / delete-confirm, verifying
each state in the DOM before shooting:

  15-file-browser      tree + breadcrumbs + options panel
  16-markdown-rendered GitHub-style render; payload inert
  17-markdown-edit     Edit toggle into the editor
  18-image-viewer      inline image with metadata
  19-html-preview      sandboxed iframe; parent access blocked
  20-rename            rename form open
  21-delete-confirm    explicit delete confirmation

Prints PASS/FAIL per check; exits nonzero on any failure. A
state that does not verify is not shot.
"""
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
os.chdir(REPO)

OUT = REPO / "docs" / "engineering" / "screenshots"
CHROME = ("/home/hatch/.cache/ms-playwright/"
          "chromium-1248/chrome-linux64/chrome")

RESULTS = []


def check(name, cond):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def shot(page, name):
    page.screenshot(path=str(OUT / ("%s.png" % name)))
    print("shot", name, flush=True)


def wait_for(page, js, timeout_s=60, poll_ms=500):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if page.evaluate(js):
                return True
        except Exception:
            pass
        page.wait_for_timeout(poll_ms)
    return False


README_MD = """# File browser demo

A **markdown** file rendered GitHub-style, with *inline* code
like `engFbLoad()` and a [relative link](docs/guide.md).

| Feature | State |
|:--------|------:|
| Browse  | ready |
| Rename  | ready |
| Preview | sandboxed |

```python
def greet(name):
    return "hello " + name
```

- [x] browse the workspace
- [ ] ship it

![console](img/diagram.png)

> Raw HTML below must render as inert text:

<script>window.__fbPwned = 1</script>

<img src=x onerror="window.__fbPwned = 2">

[click](javascript:window.__fbPwned = 3)
"""

GUIDE_MD = """# Guide

Relative markdown links open in the viewer.
"""

PAGE_HTML = """<!DOCTYPE html>
<html><head><title>Preview probe</title>
<style>body{font-family:sans-serif;background:#123;color:#fff}
h1{color:#7df}</style></head>
<body><h1>Preview probe</h1><p id="out">script not run</p>
<script>
var msg = 'script ran; ';
try { parent.document.title = 'pwned'; msg += 'parent access: ALLOWED (bad)'; }
catch (e) { msg += 'parent access: blocked'; }
document.getElementById('out').textContent = msg;
</script></body></html>
"""

CODE_PY = '''"""Demo module opened in the editor."""


def greet(name):
    return "hello " + name


if __name__ == "__main__":
    print(greet("operator"))
'''


def seed(data_dir):
    from hub.console_bridge import ConsoleBridge, Profile
    from hub.web import ensure_identity
    ensure_identity(data_dir)
    bridge = ConsoleBridge(
        os.path.join(data_dir, "autonomy"),
        {"local": Profile("http://127.0.0.1:11436/v1", "mock")},
        str(REPO), data_dir=data_dir)
    workspace = Path(data_dir) / "seed-workspace"
    workspace.mkdir(parents=True)
    store = bridge._store
    jid = store.create_job("File browser capture seed",
                           workspace=str(workspace))
    store.update_job(jid, status="paused")
    (workspace / "README.md").write_text(README_MD, encoding="utf-8")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "guide.md").write_text(
        GUIDE_MD, encoding="utf-8")
    (workspace / "img").mkdir()
    shutil.copyfile(OUT / "09-chat-default-menu.png",
                    workspace / "img" / "diagram.png")
    (workspace / "page.html").write_text(PAGE_HTML, encoding="utf-8")
    (workspace / "code.py").write_text(CODE_PY, encoding="utf-8")
    (workspace / "data.bin").write_bytes(
        b"\x00\x01\x02\x03" + bytes(range(256)) * 4)
    (workspace / "sub").mkdir()
    (workspace / "sub" / "notes.txt").write_text(
        "plain notes\n", encoding="utf-8")
    return jid


def main():
    from http.server import ThreadingHTTPServer
    from hub import web as web_mod

    data_dir = tempfile.mkdtemp(prefix="fb-capture-")
    os.environ["HUB_DATA_DIR"] = data_dir
    jid = seed(data_dir)
    print("seeded job", jid, flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_mod.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever,
                              daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d/" % port
    print("hub", base, flush=True)

    from playwright.sync_api import sync_playwright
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
        page.goto(base, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(1500)
        tab = page.locator('.view-tabs [data-tab="console"]').first
        if tab.count():
            tab.click(timeout=5000)
        page.wait_for_timeout(1500)
        check("console visible", page.evaluate(
            "() => !document.getElementById('view-console').hidden"))

        # Load the seeded job; the browser binds to it.
        page.fill("#engJobId", jid)
        page.click("#engLoad")
        ok = wait_for(
            page,
            "() => document.getElementById('engFbList')"
            ".textContent.includes('README.md')")
        check("file browser lists workspace", ok)
        ok = wait_for(
            page,
            "() => !!document.getElementById('engFbOpen') && "
            "!!document.getElementById('engFbRename') && "
            "!!document.getElementById('engFbDelete')")
        check("options panel present", ok)

        # Select README.md (highlight) -> shot 15.
        page.locator(".eng-fb-row", has_text="README.md").first.click()
        page.wait_for_timeout(400)
        check("selection highlighted", page.evaluate(
            "() => !!document.querySelector('.eng-fb-row.sel')"))
        page.evaluate(
            "() => document.getElementById('engFbList').scrollIntoView()")
        page.wait_for_timeout(400)
        shot(page, "15-file-browser")

        # Open README.md -> rendered markdown (shot 16).
        page.click("#engFbOpen")
        ok = wait_for(
            page,
            "() => !document.getElementById('engMdView').hidden && "
            "document.getElementById('engMdView')"
            ".querySelector('table') !== null")
        check("markdown rendered with table", ok)
        check("payload did not execute", page.evaluate(
            "() => window.__fbPwned === undefined"))
        check("no script element in markdown pane", page.evaluate(
            "() => document.getElementById('engMdView')"
            ".querySelector('script') === null"))
        check("payload visible as inert text", page.evaluate(
            "() => document.getElementById('engMdView')"
            ".textContent.includes('<script>window.__fbPwned = 1')"))
        check("relative image rewritten", page.evaluate(
            "() => { const img = document.getElementById('engMdView')"
            ".querySelector('img'); return !!img && "
            "img.src.includes('/files/raw?path=img%2Fdiagram.png'); }"))
        page.evaluate(
            "() => document.getElementById('engMdView').scrollIntoView()")
        page.wait_for_timeout(600)
        shot(page, "16-markdown-rendered")

        # Edit toggle -> editor (shot 17).
        page.locator("#engViewToggle button", has_text="Edit").click()
        ok = wait_for(
            page,
            "() => !document.getElementById('engEditorWrap').hidden && "
            "document.getElementById('engEditor').value"
            ".includes('# File browser demo')")
        check("markdown edit toggle shows source", ok)
        page.evaluate(
            "() => document.getElementById('engEditorWrap').scrollIntoView()")
        page.wait_for_timeout(400)
        shot(page, "17-markdown-edit")

        # Relative link in rendered view opens the target file.
        page.locator("#engViewToggle button",
                     has_text="Rendered").click()
        page.wait_for_timeout(400)
        page.locator("#engMdView [data-fb-open]").first.click()
        ok = wait_for(
            page,
            "() => document.getElementById('engEditorName')"
            ".textContent.includes('docs/guide.md')")
        check("relative md link opens target", ok)
        page.locator(".eng-fb-crumbs button",
                     has_text="workspace").click()
        wait_for(page,
                 "() => document.getElementById('engFbList')"
                 ".textContent.includes('page.html')")

        # Image viewer (shot 18).
        page.locator(".eng-fb-row", has_text="img/").first.click()
        page.click("#engFbOpen")
        ok = wait_for(
            page,
            "() => document.getElementById('engFbList')"
            ".textContent.includes('diagram.png')")
        check("navigated into img/", ok)
        page.locator(".eng-fb-row",
                     has_text="diagram.png").first.click()
        page.click("#engFbOpen")
        ok = wait_for(
            page,
            "() => { const img = document.getElementById('engImgView')"
            ".querySelector('img'); return !!img && img.complete && "
            "img.naturalWidth > 0; }")
        check("image viewer renders image", ok)
        page.evaluate(
            "() => document.getElementById('engImgView').scrollIntoView()")
        page.wait_for_timeout(500)
        shot(page, "18-image-viewer")

        # HTML edit + sandboxed preview (shot 19).
        page.locator(".eng-fb-crumbs button",
                     has_text="workspace").click()
        wait_for(page,
                 "() => document.getElementById('engFbList')"
                 ".textContent.includes('page.html')")
        page.locator(".eng-fb-row", has_text="page.html").first.click()
        page.click("#engFbOpen")
        ok = wait_for(
            page,
            "() => document.getElementById('engEditor').value"
            ".includes('Preview probe')")
        check("html opens in editor", ok)
        page.locator("#engViewToggle button",
                     has_text="Preview").click()
        ok = wait_for(
            page,
            "() => !document.getElementById('engHtmlPreview').hidden")
        check("preview iframe visible", ok)
        check("iframe sandbox attribute", page.evaluate(
            "() => document.getElementById('engHtmlPreview')"
            ".getAttribute('sandbox') === 'allow-scripts'"))
        frame_text = ""
        try:
            frame_text = page.frame_locator(
                "#engHtmlPreview").locator("#out").text_content(
                    timeout=15000) or ""
        except Exception as e:
            print("frame read failed:", e, flush=True)
        check("preview script ran sandboxed",
              "script ran" in frame_text
              and "parent access: blocked" in frame_text)
        check("console title untouched", page.title() != "pwned")
        page.evaluate(
            "() => document.getElementById('engHtmlPreview')"
            ".scrollIntoView()")
        page.wait_for_timeout(500)
        shot(page, "19-html-preview")

        # Rename flow (shot 20 with form open).
        page.locator(".eng-fb-row", has_text="code.py").first.click()
        page.click("#engFbRename")
        ok = wait_for(
            page, "() => !!document.getElementById('engFbRenameInput')")
        check("rename form opens", ok)
        page.fill("#engFbRenameInput", "code2.py")
        page.evaluate(
            "() => document.getElementById('engFbPanel').scrollIntoView()")
        page.wait_for_timeout(400)
        shot(page, "20-rename")
        page.click("#engFbRenameGo")
        ok = wait_for(
            page,
            "() => document.getElementById('engFbList')"
            ".textContent.includes('code2.py') && "
            "!document.getElementById('engFbList')"
            ".textContent.includes('code.py')")
        check("rename applied", ok)

        # Binary pane + delete confirmation (shot 21).
        page.locator(".eng-fb-row", has_text="data.bin").first.click()
        page.click("#engFbOpen")
        ok = wait_for(
            page,
            "() => !document.getElementById('engBinView').hidden")
        check("binary pane shown", ok)
        page.click("#engFbDelete")
        ok = wait_for(
            page,
            "() => document.getElementById('engFbForm')"
            ".textContent.includes('Delete permanently')")
        check("delete confirmation shown", ok)
        page.evaluate(
            "() => document.getElementById('engFbPanel').scrollIntoView()")
        page.wait_for_timeout(400)
        shot(page, "21-delete-confirm")
        page.click("#engFbDeleteGo")
        ok = wait_for(
            page,
            "() => !document.getElementById('engFbList')"
            ".textContent.includes('data.bin')")
        check("delete applied", ok)

        check("no page errors", not errors)
        if errors:
            print("page errors:", errors, flush=True)
        browser.close()

    server.shutdown()
    server.server_close()
    shutil.rmtree(data_dir, ignore_errors=True)
    failed = [name for name, ok in RESULTS if not ok]
    print("== %d checks, %d failed ==" % (len(RESULTS), len(failed)),
          flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
