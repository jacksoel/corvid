import json
import os
import tempfile
import unittest

from corvid import engine, ingest
from test_end_to_end import make_transcript, call, result

import time


class Inner:
    name = "inner"

    def __init__(self):
        self.calls = 0

    def select_context(self, request_messages, *, conversation_messages=None,
                       incoming_message=None, budget_tokens=0):
        self.calls += 1
        return None

    def should_compress(self, prompt_tokens=None):
        return False


REQ = [{"role": "system", "content": "you are a seat"},
       {"role": "user", "content": "nothing.service keeps failing, what happened last time?"}]


class EngineDecorator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        src = os.path.join(self.tmp, "state.db")
        self.led = os.path.join(self.tmp, "ledger.db")
        now = time.time()
        make_transcript(src, [
            call(1, "terminal", {"command": "systemctl --user status nothing.service"}, now - 100),
            result(2, '{"output": "", "exit_code": 5, "error": "Unit nothing.service not found."}', now - 99),
        ])
        ingest.ingest(src, self.led, verbose=False)
        self.inner = Inner()
        self.eng = engine.CorvidEngine(inner=self.inner, ledger_path=self.led)

    def test_name_is_corvid(self):
        self.assertEqual(self.eng.name, "corvid")

    def test_injects_episode_into_the_system_prompt(self):
        req = [dict(m) for m in REQ]
        out = self.eng.select_context(req, incoming_message={"role": "user", "content": REQ[1]["content"]})
        self.assertIsNotNone(out)
        self.assertIn("corvid-episodes", out[0]["content"])
        self.assertIn("nothing.service", out[0]["content"])
        self.assertIn("session s1 msg 2", out[0]["content"])
        self.assertEqual(self.eng.injected, 1)

    def test_stays_out_of_the_way_when_silent(self):
        req = [dict(m) for m in REQ]
        out = self.eng.select_context(
            req, incoming_message={"role": "user", "content": "lattice QCD fermion determinant spacing"})
        self.assertIsNone(out)
        self.assertEqual(self.eng.silent, 1)
        self.assertEqual(self.inner.calls, 1)

    def test_no_ledger_no_injection(self):
        eng = engine.CorvidEngine(inner=self.inner, ledger_path=os.path.join(self.tmp, "nope.db"))
        out = eng.select_context([dict(m) for m in REQ],
                                 incoming_message={"role": "user", "content": REQ[1]["content"]})
        self.assertIsNone(out)

    def test_off_switch(self):
        self.eng.enabled = False
        out = self.eng.select_context([dict(m) for m in REQ],
                                      incoming_message={"role": "user", "content": REQ[1]["content"]})
        self.assertIsNone(out)
        self.assertEqual(self.eng.injected, 0)

    def test_tool_call_returns_json_episodes(self):
        raw = self.eng.handle_tool_call("corvid_ask", {"query": "nothing.service", "limit": 1})
        data = json.loads(raw)
        self.assertEqual(data["status"], "hits")
        self.assertEqual(data["hits"][0]["msg_id"], 2)

    def test_status_reports_counts(self):
        st = self.eng.get_status()
        self.assertEqual(st["corvid"]["name"], "corvid")
        self.assertTrue(st["corvid"]["enabled"])


if __name__ == "__main__":
    unittest.main()
