"""Corvid — episodic memory over a Hermes seat's own tool log.

The ledger records what this seat actually did: which tool ran against which
artifact, what came back, and how to prove it. The selector puts an old
episode back in front of the model before it re-derives the work, and refuses
to answer when the record does not cover the question.

Read-only on the source: Corvid reads `state.db` and never writes it.
"""

__version__ = "0.1.0"

from . import artifact, ask, gate, ingest, ledger, redact  # noqa: F401

__all__ = ["artifact", "ask", "gate", "ingest", "ledger", "redact", "__version__"]
