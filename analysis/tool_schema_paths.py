"""Check that corvid_ask survives both host paths that publish engine tool schemas.

Regression guard for the 2026-12-03 failure: `get_tool_schemas()` returned the
wrapped OpenAI form `{"type": "function", "function": {...}}`, which
`tools.mcp_tool_agent._reinject_post_build_tools` reads as `schema["name"]` —
that lookup returned None and the tool was dropped without an error, so the
model could not see corvid_ask at all. The flat form is the documented shape.

Runs the live `CorvidEngine.get_tool_schemas()` output through:
  1. `agent_init._inject_context_engine_tools`   (normalizes before appending)
  2. `tools.mcp_tool_agent._reinject_post_build_tools` (reads schema["name"] raw)

Usage:
    python analysis/tool_schema_paths.py [--hermes-home ~/.hermes/hermes-agent]

Exit status 0 = both paths carry corvid_ask, 1 = at least one dropped it.
"""
import argparse
import sys
import types

DEFAULT_HERMES = '/home/eric/.hermes/hermes-agent'


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--hermes-home', default=DEFAULT_HERMES,
                    help='Hermes install root (contains agent/ and tools/)')
    args = ap.parse_args()

    sys.path.insert(0, DEFAULT_HERMES + '/venv/lib/python3.11/site-packages')
    sys.path.insert(0, args.hermes_home)
    sys.path.insert(0, '/home/eric/src/corvid')

    from corvid.engine import CorvidEngine
    from agent.agent_init import _inject_context_engine_tools
    from tools.mcp_tool_agent import _reinject_post_build_tools

    class Engine:
        """Only what the two injection paths touch."""
        name = 'corvid'

        def get_tool_schemas(self):
            # unbound call: the method does not read self
            return CorvidEngine.get_tool_schemas(None)  # type: ignore[arg-type]

        def on_session_start(self, *a, **k):
            return None

    def fresh_agent(engine):
        a = types.SimpleNamespace()
        a.context_compressor = engine
        a.tools = []
        a.enabled_toolsets = ['context_engine']
        a.valid_tool_names = set()
        a.session_id = 'probe'
        a.platform = 'cli'
        a.model = 'm'
        a._gateway_session_key = None
        return a

    raw = CorvidEngine.get_tool_schemas(None)  # type: ignore[arg-type]
    print('raw schema:', raw)
    if isinstance(raw, dict):
        print('WARNING: get_tool_schemas returned a single dict, expected a list')

    a1 = fresh_agent(Engine())
    _inject_context_engine_tools(a1)
    names1 = [t.get('function', {}).get('name') for t in a1.tools]
    print('agent_init path -> tools=%d names=%s claimed=%s'
          % (len(a1.tools), names1, a1._context_engine_tool_names))

    a2 = fresh_agent(Engine())
    staged, name_set = [], set()
    claimed = _reinject_post_build_tools(a2, staged, name_set)
    names2 = [t.get('function', {}).get('name') for t in staged]
    print('reinject path   -> tools=%d names=%s claimed=%s'
          % (len(staged), names2, claimed))

    ok = 'corvid_ask' in names1 and 'corvid_ask' in names2
    print('RESULT:', 'PASS corvid_ask present on both paths' if ok
          else 'FAIL corvid_ask dropped on at least one path')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
