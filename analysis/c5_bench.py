#!/usr/bin/env python3
"""C5 paired bench: cold (no memory) vs warm (corvid recall) on one repeat task class.

The claim under test: a task class this seat has done before costs fewer tool
calls when episodic memory is live than when it is not.

Arms
----
Each arm is its own Hermes profile, cloned from the production profile with
``hermes profile create <name> --clone-from a8-obsidian --no-alias`` so both
share model, tools, skills and MCP wiring, and differ in exactly one key:

    cold  -> context.engine: compressor   (corvid is not loaded at all)
    warm  -> context.engine: corvid       (recall injected from CORVID_LEDGER)

Neither arm is the production profile. The live gateway serves a profile
directory on demand (gateway.host_attach.request_serve_profile), so adding a
profile needs no gateway restart: `hermes -z` routes to the host gateway with
HERMES_HOME pointing at that profile.

Metric
------
``sessions.tool_call_count`` for the arm's newest session in its own
state.db -- the same counter the seat reports, not a guess from the
transcript. Success is read from the desktop: a CadCraft window on
workspace 1.

Reset
-----
The task is "open the app", so a leftover window makes the next run trivial.
Every run starts by closing any CadCraft window and proving none is left.

    python analysis/c5_bench.py --reps 3 --task "Open CADCraft in WS1"
    python analysis/c5_bench.py --json
"""
import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time

# C5_HOMES / C5_COLD / C5_WARM contract (analysis/README.md), defaulting to the
# original ~/.hermes/profiles + c5cold/c5warm layout.
PROFILES = os.path.expanduser(os.environ.get("C5_HOMES", "~/.hermes/profiles"))
ARMS = {
    "cold": os.environ.get("C5_COLD", "c5cold"),
    "warm": os.environ.get("C5_WARM", "c5warm"),
}
BIN = "cadcraft"
TRACE = os.path.expanduser("~/.corvid/trace.jsonl")


def hypr_clients():
    try:
        out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=20).stdout
        return json.loads(out or "[]")
    except Exception:
        return []


def cadcraft_windows():
    hits = []
    for c in hypr_clients():
        blob = " ".join(str(c.get(k, "")) for k in ("class", "initialClass", "title")).lower()
        if "cadcraft" in blob:
            hits.append(c)
    return hits


def reset(timeout: int = 25) -> bool:
    """Close CadCraft and prove it is gone; a leftover window makes the next run free."""
    for i in range(timeout):
        wins = cadcraft_windows()
        if not wins:
            return True
        for w in wins:
            subprocess.run(["hyprctl", "dispatch", "closewindow", "address:" + w["address"]],
                           capture_output=True, timeout=20)
        if i % 5 == 4:
            subprocess.run(["pkill", "-x", BIN], capture_output=True, timeout=20)
        time.sleep(1)
    return not cadcraft_windows()


def trace_since(offset: int):
    """Trace lines the engine appended during one run: its own record of whether it spoke."""
    if not os.path.exists(TRACE):
        return [], offset
    try:
        with open(TRACE, "rb") as fh:
            fh.seek(offset)
            blob = fh.read()
            end = fh.tell()
    except OSError:
        return [], offset
    rows = []
    for line in blob.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows, end


def success() -> tuple[bool, int | None]:
    wins = cadcraft_windows()
    if not wins:
        return False, None
    ws = wins[0].get("workspace", {}).get("id")
    return ws == 1, ws


def newest_session(db_path):
    if not os.path.exists(db_path):
        return None
    db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    row = db.execute(
        "select id, source, tool_call_count, started_at from sessions order by started_at desc limit 1"
    ).fetchone()
    db.close()
    return row


def run_arm(arm: str, task: str, timeout: int) -> dict:
    home = os.path.join(PROFILES, ARMS[arm])
    env = {**os.environ, "HERMES_HOME": home, "HERMES_SKIP_UPDATE_CHECK": "1", "NO_COLOR": "1"}
    before = newest_session(os.path.join(home, "state.db"))
    trace_at = os.path.getsize(TRACE) if os.path.exists(TRACE) else 0
    t0 = time.time()
    try:
        p = subprocess.run(["hermes", "-z", task], cwd="/tmp", env=env,
                           capture_output=True, text=True, timeout=timeout)
        rc, out = p.returncode, (p.stdout or "") + (p.stderr or "")
        timed_out = False
    except subprocess.TimeoutExpired as e:
        rc, out, timed_out = -9, (e.stdout or "") if isinstance(e.stdout, str) else "", True
    dur = round(time.time() - t0, 1)

    trace_rows, _ = trace_since(trace_at)
    mine = [r for r in trace_rows if str(r.get("incoming", "")).strip().endswith(task.strip()[-40:])]
    injected = any(r.get("injected") for r in mine)
    hits = sum(len(r.get("hits") or ()) for r in mine)
    statuses = [r.get("status") for r in mine]

    after = newest_session(os.path.join(home, "state.db"))
    calls = None
    sid = None
    if after and (before is None or after[0] != before[0]):
        sid, _src, calls, _ts = after
    ok, ws = success()
    return dict(arm=arm, calls=calls, session=sid, success=ok, ws=ws,
                injected=injected, hits=hits, trace_status=statuses,
                rc=rc, seconds=dur, timed_out=timed_out,
                tail=(out or "").strip().splitlines()[-3:])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", default="Open CADCraft in WS1")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--arms", default="cold,warm")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=None, help="append JSONL records here")
    a = ap.parse_args()

    arms = [x.strip() for x in a.arms.split(",") if x.strip()]
    for arm in arms:
        if arm not in ARMS:
            sys.exit("unknown arm %r" % arm)
        if not os.path.isdir(os.path.join(PROFILES, ARMS[arm])):
            sys.exit("missing profile %s -- create it with: hermes profile create %s --clone-from a8-obsidian --no-alias"
                     % (ARMS[arm], ARMS[arm]))

    records = []
    for rep in range(1, a.reps + 1):
        for arm in arms:
            clean = reset()
            rec = run_arm(arm, a.task, a.timeout)
            rec.update(rep=rep, task=a.task, reset_clean=clean)
            records.append(rec)
            if not a.json:
                print(f"rep {rep} {arm:5s} calls={rec['calls']} success={rec['success']} "
                      f"ws={rec['ws']} {rec['seconds']}s injected={rec['injected']} "
                      f"hits={rec['hits']} rc={rec['rc']} reset_clean={clean}")
                if not rec["success"]:
                    for line in rec["tail"]:
                        print("      | " + line[:160])
            if a.out:
                with open(a.out, "a") as fh:
                    fh.write(json.dumps(rec) + "\n")

    if a.json:
        print(json.dumps(records, indent=2))
        return

    print()
    for arm in arms:
        vals = [r["calls"] for r in records if r["arm"] == arm and r["calls"] is not None]
        oks = sum(1 for r in records if r["arm"] == arm and r["success"])
        if vals:
            vals_sorted = sorted(vals)
            med = vals_sorted[len(vals_sorted) // 2]
            print(f"{arm:5s} n={len(vals)} calls={vals} median={med} success={oks}/{sum(1 for r in records if r['arm']==arm)}")


if __name__ == "__main__":
    main()
