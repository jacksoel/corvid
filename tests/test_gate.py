import unittest

from corvid import gate


class FailureDetection(unittest.TestCase):
    def test_nonzero_exit_code_is_a_failure(self):
        self.assertTrue(gate.looks_failed('{"output": "boom", "exit_code": 2}', 2))

    def test_zero_exit_code_is_not(self):
        payload = '{"output": "Traceback (most recent call last): fake", "exit_code": 0}'
        self.assertFalse(gate.looks_failed(payload, "0"))

    def test_pending_approval_is_not_a_failure(self):
        payload = '{"output": "", "exit_code": -1, "status": "pending_approval"}'
        self.assertFalse(gate.looks_failed(payload, -1))

    def test_traceback_is_a_failure_without_exit_code(self):
        self.assertTrue(gate.looks_failed("Traceback (most recent call last):\n  File x"))

    def test_structured_error_object(self):
        self.assertTrue(gate.looks_failed('{"status": "error", "error": "BLOCKED: nope"}'))

    def test_word_failed_inside_successful_output_is_not_a_failure(self):
        payload = "grep hits:\n3: 'failed' in a log line\n7: 'failure' in another"
        self.assertFalse(gate.looks_failed(payload))

    def test_pattern_never_matches_empty_alternation(self):
        # Regression: an empty alternation branch once made this match everything.
        self.assertIsNone(gate.FAIL_PATTERNS.search(""))


class Admission(unittest.TestCase):
    def test_error_is_kept(self):
        keep, rule = gate.decide("terminal", "ls", '{"exit_code": 1}', exit_code=1)
        self.assertTrue(keep)
        self.assertEqual(rule, "error")

    def test_known_artifact_small_ok_call_is_skipped(self):
        keep, rule = gate.decide(
            "read_file", '{"path": "/etc/hosts"}', "127.0.0.1 localhost",
            exit_code=0, input_bytes=24, payload_bytes=20, artifact_seen=True,
        )
        self.assertFalse(keep)
        self.assertEqual(rule, "skip")

    def test_first_sight_is_kept_by_novelty(self):
        keep, rule = gate.decide(
            "read_file", '{"path": "/etc/hosts"}', "x", exit_code=0,
            input_bytes=24, payload_bytes=1, artifact_seen=False,
        )
        self.assertTrue(keep)
        self.assertEqual(rule, "novelty")

    def test_state_change_tool_is_kept(self):
        keep, rule = gate.decide("write_file", '{"path": "/tmp/a"}', "ok", exit_code=0,
                                 input_bytes=30, payload_bytes=2, artifact_seen=True)
        self.assertTrue(keep)
        self.assertEqual(rule, "state_change")

    def test_large_payload_is_kept(self):
        keep, rule = gate.decide("terminal", "cat x", "y" * 3000, exit_code=0,
                                 payload_bytes=3000, input_bytes=8, artifact_seen=True)
        self.assertTrue(keep)
        self.assertEqual(rule, "payload")


if __name__ == "__main__":
    unittest.main()
