"""Live human-readable transcript formatting for headless worker turns.

Tails a seat's stdout/stderr temp files while a worker runs and writes compact, timestamped
lines (tool calls, assistant text, errors, turn boundaries) to the worker's log stream so both
`thebees logs <agent> -f` and `l` in `thebees board` show live worker activity.
"""
from __future__ import annotations

import codecs
import datetime
import json
import os
import re
import sys

MAX_LINE_CHARS = 240
MAX_TEXT_LINES = 6
TEXT_PREFIX = "│ "
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def _clean_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    cleaned = _CTRL_RE.sub(" ", text or "").strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


def _tool_summary(name: str, args) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return f"▸ {name} {_clean_line(args, 140)}".strip()
    if not isinstance(args, dict):
        return f"▸ {name}"
    for key in ("command", "cmd", "file_path", "path", "pattern", "query", "url", "description"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return f"▸ {name} {_clean_line(val, 160)}"
    return f"▸ {name}"


def _text_lines(text: str) -> list[str]:
    out = []
    for raw in (text or "").splitlines():
        line = _clean_line(raw)
        if line:
            out.append(f"{TEXT_PREFIX}{line}")
            if len(out) >= MAX_TEXT_LINES:
                break
    return out


def _blocks_to_lines(content) -> list[str]:
    if isinstance(content, str):
        return _text_lines(content)
    if not isinstance(content, list):
        return []
    lines: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("tool_use", "toolCall"):
            lines.append(_tool_summary(str(block.get("name") or "tool"), block.get("input") or block.get("arguments")))
        elif btype == "text":
            lines.extend(_text_lines(str(block.get("text") or "")))
    return lines


def format_event(kind: str, obj: dict) -> list[str]:
    """Turn one parsed JSON event from a seat's stdout stream into 0..N readable lines."""
    if not isinstance(obj, dict):
        return []
    etype = obj.get("type")

    if etype == "assistant":
        msg = obj.get("message") or {}
        return _blocks_to_lines(msg.get("content") if isinstance(msg, dict) else None)

    if etype == "result":
        if obj.get("is_error"):
            return [f"✗ {_clean_line(str(obj.get('result') or 'error'))}"]
        cost = obj.get("total_cost_usd")
        turns = obj.get("num_turns")
        bits = []
        if isinstance(turns, int):
            bits.append(f"turns={turns}")
        if isinstance(cost, (int, float)):
            bits.append(f"cost=${cost:.4f}")
        suffix = f" ({', '.join(bits)})" if bits else ""
        return [f"✓ done{suffix}"]

    if etype in ("item.started", "item.completed"):
        item = obj.get("item")
        if not isinstance(item, dict):
            return []
        itype = item.get("type")
        if itype == "command_execution":
            cmd = _clean_line(str(item.get("command") or ""), 160)
            if etype == "item.started" and cmd:
                return [f"▸ $ {cmd}"]
            code = item.get("exit_code")
            if etype == "item.completed" and isinstance(code, int) and code != 0:
                return [f"  exit={code} ({cmd})"]
            return []
        if itype == "file_change" and etype == "item.completed":
            changes = item.get("changes") or []
            if isinstance(changes, list) and changes:
                paths = ", ".join(_clean_line(str(c.get("path") or ""), 60) for c in changes[:4] if isinstance(c, dict))
                if paths:
                    return [f"▸ edit {paths}"]
            return []
        if itype == "agent_message" and etype == "item.completed":
            return _text_lines(str(item.get("text") or ""))
        if itype == "reasoning" and etype == "item.completed":
            text = _clean_line(str(item.get("text") or ""), 160)
            return [f"… {text}"] if text else []
        return []

    if etype == "turn.completed":
        usage = obj.get("usage")
        if isinstance(usage, dict):
            inp = usage.get("input_tokens") or 0
            out = usage.get("output_tokens") or 0
            return [f"✓ turn done (in={inp}, out={out})"]
        return []

    if etype in ("error", "turn.failed"):
        raw_err = obj.get("error")
        nested = raw_err.get("message") if isinstance(raw_err, dict) else None
        err = obj.get("message") or nested or etype
        return [f"✗ {_clean_line(str(err))}"]

    if etype == "tool_execution_start":
        return [_tool_summary(str(obj.get("toolName") or obj.get("name") or "tool"), obj.get("args") or obj.get("input"))]

    if etype == "message_end":
        msg = obj.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return _blocks_to_lines(msg.get("content"))
        return []

    if kind == "agy" and isinstance(obj.get("response"), str):
        return _text_lines(obj["response"])

    return []


def format_raw_line(kind: str, raw: str) -> list[str]:
    stripped = (raw or "").strip()
    if not stripped:
        return []
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(obj, dict):
                return format_event(kind, obj)
    cleaned = _clean_line(stripped)
    return [f"{TEXT_PREFIX}{cleaned}"] if cleaned else []


class TranscriptTailer:
    """Incrementally tails seat stdout/stderr files and emits formatted transcript lines."""

    def __init__(self, out_path: str, err_path: str, kind: str, stream=None):
        self.out_path = out_path
        self.err_path = err_path
        self.kind = kind
        self.stream = sys.stdout if stream is None else stream
        self._offsets = {out_path: 0, err_path: 0}
        self._buffers = {out_path: "", err_path: ""}
        self._decoders = {
            out_path: codecs.getincrementaldecoder("utf-8")("replace"),
            err_path: codecs.getincrementaldecoder("utf-8")("replace"),
        }

    def _ts(self) -> str:
        return datetime.datetime.now().strftime("%H:%M:%S")

    def emit(self, text: str) -> None:
        line = _clean_line(text)
        if not line:
            return
        try:
            self.stream.write(f"[{self._ts()}] {line}\n")
            self.stream.flush()
        except OSError:
            pass

    def _read_lines(self, path: str, *, final: bool) -> list[str]:
        if not path or not os.path.isfile(path):
            return []
        try:
            with open(path, "rb") as handle:
                handle.seek(self._offsets[path])
                chunk = handle.read()
                self._offsets[path] += len(chunk)
        except OSError:
            return []
        if not chunk and not final:
            return []
        decoded = self._decoders[path].decode(chunk, final=final)
        data = self._buffers[path] + decoded
        if final:
            self._buffers[path] = ""
            return data.splitlines()
        if "\n" not in data:
            self._buffers[path] = data
            return []
        head, tail = data.rsplit("\n", 1)
        self._buffers[path] = tail
        return head.splitlines()

    def drain(self, *, final: bool = False) -> None:
        for raw in self._read_lines(self.out_path, final=final):
            for line in format_raw_line(self.kind, raw):
                self.emit(line)
        for raw in self._read_lines(self.err_path, final=final):
            line = _clean_line(raw)
            if line:
                self.emit(f"stderr: {line}")
