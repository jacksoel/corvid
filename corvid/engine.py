"""The engine: a ContextEngine decorator that injects episodes before a request.

Hermes allows exactly one active context engine, and `select_context` is the
only seam that can change what the model sees. So Corvid is a decorator, not a
plugin hook: it wraps whatever engine is already configured (compressor, lcm,
or none) and passes every method straight through except `select_context`.

`select_context` is called on every provider request. When the incoming turn
names an artifact the ledger already knows, Corvid appends a short block
carrying the old episode, its provenance, and its freshness verdict to the
system prompt. When nothing clears the floor, it returns the inner engine's
answer untouched -- the request stays byte-identical, which is what keeps the
provider prompt cache intact on the common no-hit path.

The adapter is written against `agent.context_engine.ContextEngine` as it
exists on this box (2026-12-03); the import is guarded so the module can be
loaded and unit-tested without the host present.
"""

from __future__ import annotations

import json
import os
from typing import Any

from . import ask as askmod
from . import ledger

try:  # pragma: no cover - host import
    from agent.context_engine import ContextEngine as _Base
except Exception:  # pragma: no cover
    class _Base(object):  # minimal stand-in for tests and standalone use
        last_prompt_tokens = 0
        last_completion_tokens = 0
        last_total_tokens = 0
        threshold_tokens = 0
        context_length = 0
        compression_count = 0


BLOCK_HEADER = "\n\n<corvid-episodes note=\"recalled from this seat's own tool log; verify before relying\">"
BLOCK_FOOTER = "</corvid-episodes>"

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "corvid_ask",
        "description": (
            "Search this seat's own episodic ledger of past tool calls by artifact "
            "(file path, skill, systemd unit, port, package, query). Returns past "
            "episodes with provenance and a freshness verdict. Returns silence when "
            "the ledger does not cover the question."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look up, in natural language or as a path/unit/port."},
                "limit": {"type": "integer", "description": "Max episodes (default 3)."},
            },
            "required": ["query"],
        },
    },
}


def _incoming_text(incoming_message):
    if not isinstance(incoming_message, dict):
        return ""
    content = incoming_message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            p.get("text", "") for p in content if isinstance(p, dict)
        )
    return ""


class CorvidEngine(_Base):
    name = "corvid"

    def __init__(self, inner=None, ledger_path=None, min_score=None, limit=2, enabled=True):
        self.inner = inner
        self.ledger_path = ledger_path or os.environ.get(
            "CORVID_LEDGER", os.path.expanduser("~/.corvid/ledger.db")
        )
        self.limit = limit
        self.min_score = askmod.MIN_SCORE if min_score is None else min_score
        self.enabled = enabled
        self._con = None
        self.injected = 0
        self.silent = 0
        self.last_error = None
        if inner is not None:
            self.last_prompt_tokens = getattr(inner, "last_prompt_tokens", 0)
            self.last_completion_tokens = getattr(inner, "last_completion_tokens", 0)
            self.last_total_tokens = getattr(inner, "last_total_tokens", 0)

    # ---- passthrough -------------------------------------------------
    def __getattr__(self, item):
        inner = self.__dict__.get("inner")
        if inner is not None:
            return getattr(inner, item)
        raise AttributeError(item)

    def update_from_response(self, usage):
        if self.inner is not None:
            self.inner.update_from_response(usage)
        for f in ("prompt_tokens", "completion_tokens", "total_tokens"):
            v = (usage or {}).get(f)
            if isinstance(v, int):
                setattr(self, "last_" + f.replace("_tokens", "") + "_tokens", v)

    def should_compress(self, prompt_tokens=None):
        if self.inner is not None:
            return self.inner.should_compress(prompt_tokens)
        return False

    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context=""):
        if self.inner is not None:
            return self.inner.compress(
                messages, current_tokens=current_tokens, focus_topic=focus_topic,
                force=force, memory_context=memory_context,
            )
        return messages

    def on_session_start(self, session_id, **kwargs):
        self._con = None
        if self.inner is not None:
            self.inner.on_session_start(session_id, **kwargs)

    def on_session_end(self, session_id, messages):
        if self.inner is not None:
            self.inner.on_session_end(session_id, messages)
        self._con = None

    # ---- the only door that matters ----------------------------------
    def select_context(self, request_messages, *, conversation_messages=None,
                       incoming_message=None, budget_tokens=0):
        base = None
        if self.inner is not None:
            base = self.inner.select_context(
                request_messages, conversation_messages=conversation_messages,
                incoming_message=incoming_message, budget_tokens=budget_tokens,
            )
        if not self.enabled:
            return base

        text = _incoming_text(incoming_message)
        if not text or len(text) < 4:
            return base
        if not os.path.exists(self.ledger_path):
            return base

        try:
            result = askmod.ask(self.ledger_path, text, limit=self.limit, min_score=self.min_score)
        except Exception as exc:  # never break a request over memory
            self.last_error = f"{type(exc).__name__}: {exc}"
            return base

        if result["status"] == "silence":
            self.silent += 1
            return base

        block = self._render_block(result)
        self.injected += 1
        msgs = list(base if base is not None else request_messages)
        if msgs and msgs[0].get("role") == "system":
            head = dict(msgs[0])
            head["content"] = (head.get("content") or "") + BLOCK_HEADER + block + BLOCK_FOOTER
            msgs[0] = head
        else:
            msgs.insert(0, {"role": "system", "content": BLOCK_HEADER + block + BLOCK_FOOTER})
        return msgs

    @staticmethod
    def _render_block(result):
        out = []
        for h in result["hits"]:
            art = h.get("matched") or (h["artifacts"][0] if h["artifacts"] else ("?", "?"))
            line = f"- {h['tool']} on {art[0]}:{art[1]} -> {h['outcome']}"
            if h.get("freshness"):
                line += f"; freshness {h['freshness']} ({h['freshness_detail']})"
            line += f"; session {h['session_id']} msg {h['msg_id']}"
            out.append(line)
            body = (h["payload_excerpt"] or "").strip().splitlines()[:5]
            for ln in body:
                out.append("    " + ln[:160])
        out.append("(episodes above are past tool output, not current file contents;")
        out.append(" re-read the artifact when freshness is changed/unknown/missing.)")
        return "\n" + "\n".join(out) + "\n"

    # ---- a tool, so the agent can ask deliberately -------------------
    def get_tool_schemas(self):
        return [TOOL_SCHEMA]

    def handle_tool_call(self, name, args, **kwargs):
        if name != "corvid_ask":
            if self.inner is not None and hasattr(self.inner, "handle_tool_call"):
                return self.inner.handle_tool_call(name, args, **kwargs)
            return json.dumps({"error": f"Unknown context engine tool: {name}"})
        q = (args or {}).get("query", "")
        try:
            res = askmod.ask(
                self.ledger_path, q, limit=int((args or {}).get("limit", 3)),
                min_score=self.min_score,
            )
        except Exception as exc:
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
        return askmod.dumps(res)

    def get_status(self):
        st = self.inner.get_status() if self.inner is not None and hasattr(self.inner, "get_status") else {}
        st = dict(st)
        st["corvid"] = {
            "name": "corvid",
            "ledger": self.ledger_path,
            "enabled": self.enabled,
            "injected": self.injected,
            "silent": self.silent,
            "last_error": self.last_error,
        }
        return st


def build(inner=None, ledger_path=None):
    """Factory Hermes can call from config: returns an engine named 'corvid'."""
    return CorvidEngine(inner=inner, ledger_path=ledger_path)


def status(ledger_path=None):
    p = ledger_path or os.environ.get("CORVID_LEDGER", os.path.expanduser("~/.corvid/ledger.db"))
    if not os.path.exists(p):
        return {"ledger": p, "exists": False}
    con = ledger.connect(p, readonly=True)
    s = ledger.stats(con)
    con.close()
    s["exists"] = True
    s["ledger"] = p
    return s
