#!/usr/bin/env python3
"""C5 paired bench, local class: cold (no memory) vs warm (corvid recall).

Task class: read Obsidian's live tab list over Surfing's MCP server and report
the titles. Read-only, so a run changes no state and needs no reset between
runs; the ground truth is re-read from the server before every run.

Arms
----
Two cloned profiles, identical except for ``context.engine``:

    cold -> compressor   (corvid plugin not loaded at all)
    warm -> corvid       (recall injected from a frozen ledger copy)

The warm arm reads a *copy* of the production ledger (``~/.corvid/bench/``), so
the bench never appends to production and every rep sees the same episodes.

Metric
------
``sessions.tool_call_count`` for the arm's newest session in its own state.db.
Success is graded from the reply text against the tab titles read from the
server at run start: at least ``--min-keys`` distinct title keys must appear.
Neither the count nor the grade is read from the agent's own claim.

    python analysis/surfing_tab_bench.py --reps 1            # pilot
    python analysis/surfing_tab_bench.py --reps 10 --json
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

PROFILES = os.path.expanduser(os.environ.get("C5_HOMES", "~/.hermes/profiles"))
ARMS = {"cold": os.environ.get("C5_COLD", "c5cold"), "warm": os.environ.get("C5_WARM", "c5warm")}
SURFING = "/home/eric/.hermes/profiles/a8-obsidian/bin/surfing_mcp.py"
LEDGER_SRC = os.path.expanduser("~/.corvid/ledger.db")
BENCH_DIR = os.path.expanduser("~/.corvid/bench")
LEDGER_FROZEN = os.path.join(BENCH_DIR, "surfing_frozen.db")
TRACE = os.path.expanduser("~/.corvid/trace.jsonl")  # the engine ignores CORVID_TRACE
DEFAULT_TASK = "List the tabs currently open in Surfing and report each tab's title."
KEY_STOP = {"home", "feed", "docs", "|"}


def tabs() -> list:
    p = subprocess.run([sys.executable, SURFING, "call", "tabs_list", "{}"],
                       capture_output=True, text=True, timeout=60)
    blob = p.stdout
    try:
        outer = json.loads(blob)
        inner = json.loads(outer["content"][0]["text"])
    except Exception:
        return []
    return inner if isinstance(inner, list) else []


def keys_for(titles: list) -> list:
    keys = []
    for t in titles:
        for w in "".join(c if c.isalnum() else " " for c in t).split():
            if len(w) >= 5 and w.lower() not in KEY_STOP:
                keys.append(w.lower())
                break
    return sorted(set(keys))


def grade(reply: str, keys: list) -> tuple:
    low = (reply or "").lower()
    hit = [k for k in keys if k in low]
    return len(hit), hit


def newest_session(db_path):
    if not os.path.exists(db_path):
        return None
    db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    row = db.execute(
        "select id, source, tool_call_count, started_at from sessions order by started_at desc limit 1"
    ).fetchone()
    db.close()
    return row


def trace_since(offset: int):
    if not os.path.exists(TRACE):
        return [], offset
    with open(TRACE, "rb") as fh:
        fh.seek(offset)
        blob = fh.read()
        end = fh.tell()
    rows = []
    for line in blob.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows, end


def prepare_ledger() -> None:
    os.makedirs(BENCH_DIR, exist_ok=True)
    if not os.path.exists(LEDGER_FROZEN):
        shutil.copy2(LEDGER_SRC, LEDGER_FROZEN)
        print("froze ledger ->", LEDGER_FROZEN)


def run_arm(arm: str, task: str, timeout: int, keys: list, min_keys: int,
            nonce: str = "") -> dict:
    home = os.path.join(PROFILES, ARMS[arm])
    env = {**os.environ, "HERMES_HOME": home, "HERMES_SKIP_UPDATE_CHECK": "1",
           "NO_COLOR": "1", "CORVID_LEDGER": LEDGER_FROZEN}
    stmt = f"{task} [{nonce}]" if nonce else task
    before = newest_session(os.path.join(home, "state.db"))
    trace_at = os.path.getsize(TRACE) if os.path.exists(TRACE) else 0
    t0 = time.time()
    try:
        p = subprocess.run(["hermes", "-z", stmt], cwd="/tmp", env=env,
                           capture_output=True, text=True, timeout=timeout)
        rc, out, timed_out = p.returncode, (p.stdout or ""), False
        err = p.stderr or ""
    except subprocess.TimeoutExpired as e:
        rc, timed_out, err = -9, True, ""
        out = e.stdout if isinstance(e.stdout, str) else ""
    dur = round(time.time() - t0, 1)

    rows, _ = trace_since(trace_at)
    # attribute injection by the per-rep nonce carried in the statement, never by arm
    rows = [r for r in rows if nonce and nonce in (r.get("incoming") or "")]
    blocked = [r for r in rows if r.get("injected")]
    hits = sum(len(r.get("hits") or ()) for r in rows)
    chars = max([int(r.get("block_chars") or 0) for r in rows] or [0])

    after = newest_session(os.path.join(home, "state.db"))
    calls = sid = None
    if after and (before is None or after[0] != before[0]):
        sid, _src, calls, _ts = after
    nk, hit_keys = grade(out, keys)
    return dict(arm=arm, calls=calls, session=sid, keys_hit=nk, keys_total=len(keys),
                hit_keys=hit_keys, success=nk >= min_keys, injected=bool(blocked),
                hits=hits, block_chars=chars, rc=rc, seconds=dur, timed_out=timed_out,
                reply=(out or "").strip()[-1200:], stderr=err.strip()[-400:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", default=DEFAULT_TASK)
    ap.add_argument("--keys", default="", help="comma-separated grading keys; "
                    "skips the live-tab key derivation and the tabs_list precondition")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--min-keys", type=int, default=4)
    ap.add_argument("--arms", default="cold,warm")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "results",
                                                  "surfing_tab_bench.jsonl"))
    a = ap.parse_args()

    arms = [x.strip() for x in a.arms.split(",") if x.strip()]
    for arm in arms:
        if arm not in ARMS:
            sys.exit("unknown arm %r" % arm)
        if not os.path.isdir(os.path.join(PROFILES, ARMS[arm])):
            sys.exit("missing profile %s -- create it with: hermes profile create %s "
                     "--clone-from a8-obsidian --no-alias" % (ARMS[arm], ARMS[arm]))
    prepare_ledger()
    fixed_keys = [k.strip().lower() for k in a.keys.split(",") if k.strip()]

    records = []
    for rep in range(1, a.reps + 1):
        for arm in arms:
            if fixed_keys:
                before_tabs, keys = [], fixed_keys
            else:
                before_tabs = tabs()
                keys = keys_for([t.get("title", "") for t in before_tabs])
            nonce = "c5-%s-r%d-%s" % (arm, rep, uuid.uuid4().hex[:6])
            rec = run_arm(arm, a.task, a.timeout, keys, a.min_keys, nonce)
            rec.update(rep=rep, task=a.task, nonce=nonce,
                       tab_count=len(before_tabs), keys=keys)
            records.append(rec)
            if not a.json:
                print(f"rep {rep} {arm:5s} calls={rec['calls']} keys={rec['keys_hit']}/"
                      f"{rec['keys_total']} success={rec['success']} injected={rec['injected']} "
                      f"hits={rec['hits']} block={rec['block_chars']} {rec['seconds']}s rc={rec['rc']}")
            os.makedirs(os.path.dirname(a.out), exist_ok=True)
            with open(a.out, "a") as fh:
                fh.write(json.dumps(rec) + "\n")

    if a.json:
        print(json.dumps(records, indent=2))
        return

    print()
    for arm in arms:
        mine = [r for r in records if r["arm"] == arm]
        vals = sorted(r["calls"] for r in mine if r["calls"] is not None)
        oks = sum(1 for r in mine if r["success"])
        if vals:
            med = vals[len(vals) // 2]
            print(f"{arm:5s} n={len(vals)} calls={vals} median={med} success={oks}/{len(mine)} "
                  f"injected={sum(1 for r in mine if r['injected'])}/{len(mine)}")


if __name__ == "__main__":
    main()
