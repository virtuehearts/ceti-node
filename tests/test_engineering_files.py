"""Workspace file browser: bridge file operations, confinement,
view kinds, and markdown sanitization. Providers/processes
mocked; no network, no spend.
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from hub.console_bridge import ConsoleBridge, Profile  # noqa: E402
from hub.engineering.markdown_render import render_markdown  # noqa: E402

_REAL_POPEN = subprocess.Popen


class _FakeProc:
    def __init__(self, pid=424242, rc=None):
        self.pid = pid
        self._rc = rc

    def poll(self):
        return self._rc

    def terminate(self):
        if self._rc is None:
            self._rc = -15

    def kill(self):
        if self._rc is None:
            self._rc = -9

    def wait(self, timeout=None):
        return self._rc


def _fake_popen_factory(procs, rc=None):
    def factory(*args, **kwargs):
        argv = list(args[0]) if args else []
        if len(argv) >= 2 and argv[-2] in ("worker", "resume"):
            proc = _FakeProc(pid=424242 + len(procs), rc=rc)
            procs.append(proc)
            return proc
        return _REAL_POPEN(*args, **kwargs)
    return factory


class MarkdownRenderTests(unittest.TestCase):
    def test_blocks_and_inline(self):
        html = render_markdown(
            "# Title\n\nSome **bold** and *italic* and `code`.\n\n"
            "- one\n- two\n\n> quoted\n\n---\n")
        self.assertIn("<h1>Title</h1>", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<em>italic</em>", html)
        self.assertIn("<code>code</code>", html)
        self.assertIn("<li>one</li>", html)
        self.assertIn("<blockquote><p>quoted</p></blockquote>", html)
        self.assertIn("<hr>", html)

    def test_table_and_fence(self):
        html = render_markdown(
            "| Name | Count |\n|:-----|------:|\n| a | 3 |\n\n"
            "```python\nif a < b:\n    pass\n```\n")
        self.assertIn("<table>", html)
        self.assertIn('style="text-align:left"', html)
        self.assertIn('style="text-align:right"', html)
        self.assertIn("<td style=\"text-align:right\">3</td>", html)
        self.assertIn('class="language-python"', html)
        self.assertIn("a &lt; b", html)

    def test_script_and_raw_html_are_inert(self):
        html = render_markdown(
            "before\n\n<script>alert(1)</script>\n\n"
            "<img src=x onerror=alert(2)>\n\n"
            "<a href=\"javascript:alert(3)\">x</a>\n")
        self.assertNotIn("<script", html)
        self.assertNotIn("<img src=x onerror", html)
        self.assertNotIn('<a href="javascript:', html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", html)
        self.assertIn(
            '&lt;a href="javascript:alert(3)"&gt;x&lt;/a&gt;', html)

    def test_dangerous_link_schemes_degrade_to_text(self):
        html = render_markdown(
            "[click](javascript:alert(1)) and "
            "[ok](https://example.test/x) and "
            "[local](docs/guide.md)")
        self.assertNotIn("javascript:", html)
        self.assertIn("click", html)
        self.assertIn('href="https://example.test/x"', html)
        self.assertIn('rel="noopener noreferrer"', html)
        self.assertIn('data-fb-open="docs/guide.md"', html)

    def test_image_alt_cannot_break_attribute(self):
        html = render_markdown(
            '![x" onerror="alert(1)](pic.png)',
            image_url=lambda src: "/raw?path=" + src)
        self.assertIn('src="/raw?path=pic.png"', html)
        self.assertNotIn('" onerror="', html)
        self.assertIn("&quot;", html)

    def test_relative_image_resolution(self):
        html = render_markdown(
            "![diagram](img/d.png)",
            image_url=lambda src: "/files/raw?path=" + src)
        self.assertIn('src="/files/raw?path=img/d.png"', html)
        dropped = render_markdown("![diagram](img/d.png)",
                                  image_url=lambda src: None)
        self.assertNotIn("<img", dropped)
        self.assertIn("diagram", dropped)

    def test_task_list_and_setext(self):
        html = render_markdown(
            "Heading\n=======\n\n- [x] done\n- [ ] todo\n")
        self.assertIn("<h1>Heading</h1>", html)
        self.assertIn('type="checkbox" disabled checked', html)
        self.assertIn('type="checkbox" disabled>', html)


class FileBrowserBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "jobs"
        self.bridge = ConsoleBridge(
            self.root,
            {"local": Profile("http://localhost:8080/v1", "mock")},
            self.tmp.name)
        patcher = patch("hub.console_bridge.subprocess.Popen")
        self.popen = patcher.start()
        self.addCleanup(patcher.stop)
        self.popen.side_effect = _fake_popen_factory([])
        self.job = self.bridge.start("files", "local", clarify=False)
        self.jid = self.job["id"]
        self.ws = self.bridge._workspace_dir(self.jid)
        self.ws.mkdir(parents=True, exist_ok=True)

    def _write(self, rel, data):
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")
        return path

    def _events(self):
        status = self.bridge.status(self.jid)
        return [e.get("kind") for e in status.get("events") or []]

    # ---- listing -------------------------------------------------

    def test_listing_dirs_first_with_metadata(self):
        self._write("b.txt", "bb")
        self._write("a.txt", "a")
        self._write("sub/c.txt", "ccc")
        listing = self.bridge.list_workspace_dir(self.jid)
        self.assertEqual(listing["path"], "")
        self.assertIsNone(listing["parent"])
        names = [e["name"] for e in listing["entries"]]
        kinds = {e["name"]: e["kind"] for e in listing["entries"]}
        self.assertEqual(kinds["sub"], "dir")
        self.assertEqual(kinds["a.txt"], "file")
        # Directories sort before files; files alphabetical.
        self.assertLess(names.index("sub"), names.index("a.txt"))
        self.assertLess(names.index("a.txt"), names.index("b.txt"))
        sizes = {e["name"]: e["size"] for e in listing["entries"]}
        self.assertEqual(sizes["b.txt"], 2)
        sub = self.bridge.list_workspace_dir(self.jid, "sub")
        self.assertEqual(sub["path"], "sub")
        self.assertEqual(sub["parent"], "")
        self.assertEqual(sub["entries"][0]["path"], "sub/c.txt")

    def test_listing_rejects_files_and_escapes(self):
        self._write("a.txt", "a")
        with self.assertRaises(ValueError):
            self.bridge.list_workspace_dir(self.jid, "a.txt")
        with self.assertRaises(ValueError):
            self.bridge.list_workspace_dir(self.jid, "../")
        with self.assertRaises(FileNotFoundError):
            self.bridge.list_workspace_dir(self.jid, "missing")

    # ---- view kinds ----------------------------------------------

    def test_view_kinds_and_truncation(self):
        self._write("code.py", "print('hi')\n")
        view = self.bridge.workspace_file(self.jid, "code.py")
        self.assertEqual(view["kind"], "text")
        self.assertEqual(view["content"], "print('hi')\n")
        self.assertTrue(view["editable"])
        self._write("page.html", "<h1>hi</h1>\n")
        view = self.bridge.workspace_file(self.jid, "page.html")
        self.assertEqual(view["kind"], "html")
        self.assertEqual(view["content_type"], "text/html")
        self._write("blob.bin", b"\x00\x01\x02\x03")
        view = self.bridge.workspace_file(self.jid, "blob.bin")
        self.assertEqual(view["kind"], "binary")
        self.assertIsNone(view["content"])
        self.assertFalse(view["editable"])
        self._write("pic.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        view = self.bridge.workspace_file(self.jid, "pic.png")
        self.assertEqual(view["kind"], "image")
        self.assertEqual(view["content_type"], "image/png")
        self.assertIsNone(view["content"])
        self._write("big.txt", "x" * 300000)
        view = self.bridge.workspace_file(self.jid, "big.txt")
        self.assertTrue(view["truncated"])
        self.assertEqual(len(view["content"]), 262144)
        self.assertFalse(view["editable"])

    def test_markdown_view_renders_sanitized(self):
        self._write("notes.md",
                    "# Notes\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n"
                    "<script>alert(1)</script>\n")
        view = self.bridge.workspace_file(self.jid, "notes.md")
        self.assertEqual(view["kind"], "markdown")
        self.assertIn("<h1>Notes</h1>", view["markdown_html"])
        self.assertIn("<table>", view["markdown_html"])
        self.assertNotIn("<script", view["markdown_html"])
        self.assertIn("&lt;script&gt;", view["markdown_html"])

    def test_markdown_relative_image_rewritten_confined(self):
        self._write("docs/guide.md", "![d](img/d.png) ![e](../x.png)\n")
        self._write("docs/img/d.png", b"\x89PNG")
        view = self.bridge.workspace_file(self.jid, "docs/guide.md")
        self.assertIn("files/raw?path=docs%2Fimg%2Fd.png",
                      view["markdown_html"])
        # ../x.png does not exist inside the workspace: dropped.
        self.assertEqual(view["markdown_html"].count("<img"), 1)

    # ---- confinement ---------------------------------------------

    def test_read_confinement_and_symlinks(self):
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        self._write("ok.txt", "ok")
        with self.assertRaises(ValueError):
            self.bridge.workspace_file(self.jid, "../outside.txt")
        with self.assertRaises(ValueError):
            self.bridge.workspace_file(self.jid, str(outside))
        link = self.ws / "link.txt"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.bridge.workspace_file(self.jid, "link.txt")
        linkdir = self.ws / "linkdir"
        linkdir.symlink_to(Path(self.tmp.name), target_is_directory=True)
        with self.assertRaises(ValueError):
            self.bridge.workspace_file(self.jid, "linkdir/outside.txt")
        with self.assertRaises(ValueError):
            self.bridge.list_workspace_dir(self.jid, "linkdir")

    # ---- rename ----------------------------------------------------

    def test_rename_move_and_clobber(self):
        self._write("a.txt", "a")
        self._write("sub/keep.txt", "k")
        out = self.bridge.rename_workspace_entry(
            self.jid, "a.txt", "sub/moved.txt")
        self.assertEqual(out["path"], "sub/moved.txt")
        self.assertFalse((self.ws / "a.txt").exists())
        self.assertEqual((self.ws / "sub/moved.txt").read_text(), "a")
        self.assertIn("operator_file_rename", self._events())
        with self.assertRaises(RuntimeError):
            self.bridge.rename_workspace_entry(
                self.jid, "sub/moved.txt", "sub/keep.txt")
        with self.assertRaises(FileNotFoundError):
            self.bridge.rename_workspace_entry(
                self.jid, "ghost.txt", "x.txt")
        with self.assertRaises(ValueError):
            self.bridge.rename_workspace_entry(
                self.jid, "sub/moved.txt", "../escape.txt")
        with self.assertRaises(ValueError):
            self.bridge.rename_workspace_entry(self.jid, "", "x")

    def test_rename_symlink_moves_link_not_target(self):
        target = self._write("real.txt", "real")
        (self.ws / "link.txt").symlink_to(target)
        self.bridge.rename_workspace_entry(
            self.jid, "link.txt", "moved-link.txt")
        self.assertTrue((self.ws / "moved-link.txt").is_symlink())
        self.assertEqual(target.read_text(), "real")

    # ---- delete ----------------------------------------------------

    def test_delete_file_dir_and_symlink(self):
        doomed = self._write("gone.txt", "bye")
        out = self.bridge.delete_workspace_entry(self.jid, "gone.txt")
        self.assertEqual(out["kind"], "file")
        self.assertFalse(doomed.exists())
        self.assertIn("operator_file_delete", self._events())
        self._write("tree/a.txt", "a")
        self._write("tree/deep/b.txt", "bb")
        out = self.bridge.delete_workspace_entry(self.jid, "tree")
        self.assertEqual(out["kind"], "dir")
        self.assertEqual(out["files"], 2)
        self.assertEqual(out["bytes"], 3)
        self.assertFalse((self.ws / "tree").exists())
        target = self._write("keep.txt", "keep")
        (self.ws / "link.txt").symlink_to(target)
        self.bridge.delete_workspace_entry(self.jid, "link.txt")
        self.assertFalse((self.ws / "link.txt").exists())
        self.assertEqual(target.read_text(), "keep")
        with self.assertRaises(FileNotFoundError):
            self.bridge.delete_workspace_entry(self.jid, "gone.txt")
        with self.assertRaises(ValueError):
            self.bridge.delete_workspace_entry(self.jid, "")

    def test_delete_event_carries_hash(self):
        self._write("gone.txt", "bye")
        self.bridge.delete_workspace_entry(self.jid, "gone.txt")
        page = self.bridge.events(self.jid, after_seq=0, limit=500)
        events = [e for e in page["events"]
                  if e.get("kind") == "operator_file_delete"]
        self.assertTrue(events)
        data = events[-1].get("data") or {}
        self.assertEqual(
            data.get("sha256"),
            hashlib.sha256(b"bye").hexdigest())

    # ---- create ----------------------------------------------------

    def test_create_file_and_dir(self):
        out = self.bridge.create_workspace_entry(
            self.jid, "newdir", "dir")
        self.assertEqual(out["kind"], "dir")
        self.assertTrue((self.ws / "newdir").is_dir())
        out = self.bridge.create_workspace_entry(
            self.jid, "newdir/note.txt", "file", "hello\n")
        self.assertEqual(out["size"], 6)
        self.assertIn("operator_file_create", self._events())
        with self.assertRaises(RuntimeError):
            self.bridge.create_workspace_entry(
                self.jid, "newdir/note.txt", "file")
        with self.assertRaises(ValueError):
            self.bridge.create_workspace_entry(
                self.jid, "../escape.txt", "file")
        with self.assertRaises(ValueError):
            self.bridge.create_workspace_entry(
                self.jid, "x.txt", "file", "x" * 262145)
        with self.assertRaises(ValueError):
            self.bridge.create_workspace_entry(
                self.jid, "x.txt", "socket")

    # ---- upload ----------------------------------------------------

    def test_upload_roundtrip_and_overwrite_gate(self):
        out = self.bridge.upload_workspace_file(
            self.jid, "", "up.bin", b"\x01\x02\x03")
        self.assertEqual(out["size"], 3)
        self.assertEqual((self.ws / "up.bin").read_bytes(),
                         b"\x01\x02\x03")
        self.assertIn("operator_file_upload", self._events())
        with self.assertRaises(RuntimeError):
            self.bridge.upload_workspace_file(
                self.jid, "", "up.bin", b"new")
        out = self.bridge.upload_workspace_file(
            self.jid, "", "up.bin", b"new!", overwrite=True)
        self.assertEqual(out["size"], 4)
        self._write("sub/keep.txt", "k")
        out = self.bridge.upload_workspace_file(
            self.jid, "sub", "into.txt", b"in")
        self.assertEqual(out["path"], "sub/into.txt")

    def test_upload_rejections(self):
        with self.assertRaises(ValueError):
            self.bridge.upload_workspace_file(
                self.jid, "", "../evil.txt", b"x")
        with self.assertRaises(ValueError):
            self.bridge.upload_workspace_file(
                self.jid, "", "a/b.txt", b"x")
        with self.assertRaises(ValueError):
            self.bridge.upload_workspace_file(
                self.jid, "", "big.bin",
                b"x" * (8 * 1024 * 1024 + 1))
        with self.assertRaises(FileNotFoundError):
            self.bridge.upload_workspace_file(
                self.jid, "missing-dir", "x.txt", b"x")
        target = self._write("real.txt", "real")
        (self.ws / "link.txt").symlink_to(target)
        with self.assertRaises(ValueError):
            self.bridge.upload_workspace_file(
                self.jid, "", "link.txt", b"pwn", overwrite=True)
        self.assertEqual(target.read_text(), "real")

    # ---- raw serving -------------------------------------------------

    def test_raw_kinds_and_content_types(self):
        self._write("pic.png", b"\x89PNG\r\n\x1a\n")
        path, ctype, size, kind = self.bridge.workspace_file_raw(
            self.jid, "pic.png")
        self.assertEqual((ctype, kind), ("image/png", "image"))
        self._write("page.html", "<p>x</p>")
        _p, ctype, _s, kind = self.bridge.workspace_file_raw(
            self.jid, "page.html")
        self.assertEqual((ctype, kind), ("text/html", "html"))
        self._write("doc.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>")
        _p, ctype, _s, _k = self.bridge.workspace_file_raw(
            self.jid, "doc.svg")
        self.assertEqual(ctype, "image/svg+xml")
        with self.assertRaises(FileNotFoundError):
            self.bridge.workspace_file_raw(self.jid, "ghost.png")
        with self.assertRaises(ValueError):
            self.bridge.workspace_file_raw(self.jid, "../outside.txt")


if __name__ == "__main__":
    unittest.main()
