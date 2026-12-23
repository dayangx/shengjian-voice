"""One-shot HTTPS requests using the selected ChatGPT plan's OAuth grant."""

from collections.abc import Callable, Iterator
from contextlib import closing, suppress
import http.client
import json
import math
import re
import socket
import threading
import time
from typing import TypeVar


_HOST = "api.openai.com"
_MAX_JSON = 2 * 1024 * 1024
_MAX_STREAM = 8 * 1024 * 1024
_T = TypeVar("_T")


class PlanError(Exception):
    """Only a local code goes into the exception message, never server text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
        self.status = None
        self.request_id = ""
        self.api_code = ""
        self.shape = ""


def _classify(status: int, fields: dict) -> str:
    code = fields.get("code")
    if code in ("subscription_sharing_usage_limit_exceeded", "rate_limit_exceeded"):
        return "limit"
    if code in ("subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
                "server_error", "service_unavailable"):
        return "unavailable"
    if code in ("subscription_sharing_invalid_user", "token_expired", "invalid_token"):
        return "expired"
    if code in ("subscription_sharing_user_not_eligible", "chatpass_v2_scope_not_authorized",
                "chatpass_v2_invalid_authorization_context"):
        return "denied"
    if code in ("model_not_found", "invalid_model") or fields.get("param") == "model":
        return "model"
    if code in ("subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported"):
        return "unsupported"
    if status >= 500:
        return "unavailable"
    return {400: "unsupported", 401: "expired", 403: "denied", 408: "timeout",
            429: "limit"}.get(status, "incomplete")


def _failure(status: int, error: object, shape: str) -> PlanError:
    fields = error if isinstance(error, dict) else {}
    failure = PlanError(_classify(status, fields))
    failure.status = status
    failure.shape = shape
    code = fields.get("code")
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,96}", code):
        failure.api_code = code
    return failure


def _check_status(response: http.client.HTTPResponse) -> None:
    if response.status == 200:
        return
    # Direct admission can return plain text, HTML or {"detail": ...}.
    body = {}
    if response.status >= 400:
        with suppress(ValueError, RecursionError):
            parsed = json.loads(response.read(65536))
            if isinstance(parsed, dict):
                body = parsed
    shape = "error" if "error" in body else "detail" if "detail" in body else "other"
    raise _failure(response.status, body.get("error"), shape)


def _read_response(response: http.client.HTTPResponse, parse: Callable[[http.client.HTTPResponse], _T]) -> _T:
    try:
        _check_status(response)
        return parse(response)
    except PlanError as exc:
        exc.status = response.status
        request_id = getattr(response, "headers", {}).get("x-request-id")
        if isinstance(request_id, str) and re.fullmatch(r"req_[a-zA-Z0-9_-]{1,128}", request_id):
            exc.request_id = request_id
        raise


def _request(access_token: str, path: str, body: bytes | None, parse: Callable[[http.client.HTTPResponse], _T],
             timeout: float, cancel: Callable[[], bool]) -> _T:
    if cancel():
        raise PlanError("cancelled")
    if not math.isfinite(timeout) or not 0 < timeout <= threading.TIMEOUT_MAX:
        raise PlanError("timeout")
    if (not isinstance(access_token, str) or not re.fullmatch(r"[!-~]+", access_token)
            or access_token.startswith("sk-")):
        raise PlanError("expired")

    # Keep a total deadline even during DNS, TLS and stalls between SSE events.
    deadline = time.monotonic() + timeout
    stopped = threading.Event()
    finished = threading.Event()
    transport = None
    result = None
    failure = None

    def run() -> None:
        nonlocal transport, result, failure
        try:
            # A direct connection never follows redirects or consults proxy/auth settings.
            with closing(http.client.HTTPSConnection(_HOST, timeout=timeout)) as conn:
                conn.set_debuglevel(0)
                conn.connect()
                transport = conn.sock
                if stopped.is_set() or cancel():
                    raise PlanError("cancelled")
                if time.monotonic() >= deadline:
                    raise PlanError("timeout")
                headers = {"Authorization": "Bearer " + access_token}
                if body is not None:
                    headers.update({"Content-Type": "application/json", "Accept": "text/event-stream"})
                conn.request("GET" if body is None else "POST", path, body, headers)
                with conn.getresponse() as response:
                    result = _read_response(response, parse)
        except PlanError as exc:
            failure = exc.with_traceback(None)
        except TimeoutError:
            failure = PlanError("timeout")
        except (OSError, http.client.HTTPException):
            failure = PlanError("network")
        except Exception:
            # Never let malformed data reach threading.excepthook with a raw message.
            failure = PlanError("incomplete")
        finally:
            finished.set()

    threading.Thread(target=run, daemon=True).start()
    while True:
        remaining = deadline - time.monotonic()
        cancelled = cancel()
        if cancelled or remaining <= 0:
            stopped.set()
            sock = transport
            if sock is not None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            raise PlanError("cancelled" if cancelled else "timeout")
        if finished.is_set():
            if failure:
                raise failure
            if result is None:
                raise PlanError("incomplete")
            return result
        finished.wait(min(remaining, 0.05))


def _catalog(response: http.client.HTTPResponse) -> list[tuple[str, str]]:
    raw = response.read(_MAX_JSON + 1)
    if len(raw) > _MAX_JSON:
        raise PlanError("incomplete")
    body = json.loads(raw)
    if not isinstance(body, dict) or not isinstance(body.get("models"), list):
        raise PlanError("incomplete")
    choices = []
    for entry in body["models"]:
        if isinstance(entry, dict) and entry.get("visibility") == "list":
            slug, name = entry.get("slug"), entry.get("display_name")
            if all(isinstance(value, str) and value.strip() and value.isprintable() for value in (slug, name)):
                choices.append((slug, name))
    return choices


def list_models(access_token: str, *, timeout: float = 10) -> list[tuple[str, str]]:
    return _request(access_token, "/v1/models", None, _catalog, timeout, lambda: False)


def _events(response: http.client.HTTPResponse) -> Iterator[dict]:
    data = []
    remaining = _MAX_STREAM
    while remaining > 0:
        line = response.readline(min(remaining, _MAX_JSON) + 1)
        if not line or len(line) > min(remaining, _MAX_JSON):
            break
        remaining -= len(line)
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" "))
        elif not line and data:
            raw = b"\n".join(data)
            data.clear()
            if raw == b"[DONE]":
                break
            event = json.loads(raw.decode("utf-8"))
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                break
            yield event
    raise PlanError("incomplete")


def _final_text(output: object) -> str:
    if not isinstance(output, list):
        raise PlanError("incomplete")
    parts = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("role") != "assistant" or item.get("phase") not in (None, "final_answer"):
            continue
        if item.get("status", "completed") != "completed" or not isinstance(item.get("content"), list):
            raise PlanError("incomplete")
        for part in item["content"]:
            if not isinstance(part, dict):
                raise PlanError("incomplete")
            if part.get("type") == "refusal":
                raise PlanError("refused")
            if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                parts.append(part["text"])
            else:
                raise PlanError("incomplete")
    return "".join(parts)


def _stream(response: http.client.HTTPResponse) -> str:
    deltas = []
    messages = []
    for event in _events(response):
        kind = event["type"]
        details = event.get("response", {})
        if not isinstance(details, dict):
            raise PlanError("incomplete")
        if kind == "error":
            raise _failure(200, event.get("error", event), kind)
        if kind == "response.failed" or details.get("error"):
            raise _failure(200, details.get("error"), "response.failed")
        if kind in ("response.incomplete", "response.cancelled"):
            raise PlanError("incomplete")
        if kind in ("response.refusal.delta", "response.refusal.done"):
            raise PlanError("refused")
        if kind == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "message":
                messages.append(item)
        if kind == "response.output_text.delta":
            if not isinstance(event.get("delta"), str):
                raise PlanError("incomplete")
            deltas.append(event["delta"])
        if kind == "response.completed":
            if details.get("status", "completed") != "completed" or details.get("incomplete_details"):
                raise PlanError("incomplete")
            # Prefer the authoritative output, which also marks non-final commentary.
            output = details.get("output", messages)
            # A streamed response can finish with an empty summary after complete
            # output items. Require the terminal event AND completed messages,
            # never recover a truncated stream or use a commentary delta.
            if output == [] and messages and all(m.get("status") == "completed" for m in messages):
                output = messages
            text = _final_text(output) if "output" in details or messages else "".join(deltas)
            if not text.strip():
                raise PlanError("incomplete")
            text.encode("utf-8")  # Reject unpaired surrogates before handing text to the UI.
            return text
    raise PlanError("incomplete")


def generate(access_token: str, model: str, instructions: str, text: str, *,
             timeout: float, cancel: Callable[[], bool]) -> str:
    if not isinstance(model, str) or not model.strip():
        raise PlanError("model")
    if not isinstance(instructions, str) or not isinstance(text, str) or not text.strip():
        raise PlanError("unsupported")
    body = json.dumps({
        "model": model,
        "instructions": instructions,
        "input": [{"role": "user", "content": text}],
        "store": False,
        "stream": True,
    }).encode("utf-8")
    return _request(access_token, "/v1/responses", body, _stream, timeout, cancel)
