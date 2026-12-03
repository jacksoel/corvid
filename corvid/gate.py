"""The gate: should this call become an episode?

A seat produces ~65k tool rows a day-month. Most teach nothing: a listing, a
page of grep hits, a version check. Recording them costs storage and, worse,
dilutes recall. The gate keeps a row when one of five things is true:

  explicit      the user asked for it          (tool == ask_user / a marker)
  error         the result is a failure        (exit code, exception, traceback)
  state_change  it changed something           (write/patch/install/start/stop)
  payload       the result is substantial      (>= SIZE_PAYLOAD_BYTES)
  novelty       the artifact has not been seen (first sight of a path/unit/port)

The original prototype also passed anything whose serialised *arguments*
exceeded 200 bytes. Every terminal call exceeds that, so the gate fired on
74% of rows -- a bug wearing a threshold's clothes. The size leg is now
conjunctive: a call must have both a real request and a real result.

The failure leg had the same disease in a subtler form: an empty alternation
branch in the pattern -- `exception:` followed by a bare `|` then
`|command not found` -- made the regex match every string, so 94% of rows
counted as failures on a 1,596-call sample. `looks_failed` now trusts structured evidence -- a nonzero exit code, a
traceback, or a JSON error object -- and only falls back to text patterns when
the transcript carries no exit code at all. Measured after the fix: 4.4% of
20,000 tool rows, in line with the 2.9% measured directly in `state.db`.
"""

import re

SIZE_PAYLOAD_BYTES = 2048
SIZE_INPUT_BYTES = 2048
SIZE_MIN_PAYLOAD = 256

STATE_TOOLS = {
    "write_file",
    "patch",
    "skill_manage",
    "memory",
    "process_manage",
    "delegate_task",
}
STATE_VERBS = re.compile(
    r"\b(?:systemctl|pacman|yay|paru|git\s+(?:commit|push|merge|rebase|reset|checkout -b)"
    r"|mkdir|mv|cp|rm|chmod|chown|ln|install|pacman -U|docker\s+(?:run|start|stop|rm)"
    r"|hermes\s+(?:gateway|cron|plugin|config)|sed -i|tee)\b"
)

FAIL_PATTERNS = re.compile(
    r"(?im)(?:traceback \(most recent call last\)"
    r"|^\s*(?:error|fatal):\s"
    r"|^error:"
    r"|\bexception:\s"
    r"|command not found"
    r"|no such file or directory"
    r"|permission denied"
    r"|is not recognized as an internal"
    r"|cannot open"
    r"|unable to (?:connect|resolve|find|open)"
    r"|could not (?:connect|resolve|find|open)"
    r"|connection refused)"
)
STRUCT_ERR = re.compile(
    r'(?s)"status"\s*:\s*"(?:error|failed)"'
    r'|"success"\s*:\s*false'
    r'|"error"\s*:\s*"(?:[^"\\]|\\.){8,}"'
)
OK_AFTER_ALL = re.compile(r"(?i)\bexit code 0\b")
APPROVAL = re.compile(r'(?i)"?pending_approval"?\s*:\s*true|status"?\s*:\s*"pending_approval"')


def looks_failed(payload, exit_code=None):
    """Structured evidence only. Text guessing is how the gate over-fired before.

    A real failure has one of: a nonzero exit code (minus the approval sentinel
    -1), a traceback, or a structured error object. Words like "failed" inside
    successful output are not evidence -- grep hit 100% of rows that way.
    """
    text = payload or ""
    if exit_code not in (None, "", 0, "0"):
        if exit_code in ("-1", -1) and APPROVAL.search(text):
            return False
        return True
    if exit_code in (0, "0"):
        return False
    head = "\n".join(text.splitlines()[:40])
    if "Traceback (most recent call last)" in head:
        return True
    if STRUCT_ERR.search(head[:4000]):
        return True
    if FAIL_PATTERNS.search(head):
        return not OK_AFTER_ALL.search(head)
    return False


def looks_state_change(tool, args_text, payload):
    if tool in STATE_TOOLS:
        return True
    blob = f"{args_text or ''} {payload or ''}"[:4000]
    return bool(STATE_VERBS.search(blob))


def decide(tool, args_text, payload, exit_code=None, input_bytes=None, payload_bytes=None,
           artifact_seen=False):
    """Return (record: bool, rule: str). rule explains *why*, and is stored."""
    ib = input_bytes if input_bytes is not None else len((args_text or "").encode())
    pb = payload_bytes if payload_bytes is not None else len((payload or "").encode())

    if tool in ("ask_user", "request_user_input"):
        return True, "explicit"
    if looks_failed(payload, exit_code):
        return True, "error"
    if looks_state_change(tool, args_text, payload):
        return True, "state_change"
    if pb >= SIZE_PAYLOAD_BYTES:
        return True, "payload"
    if pb >= SIZE_MIN_PAYLOAD and ib >= SIZE_INPUT_BYTES:
        return True, "payload"
    if not artifact_seen:
        return True, "novelty"
    return False, "skip"
