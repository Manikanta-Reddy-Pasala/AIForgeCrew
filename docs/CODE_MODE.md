# Fewer model calls per chat turn: batching and a script tool

Status: Phase 0 measured. Phase 1a dropped (see below). Phase 1b (`run_script`)
built, off by default (`AIFORGE_CHAT_CODE_MODE=off`); bench pending.

## Problem

Each model call re-reads the whole prompt. On a local model that costs most of
a turn's time and tokens (bad semver runs: 213–436 calls and 15–36M tokens in;
good ones: about 54 calls and 2.2M tokens).

The loop can already run several calls from one reply
(`chat_agent/_native.py`: up to `AIFORGE_CHAT_BATCH_READS=8` reads, 4 at once;
independent writes to different files run in order). That works only when the
model asks for several calls in one reply.

## Phase 0: what the traces show

`scripts/tool_chain_stats.py` over 158 bench runs (`<run>/cfg/chat_traces`):

| | count | share |
|---|---|---|
| tool calls | 23,071 | |
| model requests | 24,286 | 1.05 per tool call |
| reads the loop can batch (`_BATCHABLE`, one-program read commands) | 7,190 | 31% of calls |
| read-only shell lines the loop does **not** batch (`cd D && grep … \| head`, `git diff 2>&1`, `jar tf x \| grep`) | 3,899 | 17% of calls |
| file writes | 1,973 | 9% |
| other commands (build, test, run) | 7,735 | 34% |
| **foldable**: reads in a row that could be one call | 7,904 | **34% of calls** |
| dependent reads (arguments name something first seen in an earlier result) | 1,258 | 11% of reads |
| read output put into the context | 25M chars | about 158K chars per run |

What this means:

1. **The model almost never batches.** About one model request per tool call,
   so the existing batching rarely runs.
2. **About half of all calls are reads, and a third of all calls follow
   another read.** Collapsing each run of reads into one call would save
   about a third of the model calls.
3. **Most of those reads do not need an earlier result** (dependent reads are
   about 11%, by a name-matching estimate that undercounts reasoning
   dependence). Plain batching covers most of the gain. A script tool adds
   value for the rest: chains, loops and filtering big output.
4. **17% of calls are read-only shell lines the loop treats as commands**,
   because `_readonly_command` refuses `&&`, pipes and `2>&1`.

The share varies by job: foldable is 9% on pcb-aging and 71% on pcb-misincome.

## Plan

One change at a time, each benched against main on nuc with new tags.

### Phase 1a: widen batching (dropped)

Dropped before building: the system prompt has asked for several reads per
reply since `BATCH_READS_RULE` was added, and the model still sent one call per
reply in 1,016 of 1,018 benchmark replies. Wider batching only helps when a
reply carries several calls, so it would rarely run. The read-only shell check
it needed (`chat_agent/_readonly_shell.py`) is used by `run_script`'s `t.sh`.

Original plan:

- Read-only shell pipelines count as batchable reads
  (`readonly_pipeline` in the analyzer: every stage is a known read program,
  no writing redirect or flag, and `cd`/`VAR=`/`timeout` prefixes are allowed).
- The native tool descriptions and system prompt ask for every independent
  read in one reply.
- Pass: model calls drop by 15% or more, score holds on every job.

### Phase 1b: a `run_script` tool for reads only (built)

Code: `chat_agent/_tools/_script.py`, tests `tests/python/runtime/test_run_script.py`.

- The model writes short Python; tools are functions on `t`
  (`t.grep`, `t.read_lines`, `t.git_log`, `t.sh` for read-only lines,
  `t.codegraph_callers`, `t.memory_lookup`).
- A child process runs it (the docker sandbox when on). Each tool call goes
  over JSON lines on stdio back to the parent and through `_invoke_tool`, so
  scope, approval, hooks and trace all still apply.
- Only what the script prints comes back (capped near 8K chars).
- Limits: 30 inner calls, 60 s, a deadline check between calls.
- The probe guard counts every read a script made toward its read streak.
  A script's reads are not marked as already seen, so the duplicate-read
  guard never skips a later direct read of a file the script only printed
  part of.
- Read-only by construction: no `open`/`exec`/`eval`, no dunder or frame
  attributes, imports from pure modules only (checked on the syntax tree and
  again by the child's builtins), `RLIMIT_FSIZE` 0, an environment with no
  secrets. This stops mistakes, not hostile code; under `AIFORGE_SANDBOX` the
  box is the boundary.
- Off by default: `AIFORGE_CHAT_CODE_MODE=off|auto|on`; `auto` only with native
  tool calling. No model names in code.
- Pass: calls and tokens in each drop by 30% or more against Phase 1a, and
  score is at least the baseline on every job.

### Not now

Writes inside scripts (the same edit across N files) wait until Phase 1b has
been measured.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AIFORGE_CHAT_CODE_MODE` | `off` | `on`, or `auto` (only with native tool calling) offers `run_script` |
| `AIFORGE_CHAT_SCRIPT_MAX_CALLS` | 30 | tool calls per script |
| `AIFORGE_CHAT_SCRIPT_WALL_S` | 60 | seconds per script, tool calls included |
| `AIFORGE_CHAT_SCRIPT_OUT_CHARS` | 8000 | printed characters returned |

## Re-running Phase 0

```
PYTHONPATH=. python scripts/tool_chain_stats.py ~/work/bench-real/runs/*/ --json rows.json
```
