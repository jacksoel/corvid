"""Ask: the selector. Turn a question into ranked, provenance-carrying episodes.

Silence is an output. If nothing in the ledger clears the evidence floor,
`ask` says so and exits 0 -- a memory tier that always has an answer is
indistinguishable from one that invents them.

Freshness is conditional. A replayed file episode carries the mtime captured
at ingest; at ask time the file is stat'd again. Four verdicts:
  unchanged     mtime equal, and the file predated the call -> still describes it
  changed       mtime differs, or the file was written after the call, so the
                excerpt is history rather than the current file
  missing       the file is gone
  unknown       no mtime was captured for the source
"""

import json
import os
import re
import time

from . import artifact, ledger

STOP = {
    "the", "and", "for", "what", "when", "where", "which", "that", "this", "with",
    "did", "does", "was", "were", "how", "why", "who", "about", "from", "have",
    "had", "has", "not", "but", "you", "your", "our", "its", "it's", "into",
    "then", "than", "them", "they", "there", "here", "last", "again", "before",
    "after", "should", "would", "could", "can", "any", "all", "out", "get",
    "got", "one", "two", "say", "said", "tell", "know", "like", "make", "made",
    "was", "been", "were", "will", "still", "ever", "done", "work", "worked",
}

MIN_SCORE = 3


def _words(q):
    return [
        w.lower()
        for w in re.findall(r"[A-Za-z0-9_.-]{3,}", q)
        if w.lower() not in STOP
    ]


def _basename(key):
    return key.rstrip("/").rsplit("/", 1)[-1]


def freshness(ep):
    """(verdict, detail) for a file episode, or (None, None).

    Backfill cannot attribute a file's mtime to the moment of the call: if the
    file was written *after* the call, the stored excerpt describes an older
    version, and that is reported as `changed` -- the ledger was honest about
    what it could not witness rather than pretending the copy is current.
    """
    path = ep.get("src_path")
    if not path:
        return None, None
    real = os.path.expanduser(path.replace("$HOME", os.path.expanduser("~")))
    stored = ep.get("src_mtime")
    if stored is None:
        return "unknown", "no mtime captured for this source"
    if not os.path.exists(real):
        return "missing", f"{path} no longer exists"
    try:
        cur = os.stat(real).st_mtime
    except OSError as exc:
        return "missing", str(exc)
    if abs(cur - stored) >= 1.0:
        return "changed", f"{path} modified {cur - stored:+.0f}s after ingest"
    if not ep.get("mtime_verifiable"):
        return "changed", (
            f"{path} was written after this call, so the excerpt may predate "
            "the current file"
        )
    return "unchanged", f"{path} unchanged since the call"


def _candidates(con, arts, words, since_days=None, tool=None):
    clauses, params = [], []
    for kind, key in arts:
        clauses.append("a.key LIKE ?")
        params.append(f"%{key}%")
        base = _basename(key)
        if base and base != key:
            clauses.append("a.key LIKE ?")
            params.append(f"%{base}%")
        params.append(f"%{key}%")
        clauses.append("e.payload_excerpt LIKE ?")
    for w in words[:8]:
        clauses.append("e.payload_excerpt LIKE ?")
        params.append(f"%{w}%")
    if not clauses:
        return []

    where = "(" + " OR ".join(clauses) + ")"
    if since_days:
        where += " AND e.ts >= ?"
        params.append(time.time() - since_days * 86400)
    if tool:
        where += " AND e.tool = ?"
        params.append(tool)

    sql = f"""SELECT DISTINCT e.id, e.session_id, e.source, e.msg_id, e.call_id, e.ts,
                     e.tool, e.outcome, e.rule, e.payload_excerpt, e.exit_code,
                     e.src_path, e.src_mtime, e.mtime_at_ingest, e.mtime_verifiable,
                     e.redactions, e.ambiguous, e.payload_bytes
              FROM episodes e
              LEFT JOIN episode_artifacts a ON a.episode_id = e.id
              WHERE {where}
              ORDER BY e.ts DESC
              LIMIT 400"""
    rows = [dict(r) for r in con.execute(sql, params)]
    if not rows:
        return []

    ids = [r["id"] for r in rows]
    q = ",".join("?" * len(ids))
    per = {}
    for a in con.execute(
        f"SELECT episode_id, kind, key FROM episode_artifacts WHERE episode_id IN ({q}) "
        "ORDER BY episode_id, rowid", ids
    ):
        per.setdefault(a["episode_id"], []).append((a["kind"], a["key"]))
    for r in rows:
        r["artifacts"] = per.get(r["id"], [])
    return rows


def best_artifact(row, arts, words):
    """Which of this episode's artifacts the question is actually about."""
    keys = row["artifacts"]
    excerpt = (row["payload_excerpt"] or "").lower()
    best, best_s = None, -1
    for kind, key in keys:
        k, base = key.lower(), _basename(key.lower())
        s = 0
        for qk, qv in arts:
            ql = qv.lower()
            if qk == kind and ql == k:
                s += 6
            elif ql == k or (base and base == _basename(ql)):
                s += 5
            elif ql in k:
                s += 4
        for w in words:
            if w in k:
                s += 2
        if s > best_s:
            best, best_s = (kind, key), s
    if best is None and keys:
        best = keys[0]
    return best or ("?", "?")


def score(row, arts, words, query_norm=""):
    s = 0
    anchored = False
    keys = [f"{k}:{v}" for k, v in row["artifacts"]]
    lower_keys = " ".join(keys).lower()
    excerpt = (row["payload_excerpt"] or "").lower()
    word_hits = 0
    for kind, key in arts:
        k = key.lower()
        base = _basename(k)
        if any(v.lower() == k for v in keys):
            s += 6
            anchored = True
        elif k in lower_keys:
            s += 5
            anchored = True
        elif base and base in lower_keys:
            s += 4
            anchored = True
        elif base and base in excerpt:
            s += 2
    for w in words:
        if w in lower_keys:
            s += 3
            word_hits += 1
        elif w in excerpt:
            s += 1
    # An episode is evidence *about* something only when the question and the
    # episode share an artifact, or name it in at least two words. Prose overlap
    # alone ("line", "tools", "record") produces confident-looking false alarms,
    # and a false alarm costs more than a miss here.
    if word_hits >= 2:
        anchored = True
    row["anchored"] = anchored
    if row["outcome"] == "error":
        s += 2
    # The transcript is not evidence about the world: a payload that merely
    # contains the question verbatim is the seat reading its own conversation.
    if query_norm and len(query_norm) >= 12 and query_norm in excerpt:
        s -= 4
        row["echo"] = True
    return s


def ask(ledger_path, query, limit=5, since_days=None, tool=None, min_score=MIN_SCORE):
    con = ledger.connect(ledger_path, readonly=True)
    arts = artifact.from_text(query)
    words = _words(query)
    rows = _candidates(con, arts, words, since_days, tool)
    total = con.execute("SELECT COUNT(*) c FROM episodes").fetchone()["c"]

    qnorm = re.sub(r"\s+", " ", query.strip().lower())
    for r in rows:
        r["score"] = score(r, arts, words, qnorm)
        r["matched"] = best_artifact(r, arts, words)
    rows = [r for r in rows if r.get("anchored") and r["score"] >= min_score]
    rows.sort(key=lambda r: (r["score"], r["ts"]), reverse=True)

    picked, seen_primary = [], set()
    for r in rows:
        prim = r["matched"]
        if prim in seen_primary:
            continue
        seen_primary.add(prim)
        verdict, detail = freshness(r)
        r["freshness"], r["freshness_detail"] = verdict, detail
        picked.append(r)
        if len(picked) >= limit:
            break

    result = {
        "query": query,
        "status": "hits" if picked else "silence",
        "episodes_in_ledger": total,
        "candidates_scanned": len(rows),
        "artifacts_parsed": [{"kind": k, "key": v} for k, v in arts],
        "hits": picked,
    }
    con.close()
    return result


def _fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def render(result, max_lines=8):
    if result["status"] == "silence":
        q = result["query"]
        return (
            f'corvid: no episode matched "{q}"\n'
            f"  {result['episodes_in_ledger']} episodes in the ledger; "
            "nothing cleared the evidence floor.\n"
            "  Silence is an answer: this seat's record does not cover it.\n"
        )
    out = []
    for h in result["hits"]:
        art = h.get("matched") or (h["artifacts"][0] if h["artifacts"] else ("?", "?"))
        out.append(
            f"#{h['id']}  {_fmt_ts(h['ts'])}  {h['tool']}  {h['outcome']}  "
            f"[{h['rule']}]  score {h['score']}"
        )
        out.append(
            f"    provenance: session {h['session_id']} msg {h['msg_id']} "
            f"({h['source']}) call {h['call_id'] or '-'}"
        )
        out.append(f"    artifact: {art[0]}:{art[1]}")
        others = [a for a in h["artifacts"] if a != art][:3]
        if others:
            out.append("    also: " + ", ".join(f"{k}:{v}" for k, v in others))
        if h.get("freshness"):
            out.append(f"    freshness of {h['src_path']}: {h['freshness']} — {h['freshness_detail']}")
        flags = []
        if h["ambiguous"]:
            flags.append("ambiguous result set in transcript")
        if h["redactions"]:
            flags.append(f"{h['redactions']} secret(s) redacted")
        if flags:
            out.append("    flags: " + "; ".join(flags))
        body = (h["payload_excerpt"] or "").strip().splitlines()[:max_lines]
        for ln in body:
            out.append("    | " + ln[:200])
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def dumps(result):
    return json.dumps(result, indent=2, ensure_ascii=False)
