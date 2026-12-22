"""The selector's admission rule: artifact evidence, not prose overlap.

The last two tests are the EWCHEC regression: on the 2026-12-03 seat run, five
natural phrasings of a question about work the ledger held in volume returned
silence or `.obsidian/app.json`, because the candidate query OR'd artifact keys
with question words and then took the newest 400 rows, so recent sessions
containing "build"/"plan"/"viewer" filled the window and admission discarded
all of them.
"""

import json
import os
import tempfile
import time
import unittest

from corvid import artifact, ask, ingest, ledger
from test_end_to_end import make_transcript, call, result

NOISE = 450


class Anchoring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        src = os.path.join(self.tmp, "state.db")
        self.led = os.path.join(self.tmp, "ledger.db")
        now = time.time()
        make_transcript(src, [
            call(1, "terminal", {"command": "systemctl --user status greenlight-gui.service"}, now - 100),
            result(2, '{"output": "", "exit_code": 5, "error": "Unit greenlight-gui.service not found."}', now - 99),
            call(3, "terminal", {"command": "cat /proc/cpuinfo"}, now - 60),
            result(4, '{"output": "model name : some cpu\\nline 3: nothing", "exit_code": 0}', now - 59),
        ])
        ingest.ingest(src, self.led, verbose=False)

    def test_artifact_question_hits(self):
        res = ask.ask(self.led, "greenlight-gui.service keeps dying", limit=3)
        self.assertEqual(res["status"], "hits")
        self.assertEqual(res["hits"][0]["matched"], ("unit", "greenlight-gui.service"))

    def test_prose_overlap_alone_is_silence(self):
        # shares the words "line"/"nothing" with an unrelated payload, but no
        # artifact: must not be presented as evidence.
        res = ask.ask(self.led, "what is the lattice spacing in a line of nothing?", limit=3)
        self.assertEqual(res["status"], "silence")
        self.assertEqual(res["hits"], [])

    def test_uncovered_question_is_silence(self):
        res = ask.ask(self.led, "fermion determinant in lattice QCD", limit=3)
        self.assertEqual(res["status"], "silence")

    def test_every_hit_is_marked_anchored(self):
        res = ask.ask(self.led, "greenlight-gui.service", limit=3)
        for h in res["hits"]:
            self.assertTrue(h["anchored"])


class CandidateWindow(unittest.TestCase):
    """The split pass, the anchored key match, and the per-pass windows."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "vault")
        self.plan = os.path.join(root, "EWCHEC Hutto Plan Extrusion Build.md")
        self.app = os.path.join(root, "EWCHEC Hutto 3D", "viewer", "app.js")
        self.config = os.path.join(self.tmp, ".obsidian", "app.json")
        for path in (self.plan, self.app, self.config):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write("three.js revision r160; footprint 18.4 m\n")

        now = time.time()
        rows, mid = [], 1

        def add(tool, args, payload, ts):
            nonlocal mid
            rows.append(call(mid, tool, args, ts))
            rows.append(result(mid + 1, payload, ts + 0.5))
            mid += 2

        # the two episodes the questions are about: oldest in the ledger
        add("read_file", {"path": self.app},
            '{"output": "import * as THREE from three.js; const W = 18.4"}', now - 9000)
        add("patch", {"path": self.plan},
            '{"output": "EWCHEC Hutto Plan Extrusion Build: applied 3 hunks"}', now - 8000)
        # an episode that mentions the words but anchors elsewhere: this is the
        # `.obsidian/app.json` false alarm
        add("read_file", {"path": self.config},
            '{"output": "{\\"app.js\\": 1, \\"three.js\\": 2, \\"build\\": 3, \\"viewer\\": 4}"}',
            now - 7000)
        # then a flood that shares every question word, all newer
        for i in range(NOISE):
            add("terminal", {"command": f"cat notes/{i}.md"},
                '{"output": "build plan viewer three.js pass %d", "exit_code": 0}' % i,
                now - 6000 + i * 10)
        # and the newest episode of all carries ONE question word
        add("terminal", {"command": "cat notes/newest.md"},
            '{"output": "build only", "exit_code": 0}', now - 1)

        src = os.path.join(self.tmp, "state.db")
        self.led = os.path.join(self.tmp, "ledger.db")
        make_transcript(src, rows)
        ingest.ingest(src, self.led, verbose=False)

    def test_plan_note_title_finds_the_plan_note(self):
        res = ask.ask(self.led, "EWCHEC Hutto Plan Extrusion Build", limit=3)
        self.assertEqual(res["status"], "hits")
        self.assertEqual(res["hits"][0]["matched"], ("file", artifact.norm_path(self.plan)))

    def test_app_js_question_finds_app_js_not_the_obsidian_config(self):
        res = ask.ask(
            self.led,
            "EWCHEC Hutto viewer app.js: which three.js revision is vendored, "
            "and what footprint width anchors the scale?",
            limit=5,
        )
        self.assertEqual(res["status"], "hits")
        keys = [h["matched"][1] for h in res["hits"]]
        self.assertTrue([k for k in keys if k.endswith("EWCHEC Hutto 3D/viewer/app.js")],
                        keys)
        self.assertFalse([k for k in keys if k.endswith("app.json")],
                         "the word pass must not answer an artifact question")
        for h in res["hits"]:
            self.assertTrue(h["anchored"])

    def test_windows_are_parameters(self):
        con = ledger.connect(self.led, readonly=True)
        try:
            self.assertEqual(len(ask._artifact_pass(con, [("file", self.app)], window=1)), 1)
            self.assertEqual(len(ask._word_pass(con, ["build", "plan"], window=7)), 7)
        finally:
            con.close()

    def test_two_word_query_reaches_past_the_recency_fallback(self):
        # The plan note is the oldest row and carries only two question words,
        # the same coverage as every one of the 450 newer noise rows. The wide
        # tier must still reach it instead of letting recency fill the window.
        res = ask.ask(self.led, "build plan", limit=3)
        self.assertEqual(res["status"], "hits")
        keys = [h["matched"][1] for h in res["hits"]]
        self.assertTrue(
            [k for k in keys if k.endswith("EWCHEC Hutto Plan Extrusion Build.md")], keys
        )

    def test_word_pass_ranks_by_coverage_not_recency(self):
        con = ledger.connect(self.led, readonly=True)
        try:
            rows = ask._word_pass(con, ["build", "plan", "viewer"], window=5)
        finally:
            con.close()
        self.assertTrue(rows)
        # the newest matching episode carries only "build"; coverage wins
        self.assertIn("plan", rows[0]["payload_excerpt"])


if __name__ == "__main__":
    unittest.main()
