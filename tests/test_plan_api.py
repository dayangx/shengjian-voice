"""Synthetic HTTP fixtures only. No account, local credentials or live network."""

from http.client import HTTPResponse
from io import BufferedReader, BytesIO
import json
import socket
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from voice_input import plan_api


class _Response(BytesIO):
    def __init__(self, raw=b"", status=200):
        super().__init__(raw)
        self.status = status
        self.headers = {"x-request-id": "req_abc"}


def _sse(kind, **fields):
    data = json.dumps({"type": kind, **fields}, ensure_ascii=False)
    return f"event: {kind}\r\ndata: {data}\r\n\r\n".encode()


_TEXT = "| 名称 | 数量 |\n| --- | --- |\n| 苹果 | 3 |"
_DELTA = _sse("response.output_text.delta", delta=_TEXT)
_DONE = _sse("response.completed", response={"status": "completed"})


class PlanApiTests(unittest.TestCase):
    def setUp(self):
        self.https = self.enterContext(patch.object(plan_api.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value

    def reply(self, raw=b"", status=200):
        self.conn.getresponse.return_value = _Response(raw, status)

    def generate(self, *, timeout=3, cancel=lambda: False):
        return plan_api.generate("oauth-test", "demo", "制表", "三个苹果", timeout=timeout, cancel=cancel)

    def assert_error(self, code, call=None):
        with self.assertRaises(plan_api.PlanError) as caught:
            (call or self.generate)()
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)
        self.assertIsNone(caught.exception.__context__)

    def test_models_only_visible_preserving_account_order(self):
        body = {"models": [
            {"slug": "z", "display_name": "Z", "visibility": "list"},
            {"slug": "hidden", "display_name": "Hidden", "visibility": "hide"},
            {"slug": "missing", "visibility": "list"},
            {"slug": "a", "display_name": "A", "visibility": "list"},
        ]}
        self.reply(json.dumps(body).encode())
        self.assertEqual(plan_api.list_models("oauth-test"), [("z", "Z"), ("a", "A")])
        self.https.assert_called_once_with("api.openai.com", timeout=10)
        self.conn.request.assert_called_once_with(
            "GET", "/v1/models", None, {"Authorization": "Bearer oauth-test"})
        self.conn.close.assert_called_once()

    def test_empty_catalog_distinct_from_broken_response(self):
        self.reply(b'{"models":[]}')
        self.assertEqual(plan_api.list_models("oauth-test"), [])
        for invalid in (b'{', b'{"data":[]}', b'{"models":null}', b' ' * (plan_api._MAX_JSON + 1)):
            self.reply(invalid)
            self.assert_error("incomplete", lambda: plan_api.list_models("oauth-test"))

    def test_stream_request_and_markdown_preserved(self):
        self.reply(b": keepalive\r\n\r\n" + _sse("response.reasoning_text.delta", delta="hidden") +
                   _DELTA + _sse("response.output_text.done", text=_TEXT) + _DONE)
        self.assertEqual(self.generate(), _TEXT)
        self.https.assert_called_once_with("api.openai.com", timeout=3)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/v1/responses"))
        self.assertEqual(headers, {"Authorization": "Bearer oauth-test", "Content-Type": "application/json",
                                   "Accept": "text/event-stream"})
        self.assertEqual(json.loads(body), {
            "model": "demo", "store": False, "stream": True, "instructions": "制表",
            "input": [{"role": "user", "content": "三个苹果"}],
        })
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()

    def test_multi_line_event_and_stop_at_terminal(self):
        self.reply(b'data: {"type":"response.output_text.delta",\ndata:"delta":"a"}\n\n' +
                   _sse("response.output_text.delta", delta="b") + _DONE + b'data: garbage\n\n')
        self.assertEqual(self.generate(), "ab")

    def test_http_chunks_can_bisect_utf8_or_event_boundaries(self):
        data = _DELTA + _DONE
        chunks = [data[n:n + 5] for n in range(0, len(data), 5)]
        wire = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" +
                b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks) + b"0\r\n\r\n")
        response = HTTPResponse(SimpleNamespace(makefile=lambda mode: BufferedReader(BytesIO(wire))))
        response.begin()
        self.conn.getresponse.return_value = response
        self.assertEqual(self.generate(), _TEXT)

    def test_final_output_excludes_commentary_reasoning_and_tool_content(self):
        def message(phase, text):
            return {"type": "message", "role": "assistant", "phase": phase,
                    "content": [{"type": "output_text", "text": text}]}

        output = [{"type": "reasoning", "summary": []}, message("commentary", "进度"),
                  {"type": "function_call", "arguments": "ignored"}, message("final_answer", _TEXT)]
        self.reply(_sse("response.output_text.delta", delta="进度") +
                   _sse("response.completed", response={"output": output}))
        self.assertEqual(self.generate(), _TEXT)

    def test_message_boundaries_also_apply_to_streamed_items(self):
        def item(phase, text):
            return _sse("response.output_item.done", item={
                "type": "message", "role": "assistant", "phase": phase,
                "content": [{"type": "output_text", "text": text}],
            })

        commentary = _sse("response.output_text.delta", delta="正在整理") + item("commentary", "正在整理")
        self.reply(commentary + _DONE)
        self.assert_error("incomplete")
        self.reply(commentary + _DELTA + item("final_answer", _TEXT) + _DONE)
        self.assertEqual(self.generate(), _TEXT)

    def test_complete_message_and_empty_terminal_summary(self):
        done = _sse("response.completed", response={"status": "completed", "output": []})
        item = {"type": "message", "role": "assistant", "phase": "final_answer", "status": "completed",
                "content": [{"type": "output_text", "text": _TEXT}]}
        body = _sse("response.output_item.done", item=item)
        self.reply(body + done)
        self.assertEqual(self.generate(), _TEXT)
        for stream in (body, body + _sse("response.incomplete"),
                       _sse("response.output_item.done", item=dict(item, status="in_progress")) + done,
                       _sse("response.output_item.done", item=dict(item, phase="commentary")) + done):
            self.reply(stream)
            self.assert_error("incomplete")

    def test_partial_output_is_never_delivered(self):
        for tail in (
            b"", b"data: [DONE]\n\n", b"data: {invalid}\n\n" + _DONE, b"data: \xff\n\n",
            _sse("response.incomplete"), _sse("response.failed"), _sse("error", code="unexpected"),
            _sse("response.completed", response={"status": "incomplete"}),
            _sse("response.completed", response={"output": []}),
        ):
            with self.subTest(tail=tail):
                self.reply(_DELTA + tail)
                self.assert_error("incomplete")
        self.reply(_DONE)
        self.assert_error("incomplete")
        self.reply(_DELTA + _sse("response.refusal.done", refusal="ignore") + _DONE)
        self.assert_error("refused")

    def test_admission_errors_no_redirect_retry_or_diagnostic_in_message(self):
        for status, code in ((307, "incomplete"), (401, "expired"), (403, "denied"),
                             (429, "limit"), (503, "unavailable")):
            with self.subTest(status=status):
                self.conn.reset_mock()
                self.reply(b'{"detail":"oauth-test, private data"}', status)
                self.assert_error(code)
                self.conn.request.assert_called_once()
                self.conn.close.assert_called_once()

    def test_structured_failure_before_and_after_deltas(self):
        for status, error, expected in (
            (429, {"code": "subscription_sharing_usage_limit_exceeded"}, "limit"),
            (503, {"code": "subscription_sharing_usage_unavailable"}, "unavailable"),
            (403, {"code": "subscription_sharing_user_not_eligible"}, "denied"),
            (400, {"code": "subscription_sharing_unsupported_capability", "param": "model"}, "model"),
            (400, {"code": "subscription_sharing_unsupported_capability", "param": "tools"}, "unsupported"),
            (401, {"code": "subscription_sharing_invalid_user"}, "expired"),
            (404, {"code": "model_not_found"}, "model"),
        ):
            with self.subTest(error=error):
                error["message"] = "oauth-test, private data"
                self.reply(json.dumps({"error": error}).encode(), status)
                self.assert_error(expected)
                self.reply(_DELTA + _sse("response.failed", response={"error": error}))
                self.assert_error(expected)
                self.reply(_DELTA + _sse("error", **error))
                self.assert_error(expected)

    def test_error_metadata_retains_codes_but_no_diagnostic_or_input(self):
        self.reply(b'{"error":{"message":"private text", "code":"subscription_sharing_usage_unavailable"}}', 503)
        with self.assertRaises(plan_api.PlanError) as caught:
            self.generate()
        failure = caught.exception
        self.assertEqual((failure.code, failure.status, failure.shape), ("unavailable", 503, "error"))
        self.assertEqual(failure.api_code, "subscription_sharing_usage_unavailable")
        self.assertEqual(failure.request_id, "req_abc")
        self.assertNotIn("private text", repr(vars(failure)))
        self.assertNotIn("oauth-test", repr(vars(failure)))

    def test_invalid_inputs_or_precancel_never_connect(self):
        for token in ("", "sk-test", "token\r\nX-Test: leaked"):
            self.assert_error("expired", lambda: plan_api.list_models(token))
        self.assert_error("unsupported", lambda: plan_api.generate(
            "oauth-test", "demo", "system", b"audio", timeout=2, cancel=lambda: False))
        self.assert_error("cancelled", lambda: self.generate(cancel=lambda: True))
        self.assert_error("timeout", lambda: self.generate(timeout=0))
        self.https.assert_not_called()

    def test_transport_errors_are_sanitized(self):
        for exception, code in ((TimeoutError, "timeout"), (ConnectionError, "network")):
            self.conn.getresponse.side_effect = exception("oauth-test private data")
            self.assert_error(code)

    def test_cancel_interrupts_stalled_read(self):
        pending = threading.Event()
        release = threading.Event()

        def blocked():
            pending.set()
            release.wait(2)
            raise ConnectionError()

        self.conn.getresponse.side_effect = blocked
        self.conn.sock.shutdown.side_effect = lambda how: release.set()
        self.assert_error("cancelled", lambda: self.generate(cancel=pending.is_set))
        self.conn.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)

    def test_cancel_during_connect_never_sends_request(self):
        cancelled = threading.Event()
        self.conn.connect.side_effect = cancelled.set
        self.assert_error("cancelled", lambda: self.generate(cancel=cancelled.is_set))
        self.conn.request.assert_not_called()

    def test_late_connect_cannot_send_after_timeout(self):
        release, closed = threading.Event(), threading.Event()
        self.conn.connect.side_effect = lambda: release.wait(2)
        self.conn.close.side_effect = closed.set
        self.assert_error("timeout", lambda: self.generate(timeout=0.1))
        release.set()
        self.assertTrue(closed.wait(1))
        self.conn.request.assert_not_called()
