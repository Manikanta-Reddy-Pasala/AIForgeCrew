"""Streaming responses: assembling SSE chunks into a message, and reading a
plain or streamed HTTP response."""
from __future__ import annotations

import contextvars
import http.client
import io
import json
import urllib.error


class ReasoningOverCap(Exception):
    """The streamed reasoning ran past the model's Low/Medium thinking cap
    before any answer or tool call. Not a transport error: the caller asks
    again with reasoning off (see client._native_post)."""


class ContentOverCap(Exception):
    """The streamed reply TEXT ran past :data:`CONTENT_CAP_CHARS` before any
    tool call started, on a request that offered tools. A real Java service
    turn spent 188 s writing a 49,000-character monologue — whole test files
    pasted into its reply — then called read_lines. The caller asks again once
    with a note to act through the tools (see client._native_post)."""


#: Reply-text characters a tool-offering stream may carry before any tool
#: call (0 = no cap). Set per request by the transport.
CONTENT_CAP_CHARS: "contextvars.ContextVar[int]" = contextvars.ContextVar(
    "aiforge_content_cap_chars", default=0)


#: Reasoning characters a stream may carry before :class:`ReasoningOverCap`
#: (0 = no cap). Set per request by the transport from Models → Thinking.
REASONING_CAP_CHARS: "contextvars.ContextVar[int]" = contextvars.ContextVar(
    "aiforge_reasoning_cap_chars", default=0)


def _pkg():
    """The parent module, looked up on each call so a name patched there is the
    one used here."""
    import aiforge_core.llm.client._http as package
    return package


class _StreamAssembler:
    """Folds OpenAI-style ``chat.completion.chunk`` events back into one
    ``chat.completion`` body, handing each text piece to the sink as it comes."""

    def __init__(self, sink) -> None:
        self.sink = sink
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.tools: dict[int, dict] = {}
        self.finish = None
        self.usage = None
        self.meta: dict = {}
        self.cap = REASONING_CAP_CHARS.get()
        self.reasoned = 0
        self.text_cap = CONTENT_CAP_CHARS.get()
        self.said = 0

    def _emit(self, kind: str, text: str) -> None:
        try:
            self.sink(kind, text)
        except Exception:  # noqa: BLE001 — a display hook never fails a call
            pass

    def _tool_index(self, tc: dict) -> int:
        """The slot a tool-call delta belongs to. Servers that leave ``index``
        out (or send null) stream one call as several deltas: they continue
        the last open call unless a new call id starts another."""
        idx = tc.get("index")
        if isinstance(idx, bool):
            idx = None
        if idx is not None:
            try:
                return int(idx)
            except (TypeError, ValueError):
                pass
        if not self.tools:
            return 0
        last = max(self.tools)
        new_id = tc.get("id")
        if new_id and self.tools[last]["id"] and new_id != self.tools[last]["id"]:
            return last + 1
        return last

    def _merge_tool(self, tc: dict) -> None:
        if not isinstance(tc, dict):
            return
        slot = self.tools.setdefault(self._tool_index(tc), {
            "id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        if tc.get("id"):
            slot["id"] = tc["id"]
        fn = tc.get("function") or {}
        if not isinstance(fn, dict):
            return
        slot["function"]["name"] += str(fn.get("name") or "")
        args = fn.get("arguments")
        if isinstance(args, (dict, list)):
            # Some servers send the arguments already parsed, in one piece.
            args = json.dumps(args)
        slot["function"]["arguments"] += str(args) if args else ""

    def feed(self, chunk: dict) -> None:
        _pkg()._raise_if_model_dropped(chunk)
        if chunk.get("error"):
            # A proxy whose upstream failed mid-stream sends an error chunk;
            # ignoring it returned half an answer as a finished one.
            err = chunk["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ConnectionError(f"stream error from the model server: {str(msg)[:200]}")
        for k in ("id", "model", "created"):
            if chunk.get(k) is not None:
                self.meta.setdefault(k, chunk[k])
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        for ch in chunk.get("choices") or []:
            self._feed_choice(ch)

    def _feed_choice(self, ch: dict) -> None:
        d = ch.get("delta") or {}
        if d.get("content"):
            self.content.append(d["content"])
            self._emit("content", d["content"])
            self.said += len(d["content"])
            if self.text_cap and self.said > self.text_cap and not self.tools \
                    and not d.get("tool_calls"):
                raise ContentOverCap(
                    f"reply text passed {self.text_cap} characters with no tool call")
        r = d.get("reasoning_content") or d.get("reasoning")
        if r:
            self.reasoning.append(r)
            self._emit("reasoning", r)
            self.reasoned += len(r)
            if self.cap and self.reasoned > self.cap and not self.content \
                    and not self.tools:
                raise ReasoningOverCap(
                    f"reasoning passed {self.cap // 4} tokens with no answer yet")
        for tc in d.get("tool_calls") or []:
            self._merge_tool(tc)
        if ch.get("finish_reason"):
            self.finish = ch["finish_reason"]

    def body(self) -> dict:
        msg: dict = {"role": "assistant", "content": "".join(self.content)}
        if self.reasoning:
            msg["reasoning_content"] = "".join(self.reasoning)
        if self.tools:
            msg["tool_calls"] = [self.tools[i] for i in sorted(self.tools)]
            msg["content"] = msg["content"] or None
        out = {**self.meta, "object": "chat.completion",
               "choices": [{"index": 0, "message": msg,
                            "finish_reason": self.finish}]}
        if self.usage is not None:
            out["usage"] = self.usage
        return out


def _streaming_payload(payload: bytes) -> bytes:
    body = json.loads(payload)
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    return json.dumps(body).encode()


# Marker attribute set on an exception whose prompt REACHED the model and was
# abandoned on a read timeout. Callers above the transport (the chat loop's own
# retry sweep) must not re-issue that completion: each attempt leaves another
# generation running on a box that already could not finish the first.
TIMEOUT_SHIPPED_ATTR = "aiforge_llm_timeout_shipped"


def _read_http_response(conn, url: str) -> dict:
    """Read + parse the response body. Mimics urllib's HTTPError on a >=400 so
    the retry classifier handles it identically, and treats a 200-OK error body
    as transient."""
    resp = conn.getresponse()
    data = resp.read()
    if resp.status >= 400:
        raise urllib.error.HTTPError(
            url, resp.status, resp.reason, resp.headers, io.BytesIO(data))
    body = json.loads(data)
    _pkg()._raise_if_model_dropped(body)   # 200-OK error body → transient
    return body


def _read_sse_response(conn, url: str, sink, payload: bytes | None = None,
                       read_timeout: float | None = None) -> dict:
    """Read a streamed completion, feeding each token to ``sink``, and return
    it reassembled as a normal body. A server that ignored ``stream`` and
    answered with plain JSON is read as such.

    Health-bounded (see :mod:`._stream_health`): silence before the first
    token, or between chunks, past its bound raises the retryable
    :class:`LLMStreamStalled` instead of waiting out the read timeout."""
    from ._stream_health import StreamWatch
    watch = StreamWatch(getattr(conn, "sock", None), payload, read_timeout,
                        url=url.rsplit("/chat/completions", 1)[0])
    watch.arm_first_token()
    try:
        return _read_sse_watched(conn, url, sink, watch)
    except (TimeoutError, OSError) as exc:
        stalled = watch.stalled(exc)
        if stalled is exc:
            raise
        raise stalled from exc


def _read_sse_watched(conn, url: str, sink, watch) -> dict:
    pkg = _pkg()
    resp = conn.getresponse()
    if resp.status >= 400:
        watch.release()
        data = resp.read()
        raise urllib.error.HTTPError(
            url, resp.status, resp.reason, resp.headers, io.BytesIO(data))
    if "text/event-stream" not in (resp.getheader("Content-Type") or ""):
        watch.release()
        body = json.loads(resp.read())
        pkg._raise_if_model_dropped(body)
        return body
    asm = _StreamAssembler(sink)
    asm._emit("start", "")          # a retried call starts its text afresh
    done = _pump_sse(resp, asm, watch)
    if not done and asm.finish is None:
        # Cut off: no [DONE] and no finish_reason. Accepting the partial body
        # made half an answer the FINAL.
        raise ConnectionError("model stream ended before the answer was complete")
    body = asm.body()
    pkg._raise_if_model_dropped(body)
    return body


def _pump_sse(resp, asm: "_StreamAssembler", watch=None) -> bool:
    """Feed every ``data:`` event to ``asm``; True when ``[DONE]`` arrived. A
    chunked read cut mid-way is a dropped connection (retryable), not the
    non-OSError IncompleteRead that escaped the retry classifier. The first
    data event moves ``watch`` from the first-token to the idle bound."""
    try:
        while True:
            line = resp.readline()
            if not line:
                return False
            line = line.strip()
            if not line.startswith(b"data:"):
                if watch is not None:
                    watch.check_silence()
                continue
            data = line[5:].strip()
            if watch is not None:
                watch.got_data()
            if data == b"[DONE]":
                return True
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            asm.feed(chunk)
    except http.client.IncompleteRead as exc:
        raise ConnectionError("model stream was cut off mid-response") from exc


# Endpoints that answered a stream request with 400: asked unstreamed from then
# on, instead of paying two round trips on every call.
_NO_STREAM: set = set()
