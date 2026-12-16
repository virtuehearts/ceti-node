#!/usr/bin/env python3
"""Deterministic OpenAI-compatible provider shim for UI capture.

Stands in for a local llama-server on HUB_CHAT_PORT when the
box's single model slot is busy. It is a *scripted* provider in
the A.1 demo-mission sense: it executes a fixed, honest script
through the real tool path (write_file / run_tests via the
console's executor, verifier, and receipts), answers job chat
by citing the evidence tags present in the prompt, and returns
clarification questions as JSON. Nothing is faked at the UI
layer: every file, test run, receipt, and citation in the
screenshots comes from the real runtime acting on this shim's
tool calls.

Usage: scripted_provider_shim.py [port]   (default 11470)
"""
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Optional per-completion delay so capture runs can observe a
# mission mid-flight (queue positions, interrupt). Default 0.
DELAY_S = float(os.environ.get("SHIM_DELAY_S") or 0)

FIZZBUZZ = '''"""FizzBuzz for 1..30."""


def fizzbuzz(n):
    if n % 15 == 0:
        return "FizzBuzz"
    if n % 3 == 0:
        return "Fizz"
    if n % 5 == 0:
        return "Buzz"
    return str(n)


def main():
    for n in range(1, 31):
        print(fizzbuzz(n))


if __name__ == "__main__":
    main()
'''

TEST_FIZZBUZZ = '''import unittest

from fizzbuzz import fizzbuzz


class FizzBuzzTest(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(fizzbuzz(1), "1")
        self.assertEqual(fizzbuzz(2), "2")

    def test_fizz(self):
        self.assertEqual(fizzbuzz(3), "Fizz")
        self.assertEqual(fizzbuzz(6), "Fizz")

    def test_buzz(self):
        self.assertEqual(fizzbuzz(5), "Buzz")
        self.assertEqual(fizzbuzz(10), "Buzz")

    def test_fizzbuzz(self):
        self.assertEqual(fizzbuzz(15), "FizzBuzz")
        self.assertEqual(fizzbuzz(30), "FizzBuzz")


if __name__ == "__main__":
    unittest.main()
'''

NOTES = """# fizzbuzz.py notes

`fizzbuzz.py` prints FizzBuzz for 1..30: multiples of 3 print
Fizz, multiples of 5 print Buzz, multiples of 15 print
FizzBuzz, everything else prints the number.

Run the tests with: python3 -m unittest test_fizzbuzz.py
"""


def _tool_call(name, args, cid):
    return {"id": cid, "type": "function",
            "function": {"name": name,
                         "arguments": json.dumps(args)}}


def _completion(message):
    return {
        "id": "shim-1", "object": "chat.completion",
        "model": "scripted-shim",
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls"
                     if message.get("tool_calls") else "stop"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 40,
                  "total_tokens": 160},
    }


def _text_of(messages):
    return "\n".join(str(m.get("content") or "")
                     for m in messages)


def _chat_answer(messages):
    text = _text_of(messages)
    tags = re.findall(r"\[(E\d+)\] \((\w+) ([^)]*)\)", text)
    by_kind = {}
    for tag, kind, ref in tags:
        by_kind.setdefault(kind, tag)
    cites = []
    for kind in ("job", "task", "verification", "event"):
        if kind in by_kind:
            cites.append(by_kind[kind])
    if not cites:
        return "The job state doesn't answer that."
    status = re.search(r"\bstatus=(\w+)", text)
    parts = ["The job is %s [%s]." % (
        status.group(1) if status else "in progress", cites[0])]
    if "task" in by_kind:
        parts.append("The recorded task state is in [%s]."
                     % by_kind["task"])
    if "verification" in by_kind:
        parts.append("The latest verification record is [%s]."
                     % by_kind["verification"])
    elif "event" in by_kind:
        parts.append("Recent recorded events are in [%s]."
                     % by_kind["event"])
    return " ".join(parts)


def _task_step(messages):
    text = _text_of(messages)
    done = sum(1 for m in messages if m.get("role") == "tool")
    tests_first = "tests first" in text.lower()
    if "notes.md" in text and "fizzbuzz.py that prints" not in text:
        script = [
            _tool_call("write_file",
                       {"path": "notes.md", "content": NOTES}, "n1"),
        ]
        finish = "Wrote notes.md."
    else:
        write_fb = _tool_call(
            "write_file",
            {"path": "fizzbuzz.py", "content": FIZZBUZZ}, "f1")
        write_test = _tool_call(
            "write_file",
            {"path": "test_fizzbuzz.py", "content": TEST_FIZZBUZZ},
            "f2")
        run = _tool_call("run_tests",
                         {"path": "test_fizzbuzz.py"}, "f3")
        script = [write_test, write_fb, run] if tests_first \
            else [write_fb, write_test, run]
        finish = ("Wrote fizzbuzz.py and test_fizzbuzz.py and "
                  "ran the tests.")
    if done < len(script):
        return {"role": "assistant", "content": None,
                "tool_calls": [script[done]]}
    return {"role": "assistant", "content": finish}


def respond(payload):
    if DELAY_S:
        time.sleep(DELAY_S)
    messages = payload.get("messages") or []
    text = _text_of(messages)
    system = " ".join(str(m.get("content") or "")
                      for m in messages if m.get("role") == "system")
    if "clarifying questions" in text.lower() or \
            "clarification" in system.lower():
        return _completion({"role": "assistant", "content":
                            json.dumps({"questions": [
                                "Which files or area should this "
                                "focus on?",
                                "What does done look like — a "
                                "passing test, a file, or a "
                                "behavior change?",
                                "Any constraints or things not "
                                "to touch?"]})})
    if "[E1]" in text and "cite" in system.lower():
        return _completion({"role": "assistant",
                            "content": _chat_answer(messages)})
    if payload.get("tools"):
        return _completion(_task_step(messages))
    # Planning and anything else: non-JSON -> deterministic
    # fallback plan in the runtime.
    return _completion({"role": "assistant", "content": "no plan"})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._send({"object": "list", "data": [
                {"id": "scripted-shim", "object": "model"}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}
        if not self.path.startswith("/v1/chat/completions"):
            self._send({"error": "not found"}, 404)
            return
        result = respond(payload)
        if payload.get("stream"):
            self._send_sse(result)
        else:
            self._send(result)

    def _send_sse(self, result):
        message = result["choices"][0]["message"]
        delta = {"role": "assistant",
                 "content": message.get("content")}
        if message.get("tool_calls"):
            delta["tool_calls"] = [
                {"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"],
                              "arguments":
                              c["function"]["arguments"]}}
                for i, c in enumerate(message["tool_calls"])]
        chunks = [
            {"id": "shim-1", "object": "chat.completion.chunk",
             "model": "scripted-shim",
             "choices": [{"index": 0, "delta": delta,
                          "finish_reason": None}]},
            {"id": "shim-1", "object": "chat.completion.chunk",
             "model": "scripted-shim",
             "choices": [{"index": 0, "delta": {},
                          "finish_reason":
                          result["choices"][0]["finish_reason"]}],
             "usage": result["usage"]},
        ]
        body = "".join("data: %s\n\n" % json.dumps(c)
                       for c in chunks) + "data: [DONE]\n\n"
        encoded = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 11470
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
