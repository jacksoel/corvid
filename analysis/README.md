# analysis/

Benchmarks and run artifacts for the Corvid context engine. Kept in the repo
because the claims they support are made outside it — in the vault note
`Corvid Seat Build and Test A8 2026-12-03` — and the bench homes that produced
them were deleted after the run. Without these files the numbers cannot be
re-derived or checked, only re-run at the cost of two cloned profiles and an
API budget.

## Harnesses

| file | question it answers |
| --- | --- |
| `c5_bench.py` | Paired cold-vs-warm bench on a task class the seat has done before: does recall cost fewer tool calls? |
| `surfing_tab_bench.py` | Same paired design, local class: read Obsidian's live tab list over Surfing MCP. Read-only, so no reset between reps. |
| `discovery_census.py` | Read-only ceiling estimate over the ledger: how many calls pass before the agent first reaches a target it has touched before? If that ceiling is small on every class, the call-count bench cannot reach its threshold. |
| `tool_schema_paths.py` | Regression guard that `corvid_ask` survives both host paths that publish engine tool schemas (the wrapped-vs-flat schema drop of 2026-12-03). |

Both benches drive two cloned Hermes profiles that differ in exactly one key,
`context.engine`: `compressor` (cold, Corvid not loaded) and `corvid` (warm).
The warm arm reads a frozen copy of the ledger, never production.

## results/

- `prereg-c5b.json` — the design, written before grading. Timestamps inside
  show the pre-registration and the one revision that preceded any graded rep;
  that ordering is the whole point of keeping the file.
- `c5b_ab.jsonl` — one row per rep, 8 per arm: keys hit, tool calls, injected
  flag, block size, wall seconds, session id, nonce. This is the raw evidence
  for the reported p-value.
- `c5b_summary.json` — per-arm call counts and the exact permutation test over
  all C(16,8) = 12,870 splits.
- `surfing_tab_bench.jsonl` — rows from the local-class run.

`c5b_smoke.jsonl` and `c5b_rerun_prefix.jsonl` are deliberately ignored (see
the root `.gitignore`): they record failed launches from the gateway-collision
fault, not results. The fault and its fix are written up in the vault note.

## Running

The harnesses expect the arms' Hermes homes to exist and take their paths from
the environment, because a profile created under `~/.hermes/profiles` is parked
by the multiplexer: set `C5_HOMES`, `C5_COLD`, `C5_WARM`. Each arm's `.env`
must carry its own `CORVID_LEDGER` — an exported variable does not reach a
gateway started for a named home, and the fallback is the production ledger,
which reads as a passing run. The rebuild recipe is in the vault note under
`Second run: the same arms, pre-registered`.
