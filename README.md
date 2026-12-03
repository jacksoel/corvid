# Corvid

Episodic memory for an agent seat, built over the one record that is already
true: its own tool log.

A seat re-derives work it has already done — reads the same config again,
re-probes the same port, forgets that a unit is broken in a particular way.
Conversation memory does not fix this, because the failure lives in the
*execution* record, not in what was said about it. Corvid reads that record,
keeps the episodes that carry evidence, keys them by artifact, and puts the
right one back in front of the model before it starts over.

It is a `ContextEngine` decorator for [Hermes Agent](https://hermes-agent.nousresearch.com):
one engine may be active, and `select_context()` is the only seam that can
change what the model sees, so Corvid wraps the configured engine and passes
everything through except that one door.

## What it does

- **Reads the transcript, never writes it.** `state.db` is opened `mode=ro`.
  The ledger is a separate SQLite file.
- **Keys on the artifact, not the call.** A file path, a systemd unit, a port,
  a package, a search query. Two sessions that touched the same config are the
  same fact even though the calls share nothing.
- **Gates admission.** A call becomes an episode when it errored, changed
  something, returned a substantial payload, or was the first sight of an
  artifact. Listings, version checks and repeat noise are dropped.
- **Carries provenance per claim.** Every episode can name its session, message
  id, tool call id and timestamp.
- **Checks freshness before replay.** A replayed file episode carries the mtime
  captured at ingest; at ask time the file is stat'd again and the verdict is
  `unchanged`, `changed`, `missing` or `unknown`. Replay is conditional, because
  on this seat 43.1% of repeat file reads changed between reads.
- **Treats silence as an answer.** If nothing clears the evidence floor,
  `corvid ask` says so instead of inventing a hit.
- **Redacts credential-shaped text** before storage and before replay, and
  counts the redactions so a replayed episode can say how many were masked.
- **Has an off switch and a doctor.** `enabled=False` and `corvid doctor`.

## Install

```bash
git clone <this repo> ~/src/corvid
cd ~/src/corvid
python -m pip install -e .
```

No runtime dependencies beyond the standard library.

## Use from the shell

```bash
corvid ingest                      # discover state.db, ingest new messages
corvid ingest --src ~/.hermes/profiles/a8-obsidian/state.db --full
corvid ask "greenlight-gui.service failed to start"
corvid ask "searxng settings.yml" --json
corvid show 12598                  # one episode, with freshness
corvid stats
corvid doctor
```

`ask` prints ranked episodes with provenance, the artifact the question is
about, the freshness verdict, and the first lines of the stored payload. When
the ledger does not cover the question:

```
corvid: no episode matched "lattice QCD spacing in fermion determinant"
  30045 episodes in the ledger; nothing cleared the evidence floor.
  Silence is an answer: this seat's record does not cover it.
```

## Wire it into a seat

Hermes allows one active context engine, chosen in `config.yaml`:

```yaml
context:
  engine: corvid     # "compressor" switches back to the built-in
```

Install the plugin directory next to the profile, so the host's own loader
finds it:

```
$HERMES_HOME/plugins/corvid/
├── __init__.py      # puts the checkout on sys.path, calls register(ctx)
└── plugin.yaml
```

`corvid/plugin/` in this repo is that shim, ready to symlink. Setting
`context.engine` is the activation; no `plugins.enabled` entry is needed.

Registered this way Corvid *is* the engine, so it must also own compaction: it
builds a built-in `ContextCompressor` at the first `update_model()` (the moment
the host hands over the resolved model) and delegates every compression call to
it, so the seat keeps the compaction policy it had before. If no compressor can
be built, the engine falls back to a head-and-tail compactor rather than
letting the context grow to a provider error.

The engine exposes `name == "corvid"`, adds one tool, `corvid_ask`, so the agent
can ask the ledger deliberately rather than waiting to be fed, and logs one JSON
line per decision to `~/.corvid/trace.jsonl` (`CORVID_TRACE` overrides the path).

On the no-hit path `select_context()` returns the inner engine's value
unchanged, so the request stays byte-identical and the provider prompt cache is
not broken by a memory that had nothing to say.

A running gateway holds the engine it loaded at startup: changing
`context.engine` takes effect on the next `hermes gateway restart`, not in the
session that is already up.

## Layout

| path | what it holds |
| --- | --- |
| `corvid/artifact.py` | extraction of `(kind, key)` artifacts from text and from a tool call |
| `corvid/gate.py` | admission rules: `explicit`, `error`, `state_change`, `payload`, `novelty` |
| `corvid/redact.py` | credential-shape masks applied before storage and replay |
| `corvid/ledger.py` | SQLite schema: `episodes`, `episode_artifacts`, `artifacts`, `meta` |
| `corvid/ingest.py` | read-only transcript walk, call/result pairing, episode writing |
| `corvid/ask.py` | candidate retrieval, scoring, freshness, rendering, silence |
| `corvid/engine.py` | the `ContextEngine` decorator and the `corvid_ask` tool |
| `corvid/cli.py` | `ingest`, `ask`, `show`, `stats`, `doctor` |

## Measured on the A8 seat (2026-12-03)

Source: `~/.hermes/profiles/a8-obsidian/state.db`, read-only, full pass.

| metric | value |
| --- | --- |
| sessions scanned / tool calls paired | 1,350 / 50,843 |
| episodes kept | 30,045 (59.1% of calls) |
| calls gated out | 20,791 |
| rules | `state_change` 9,575, `payload` 9,358, `novelty` 8,897, `error` 2,215 |
| distinct artifacts | 19,100, of which 3,705 seen twice or more |
| calls whose `tool_call_id` carried a duplicated result row | 3,491 (flagged `ambiguous`) |
| secret-shaped strings redacted | 1,211 |
| file episodes whose source predates the call | 3,491 of 13,484 |
| full ingest wall time | 43 s |

The failure detector was measured separately at 4.4% of 20,000 tool rows, in
line with the 2.9% measured directly against the transcript.

### Live run (A8 seat, 2026-12-03)

Loaded through Hermes's own context-engine loader (`context.engine: corvid`,
plugin directory under `$HERMES_HOME/plugins/`), in a separate gateway process
so the running seat was not disturbed:

| what was asked | ledger answer | provider request |
| --- | --- | --- |
| "what does this seat's record say about greenlight-gui.service?" | episode #12599, `unit:greenlight-gui.service`, error, `unchanged` | block appended, 859 chars |
| "what is the lattice QCD spacing in the fermion determinant?" | silence | request untouched |

The positive turn answered from the episode with its provenance
(`session api-6acc7c652b4a5f64 msg 124820 call call_rt3f9tyk`) rather than
re-running `systemctl`. The negative turn is the one that found a bug: the
first version injected two irrelevant episodes (score 6, artifacts
`/run/user/1000` and `$HOME/.config/systemd/user`) because prose words alone
admitted them. Admission now requires an artifact anchor — a shared artifact,
or the question naming it in two words — and that question returns silence.

## What is not true yet

- **The gate is not tuned.** 58.9% admission is a starting point, not a
  result; the rules were written to avoid the two over-fires documented in
  `gate.py` (a 200-byte arguments leg that passed 74% of rows, and an empty
  alternation branch that made 94% of rows look like failures), not to hit a
  target.
- **The engine has run for two live turns, not a week.** It was exercised once
  as the active engine in a separate gateway process on this seat; the long
  session that is already up still runs the compressor until the gateway
  restarts.
- **Anchoring is a heuristic.** A question whose artifact is named only
  obliquely ("the thing that keeps dying") now returns silence instead of a
  guess. That is the chosen error budget, not a solved problem.
- **Redaction covers shapes, not values.** Twelve patterns; a secret in an
  unrecognised shape survives.
- **Backfill cannot witness freshness.** Only 3,491 of 13,484 file episodes
  describe a source that predates the call that read it — the rest replay with
  a `changed` verdict because the file on disk is newer than the excerpt. Live
  capture, ingesting minutes after the call, is where `unchanged` becomes the
  normal answer.
- **The selector is a scorer, not a model.** Ranking quality on a question
  written by someone other than the person who did the work is unmeasured.
- **The product case is not proven.** The gate it must pass is evidence that
  people lose time to re-derivation, and that a non-author can install this and
  reach an episode unaided. Neither has been observed.

## License

MIT
