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

# Each pass gets its own window, and the windows are arguments rather than
# literals in the SQL. Pass A sees only artifact matches, which are rare and
# specific, and is a candidate window rather than a result window: ask() scores
# and ranks every row the pass returns. The window must therefore cover the
# artifact's whole history, or ORDER BY e.ts DESC LIMIT would let the newest
# rows of a heavily used artifact (e.g. a bin script with 1163 episodes) crowd
# out older evidence before it is ever scored. At 5000 the heaviest artifact in
# the 63k-episode ledger fits with 4x headroom; every row the pass returns is
# anchored by its key clause, so widening adds no unanchored rows and the
# MIN_SCORE admission floor still applies. Pass B has a wide tier keyed on rows
# carrying at least two distinct question words (WORD_WINDOW), and a recency
# fallback for one-word rows (WORD_FALLBACK, the width the single window used
# to have).
ARTIFACT_WINDOW = 5000
WORD_WINDOW = 2000
WORD_FALLBACK = 400


# The harness wraps a Rakazo turn in tagged blocks: <conversation_context>
# (reminder preamble) and <current_time> (date/time boilerplate), then appends a
# plain-text "Current turn data from Rakazo (JSON)" section. None of it is the
# user's question, and all of it is dense with words/artifacts ("current",
# "time", "user", "memory.md", ports from timestamps) that used to win slots and
# anchors away from the question itself.
_PREAMBLE_TAGS = ("conversation_context", "current_time")
_PREAMBLE_STRIPPERS = tuple(
    (
        re.compile(rf"<{tag}>.*?</{tag}>", re.IGNORECASE | re.DOTALL),
        re.compile(rf"<{tag}>.*\Z", re.IGNORECASE | re.DOTALL),
    )
    for tag in _PREAMBLE_TAGS
)
_TURN_DATA = re.compile(
    r"Current\s+turn\s+data\s+from\s+Rakazo\s*\(JSON\)", re.IGNORECASE
)


def _strip_preamble(q):
    """Drop the Rakazo turn envelope, leaving only the user's own words.

    Removes every <conversation_context> and <current_time> block (each
    case-insensitive, DOTALL; an unclosed opening tag strips through the end of
    the string), then cuts the trailing "Current turn data from Rakazo (JSON)"
    section and everything after it.

    A Rakazo turn arrives wrapped in that boilerplate, and its vocabulary used to
    fill all eight word-pass slots (and inject wrapper paths such as
    `/conversation_context`, `/current_time`, `MEMORY.md` as artifacts) so the
    real question never reached the query and the ask answered with unrelated
    episodes. Bare questions pass through unchanged.
    """
    q = q or ""
    for block, unclosed in _PREAMBLE_STRIPPERS:
        q = unclosed.sub(" ", block.sub(" ", q))
    cut = _TURN_DATA.search(q)
    if cut:
        q = q[:cut.start()]
    return q


def _words(q):
    seen, words = set(), []
    for w in re.findall(r"[A-Za-z0-9_.-]{3,}", _strip_preamble(q)):
        wl = w.lower()
        if wl in STOP or wl in seen:
            continue
        seen.add(wl)
        words.append(wl)
    return words


def _basename(key):
    return key.rstrip("/").rsplit("/", 1)[-1]


def _age(seconds):
    """Compact human age for a changed file ('45s', '12m 30s', '3h 05m', '2d 04h')."""
    s = abs(int(round(seconds)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h {(s % 3600) // 60:02d}m"
    return f"{s // 86400}d {(s % 86400) // 3600:02d}h"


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
    # Age of the change, measured from the episode's own timestamp to the file
    # mtime this check already read -- no second stat, no clock read.
    age = cur - ep.get("ts", cur)
    if abs(cur - stored) >= 1.0:
        return "changed", (
            f"{path} modified {cur - stored:+.0f}s after ingest "
            f"(changed {_age(age)} after this episode)"
        )
    if not ep.get("mtime_verifiable"):
        return "changed", (
            f"{path} was written after this call (changed {_age(age)} after "
            "this episode), so the excerpt may predate the current file"
        )
    return "unchanged", f"{path} unchanged since the call"


_EP_COLS = """e.id, e.session_id, e.source, e.msg_id, e.call_id, e.ts,
              e.tool, e.outcome, e.rule, e.payload_excerpt, e.exit_code,
              e.src_path, e.src_mtime, e.mtime_at_ingest, e.mtime_verifiable,
              e.redactions, e.ambiguous, e.payload_bytes"""


def _like(text):
    """Escape LIKE metacharacters so an artifact key matches itself."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _anchor_clauses(arts, collapse=False):
    """Clauses matching the artifact key itself, anchored at a path boundary.

    `.obsidian/app.json` is why the match cannot be a bare substring: a
    question about `app.js` matched it, and admission returned config files
    for a question about a viewer. The key must equal the artifact or end at
    `/` + artifact.
    """
    seen, clauses, params = set(), [], []
    for _kind, key in arts:
        k = key.rstrip("/")
        if not k:
            continue
        if collapse:
            k = _basename(k)
        if not k or k in seen:
            continue
        seen.add(k)
        esc = _like(k)
        clauses.append("(a.key = ? OR a.key LIKE ? ESCAPE '\\')")
        params.extend([esc, "%/" + esc])
    return clauses, params


def _filters(since_days=None, tool=None):
    sql, params = "", []
    if since_days:
        sql += " AND e.ts >= ?"
        params.append(time.time() - since_days * 86400)
    if tool:
        sql += " AND e.tool = ?"
        params.append(tool)
    return sql, params


def _attach(con, rows):
    if not rows:
        return rows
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


def _artifact_window(con, clauses, params, fsql, fparams, window):
    return [dict(r) for r in con.execute(
        f"""SELECT DISTINCT {_EP_COLS}
              FROM episodes e
              LEFT JOIN episode_artifacts a ON a.episode_id = e.id
              WHERE ({" OR ".join(clauses)}){fsql}
              ORDER BY e.ts DESC
              LIMIT ?""",
        params + fparams + [window],
    )]


def _artifact_pass(con, arts, since_days=None, tool=None, window=ARTIFACT_WINDOW):
    """Pass A: the episodes that carry the artifact the question names.

    An artifact match is evidence on its own, so this pass has its own window
    and never competes for slots with recent sessions that merely share a word
    with the question. That competition is what buried the EWCHEC work: the
    plan note and the viewer sat under 400 newer episodes containing "build".
    The window is wide enough to span the artifact's whole history, because the
    ranking happens on the returned candidates in ask(): a narrow recency
    LIMIT here would hide older evidence about a frequently touched artifact
    before score() ever saw it.
    """
    clauses, params = _anchor_clauses(arts)
    if not clauses:
        return []
    fsql, fparams = _filters(since_days, tool)
    rows = _artifact_window(con, clauses, params, fsql, fparams, window)
    if rows:
        return _attach(con, rows)
    # The ledger may hold the file under a shorter key than the question named
    # (a bare `app.js` for a `$HOME/.../app.js`); try the basenames once before
    # falling through to the word pass.
    clauses, params = _anchor_clauses(arts, collapse=True)
    if not clauses:
        return []
    return _attach(con, _artifact_window(con, clauses, params, fsql, fparams, window))


def _word_pass(con, words, since_days=None, tool=None, window=WORD_WINDOW,
               fallback=WORD_FALLBACK):
    """Pass B: the word search, for questions that name no artifact we hold.

    Two tiers. The wide tier keeps rows carrying at least two distinct question
    words, ordered by coverage then recency, so an older episode that shares
    two words cannot be crowded out by newer rows carrying the same words. The
    fallback tier keeps the previous recency window for rows that carry only
    one question word.

    Uses the FTS5 word index when the ledger has one (token-boundary matching);
    an older ledger copy without the table falls back to substring LIKE.
    """
    if ledger.has_fts(con):
        return _word_pass_fts(con, words, since_days, tool, window, fallback)
    return _word_pass_like(con, words, since_days, tool, window, fallback)


def _word_pass_like(con, words, since_days=None, tool=None, window=WORD_WINDOW,
                    fallback=WORD_FALLBACK):
    """Legacy substring path, kept for ledgers with no FTS5 index."""
    ws = words[:8]
    if not ws:
        return []
    hits = " + ".join(["CASE WHEN e.payload_excerpt LIKE ? THEN 1 ELSE 0 END"] * len(ws))
    match = "(" + " OR ".join(["e.payload_excerpt LIKE ?"] * len(ws)) + ")"
    fsql, fparams = _filters(since_days, tool)
    ph = [f"%{w}%" for w in ws]
    sql = f"""SELECT {_EP_COLS}, ({hits}) AS word_hits
              FROM episodes e
              WHERE {match} AND ({hits}) >= 2{fsql}
              ORDER BY word_hits DESC, e.ts DESC
              LIMIT ?"""
    rows = [dict(r) for r in con.execute(sql, ph * 3 + fparams + [window])]
    remaining = min(fallback, window - len(rows))
    if remaining > 0:
        sql = f"""SELECT {_EP_COLS}, ({hits}) AS word_hits
                  FROM episodes e
                  WHERE {match} AND ({hits}) < 2{fsql}
                  ORDER BY e.ts DESC
                  LIMIT ?"""
        rows += [dict(r) for r in con.execute(sql, ph * 3 + fparams + [remaining])]
    for r in rows:
        r.pop("word_hits", None)
    return _attach(con, rows)


def _fts_phrase(word):
    """FTS5 phrase for one question word, split the way unicode61 tokenizes.

    `app.js` becomes "app js" (two adjacent tokens), `corvid-refresh` becomes
    "corvid refresh"; a bare `app` stays a one-token phrase and therefore
    matches the token app, never the token application.
    """
    toks = re.findall(r"[A-Za-z0-9]+", (word or "").lower())
    if not toks:
        return None
    return '"' + " ".join(toks) + '"'


def _word_pass_fts(con, words, since_days=None, tool=None, window=WORD_WINDOW,
                   fallback=WORD_FALLBACK):
    """Word pass over the FTS5 index with the same two-tier semantics."""
    ws = words[:8]
    phrases = [p for p in (_fts_phrase(w) for w in ws) if p]
    if not phrases:
        return []
    fsql, fparams = _filters(since_days, tool)
    union = "\nUNION ALL\n".join(
        "SELECT rowid AS id, 1 AS h FROM episode_fts WHERE episode_fts MATCH ?"
        for _ in phrases
    )
    # Materialize coverage once; both tiers read it instead of re-running the
    # FTS queries (a common token like "status" matches ~25k episodes).
    con.execute("DROP TABLE IF EXISTS temp._corvid_word_hits")
    con.execute(
        "CREATE TEMP TABLE _corvid_word_hits (id INTEGER PRIMARY KEY, h INTEGER)"
    )
    try:
        con.execute(
            f"INSERT INTO _corvid_word_hits(id, h) "
            f"SELECT id, SUM(h) FROM (\n{union}\n) GROUP BY id",
            phrases,
        )
        base = f"""SELECT {_EP_COLS}, w.h AS word_hits
FROM _corvid_word_hits w JOIN episodes e ON e.id = w.id
WHERE 1=1{fsql}"""
        sql = f"""{base} AND w.h >= 2
ORDER BY w.h DESC, e.ts DESC
LIMIT ?"""
        rows = [dict(r) for r in con.execute(sql, fparams + [window])]
        remaining = min(fallback, window - len(rows))
        if remaining > 0:
            sql = f"""{base} AND w.h < 2
ORDER BY e.ts DESC
LIMIT ?"""
            rows += [dict(r) for r in con.execute(sql, fparams + [remaining])]
    finally:
        con.execute("DROP TABLE IF EXISTS temp._corvid_word_hits")
    for r in rows:
        r.pop("word_hits", None)
    return _attach(con, rows)


def _candidates(con, arts, words, since_days=None, tool=None,
                artifact_window=ARTIFACT_WINDOW, word_window=WORD_WINDOW):
    """Admission candidates: artifact-strict first, the word search as fallback.

    Pass B runs only when pass A finds nothing -- either the question names no
    artifact, or the ledger holds none of the ones it names.
    """
    rows = _artifact_pass(con, arts, since_days, tool, artifact_window) if arts else []
    if not rows:
        rows = _word_pass(con, words, since_days, tool, word_window)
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


def ask(ledger_path, query, limit=5, since_days=None, tool=None, min_score=MIN_SCORE,
        artifact_window=ARTIFACT_WINDOW, word_window=WORD_WINDOW):
    con = ledger.connect(ledger_path, readonly=True)
    # Everything below reads the question itself, never the Rakazo envelope:
    # the wrapper's paths ("/current_time", "MEMORY.md") are not artifacts the
    # question names, and its verbatim text is not the user's echo.
    question = _strip_preamble(query)
    arts = artifact.from_text(question)
    words = _words(question)
    rows = _candidates(con, arts, words, since_days, tool, artifact_window, word_window)
    total = con.execute("SELECT COUNT(*) c FROM episodes").fetchone()["c"]

    qnorm = re.sub(r"\s+", " ", question.strip().lower())
    for r in rows:
        r["score"] = score(r, arts, words, qnorm)
        r["matched"] = best_artifact(r, arts, words)
    rows = [r for r in rows if r.get("anchored") and r["score"] >= min_score]
    rows.sort(key=lambda r: (r["score"], r["ts"]), reverse=True)

    # Tie-break, equal score only: an episode whose cited file is still
    # unchanged outranks one whose file has changed since the episode was
    # recorded (non-file, missing and unknown keep the recency order they had).
    # Bands are walked in score order and the freshness check runs only on rows
    # in a tied band that is actually reached before `limit` is filled, and
    # once per row; no extra stat is made for the label.
    picked, seen_primary = [], set()
    i = 0
    while i < len(rows) and len(picked) < limit:
        s = rows[i]["score"]
        j = i
        while j < len(rows) and rows[j]["score"] == s:
            j += 1
        band, i = rows[i:j], j
        memo = {}
        if len(band) > 1:
            for r in band:
                memo[id(r)] = freshness(r)
            ordered = ([r for r in band if memo[id(r)][0] == "unchanged"]
                       + [r for r in band if memo[id(r)][0] != "unchanged"])
        else:
            ordered = band
        for r in ordered:
            prim = r["matched"]
            if prim in seen_primary:
                continue
            seen_primary.add(prim)
            verdict, detail = memo.get(id(r)) or freshness(r)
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
