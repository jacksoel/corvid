"""Command line: ingest, ask, show, stats, doctor.

    corvid ingest --src ~/.hermes/profiles/a8-obsidian/state.db
    corvid ask "the searxng docker container port"
    corvid show 42
    corvid stats
    corvid doctor

Every command is read-only against the seat's transcript; only the ledger file
is written, and only by `ingest`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import __version__, ask as askmod, ingest as ingestmod, ledger, redact


def default_source():
    p = os.environ.get("CORVID_SOURCE_DB")
    if p:
        return os.path.expanduser(p)
    home = os.environ.get("HERMES_HOME")
    if home:
        cand = os.path.join(os.path.expanduser(home), "state.db")
        if os.path.exists(cand):
            return cand
    root = os.path.expanduser("~/.hermes")
    cand = os.path.join(root, "state.db")
    if os.path.exists(cand):
        return cand
    profiles = os.path.join(root, "profiles")
    if os.path.isdir(profiles):
        best, best_m = None, -1
        for name in os.listdir(profiles):
            p = os.path.join(profiles, name, "state.db")
            if os.path.exists(p):
                m = os.path.getmtime(p)
                if m > best_m:
                    best, best_m = p, m
        if best:
            return best
    return os.path.join(root, "state.db")


def default_ledger():
    return os.path.expanduser(os.environ.get("CORVID_LEDGER", "~/.corvid/ledger.db"))


def _fmt_ts(ts):
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def cmd_ingest(a):
    src = os.path.expanduser(a.src or default_source())
    if not os.path.exists(src):
        print(f"corvid: source transcript not found: {src}", file=sys.stderr)
        return 2
    out = ingestmod.ingest(
        src, a.ledger, since_id=0 if a.full else None,
        limit_sessions=a.limit, verbose=not a.quiet,
    )
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"source      {src}")
    print(f"ledger      {out['ledger']}")
    print(f"sessions    {out['sessions_scanned']} scanned, {out['calls_paired']} tool calls paired")
    print(f"episodes    {out['episodes']} new, {out['skipped']} gated out")
    print(f"orphans     {out['orphan_results']} results with no call, "
          f"{out['ambiguous']} calls with a duplicated result")
    if out["by_rule"]:
        print("rules       " + ", ".join(f"{k}={v}" for k, v in sorted(out["by_rule"].items())))
    return 0


def cmd_ask(a):
    q = " ".join(a.query)
    if not q:
        print("corvid: give a question", file=sys.stderr)
        return 2
    if not os.path.exists(a.ledger):
        print(f"corvid: no ledger at {a.ledger}; run `corvid ingest` first", file=sys.stderr)
        return 2
    res = askmod.ask(a.ledger, q, limit=a.limit, since_days=a.since_days,
                     tool=a.tool, min_score=a.min_score)
    print(askmod.dumps(res) if a.json else askmod.render(res, max_lines=a.lines), end="")
    return 0


def cmd_show(a):
    con = ledger.connect(a.ledger, readonly=True)
    row = con.execute("SELECT * FROM episodes WHERE id=?", (a.id,)).fetchone()
    if not row:
        print(f"corvid: no episode {a.id}", file=sys.stderr)
        return 1
    ep = dict(row)
    ep["artifacts"] = [
        {"kind": r["kind"], "key": r["key"]}
        for r in con.execute(
            "SELECT kind, key FROM episode_artifacts WHERE episode_id=? ORDER BY rowid", (a.id,)
        )
    ]
    verdict, detail = askmod.freshness(ep)
    ep["freshness"], ep["freshness_detail"] = verdict, detail
    print(json.dumps(ep, indent=2, ensure_ascii=False))
    return 0


def cmd_stats(a):
    if not os.path.exists(a.ledger):
        print(f"corvid: no ledger at {a.ledger}", file=sys.stderr)
        return 2
    con = ledger.connect(a.ledger, readonly=True)
    s = ledger.stats(con)
    con.close()
    if a.json:
        print(json.dumps(s, indent=2))
        return 0
    print(f"ledger      {a.ledger}")
    print(f"episodes    {s['episodes']} over {s['sessions']} sessions")
    print(f"span        {_fmt_ts(s['first_ts'])} -> {_fmt_ts(s['last_ts'])}")
    print(f"artifacts   {s['artifacts']} distinct, {s['recurring']} seen twice or more")
    print(f"last ingest {s['last_ingest'] or '-'}")
    if s["by_rule"]:
        print("rules       " + ", ".join(f"{k}={v}" for k, v in s["by_rule"]))
    if s["by_tool"]:
        print("tools       " + ", ".join(f"{k}={v}" for k, v in s["by_tool"][:8]))
    for t in s["top_artifacts"][:6]:
        print(f"  {t['n']:>4}x  {t['kind']}:{t['key']}")
    return 0


def cmd_rebuild_fts(a):
    if not os.path.exists(a.ledger):
        print(f"corvid: no ledger at {a.ledger}", file=sys.stderr)
        return 2
    out = ledger.rebuild_fts(a.ledger, backup=not a.no_backup)
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"ledger    {out['ledger']}")
    print(f"backup    {out['backup'] or '-'}")
    print(f"episodes  {out['episodes']} indexed, {out['rows']} fts rows")
    print(f"index     {out['index_bytes']} bytes")
    print(f"time      {out['ms']:.0f} ms")
    return 0


def cmd_doctor(a):
    ok = True
    led = a.ledger
    src = os.path.expanduser(a.src or default_source())
    canon = ingestmod.canonical_source(src)
    print(f"corvid {__version__}  python {sys.version.split()[0]}")
    print(f"ledger   {led}  {'present' if os.path.exists(led) else 'MISSING'}")
    if not os.path.exists(led):
        return 2
    con = ledger.connect(led, readonly=True)
    try:
        ver = ledger.get_meta(con, "schema_version")
        print(f"schema   {ver} (expected {ledger.SCHEMA_VERSION})")
        ok &= str(ver) == str(ledger.SCHEMA_VERSION)
        if ledger.has_fts(con):
            try:
                nf = con.execute("SELECT COUNT(*) c FROM episode_fts_docsize").fetchone()["c"]
            except Exception:
                nf = "?"
            print(f"fts      present ({nf} rows indexed, tokenizer {ledger.FTS_TOKENIZER})")
        else:
            print("fts      absent (word pass uses LIKE fallback; run `corvid rebuild-fts`)")
        s = ledger.stats(con)
        nred = con.execute("SELECT COALESCE(SUM(redactions),0) c FROM episodes").fetchone()["c"]
        namb = con.execute("SELECT COALESCE(SUM(ambiguous),0) c FROM episodes").fetchone()["c"]
        nver = con.execute("SELECT COALESCE(SUM(mtime_verifiable),0) c FROM episodes").fetchone()["c"]
        nfile = con.execute("SELECT COUNT(*) c FROM episodes WHERE src_path IS NOT NULL").fetchone()["c"]
        print(f"episodes {s['episodes']} over {s['sessions']} sessions, "
              f"{s['artifacts']} artifacts ({s['recurring']} recurring)")
        print(f"redacted {nred} secret-shaped strings; {namb} ambiguous result sets")
        print(f"mtime    {nver}/{nfile} file episodes predate their call (attributable); "
              "the rest replay as 'changed'")
        print(f"source   {src}")
        if not os.path.exists(src):
            print("         WARNING: source transcript no longer exists")
            ok = False
        # Watermark for the store being checked: its own per-source key, or a
        # legacy global mark only if that mark's source_db is this same store.
        lw = ledger.get_meta(con, f"high_water_id:{canon}")
        li = ledger.get_meta(con, f"last_ingest:{canon}")
        if lw is None:
            legacy_src = ledger.get_meta(con, "source_db")
            if legacy_src and ingestmod.canonical_source(legacy_src) == canon:
                lw = ledger.get_meta(con, "high_water_id")
                li = s["last_ingest"]
        if lw is None:
            print(f"water    none for this store; run `corvid ingest --src {src}`")
        else:
            print(f"water    message id {lw} ingested at {_fmt_ts(float(li)) if li else '-'}")
        known = sorted(
            r["key"].split(":", 1)[1]
            for r in con.execute("SELECT key FROM meta WHERE key LIKE 'high_water_id:%'")
        )
        if len(known) > 1:
            print("stores   " + ", ".join(
                f"{p}@{ledger.get_meta(con, 'high_water_id:' + p)}" for p in known))
        last = s["last_ts"] or 0
        if last and time.time() - last > 7 * 86400:
            print(f"         NOTE: newest episode is {(time.time()-last)/86400:.1f} days old; "
                  "run `corvid ingest` to advance")
    finally:
        con.close()
    exists = os.path.exists(src)
    print(f"today    source {src} {'readable' if exists else 'MISSING'}")
    ok &= exists
    try:
        from .engine import CorvidEngine  # noqa: F401
        print("engine   importable (decorator over the active ContextEngine)")
    except Exception as exc:
        print(f"engine   BROKEN: {type(exc).__name__}: {exc}")
        ok = False
    pats = len(redact.PATTERNS) if hasattr(redact, "PATTERNS") else "?"
    print(f"redaction {pats} credential patterns")
    print("status   " + ("ok" if ok else "problems above"))
    return 0 if ok else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="corvid", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=f"corvid {__version__}")
    p.add_argument("--ledger", default=default_ledger(), help="ledger path")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("ingest", help="read the transcript, write episodes")
    pi.add_argument("--src", default=None, help="Hermes state.db (default: discovered)")
    pi.add_argument("--full", action="store_true", help="re-scan from message 1")
    pi.add_argument("--limit", type=int, default=None, help="max sessions this run")
    pi.add_argument("--json", action="store_true")
    pi.add_argument("--quiet", action="store_true")
    pi.set_defaults(func=cmd_ingest)

    pa = sub.add_parser("ask", help="ranked episodes for a question, or silence")
    pa.add_argument("query", nargs="+")
    pa.add_argument("--limit", type=int, default=5)
    pa.add_argument("--lines", type=int, default=8)
    pa.add_argument("--since-days", type=float, default=None)
    pa.add_argument("--tool", default=None)
    pa.add_argument("--min-score", type=int, default=askmod.MIN_SCORE)
    pa.add_argument("--json", action="store_true")
    pa.set_defaults(func=cmd_ask)

    ps = sub.add_parser("show", help="one episode as JSON, with freshness")
    ps.add_argument("id", type=int)
    ps.set_defaults(func=cmd_show)

    pt = sub.add_parser("stats", help="ledger totals")
    pt.add_argument("--json", action="store_true")
    pt.set_defaults(func=cmd_stats)

    pf = sub.add_parser("rebuild-fts", help="build/rebuild the FTS5 word index (backs up first)")
    pf.add_argument("--no-backup", action="store_true", help="skip the pre-migration backup")
    pf.add_argument("--json", action="store_true")
    pf.set_defaults(func=cmd_rebuild_fts)

    pd = sub.add_parser("doctor", help="is this install healthy and current")
    pd.add_argument("--src", default=None)
    pd.set_defaults(func=cmd_doctor)

    a = p.parse_args(argv)
    a.ledger = os.path.expanduser(a.ledger)
    try:
        return a.func(a)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
