"""End-to-end: a fake transcript -> ingest -> ask, including freshness."""

import json
import os
import sqlite3
import tempfile
import time
import unittest

from corvid import ask, ingest, ledger

SCHEMA = """
CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT, role TEXT, content TEXT,
    tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, timestamp REAL
);
"""


def make_transcript(path, rows, session="s1"):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("INSERT INTO sessions(id, source) VALUES (?,?)", [(session, "api_server")])
    con.executemany(
        "INSERT INTO messages(id, session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [(r[0], session, r[2], r[3], r[4], r[5], r[6], r[7]) for r in rows],
    )
    con.commit()
    con.close()


def call(msg_id, tool, args, ts):
    return (msg_id, "s1", "assistant", "", None,
            json.dumps([{"id": f"c{msg_id}", "type": "function",
                         "function": {"name": tool, "arguments": json.dumps(args)}}]),
            None, ts)


def result(msg_id, payload, ts, call_id=None):
    return (msg_id, "s1", "tool", payload, call_id or f"c{msg_id - 1}", None, None, ts)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "state.db")
        self.led = os.path.join(self.tmp, "ledger.db")
        self.file = os.path.join(self.tmp, "service.conf")
        with open(self.file, "w") as fh:
            fh.write("Listen 8080\n")
        now = time.time()
        # the file must predate the call that read it, or its mtime cannot be
        # attributed to the capture
        os.utime(self.file, (now - 500, now - 500))
        make_transcript(self.src, [
            call(1, "terminal", {"command": f"cat {self.file}"}, now - 100),
            result(2, '{"output": "Listen 8080", "exit_code": 0}', now - 99),
            call(3, "terminal", {"command": "systemctl --user restart nothing.service"}, now - 50),
            result(4, '{"output": "", "exit_code": 5, "error": "Unit nothing.service not found."}', now - 49),
        ])

    def test_ingest_pairs_calls_and_records_rules(self):
        out = ingest.ingest(self.src, self.led, verbose=False)
        self.assertEqual(out["calls_paired"], 2)
        self.assertEqual(out["episodes"], 2)
        self.assertEqual(out["by_rule"]["error"], 1)
        self.assertEqual(out["orphan_results"], 0)

    def test_ask_returns_provenance(self):
        ingest.ingest(self.src, self.led, verbose=False)
        res = ask.ask(self.led, "nothing.service", limit=3)
        self.assertEqual(res["status"], "hits")
        hit = res["hits"][0]
        self.assertEqual(hit["matched"], ("unit", "nothing.service"))
        self.assertEqual(hit["session_id"], "s1")
        self.assertEqual(hit["msg_id"], 4)
        self.assertEqual(hit["outcome"], "error")

    def test_ask_is_silent_when_the_record_does_not_cover_it(self):
        ingest.ingest(self.src, self.led, verbose=False)
        res = ask.ask(self.led, "lattice QCD fermion determinant spacing", limit=3)
        self.assertEqual(res["status"], "silence")
        self.assertEqual(res["hits"], [])

    def test_freshness_unchanged_then_changed(self):
        ingest.ingest(self.src, self.led, verbose=False)
        res = ask.ask(self.led, self.file, limit=3)
        self.assertIn(res["status"], ("hits", "silence"))
        con = ledger.connect(self.led, readonly=True)
        row = dict(con.execute("SELECT * FROM episodes WHERE src_path IS NOT NULL").fetchone())
        con.close()
        self.assertIsNotNone(row["src_mtime"])
        verdict, _ = ask.freshness(row)
        self.assertEqual(verdict, "unchanged")
        time.sleep(0.01)
        os.utime(self.file, (time.time() + 5, time.time() + 5))
        verdict, detail = ask.freshness(row)
        self.assertEqual(verdict, "changed")
        self.assertIn("modified", detail)

    def test_freshness_missing(self):
        ingest.ingest(self.src, self.led, verbose=False)
        con = ledger.connect(self.led, readonly=True)
        row = dict(con.execute("SELECT * FROM episodes WHERE src_path IS NOT NULL").fetchone())
        con.close()
        os.remove(self.file)
        self.assertEqual(ask.freshness(row)[0], "missing")

    def test_ingest_is_idempotent(self):
        first = ingest.ingest(self.src, self.led, verbose=False)
        second = ingest.ingest(self.src, self.led, verbose=False, since_id=0)
        self.assertEqual(first["episodes"], 2)
        self.assertEqual(second["episodes"], 0)

    def test_full_rescan_ignores_the_high_water_mark(self):
        # --full passes since_id=0; it must rescan from message 1 even when the
        # ledger already holds a high water mark (a shared ledger ingesting a
        # second store depends on this).
        ingest.ingest(self.src, self.led, verbose=False)
        full = ingest.ingest(self.src, self.led, verbose=False, since_id=0)
        self.assertGreater(full["sessions_scanned"], 0)
        self.assertEqual(full["episodes"], 0)

    def test_incremental_skips_old_rows(self):
        ingest.ingest(self.src, self.led, verbose=False)
        now = time.time()
        con = sqlite3.connect(self.src)
        con.executemany(
            "INSERT INTO messages(id, session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [
                call(5, "terminal", {"command": "echo new"}, now - 5),
                result(6, '{"output": "new", "exit_code": 0}', now - 4),
            ],
        )
        con.commit()
        con.close()
        out = ingest.ingest(self.src, self.led, verbose=False)
        self.assertEqual(out["episodes"], 1)
        self.assertEqual(out["high_water_id"], 6)

    def test_source_is_opened_read_only(self):
        before = os.stat(self.src).st_mtime
        ingest.ingest(self.src, self.led, verbose=False)
        self.assertEqual(before, os.stat(self.src).st_mtime)

    def _other_store(self):
        other = os.path.join(self.tmp, "other.db")
        now = time.time()
        make_transcript(other, [
            call(1, "terminal", {"command": "echo from the other store"}, now - 10),
            result(2, '{"output": "from the other store", "exit_code": 0}', now - 9),
        ], session="s2")
        return other

    def test_water_mark_is_per_source(self):
        # Two Hermes profiles share one ledger. Each store has its own message
        # id sequence, so a high mark from one store must not skip the other.
        ingest.ingest(self.src, self.led, verbose=False)  # ids 1..4
        other = self._other_store()                       # ids 1..2, both below 4
        out = ingest.ingest(other, self.led, verbose=False)
        self.assertEqual(out["sessions_scanned"], 1)
        self.assertEqual(out["episodes"], 1)
        # and the first store still increments from its own mark
        again = ingest.ingest(self.src, self.led, verbose=False)
        self.assertEqual(again["sessions_scanned"], 0)

    def test_legacy_global_water_mark_is_honoured_only_for_its_source(self):
        ingest.ingest(self.src, self.led, verbose=False)
        con = ledger.connect(self.led)
        con.execute("DELETE FROM meta WHERE key LIKE 'high_water_id:%' OR key LIKE 'last_ingest:%'")
        con.commit()
        con.close()
        # legacy pair names self.src, so its mark still applies there
        same = ingest.ingest(self.src, self.led, verbose=False)
        self.assertEqual(same["sessions_scanned"], 0)
        # drop the per-source keys again to re-create the legacy-only ledger
        con = ledger.connect(self.led)
        con.execute("DELETE FROM meta WHERE key LIKE 'high_water_id:%' OR key LIKE 'last_ingest:%'")
        con.commit()
        con.close()
        other = self._other_store()
        out = ingest.ingest(other, self.led, verbose=False)
        self.assertEqual(out["sessions_scanned"], 1)  # foreign legacy mark ignored
        self.assertEqual(out["episodes"], 1)

    def test_doctor_reports_the_water_mark_of_the_store_it_is_asked_about(self):
        import contextlib
        import io
        from corvid import cli
        ingest.ingest(self.src, self.led, verbose=False)
        other = self._other_store()
        ingest.ingest(other, self.led, verbose=False)
        for src, expected in ((self.src, "message id 4 "), (other, "message id 2 ")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--ledger", self.led, "doctor", "--src", src])
            out = buf.getvalue()
            self.assertEqual(rc, 0, out)
            self.assertIn(expected, out)
            self.assertIn("stores   ", out)


if __name__ == "__main__":
    unittest.main()
