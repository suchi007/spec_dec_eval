"""OpenAI-compatible response measurement, independent of TCP chunk boundaries."""

import hashlib
import json
import time
from typing import Optional

# Bound parsing memory without changing the bytes passed through the live proxy.
MAX_EVENT_BYTES = 16 * 1024 * 1024


def _count(x):
    return x if type(x) is int and 0 <= x <= 100_000_000 else None


class Observation:
    """Measure content-bearing SSE events, never estimate token counts from chunks."""

    def __init__(self, *, stream: bool, check_greedy: bool = False):
        self.start = time.monotonic()
        self.start_s = time.time()
        self.stream = stream
        self.first = self.last = None
        self.gap = 0.0
        self.done = False
        self.error: Optional[str] = None
        self.prompt_tokens = self.tokens = None
        self._buffer = bytearray()
        self._data = []
        self._pending_bytes = 0
        self._finish_reason = None
        self._hash = hashlib.sha256() if check_greedy else None
        self._reasoning_hash = hashlib.sha256() if check_greedy else None

    def feed(self, chunk: bytes, now: float):
        if self.error or self.done:
            return
        self._buffer.extend(chunk)
        if self.stream:
            start = 0
            while True:
                index = self._buffer.find(b"\n", start)
                if index < 0:
                    break
                line = bytes(self._buffer[start:index]).rstrip(b"\r")
                start = index + 1
                if not line:
                    self._dispatch(now)
                    if self.error or self.done:
                        break
                elif line.startswith(b"data:"):
                    self._pending_bytes += len(line)
                    if self._pending_bytes > MAX_EVENT_BYTES:
                        self.error = "event_too_large"
                        break
                    self._data.append(line[5:].lstrip(b" "))
            del self._buffer[:start]
        if len(self._buffer) + self._pending_bytes > MAX_EVENT_BYTES:
            self.error = "event_too_large"

    def _dispatch(self, now):
        if not self._data:
            return
        data = b"\n".join(self._data)
        self._data.clear()
        self._pending_bytes = 0
        if data.strip() == b"[DONE]":
            self.done = True
        elif data.strip():
            self._json(data, now)

    def _json(self, data, now):
        try:
            obj = json.loads(data)
            if not isinstance(obj, dict):
                raise ValueError
            if obj.get("error"):
                self.error = "upstream_error"
                return
            usage = obj.get("usage") or {}
            if not isinstance(usage, dict):
                raise ValueError
            if "completion_tokens" in usage:
                self.tokens = _count(usage["completion_tokens"])
            if "prompt_tokens" in usage:
                self.prompt_tokens = _count(usage["prompt_tokens"])
            if not isinstance(obj.get("choices", []), list):
                raise ValueError
            visible = False
            for choice in obj.get("choices", []):
                if not isinstance(choice, dict):
                    raise ValueError
                part = choice.get("delta") or choice.get("message") or {}
                if not isinstance(part, dict):
                    raise ValueError
                if choice.get("finish_reason") is not None:
                    self._finish_reason = choice["finish_reason"]
                    if not isinstance(self._finish_reason, str):
                        raise ValueError
                    if self._finish_reason in ("error", "abort", "cancelled"):
                        self.error = "upstream_error"
                        return
                text = choice.get("text") or part.get("content") or part.get("refusal")
                reasoning = part.get("reasoning_content") or part.get("reasoning")
                calls = part.get("tool_calls") or part.get("function_call")
                visible = visible or bool(text or reasoning or calls)
                if self._hash is not None:
                    # Text equality is only meaningful for one textual generation.
                    if (
                        calls
                        or part.get("refusal")
                        or choice.get("index", 0) != 0
                        or len(obj["choices"]) > 1
                    ):
                        self.error = "uncheckable"
                        return
                    if text:
                        self._hash.update(text.encode("utf-8"))
                    if reasoning:
                        self._reasoning_hash.update(reasoning.encode("utf-8"))
            if visible:
                if self.first is None:
                    self.first = now
                else:
                    self.gap = max(self.gap, now - self.last)
                self.last = now
        except (ValueError, AttributeError, TypeError, RecursionError):
            self.error = "bad_response"

    def finish(self, error=None) -> dict:
        end = time.monotonic()
        if not error and not self.error:
            if self.stream and not self.done:
                self.feed(b"\n\n", end)
                if not self.done and not self.error:
                    self.error = "incomplete_stream"
            elif not self.stream:
                self._json(self._buffer, end)
        error = error or self.error
        if not error and (self.first is None or self.tokens == 0):
            error = "empty_output"
        event = {
            "start_s": self.start_s,
            "end_s": self.start_s + (end - self.start),
            "ok": not error,
            "stream": self.stream,
            "output_tokens": self.tokens if not error else None,
            "e2e_ms": 1000 * (self.last - self.start) if self.last is not None else None,
            "ttft_ms": 1000 * (self.first - self.start)
            if self.stream and self.first is not None
            else None,
            "max_gap_ms": 1000 * self.gap if self.stream and self.first is not None else None,
        }
        if self.prompt_tokens is not None:
            event["input_tokens"] = self.prompt_tokens
        if error:
            event["error_kind"] = error
        elif self._hash is not None:
            h = hashlib.sha256(self._reasoning_hash.digest() + self._hash.digest())
            h.update((self._finish_reason or "").encode("utf-8"))
            event["output_hash"] = h.hexdigest()
        return event
