"""Ingest: read a Hermes transcript read-only, write episodes into the ledger.

The source database is opened `mode=ro`. Corvid never writes to the seat's
state.db: it reads messages, pairs each assistant tool call with its result
row, gates the pair, and writes its own file.

Pairing is per session because `tool_call_id` is not unique in the source
(3,255 ids carry more than one result row). When a call has more than one
result row, the latest is stored and the episode is marked `ambiguous`, so a
later replay can say the transcript itself was uncertain about the outcome.
"""

import json
import os
import re
import sqlite3
import sys

from . import artifact, gate, ledger, redact

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
EXIT_JSON = re.compile(r'"exit_code"\s*:\s*(-?\d+)')
EXIT_TEXT = re.compile(r"(?i)\bexit(?:\s+code|\s+status)?\s*[:=]?\s*(-?\d+)\b")
EXCERPT_CHARS = 1600


def parse_exit_code(payload):
    m = EXIT_JSON.search(payload or "")
    if m:
        return m.group(1)
    m = EXIT_TEXT.search((payload or "")[:400])
    return m.group(1) if m else None


def clean(payload):
    text = ANSI.sub("", payload or "")
    text, n = redact.redact(text)
    return text.strip()[:EXCERPT_CHARS], n


def canonical_source(src_db):
    """Stable identity for one transcript store (resolves ~ and symlinks).

    One ledger can be shared by several Hermes profiles, and each profile's
    state.db has its own message-id sequence, so the high-water mark is kept
    per source under meta `high_water_id:<canonical path>`.
    """
    return os.path.realpath(os.path.expanduser(src_db))


def read_high_water(lcon, src_db):
    """High-water message id for this source, migrating older ledgers.

    Ledgers written before per-source marks held one global `high_water_id`
    plus the `source_db` that owned it. That value is honoured only for that
    store; every other store starts at 0, and a rescan is idempotent because
    ekey is session_id:msg_id.
    """
    canon = canonical_source(src_db)
    v = ledger.get_meta(lcon, f"high_water_id:{canon}")
    if v is not None:
        return int(v or 0)
    legacy_src = ledger.get_meta(lcon, "source_db")
    if legacy_src and canonical_source(legacy_src) == canon:
        return int(ledger.get_meta(lcon, "high_water_id", "0") or 0)
    return 0


def load_sessions(scon, since_id):
    q = """SELECT s.id, s.source FROM sessions s
           WHERE EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id AND m.id > ?)
           ORDER BY s.id"""
    return scon.execute(q, (since_id,)).fetchall()


def ingest(src_db, ledger_path, since_id=None, limit_sessions=None, verbose=True,
           record_skips=False):
    """Ingest one transcript store into the ledger.

    since_id=None (the default) resumes from this source's own high-water
    mark; since_id=0 rescans the whole store from message 1; a positive value
    starts at that message id (or just below it with record_skips).
    """
    lcon = ledger.connect(ledger_path)
    hw = read_high_water(lcon, src_db)
    if since_id is not None:
        hw = max(0, since_id - 1) if record_skips else since_id
    scon = sqlite3.connect(f"file:{os.path.abspath(src_db)}?mode=ro", uri=True, timeout=60)
    scon.row_factory = sqlite3.Row

    sessions = load_sessions(scon, hw)
    if limit_sessions:
        sessions = sessions[:limit_sessions]

    n_sessions = n_calls = n_ep = n_skip = n_orphan = n_ambig = 0
    max_id = hw
    rules = {}
    errors = 0

    for srow in sessions:
        sid, source = srow["id"], srow["source"]
        rows = scon.execute(
            """SELECT id, role, content, tool_call_id, tool_calls, tool_name, timestamp
               FROM messages WHERE session_id = ? ORDER BY id""",
            (sid,),
        ).fetchall()
        n_sessions += 1
        pending = {}
        results = {}
        for r in rows:
            max_id = max(max_id, r["id"])
            if r["role"] == "assistant" and r["tool_calls"]:
                try:
                    calls = json.loads(r["tool_calls"])
                except Exception:
                    errors += 1
                    continue
                if isinstance(calls, dict):
                    calls = [calls]
                for c in calls or []:
                    fn = (c or {}).get("function") or {}
                    cid = c.get("id") or c.get("tool_call_id") or ""
                    pending[cid] = {
                        "tool": fn.get("name") or "",
                        "args": fn.get("arguments") or "",
                        "msg_id": r["id"],
                        "ts": r["timestamp"],
                    }
            elif r["role"] == "tool":
                cid = r["tool_call_id"] or ""
                results.setdefault(cid, []).append(r)

        # Pair in call order, so the ledger's ids follow the transcript.
        for cid, call in sorted(pending.items(), key=lambda kv: (kv[1]["msg_id"], str(kv[0]))):
            n_calls += 1
            res_rows = results.get(cid) or []
            if not res_rows:
                n_orphan += 1
                continue
            r = res_rows[-1]
            ambiguous = len(res_rows) > 1 or len({x["content"] for x in res_rows}) > 1
            n_ambig += int(ambiguous)

            raw = r["content"] or ""
            excerpt, nred = clean(raw)
            payload_bytes = len(raw.encode("utf-8", "ignore"))
            args_text = call["args"] if isinstance(call["args"], str) else json.dumps(call["args"])
            input_bytes = len(args_text.encode("utf-8", "ignore"))
            exit_code = parse_exit_code(raw)

            arts = artifact.from_call(call["tool"], call["args"])
            primary = arts[0] if arts else ("call", "")
            seen = ledger.artifact_seen(lcon, primary[0], primary[1]) if primary[1] else False

            keep, rule = gate.decide(
                call["tool"], args_text, raw,
                exit_code=exit_code,
                input_bytes=input_bytes,
                payload_bytes=payload_bytes,
                artifact_seen=seen,
            )
            if not keep:
                n_skip += 1
                continue

            src_path = src_mtime = mtime_at_ingest = None
            verifiable = False
            for kind, key in arts:
                if kind != "file" or not key:
                    continue
                path = os.path.expanduser(key.replace("$HOME", os.path.expanduser("~")))
                if not os.path.exists(path):
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                src_path = key
                src_mtime = st.st_mtime
                mtime_at_ingest = st.st_mtime
                verifiable = st.st_mtime <= call["ts"] + 1.0
                break

            ep = {
                "ekey": f"{sid}:{r['id']}",
                "session_id": sid,
                "source": source,
                "msg_id": r["id"],
                "call_id": cid,
                "ts": call["ts"],
                "tool": call["tool"] or "?",
                "outcome": "error" if rule == "error" else "ok",
                "rule": rule,
                "input_bytes": input_bytes,
                "payload_bytes": payload_bytes,
                "payload_excerpt": excerpt,
                "exit_code": exit_code,
                "src_path": src_path,
                "src_mtime": src_mtime,
                "mtime_at_ingest": mtime_at_ingest,
                "mtime_verifiable": verifiable,
                "redactions": nred,
                "ambiguous": ambiguous,
                "artifacts": arts,
            }
            eid, inserted = ledger.record(lcon, ep, arts)
            if inserted:
                n_ep += 1
                rules[rule] = rules.get(rule, 0) + 1
        lcon.commit()
        if verbose and n_sessions % 100 == 0:
            print(f"  {n_sessions} sessions, {n_ep} episodes", file=sys.stderr)

    canon = canonical_source(src_db)
    now = ledger.now()
    ledger.set_meta(lcon, f"high_water_id:{canon}", max_id)
    ledger.set_meta(lcon, f"last_ingest:{canon}", now)
    # Legacy single-source keys: kept as "the last store ingested" so a reader
    # that predates per-source marks still sees a coherent source/water pair.
    # New code never watermark-reads them once a per-source key exists.
    ledger.set_meta(lcon, "high_water_id", max_id)
    ledger.set_meta(lcon, "last_ingest_at", now)
    ledger.set_meta(lcon, "source_db", canon)
    lcon.commit()

    out = {
        "sessions_scanned": n_sessions,
        "calls_paired": n_calls,
        "episodes": n_ep,
        "skipped": n_skip,
        "orphan_results": n_orphan,
        "ambiguous": n_ambig,
        "unparsed_tool_calls": errors,
        "by_rule": rules,
        "high_water_id": max_id,
        "ledger": os.path.abspath(ledger_path),
    }
    lcon.close()
    scon.close()
    return out
