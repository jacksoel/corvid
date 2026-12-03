"""Redaction of credential-shaped text before anything is stored or replayed.

The ledger keeps excerpts of tool output. Tool output occasionally contains a
key, a token, a password or a private key. Corvid stores the *shape* of what
happened, never the secret: redact first, store second, and count what was
redacted so a replayed episode can say so.
"""

import re

_MASKS = [
    # PEM blocks, before anything else can chew on their body
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED PRIVATE KEY]"),
    # common provider key shapes
    (re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"), "[REDACTED SLACK TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED AWS KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"), "[REDACTED GOOGLE KEY]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"), "[REDACTED NPM TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"), "[REDACTED JWT]"),
    # key=value / key: value where the key names a secret
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_.\-]*(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|token))"
            r"(\s*[=:]\s*)(\"[^\"]{6,}\"|'[^']{6,}'|[^\s,;]{6,})"
        ),
        r"\1\2[REDACTED]",
    ),
    # Authorization headers
    (re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)\S+"), r"\1[REDACTED]"),
    # URLs carrying userinfo
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
]


def redact(text):
    """Return (clean_text, n_redactions)."""
    if not text:
        return "", 0
    n = 0
    out = text
    for pat, repl in _MASKS:
        out, k = pat.subn(repl, out)
        n += k
    return out, n


PATTERNS = [p for p, _ in _MASKS]
