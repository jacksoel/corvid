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

A turn with tool calls issues several provider requests, and every one of them
passes through `select_context` with the same incoming user message. The
selection is therefore memoised for the life of the turn: one ledger query, one
block, delivered to each call in that turn, dropped by `on_turn_complete` (or a
session boundary) so the next turn selects afresh.

The adapter is written against `agent.context_engine.ContextEngine` as it
exists on this box (2026-12-03); the import is guarded so the module can be
loaded and unit-tested without the host present.
"""

from __future__ import annotations

import copy
import json
import os
import time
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

# Host tool registries (agent_init -> tools/mcp_tool_agent._reinject_post_build_tools)
# read `schema.get("name")` off the raw schema. A wrapped OpenAI
# {"type": "function", "function": {...}} form reads as name "" and the tool is
# dropped silently, so the schema is the flat {name, description, parameters}
# shape the host's own tools use.
TOOL_SCHEMA = {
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


def _turn_key(text, conversation_messages):
    """Name the turn a selection belongs to.

    The host clones the incoming user message for every call, so identity is
    useless. The text is stable across the turn's calls, and the count of user
    messages in the conversation grows exactly once per turn -- tool results
    and assistant turns never change it, so the key holds for the whole turn
    and differs on the next one.
    """
    n_users = 0
    if isinstance(conversation_messages, list):
        n_users = sum(
            1 for m in conversation_messages
            if isinstance(m, dict) and m.get("role") == "user"
        )
    return (text, n_users)


def _default_trace_path():
    """Where decisions are logged: next to the ledger, never inside the vault."""
    env = os.environ.get("CORVID_TRACE")
    if env:
        return env
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".corvid", "trace.jsonl")


def _default_inner(model, context_length, base_dir="", api_key="", provider="", api_mode=""):
    """A built-in ContextCompressor running the host's default compression policy.

    Mirrors DEFAULT_CONFIG["compression"]: threshold 0.50, protect_last_n 20,
    target_ratio 0.20, lean tail. Returns None if the host tree is not present.
    """
    try:  # pragma: no cover - host import
        from agent.context_compressor import ContextCompressor
    except Exception:
        return None
    try:  # pragma: no cover - host import
        return ContextCompressor(
            model=model,
            threshold_percent=0.50,
            protect_first_n=3,
            protect_last_n=20,
            summary_target_ratio=0.20,
            base_url=base_dir,
            api_key=api_key,
            provider=provider,
            api_mode=api_mode,
            config_context_length=context_length or None,
            tail_mode="lean",
        )
    except Exception:
        return None


def _degraded_compress(messages, protect_first_n=3, protect_last_n=6):
    """Last-resort compaction: keep the head and the tail, elide the middle.

    Only used when no inner compressor could be built. It cannot summarise,
    but it guarantees the request still fits rather than growing to a provider
    error -- an engine that fails to compact is worse than no engine.
    """
    if not isinstance(messages, list) or len(messages) <= protect_first_n + protect_last_n + 1:
        return messages
    sys_msgs = [m for m in messages[:1] if isinstance(m, dict) and m.get("role") == "system"]
    rest = messages[len(sys_msgs):]
    head = rest[:protect_first_n]
    tail = rest[-protect_last_n:]
    dropped = len(rest) - len(head) - len(tail)
    note = {
        "role": "user",
        "content": (
            f"[corvid: {dropped} earlier messages elided by the fallback compactor "
            "because no summary engine was available]"
        ),
    }
    return sys_msgs + head + [note] + tail


class CorvidEngine(_Base):
    name = "corvid"

    def __init__(self, inner=None, ledger_path=None, min_score=None, limit=2, enabled=True,
                 auto_inner=True, trace_path=None):
        self.inner = inner
        self.auto_inner = auto_inner
        self.inner_error = None
        self.trace_path = trace_path or _default_trace_path()
        self.ledger_path = ledger_path or os.environ.get(
            "CORVID_LEDGER", os.path.expanduser("~/.corvid/ledger.db")
        )
        self.limit = limit
        self.min_score = askmod.MIN_SCORE if min_score is None else min_score
        self.enabled = enabled
        self._con = None
        self.injected = 0
        self.silent = 0
        self.reused = 0
        self.last_error = None
        # Per-turn memo (see module docstring). `_turn_key` is None outside a
        # turn, so the first request of every turn selects afresh.
        self._memo_key = None
        self._memo = None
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
        if self.threshold_tokens and (prompt_tokens or self.last_prompt_tokens or 0) >= self.threshold_tokens:
            return True
        return False

    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context=""):
        if self.inner is not None:
            return self.inner.compress(
                messages, current_tokens=current_tokens, focus_topic=focus_topic,
                force=force, memory_context=memory_context,
            )
        self.compression_count += 1
        return _degraded_compress(messages, self.protect_first_n, self.protect_last_n)

    def on_session_start(self, session_id, **kwargs):
        self._con = None
        self._memo_key = None
        self._memo = None
        if self.inner is not None:
            self.inner.on_session_start(session_id, **kwargs)

    def on_session_end(self, session_id, messages):
        if self.inner is not None:
            self.inner.on_session_end(session_id, messages)
        self._con = None
        self._memo_key = None
        self._memo = None

    def on_session_reset(self):
        self._memo_key = None
        self._memo = None
        if self.inner is not None:
            self.inner.on_session_reset()

    def on_turn_complete(self, messages, usage=None, **kwargs):
        # Turn boundary: the next request belongs to a new turn and must be
        # allowed to select for itself.
        self._memo_key = None
        self._memo = None
        inner_hook = getattr(self.inner, "on_turn_complete", None)
        if inner_hook is not None:
            return inner_hook(messages, usage=usage, **kwargs)

    def should_compress_preflight(self, messages):
        if self.inner is not None:
            return self.inner.should_compress_preflight(messages)
        return False

    def should_defer_preflight_to_real_usage(self, rough_tokens):
        if self.inner is not None:
            return self.inner.should_defer_preflight_to_real_usage(rough_tokens)
        return False

    def should_compress_info(self, prompt_tokens=None):
        if self.inner is not None:
            return self.inner.should_compress_info(prompt_tokens)
        return self.should_compress(prompt_tokens), None

    def prune_tool_results_only(self, messages, current_tokens=None, **kwargs):
        if self.inner is not None:
            return self.inner.prune_tool_results_only(messages, current_tokens, **kwargs)
        return messages, 0

    def update_model(self, model, context_length, base_url="", api_key="", provider="", api_mode=""):
        """Recompute the budget; build the built-in compressor on first use.

        Registered as a plugin, Corvid *is* the active engine, so it has to hold
        a working compaction policy of its own. The host calls this with the
        model it resolved, which is the earliest moment a `ContextCompressor`
        can be constructed faithfully -- so the decorator builds one here,
        mirroring the host defaults, and delegates compression to it.
        """
        _Base.update_model(self, model, context_length, base_url=base_url,
                           api_key=api_key, provider=provider, api_mode=api_mode)
        if self.inner is None and self.auto_inner:
            self.inner = _default_inner(model, context_length, base_url, api_key, provider, api_mode)
            self.inner_error = None if self.inner is not None else "ContextCompressor unavailable"
        if self.inner is not None:
            self.inner.update_model(model, context_length, base_url=base_url,
                                    api_key=api_key, provider=provider, api_mode=api_mode)
            self.threshold_tokens = getattr(self.inner, "threshold_tokens", self.threshold_tokens)

    def clone_for_agent(self):
        """Each agent needs its own engine; share nothing mutable."""
        inner = None
        if self.inner is not None:
            try:
                inner = self.inner.clone_for_agent()
            except Exception:
                inner = copy.deepcopy(self.inner)
        return CorvidEngine(inner=inner, ledger_path=self.ledger_path, min_score=self.min_score,
                            limit=self.limit, enabled=self.enabled, auto_inner=self.auto_inner)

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

        msgs = list(base if base is not None else request_messages)

        # Same turn, already decided: reuse the decision instead of querying
        # the ledger again for every provider call in a tool loop.
        key = _turn_key(text, conversation_messages)
        if key == self._memo_key and self._memo is not None:
            self.reused += 1
            memo = self._memo
            self._trace(text, memo["result"], bool(memo["block"]), memo["block"], reuse=True)
            return self._inject(msgs, memo["block"]) if memo["block"] else base

        try:
            result = askmod.ask(self.ledger_path, text, limit=self.limit, min_score=self.min_score)
        except Exception as exc:  # never break a request over memory
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._memo_key = None
            self._memo = None
            return base

        if result["status"] == "silence":
            self.silent += 1
            self._memo_key = key
            self._memo = {"result": result, "block": ""}
            self._trace(text, result, False)
            return base

        block = self._render_block(result)
        self.injected += 1
        self._memo_key = key
        self._memo = {"result": result, "block": block}
        self._trace(text, result, True, block)
        return self._inject(msgs, block)

    @staticmethod
    def _strip_block(content):
        """Drop a block this engine already appended to a system prompt."""
        if BLOCK_HEADER in content and BLOCK_FOOTER in content:
            start = content.index(BLOCK_HEADER)
            end = content.index(BLOCK_FOOTER, start) + len(BLOCK_FOOTER)
            return content[:start] + content[end:]
        return content

    def _inject(self, msgs, block):
        if msgs and msgs[0].get("role") == "system":
            head = dict(msgs[0])
            head["content"] = self._strip_block(head.get("content") or "") + BLOCK_HEADER + block + BLOCK_FOOTER
            msgs[0] = head
        else:
            msgs.insert(0, {"role": "system", "content": BLOCK_HEADER + block + BLOCK_FOOTER})
        return msgs

    def _trace(self, text, result, injected, block="", reuse=False):
        """Append one JSON line per decision; this is how a live run is proved."""
        if not self.trace_path:
            return
        try:
            from .redact import redact
            rec = {
                "ts": time.time(),
                "incoming": redact(text[:200])[0],
                "status": result.get("status"),
                "injected": bool(injected),
                "hits": [
                    {"episode": h.get("id"), "tool": h.get("tool"),
                     "outcome": h.get("outcome"), "score": h.get("score"),
                     "artifact": h.get("matched"), "freshness": h.get("freshness"),
                     "provenance": f"session {h.get('session_id')} msg {h.get('msg_id')} "
                                   f"call {h.get('call_id')}"}
                    for h in result.get("hits", [])
                ],
                "block_chars": len(block),
            }
            if reuse:
                rec["reuse"] = True
            parent = os.path.dirname(self.trace_path)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with open(self.trace_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception as exc:
            # Never break a request over logging -- but never lose the reason either.
            self.trace_error = f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _render_block(result):
        out = []
        for h in result["hits"]:
            art = h.get("matched") or (h["artifacts"][0] if h["artifacts"] else ("?", "?"))
            line = f"- {h['tool']} on {art[0]}:{art[1]} -> {h['outcome']}"
            if h.get("freshness"):
                line += f"; source {h.get('src_path')} {h['freshness']} ({h['freshness_detail']})"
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
            "reused": self.reused,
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
