"""Hermes plugin shim for Corvid (user-installed, profile-scoped).

Copy this directory (or symlink it) to ``$HERMES_HOME/plugins/corvid/`` and set
``context.engine: corvid`` in the profile's config.yaml. Hermes loads the
directory only when that key names it.

The host imports this file as ``_hermes_user_context_engine.corvid`` and calls
``register(ctx)`` with a collector that captures ``register_context_engine``.
Only one engine may be active, and it owns compaction -- which is why
CorvidEngine builds a built-in ``ContextCompressor`` for itself in
``update_model()`` and delegates every compression call to it.
"""

import pathlib
import sys

# Where the corvid package lives. Set CORVID_SRC when the checkout is elsewhere.
_SRC = pathlib.Path(
    __import__("os").environ.get("CORVID_SRC") or "/home/eric/src/corvid"
)
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from corvid.engine import CorvidEngine  # noqa: E402


def register(ctx):
    ctx.register_context_engine(CorvidEngine(auto_inner=True))
