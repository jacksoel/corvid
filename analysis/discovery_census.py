#!/usr/bin/env python3
"""Discovery-phase census over the Corvid ledger.

Question: for sessions whose main target was already touched in an earlier
session, how many calls pass before the agent first reaches that target?
That count is the ceiling on what memory recall could have skipped. If the
ceiling is a small share of the session on every class, the C5 call-count
bench cannot reach its 30% threshold and the tier should be re-scoped.

Read-only: opens the ledger with mode=ro. No writes, no network.

    python analysis/discovery_census.py [--db ~/.corvid/ledger.db] [--json]

Target definition (default): the file artifact most often touched by a
mutating tool (patch, write_file, skill_manage, memory); falls back to the
most-touched read artifact. --target last re-scores with the last artifact
the session mutated, which is a looser upper bound (late targets inflate the
pre-target window).
"""
import argparse
import collections
import json
import os
import sqlite3
import statistics as stats

MUT = {"patch", "write_file", "skill_manage", "memory"}
READ = {"read_file", "vision_analyze", "search_files", "skill_view"}


def specific(path: str) -> bool:
    """Drop roots and directories; keep paths deep enough to name a real file."""
    if path in ("$HOME", "~", "/", "."):
        return False
    if path.endswith("/"):
        return False
    return path.count("/") >= 2


def load(db_path):
    uri = "file:%s?mode=ro" % os.path.expanduser(db_path)
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute(
        "select id, session_id, ts, msg_id, tool from episodes order by ts, msg_id, id"
    ).fetchall()
    arts = collections.defaultdict(list)
    for r in db.execute(
        "select episode_id, key from episode_artifacts where kind='file'"
    ):
        arts[r["episode_id"]].append(r["key"])
    sessions = collections.OrderedDict()
    for r in rows:
        sessions.setdefault(r["session_id"], []).append(r)
    return rows, arts, sessions


def score(sessions, arts, mode="frequent"):
    order = list(sessions)
    first_seen = {}
    for i, s in enumerate(order):
        for r in sessions[s]:
            for k in arts.get(r["id"], []):
                first_seen.setdefault(k, i)

    recs = []
    for i, s in enumerate(order):
        eps = sessions[s]
        n = len(eps)
        firstpos, mut, rd, lastmut = {}, collections.Counter(), collections.Counter(), None
        for idx, r in enumerate(eps):
            for k in arts.get(r["id"], []):
                if not specific(k):
                    continue
                firstpos.setdefault(k, idx)
                if r["tool"] in MUT:
                    mut[k] += 1
                    lastmut = k
                elif r["tool"] in READ:
                    rd[k] += 1
        if mode == "last":
            if lastmut is None:
                continue
            target = lastmut
        else:
            cand = mut or rd
            if not cand:
                continue
            target = cand.most_common(1)[0][0]
        recs.append(
            dict(
                session=s,
                n=n,
                target=target,
                pos=firstpos[target],
                frac=firstpos[target] / n,
                prior=first_seen[target] < i,
                kind="mut" if mut else "read",
            )
        )
    return recs


def summary(name, sub):
    fr = sorted(r["frac"] for r in sub)
    if not fr:
        return {}
    q = lambda p: fr[min(len(fr) - 1, int(p * len(fr)))]  # noqa: E731
    return dict(
        label=name,
        n=len(sub),
        median=round(stats.median(fr), 3),
        mean=round(stats.mean(fr), 3),
        p75=round(q(0.75), 3),
        p90=round(q(0.90), 3),
        share_ge_30=round(sum(1 for x in fr if x >= 0.30) / len(fr), 3),
        share_ge_50=round(sum(1 for x in fr if x >= 0.50) / len(fr), 3),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="~/.corvid/ledger.db")
    ap.add_argument("--target", choices=["frequent", "last"], default="frequent")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    rows, arts, sessions = load(a.db)
    recs = score(sessions, arts, a.target)
    rep = [r for r in recs if r["prior"]]

    out = dict(
        db=os.path.expanduser(a.db),
        episodes=len(rows),
        sessions=len(sessions),
        scorable=len(recs),
        repeat_target=len(rep),
        target_mode=a.target,
        buckets=[
            summary("all", rep),
            summary("mut-target", [r for r in rep if r["kind"] == "mut"]),
            summary("read-target", [r for r in rep if r["kind"] == "read"]),
        ],
        pre_target_calls=sum(r["pos"] for r in rep),
        calls_in_those_sessions=sum(r["n"] for r in rep),
        ledger_share=round(sum(r["pos"] for r in rep) / len(rows), 3),
        top_targets=collections.Counter(r["target"] for r in rep).most_common(10),
    )
    if a.json:
        print(json.dumps(out, indent=2))
        return

    print(f"ledger {out['db']}: {out['episodes']} episodes, {out['sessions']} sessions")
    print(f"scorable {out['scorable']}, repeat-target {out['repeat_target']} (target={a.target})")
    for b in out["buckets"]:
        if b:
            print(f"  {b['label']:12s} n={b['n']:4d} median={b['median']:.2f} mean={b['mean']:.2f} "
                  f"p75={b['p75']:.2f} p90={b['p90']:.2f} >=30%:{b['share_ge_30']:.1%} >=50%:{b['share_ge_50']:.1%}")
    print(f"pre-target calls {out['pre_target_calls']} of {out['calls_in_those_sessions']} "
          f"({out['pre_target_calls']/out['calls_in_those_sessions']:.1%}); "
          f"{out['ledger_share']:.1%} of the whole ledger")


if __name__ == "__main__":
    main()
