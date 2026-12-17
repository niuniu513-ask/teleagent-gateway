"""Protocol adapters: OpenAI normalization and Anthropic Messages compatibility."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def openai_error(message: str, *, status: int = 500, type_: str = "gateway_error", code: str | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"message": message, "type": type_}
    if code is not None:
        err["code"] = code
    return {"error": err}


def anthropic_error(message: str, *, type_: str = "api_error") -> dict[str, Any]:
    return {"type": "error", "error": {"type": type_, "message": message}}


def sse_line(data: str, event: str | None = None) -> str:
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {data}\n\n"


def anthropic_sse(event: str, obj: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {compact_json(obj)}\n\n"


# ---------------------------------------------------------------------------
# OpenAI-compatible normalization (upstream `reasoning` -> `reasoning_content`)
# ---------------------------------------------------------------------------
def normalize_openai_response_dict(obj: Any) -> tuple[Any, dict[str, Any] | None]:
    """Normalize a non-streaming upstream response object. Returns (obj, usage)."""
    if not isinstance(obj, dict):
        return obj, None
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message")
        if isinstance(msg, dict):
            reasoning = msg.get("reasoning")
            if reasoning is not None:
                if not msg.get("reasoning_content"):
                    msg["reasoning_content"] = reasoning
                msg.pop("reasoning", None)
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    return obj, usage


def normalize_openai_response_bytes(raw: bytes, content_type: str = "application/json") -> tuple[bytes, dict[str, Any] | None]:
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return raw, None
    obj, usage = normalize_openai_response_dict(obj)
    return compact_json(obj).encode("utf-8"), usage


def normalize_openai_chunk(obj: Any) -> tuple[Any, dict[str, Any] | None]:
    if not isinstance(obj, dict):
        return obj, None
    for choice in obj.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and delta.get("reasoning") is not None:
            if not delta.get("reasoning_content"):
                delta["reasoning_content"] = delta.get("reasoning")
            delta.pop("reasoning", None)
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    return obj, usage


def parse_upstream_sse_line(line: bytes | str) -> tuple[str | None, dict[str, Any] | None]:
    """Convert one upstream SSE line into one OpenAI SSE chunk line (without blank line)."""
    if isinstance(line, bytes):
        text = line.decode("utf-8", errors="replace")
    else:
        text = line
    text = text.rstrip("\r\n")
    if not text or text.startswith(":") or text.startswith("event:") or text.startswith("id:") or text.startswith("retry:"):
        return None, None
    if not text.startswith("data:"):
        return None, None
    payload = text[5:].strip()
    if not payload:
        return None, None
    if payload == "[DONE]":
        return "[DONE]", None
    try:
        obj = json.loads(payload)
    except Exception:
        return None, None
    obj, usage = normalize_openai_chunk(obj)
    return "data: " + compact_json(obj), usage


# ---------------------------------------------------------------------------
# Anthropic Messages API -> OpenAI chat/completions request
# ---------------------------------------------------------------------------
_DROP_PASSTHROUGH = {"thinking", "top_k", "context_management", "mcp_servers", "service_tier", "betas"}


def _tool_result_content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    value = block.get("text")
                    pieces.append(str(value) if value is not None else "")
                else:
                    pieces.append(compact_json(block))
            else:
                pieces.append(str(block))
        return "\n".join(p for p in pieces if p)
    if isinstance(content, dict):
        return compact_json(content)
    return str(content)


def _anthropic_image_block(block: dict[str, Any]) -> dict[str, Any] | None:
    source = block.get("source")
    if not isinstance(source, dict):
        return None
    stype = source.get("type")
    if stype == "base64":
        media_type = source.get("media_type") or "image/png"
        data = source.get("data") or ""
        return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
    if stype == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": source["url"]}}
    return None


def _convert_anthropic_tools(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return result
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not name:
            continue
        # Anthropic server tools may use a versioned name and no input_schema.
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        fn: dict[str, Any] = {"name": str(name), "parameters": schema}
        if tool.get("description"):
            fn["description"] = str(tool["description"])
        result.append({"type": "function", "function": fn})
    return result


def _convert_tool_choice(choice: Any) -> Any:
    if isinstance(choice, str):
        return choice
    if not isinstance(choice, dict):
        return None
    kind = choice.get("type")
    if kind == "auto":
        return "auto"
    if kind == "any":
        # The upstream gateway handles OpenAI-style "auto" tool selection reliably;
        # it emits plain text for "required", so use auto as the portable mode.
        return "auto"
    if kind == "none":
        return "none"
    if kind == "tool":
        # Named/forced tool choice is not honored consistently upstream; the tool
        # definition itself is still sent, and auto selection usually calls it.
        return "auto" if choice.get("name") else None
    return None


def anthropic_request_to_openai(body: dict[str, Any], model: str) -> dict[str, Any]:
    """Translate an Anthropic /v1/messages request body into chat/completions.

    Raises ValueError when the request has no usable messages.
    """
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    messages_in = body.get("messages")
    if not isinstance(messages_in, list) or not messages_in:
        raise ValueError("messages must be a non-empty array")
    out_messages: list[dict[str, Any]] = []

    system = body.get("system")
    system_parts: list[str] = []
    if isinstance(system, str) and system:
        system_parts.append(system)
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, str):
                system_parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                system_parts.append(str(block["text"]))
    if system_parts:
        out_messages.append({"role": "system", "content": "\n\n".join(system_parts)})

    for msg in messages_in:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            texts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            if isinstance(content, str):
                if content:
                    texts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text" and block.get("text") is not None:
                        texts.append(str(block.get("text")))
                    elif btype == "tool_use":
                        inp = block.get("input", {})
                        if not isinstance(inp, dict):
                            inp = {"value": inp}
                        tool_calls.append({
                            "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                            "type": "function",
                            "function": {"name": str(block.get("name") or ""), "arguments": compact_json(inp)},
                        })
            if not texts and not tool_calls:
                continue
            assistant: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
            if tool_calls:
                assistant["tool_calls"] = tool_calls
            out_messages.append(assistant)
        elif role == "user" or role == "system":
            if isinstance(content, str):
                out_messages.append({"role": role, "content": content})
                continue
            if not isinstance(content, list):
                continue
            parts: list[dict[str, Any]] = []
            tool_messages: list[dict[str, Any]] = []
            for block in content:
                if isinstance(block, str):
                    parts.append({"type": "text", "text": block})
                    continue
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    parts.append({"type": "text", "text": str(block.get("text") or "")})
                elif btype == "image":
                    image = _anthropic_image_block(block)
                    if image:
                        parts.append(image)
                elif btype == "tool_result":
                    tool_messages.append({
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id") or "",
                        "content": _tool_result_content_to_text(block.get("content")),
                    })
                # thinking / redacted_thinking / document blocks are intentionally skipped.
            out_messages.extend(tool_messages)
            if parts:
                if all(p.get("type") == "text" for p in parts):
                    out_messages.append({"role": role, "content": "\n".join(str(p.get("text") or "") for p in parts)})
                else:
                    out_messages.append({"role": role, "content": parts})

    out: dict[str, Any] = {"model": model, "messages": out_messages}
    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = 4096
    out["max_tokens"] = max_tokens
    for key in ("temperature", "top_p", "stream", "stop", "seed", "presence_penalty", "frequency_penalty", "user", "response_format", "reasoning_effort"):
        if key in body and body[key] is not None:
            out[key] = body[key]
    if "stop_sequences" in body and body["stop_sequences"]:
        out["stop"] = body["stop_sequences"]
    tools = _convert_anthropic_tools(body.get("tools"))
    if tools:
        out["tools"] = tools
        tc = _convert_tool_choice(body.get("tool_choice"))
        if tc is not None:
            out["tool_choice"] = tc
    if isinstance(body.get("tool_choice"), dict) and body["tool_choice"].get("disable_parallel_tool_use") is True:
        out["parallel_tool_calls"] = False
    if out.get("stream"):
        out["stream_options"] = {"include_usage": True}
    return out


# ---------------------------------------------------------------------------
# OpenAI chat/completions -> Anthropic Messages API response
# ---------------------------------------------------------------------------
def _map_finish_reason(finish_reason: Any, has_tools: bool) -> str:
    if finish_reason == "length":
        return "max_tokens"
    if finish_reason == "tool_calls" or has_tools:
        return "tool_use"
    if finish_reason == "content_filter":
        return "refusal"
    return "end_turn"


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                pieces.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                pieces.append(part)
        return "".join(pieces)
    return ""


def openai_to_anthropic_response(upstream: dict[str, Any], requested_model: str) -> dict[str, Any]:
    choices = upstream.get("choices") if isinstance(upstream.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content: list[dict[str, Any]] = []
    text = _message_text(message.get("content"))
    if text:
        content.append({"type": "text", "text": text})
    tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            input_obj: dict[str, Any] = raw_args
        else:
            try:
                parsed = json.loads(raw_args) if raw_args else {}
                input_obj = parsed if isinstance(parsed, dict) else {"value": parsed}
            except Exception:
                input_obj = {"_raw_arguments": raw_args}
        content.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
            "name": str(fn.get("name") or ""),
            "input": input_obj,
        })
    if not content:
        content.append({"type": "text", "text": ""})
    usage_raw = upstream.get("usage") if isinstance(upstream.get("usage"), dict) else {}
    usage = {
        "input_tokens": int(usage_raw.get("prompt_tokens") or 0),
        "output_tokens": int(usage_raw.get("completion_tokens") or 0),
    }
    upstream_id = str(upstream.get("id") or uuid.uuid4().hex)
    msg_id = upstream_id if upstream_id.startswith("msg_") else "msg_" + upstream_id
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": content,
        "stop_reason": _map_finish_reason(choice.get("finish_reason"), bool(tool_calls)),
        "stop_sequence": None,
        "usage": usage,
    }


class AnthropicStreamTranslator:
    """Incrementally translate normalized OpenAI chat.completion chunks to Anthropic SSE events."""

    def __init__(self, model: str, input_tokens_hint: int = 0) -> None:
        self.model = model
        self.input_tokens_hint = max(0, int(input_tokens_hint or 0))
        self.started = False
        self.finished = False
        self.next_block = 0
        self.text_block: int | None = None
        self.tools: dict[int, dict[str, Any]] = {}
        self.open_blocks: set[int] = set()
        self.finish_reason: Any = None
        self.usage_input: int | None = None
        self.usage_output: int | None = None
        self.output_chars = 0

    def _ensure_started(self) -> list[tuple[str, dict[str, Any]]]:
        if self.started:
            return []
        self.started = True
        return [("message_start", {
            "type": "message_start",
            "message": {
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "role": "assistant",
                "model": self.model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": self.input_tokens_hint, "output_tokens": 0},
            },
        })]

    def _close_text(self) -> list[tuple[str, dict[str, Any]]]:
        if self.text_block is None:
            return []
        idx = self.text_block
        self.text_block = None
        self.open_blocks.discard(idx)
        return [("content_block_stop", {"type": "content_block_stop", "index": idx})]

    def _start_tool(self, state: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        if state["started"]:
            return events
        events.extend(self._close_text())
        state["started"] = True
        self.open_blocks.add(state["block"])
        events.append(("content_block_start", {
            "type": "content_block_start",
            "index": state["block"],
            "content_block": {"type": "tool_use", "id": state["id"], "name": state["name"], "input": {}},
        }))
        if state["pending"]:
            events.append(("content_block_delta", {
                "type": "content_block_delta",
                "index": state["block"],
                "delta": {"type": "input_json_delta", "partial_json": state["pending"]},
            }))
            self.output_chars += len(state["pending"])
            state["pending"] = ""
        return events

    def feed(self, obj: Any) -> list[tuple[str, dict[str, Any]]]:
        if self.finished or not isinstance(obj, dict):
            return []
        events: list[tuple[str, dict[str, Any]]] = []
        usage = obj.get("usage")
        if isinstance(usage, dict):
            if usage.get("prompt_tokens") is not None:
                self.usage_input = int(usage.get("prompt_tokens") or 0)
            if usage.get("completion_tokens") is not None:
                self.usage_output = int(usage.get("completion_tokens") or 0)
        events.extend(self._ensure_started())
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                text = delta.get("content")
                if isinstance(text, str) and text:
                    if self.text_block is None:
                        idx = self.next_block
                        self.next_block += 1
                        self.text_block = idx
                        self.open_blocks.add(idx)
                        events.append(("content_block_start", {
                            "type": "content_block_start",
                            "index": idx,
                            "content_block": {"type": "text", "text": ""},
                        }))
                    self.output_chars += len(text)
                    events.append(("content_block_delta", {
                        "type": "content_block_delta",
                        "index": self.text_block,
                        "delta": {"type": "text_delta", "text": text},
                    }))
                tool_calls = delta.get("tool_calls")
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        if not isinstance(tc, dict):
                            continue
                        try:
                            tidx = int(tc.get("index") or 0)
                        except Exception:
                            tidx = 0
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        state = self.tools.get(tidx)
                        if state is None:
                            state = {
                                "block": self.next_block,
                                "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                                "name": str(fn.get("name") or ""),
                                "started": False,
                                "pending": "",
                            }
                            self.next_block += 1
                            self.tools[tidx] = state
                        else:
                            if not state["started"] and tc.get("id"):
                                state["id"] = str(tc["id"])
                            if fn.get("name") and not state["name"]:
                                state["name"] = str(fn["name"])
                        args = fn.get("arguments")
                        if isinstance(args, dict):
                            args = compact_json(args)
                        if args is not None and not isinstance(args, str):
                            args = str(args)
                        if not state["started"] and state["name"]:
                            events.extend(self._start_tool(state))
                        if args:
                            if state["started"]:
                                self.output_chars += len(args)
                                events.append(("content_block_delta", {
                                    "type": "content_block_delta",
                                    "index": state["block"],
                                    "delta": {"type": "input_json_delta", "partial_json": args},
                                }))
                            else:
                                state["pending"] += args
            finish = choice.get("finish_reason")
            if finish is not None:
                self.finish_reason = finish
        return events

    def finalize(self) -> list[tuple[str, dict[str, Any]]]:
        if self.finished:
            return []
        self.finished = True
        events: list[tuple[str, dict[str, Any]]] = []
        events.extend(self._ensure_started())
        events.extend(self._close_text())
        for tidx in sorted(self.tools):
            state = self.tools[tidx]
            if not state["started"] and state["name"]:
                events.extend(self._start_tool(state))
            if state["started"] and state["block"] in self.open_blocks:
                self.open_blocks.discard(state["block"])
                events.append(("content_block_stop", {"type": "content_block_stop", "index": state["block"]}))
        if self.finish_reason == "length":
            stop_reason = "max_tokens"
        elif self.finish_reason == "tool_calls" or self.tools:
            stop_reason = "tool_use"
        elif self.finish_reason == "content_filter":
            stop_reason = "refusal"
        else:
            stop_reason = "end_turn"
        input_tokens = self.usage_input if self.usage_input is not None else self.input_tokens_hint
        output_tokens = self.usage_output if self.usage_output is not None else (self.output_chars // 4 if self.output_chars else 0)
        events.append(("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }))
        events.append(("message_stop", {"type": "message_stop"}))
        return events


def estimate_prompt_tokens(body: Any) -> int:
    """Cheap display-only estimate used until the upstream reports exact usage."""
    try:
        text = compact_json(body) if not isinstance(body, str) else body
    except Exception:
        return 0
    return max(1, len(text) // 4)
