"""The selector's admission rule: artifact evidence, not prose overlap."""

import json
import os
import tempfile
import time
import unittest

from corvid import ask, ingest
from test_end_to_end import make_transcript, call, result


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


if __name__ == "__main__":
    unittest.main()
