"""The ledger: a SQLite file of episodes, keyed by artifact.

Two tables matter. `episodes` holds one row per recorded call, with the
provenance needed to defend it later (session, message, timestamp, tool,
rule, sizes, source mtimes). `episode_artifacts` holds every artifact the
call touched, so a question about a path, a unit or a port finds the episode
even when the path was a side mention rather than the primary subject.
"""

import json
import os
import sqlite3
import time

SCHEMA_VERSION = 1

DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS episodes (
    id               INTEGER PRIMARY KEY,
    ekey             TEXT NOT NULL UNIQUE,
    session_id       TEXT NOT NULL,
    source           TEXT,
    msg_id           INTEGER NOT NULL,
    call_id          TEXT,
    ts               REAL NOT NULL,
    tool             TEXT NOT NULL,
    outcome          TEXT NOT NULL,
    rule             TEXT NOT NULL,
    input_bytes      INTEGER NOT NULL DEFAULT 0,
    payload_bytes    INTEGER NOT NULL DEFAULT 0,
    payload_excerpt  TEXT NOT NULL DEFAULT '',
    exit_code        TEXT,
    src_path         TEXT,
    src_mtime        REAL,
    mtime_at_ingest  REAL,
    mtime_verifiable INTEGER NOT NULL DEFAULT 0,
    redactions       INTEGER NOT NULL DEFAULT 0,
    ambiguous        INTEGER NOT NULL DEFAULT 0,
    artifacts_json   TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_ep_ts      ON episodes(ts);
CREATE INDEX IF NOT EXISTS idx_ep_session ON episodes(session_id, ts);

CREATE TABLE IF NOT EXISTS episode_artifacts (
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    key        TEXT NOT NULL,
    PRIMARY KEY (episode_id, kind, key)
);
CREATE INDEX IF NOT EXISTS idx_ea_key ON episode_artifacts(key);

CREATE TABLE IF NOT EXISTS artifacts (
    kind     TEXT NOT NULL,
    key      TEXT NOT NULL,
    first_ts REAL NOT NULL,
    last_ts  REAL NOT NULL,
    n        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
);
"""


def connect(path, readonly=False):
    if readonly:
        uri = f"file:{os.path.abspath(path)}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=30)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        con = sqlite3.connect(path, timeout=30)
        con.executescript(DDL)
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        con.commit()
    con.row_factory = sqlite3.Row
    return con


def get_meta(con, key, default=None):
    try:
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.DatabaseError:
        return default
    return row["value"] if row else default


def set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(value)))


def artifact_seen(con, kind, key):
    row = con.execute(
        "SELECT 1 FROM artifacts WHERE kind=? AND key=? LIMIT 1", (kind, key)
    ).fetchone()
    return row is not None


def record(con, ep, artifacts):
    """Insert one episode plus its artifacts. Returns (episode_id, inserted)."""
    cur = con.execute(
        """INSERT OR IGNORE INTO episodes
           (ekey, session_id, source, msg_id, call_id, ts, tool, outcome, rule,
            input_bytes, payload_bytes, payload_excerpt, exit_code, src_path,
            src_mtime, mtime_at_ingest, mtime_verifiable, redactions, ambiguous,
            artifacts_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ep["ekey"], ep["session_id"], ep.get("source"), ep["msg_id"], ep.get("call_id"),
            ep["ts"], ep["tool"], ep["outcome"], ep["rule"], ep["input_bytes"],
            ep["payload_bytes"], ep["payload_excerpt"], ep.get("exit_code"),
            ep.get("src_path"), ep.get("src_mtime"), ep.get("mtime_at_ingest"),
            1 if ep.get("mtime_verifiable") else 0, ep.get("redactions", 0),
            1 if ep.get("ambiguous") else 0, json.dumps(ep.get("artifacts", []), ensure_ascii=False),
        ),
    )
    if cur.rowcount == 0:
        return None, False
    eid = cur.lastrowid
    for kind, key in artifacts:
        con.execute(
            "INSERT OR IGNORE INTO episode_artifacts(episode_id, kind, key) VALUES (?,?,?)",
            (eid, kind, key),
        )
        row = con.execute(
            "SELECT n, first_ts FROM artifacts WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        if row is None:
            con.execute(
                "INSERT INTO artifacts(kind, key, first_ts, last_ts, n) VALUES (?,?,?,?,1)",
                (kind, key, ep["ts"], ep["ts"]),
            )
        else:
            con.execute(
                "UPDATE artifacts SET n=n+1, last_ts=MAX(last_ts, ?), first_ts=MIN(first_ts, ?) "
                "WHERE kind=? AND key=?",
                (ep["ts"], ep["ts"], kind, key),
            )
    return eid, True


def stats(con):
    out = {}
    out["episodes"] = con.execute("SELECT COUNT(*) c FROM episodes").fetchone()["c"]
    out["artifacts"] = con.execute("SELECT COUNT(*) c FROM artifacts").fetchone()["c"]
    out["recurring"] = con.execute("SELECT COUNT(*) c FROM artifacts WHERE n >= 2").fetchone()["c"]
    out["sessions"] = con.execute("SELECT COUNT(DISTINCT session_id) c FROM episodes").fetchone()["c"]
    out["by_rule"] = [
        (r["rule"], r["c"])
        for r in con.execute("SELECT rule, COUNT(*) c FROM episodes GROUP BY rule ORDER BY c DESC")
    ]
    out["by_tool"] = [
        (r["tool"], r["c"])
        for r in con.execute("SELECT tool, COUNT(*) c FROM episodes GROUP BY tool ORDER BY c DESC LIMIT 12")
    ]
    out["top_artifacts"] = [
        (dict(kind=r["kind"], key=r["key"], n=r["n"]))
        for r in con.execute(
            "SELECT kind, key, n FROM artifacts ORDER BY n DESC, last_ts DESC LIMIT 12"
        )
    ]
    out["first_ts"] = con.execute("SELECT MIN(ts) t FROM episodes").fetchone()["t"]
    out["last_ts"] = con.execute("SELECT MAX(ts) t FROM episodes").fetchone()["t"]
    out["last_ingest"] = get_meta(con, "last_ingest_at")
    return out


def now():
    return time.time()
