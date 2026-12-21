import json
import os
import tempfile
import unittest
from unittest import mock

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
        self.eng = engine.CorvidEngine(inner=self.inner, ledger_path=self.led,
                                       trace_path=os.path.join(self.tmp, "trace.jsonl"))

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
        eng = engine.CorvidEngine(inner=self.inner, ledger_path=os.path.join(self.tmp, "nope.db"),
                                  trace_path=os.path.join(self.tmp, "trace.jsonl"))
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

    # ---- one selection per turn -------------------------------------
    def _conv(self, text, extra=None):
        conv = [{"role": "system", "content": "you are a seat"},
                {"role": "user", "content": text}]
        return conv + (extra or [])

    def test_one_ledger_query_per_turn(self):
        """A tool loop issues several provider calls; the ledger is asked once."""
        text = REQ[1]["content"]
        conv = self._conv(text)
        real = engine.askmod.ask
        seen = []

        def spy(*a, **k):
            seen.append(a[1])
            return real(*a, **k)

        with mock.patch.object(engine.askmod, "ask", spy):
            first = self.eng.select_context(
                [dict(m) for m in conv], conversation_messages=conv,
                incoming_message={"role": "user", "content": text})
            later = conv + [{"role": "assistant", "content": "checking"},
                            {"role": "tool", "content": "exit 5"}]
            second = self.eng.select_context(
                [dict(m) for m in later], conversation_messages=later,
                incoming_message={"role": "user", "content": text})
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(len(seen), 1)
        self.assertEqual(self.eng.injected, 1)
        self.assertEqual(self.eng.reused, 1)
        self.assertEqual(first[0]["content"], second[0]["content"])

    def test_turn_boundary_releases_the_memo(self):
        text = REQ[1]["content"]
        conv = self._conv(text)
        self.eng.select_context([dict(m) for m in conv], conversation_messages=conv,
                                incoming_message={"role": "user", "content": text})
        self.eng.on_turn_complete([dict(m) for m in conv], usage=None)
        nxt = conv + [{"role": "assistant", "content": "done"},
                      {"role": "user", "content": "and nothing.service again?"}]
        out = self.eng.select_context(
            [dict(m) for m in nxt], conversation_messages=nxt,
            incoming_message={"role": "user", "content": nxt[-1]["content"]})
        self.assertIsNotNone(out)
        self.assertEqual(self.eng.injected, 2)
        self.assertEqual(self.eng.reused, 0)

    def test_new_user_message_releases_the_memo_even_without_a_turn_boundary(self):
        """An aborted turn never calls on_turn_complete; the key still moves."""
        text = REQ[1]["content"]
        conv = self._conv(text)
        self.eng.select_context([dict(m) for m in conv], conversation_messages=conv,
                                incoming_message={"role": "user", "content": text})
        nxt = conv + [{"role": "assistant", "content": "partial"},
                      {"role": "user", "content": "nothing.service failed again"}]
        self.eng.select_context([dict(m) for m in nxt], conversation_messages=nxt,
                                incoming_message={"role": "user", "content": nxt[-1]["content"]})
        self.assertEqual(self.eng.injected, 2)

    def test_silence_is_memoised_for_the_turn(self):
        text = "lattice QCD fermion determinant spacing"
        conv = self._conv(text)
        self.assertIsNone(self.eng.select_context(
            [dict(m) for m in conv], conversation_messages=conv,
            incoming_message={"role": "user", "content": text}))
        later = conv + [{"role": "assistant", "content": "thinking"}]
        self.assertIsNone(self.eng.select_context(
            [dict(m) for m in later], conversation_messages=later,
            incoming_message={"role": "user", "content": text}))
        self.assertEqual(self.eng.silent, 1)
        self.assertEqual(self.eng.reused, 1)

    def test_does_not_stack_blocks_on_a_precomposed_prompt(self):
        text = REQ[1]["content"]
        conv = self._conv(text)
        first = self.eng.select_context([dict(m) for m in conv], conversation_messages=conv,
                                        incoming_message={"role": "user", "content": text})
        again = [{"role": "system", "content": first[0]["content"]},
                 {"role": "user", "content": text}]
        out = self.eng.select_context([dict(m) for m in again], conversation_messages=again,
                                      incoming_message={"role": "user", "content": text})
        self.assertEqual(out[0]["content"].count(engine.BLOCK_HEADER), 1)

    def test_trace_marks_the_reuse(self):
        text = REQ[1]["content"]
        self.eng.trace_path = os.path.join(self.tmp, "trace.jsonl")
        conv = self._conv(text)
        for messages in (conv, conv + [{"role": "tool", "content": "exit 5"}]):
            self.eng.select_context([dict(m) for m in messages],
                                    conversation_messages=messages,
                                    incoming_message={"role": "user", "content": text})
        with open(self.eng.trace_path, encoding="utf-8") as fh:
            lines = [json.loads(ln) for ln in fh if ln.strip()]
        self.assertEqual([bool(l["injected"]) for l in lines], [True, True])
        self.assertFalse(lines[0].get("reuse", False))
        self.assertTrue(lines[1].get("reuse", False))



if __name__ == "__main__":
    unittest.main()
