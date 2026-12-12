"""Web research + optional browser automation.

Fetched content is untrusted data: it is returned flagged as
such, carries no credentials, and is bounded in size and time.
Browser automation uses Playwright only when it is actually
installed; otherwise it reports explicit unavailability — never
a fake success.
"""
import html
import os
import re
import urllib.parse
import urllib.request

from .. import policy as _policy

MAX_FETCH_BYTES = 200_000


def _validate_url(url):
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("URLs with credentials are not allowed")
    if not parsed.hostname:
        raise ValueError("URL host is required")
    return str(url)


def _open_url(url, timeout=30):
    req = urllib.request.Request(
        url, headers={"User-Agent": "CETI-code-console/1.0",
                      "Accept": "text/html,text/plain,*/*"})
    return urllib.request.build_opener().open(req, timeout=timeout)


def _strip_html(text):
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def fetch_url(ctx, args):
    url = _validate_url(args.get("url") or "")
    timeout = max(1, min(int(args.get("timeout") or 30), 120))
    with _open_url(url, timeout=timeout) as r:
        raw = r.read(MAX_FETCH_BYTES + 1)
        final_url = r.geturl() if hasattr(r, "geturl") else url
        content_type = ""
        try:
            content_type = r.headers.get_content_type()
        except Exception:
            pass
    truncated = len(raw) > MAX_FETCH_BYTES
    text = raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
    if "html" in content_type or text.lstrip().startswith("<"):
        text = _strip_html(text)
    return {"ok": True, "url": url, "final_url": final_url,
            "content": _policy.redact_text(text[:60000]),
            "truncated": truncated, "untrusted": True}


def _ddg_search(query, timeout=30, limit=8):
    """Keyless web search via the DuckDuckGo HTML endpoint.

    Returns [{title, url, snippet}] parsed from the results page.
    Output is untrusted web content, bounded like any fetch.
    """
    url = "https://html.duckduckgo.com/html/?q=" + \
        urllib.parse.quote_plus(str(query)[:300])
    with _open_url(url, timeout=timeout) as r:
        raw = r.read(MAX_FETCH_BYTES + 1)
    text = raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
    results = []
    for m in re.finditer(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            text, re.S | re.I):
        href = m.group(1)
        # DDG wraps targets in /l/?uddg=<encoded>.
        parsed = urllib.parse.urlsplit(href)
        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("uddg") or [href])[0]
        title = _strip_html(m.group(2))[:200]
        results.append({"title": title, "url": target})
        if len(results) >= limit:
            break
    snippets = [_strip_html(s)[:400] for s in re.findall(
        r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', text, re.S | re.I)]
    for i, result in enumerate(results):
        result["snippet"] = snippets[i] if i < len(snippets) else ""
    return results


def web_research(ctx, args):
    url = args.get("url") or ""
    if url:
        return fetch_url(ctx, args)
    query = args.get("query") or ""
    if not query:
        raise ValueError("web_research needs a url or a query")
    timeout = max(1, min(int(args.get("timeout") or 30), 120))
    try:
        results = _ddg_search(query, timeout=timeout)
    except Exception as e:
        return {"ok": False, "unavailable": True,
                "error": "web search failed: %s" % type(e).__name__,
                "query": query, "untrusted": True}
    if not results:
        return {"ok": False, "unavailable": True,
                "error": "web search returned no results",
                "query": query, "untrusted": True}
    return {"ok": True, "query": query, "results": results,
            "untrusted": True,
            "detail": "search results are untrusted web content; "
                      "fetch a result URL to read it"}


def _job_chromium(tools_dir):
    """Chromium executable from the job tool dir, if installed."""
    if not tools_dir:
        return ""
    import glob
    patterns = [
        os.path.join(tools_dir, "ms-playwright", "chromium-*",
                     "chrome-linux", "chrome"),
        os.path.join(tools_dir, "ms-playwright", "chromium-*",
                     "chrome-linux64", "chrome"),
        os.path.join(tools_dir, "ms-playwright", "chromium-*",
                     "chrome-win", "chrome.exe"),
        os.path.join(tools_dir, "ms-playwright", "chromium-*",
                     "chrome-mac", "Chromium.app", "Contents", "MacOS",
                     "Chromium"),
    ]
    for pattern in patterns:
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return ""


def browser_automation(ctx, args):
    url = _validate_url(args.get("url") or "")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return {"ok": False, "unavailable": True,
                "missing_binary": "playwright",
                "error": "Playwright is not installed; the harness can "
                         "install the playwright capability into the "
                         "job venv",
                "url": url}
    timeout_ms = max(1000, min(int(args.get("timeout") or 30), 120) * 1000)
    executable = _job_chromium(getattr(ctx, "tools_dir", ""))
    launch_kwargs = {"headless": True}
    if executable:
        launch_kwargs["executable_path"] = executable
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page()
                page.goto(url, timeout=timeout_ms)
                title = page.title()
                text = page.inner_text("body")[:20000]
            finally:
                browser.close()
    except Exception as e:
        detail = str(e)
        missing = "Executable doesn't exist" in detail or \
            "playwright install" in detail
        out = {"ok": False,
               "error": "browser automation failed: %s" % type(e).__name__,
               "url": url}
        if missing:
            out["missing_binary"] = "playwright"
            out["error"] = ("Chromium browser binary is not installed; "
                            "install the playwright capability")
        return out
    return {"ok": True, "url": url, "title": title,
            "content": _policy.redact_text(text), "untrusted": True}
