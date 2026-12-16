"""GitHub-style markdown rendering for the code console viewer.

Escape-first subset renderer: every byte of source text is
HTML-escaped before any markup is generated, and the renderer
emits only its own allowlisted tags. Raw HTML in a markdown
file (``<script>``, ``<img onerror=...>``) therefore renders
as inert visible text, never as live DOM. Link and image URLs
pass a scheme allowlist (http/https/mailto plus workspace
relative references); ``javascript:``/``data:`` and friends
degrade to plain text.

Supported subset: ATX + setext headings, paragraphs, bold /
italic / strikethrough, inline code, fenced code blocks,
links, images, unordered/ordered lists (one nesting level,
task items), blockquotes, horizontal rules, and GFM pipe
tables. Anything outside the subset renders as escaped text —
honest degradation, never a sanitization hole.
"""
import html
import re

__all__ = ["render_markdown"]

_FENCE_RE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})\s*([A-Za-z0-9_+.-]*)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
_SETEXT_RE = re.compile(r"^\s{0,3}(=+|-+)\s*$")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d{1,9})[.)]\s+(.*)$")
_TABLE_SEP_RE = re.compile(
    r"^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$")
_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1", re.S)
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_BOLD_RE = re.compile(r"(\*\*|__)(.+?)\1", re.S)
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.S)
_ITALIC_RE = re.compile(r"(?<![\w*])(\*|_)(?!\s)(.+?)(?<!\s)\1(?![\w*])", re.S)
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_ALLOWED_SCHEMES = ("http", "https", "mailto")
_PLACEHOLDER = "\x00%d\x00"


def _esc(text):
    return html.escape(text, quote=False)


def _esc_attr(text):
    return html.escape(text, quote=True)


def _url_kind(url):
    """Classify a markdown URL: external / relative / blocked."""
    url = (url or "").strip()
    if not url or url.startswith("//"):
        return "blocked", url
    match = _SCHEME_RE.match(url)
    if match:
        if match.group(1).lower() in _ALLOWED_SCHEMES:
            return "external", url
        return "blocked", url
    if url.startswith("#"):
        return "anchor", url
    return "relative", url


def _inline(text, image_url):
    """Render inline markdown on already-escaped text."""
    spans = []

    def stash_code(match):
        spans.append("<code>%s</code>" % match.group(2))
        return _PLACEHOLDER % (len(spans) - 1)

    text = _CODE_SPAN_RE.sub(stash_code, text)

    def image_sub(match):
        # alt arrives pre-escaped (quote=False); unescape then
        # attribute-escape so a quote in alt text cannot break
        # out of the attribute.
        alt = _esc_attr(html.unescape(match.group(1)))
        src = match.group(2)
        kind, clean = _url_kind(html.unescape(src))
        if kind == "external":
            return ('<img src="%s" alt="%s" loading="lazy">'
                    % (_esc_attr(clean), alt))
        if kind == "relative" and image_url is not None:
            resolved = image_url(clean)
            if resolved:
                return ('<img src="%s" alt="%s" loading="lazy">'
                        % (_esc_attr(resolved), alt))
        return alt

    text = _IMG_RE.sub(image_sub, text)

    def link_sub(match):
        label, href = match.group(1), match.group(2)
        kind, clean = _url_kind(html.unescape(href))
        if kind == "external":
            return ('<a href="%s" target="_blank" '
                    'rel="noopener noreferrer">%s</a>'
                    % (_esc_attr(clean), label))
        if kind == "anchor":
            return '<a href="%s">%s</a>' % (_esc_attr(clean), label)
        if kind == "relative":
            # Workspace-relative: the console intercepts the
            # click and opens the file in the viewer. The href
            # stays "#" so a stray navigation goes nowhere.
            return ('<a href="#" data-fb-open="%s">%s</a>'
                    % (_esc_attr(clean), label))
        return label

    text = _LINK_RE.sub(link_sub, text)
    text = _BOLD_RE.sub(r"<strong>\2</strong>", text)
    text = _STRIKE_RE.sub(r"<del>\1</del>", text)
    text = _ITALIC_RE.sub(r"<em>\2</em>", text)
    for i, span in enumerate(spans):
        text = text.replace(_PLACEHOLDER % i, span)
    return text


def _render_inline(raw, image_url):
    return _inline(_esc(raw), image_url)


def _split_table_row(line):
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells = []
    current = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line) and line[i + 1] == "|":
            current += "|"
            i += 2
            continue
        if ch == "|":
            cells.append(current.strip())
            current = ""
        else:
            current += ch
        i += 1
    cells.append(current.strip())
    return cells


def _table_alignments(sep_line):
    aligns = []
    for cell in _split_table_row(sep_line):
        cell = cell.strip()
        if cell.startswith(":") and cell.endswith(":"):
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        elif cell.startswith(":"):
            aligns.append("left")
        else:
            aligns.append("")
    return aligns


def _render_list(items, image_url):
    """items: list of (indent, ordered, text). One nesting level."""
    if not items:
        return ""
    base_indent = min(it[0] for it in items)
    ordered = items[0][1]
    tag = "ol" if ordered else "ul"
    out = ["<%s>" % tag]
    i = 0
    while i < len(items):
        indent, _ord, text = items[i]
        if indent > base_indent:
            # Should not happen at loop head; fold into previous.
            out.append("<li>%s</li>" % _render_inline(text, image_url))
            i += 1
            continue
        children = []
        j = i + 1
        while j < len(items) and items[j][0] > base_indent:
            children.append(items[j])
            j += 1
        task = re.match(r"^\[([ xX])\]\s+(.*)$", text, re.S)
        if task:
            checked = " checked" if task.group(1).lower() == "x" else ""
            body = ('<input type="checkbox" disabled%s> %s'
                    % (checked,
                       _render_inline(task.group(2), image_url)))
        else:
            body = _render_inline(text, image_url)
        if children:
            body += _render_list(children, image_url)
        out.append("<li>%s</li>" % body)
        i = j
    out.append("</%s>" % tag)
    return "".join(out)


def render_markdown(text, image_url=None):
    """Render markdown ``text`` to sanitized HTML.

    ``image_url`` maps a workspace-relative image reference to
    a servable URL (or None to drop the image to its alt text).
    """
    if not isinstance(text, str):
        text = str(text or "")
    text = text.replace("\x00", "")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(2)
            lang = fence.group(3)
            body = []
            i += 1
            while i < n:
                close = _FENCE_RE.match(lines[i])
                if close and close.group(2)[0] == marker[0] \
                        and len(close.group(2)) >= len(marker):
                    i += 1
                    break
                body.append(lines[i])
                i += 1
            cls = (' class="language-%s"' % _esc_attr(lang)) if lang else ""
            out.append("<pre><code%s>%s</code></pre>"
                       % (cls, _esc("\n".join(body))))
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            out.append("<h%d>%s</h%d>" % (
                level,
                _render_inline(heading.group(2), image_url),
                level))
            i += 1
            continue
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue
        if _QUOTE_RE.match(line):
            quoted = []
            while i < n and _QUOTE_RE.match(lines[i]):
                quoted.append(_QUOTE_RE.match(lines[i]).group(1))
                i += 1
            inner = render_markdown("\n".join(quoted), image_url)
            out.append("<blockquote>%s</blockquote>" % inner)
            continue
        # Table: header line + separator line.
        if "|" in line and i + 1 < n \
                and _TABLE_SEP_RE.match(lines[i + 1]) \
                and "-" in lines[i + 1]:
            header = _split_table_row(line)
            aligns = _table_alignments(lines[i + 1])
            if len(aligns) >= 1 and len(header) == len(aligns):
                i += 2
                rows = []
                while i < n and lines[i].strip() and "|" in lines[i]:
                    rows.append(_split_table_row(lines[i]))
                    i += 1
                parts = ["<table><thead><tr>"]
                for idx, cell in enumerate(header):
                    align = aligns[idx] if idx < len(aligns) else ""
                    style = (' style="text-align:%s"' % align) \
                        if align else ""
                    parts.append("<th%s>%s</th>" % (
                        style, _render_inline(cell, image_url)))
                parts.append("</tr></thead><tbody>")
                for row in rows:
                    parts.append("<tr>")
                    for idx in range(len(header)):
                        cell = row[idx] if idx < len(row) else ""
                        align = aligns[idx] if idx < len(aligns) else ""
                        style = (' style="text-align:%s"' % align) \
                            if align else ""
                        parts.append("<td%s>%s</td>" % (
                            style, _render_inline(cell, image_url)))
                    parts.append("</tr>")
                parts.append("</tbody></table>")
                out.append("".join(parts))
                continue
        ul = _UL_RE.match(line)
        ol = _OL_RE.match(line)
        if ul or ol:
            items = []
            while i < n:
                m_ul = _UL_RE.match(lines[i])
                m_ol = _OL_RE.match(lines[i])
                if m_ul:
                    items.append((len(m_ul.group(1).expandtabs(4)),
                                  False, m_ul.group(3)))
                elif m_ol:
                    items.append((len(m_ol.group(1).expandtabs(4)),
                                  True, m_ol.group(3)))
                else:
                    break
                i += 1
            out.append(_render_list(items, image_url))
            continue
        # Paragraph (with setext heading check).
        para = [line]
        i += 1
        setext_level = 0
        while i < n and lines[i].strip():
            nxt = lines[i]
            if _SETEXT_RE.match(nxt) and len(para) == 1:
                setext_level = 1 if nxt.strip().startswith("=") else 2
                i += 1
                break
            if _FENCE_RE.match(nxt) or _HEADING_RE.match(nxt) \
                    or _QUOTE_RE.match(nxt) or _HR_RE.match(nxt) \
                    or _UL_RE.match(nxt) or _OL_RE.match(nxt):
                break
            para.append(nxt)
            i += 1
        joined = "\n".join(para)
        if setext_level:
            out.append("<h%d>%s</h%d>" % (
                setext_level,
                _render_inline(joined, image_url),
                setext_level))
        else:
            out.append("<p>%s</p>" % _render_inline(joined, image_url))
    return "\n".join(out)
