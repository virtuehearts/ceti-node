"""Web research + optional browser automation.

Fetched content is untrusted data: it is returned flagged as
such, carries no credentials, and is bounded in size and time.
Browser automation uses Playwright only when it is actually
installed; otherwise it reports explicit unavailability — never
a fake success.
"""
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


def web_research(ctx, args):
    url = args.get("url") or ""
    if url:
        return fetch_url(ctx, args)
    query = args.get("query") or ""
    if not query:
        raise ValueError("web_research needs a url or a query")
    # No bundled search API key: research is fetch-based. A query
    # without a URL is answered honestly instead of fabricating
    # search results.
    return {"ok": False, "unavailable": True,
            "error": "no search provider is configured; supply a url to fetch",
            "query": query, "untrusted": True}


def browser_automation(ctx, args):
    url = _validate_url(args.get("url") or "")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return {"ok": False, "unavailable": True,
                "error": "Playwright is not installed; browser automation unavailable",
                "url": url}
    timeout_ms = max(1000, min(int(args.get("timeout") or 30), 120) * 1000)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(url, timeout=timeout_ms)
                title = page.title()
                text = page.inner_text("body")[:20000]
            finally:
                browser.close()
    except Exception as e:
        return {"ok": False, "error": "browser automation failed: %s" % type(e).__name__,
                "url": url}
    return {"ok": True, "url": url, "title": title,
            "content": _policy.redact_text(text), "untrusted": True}
