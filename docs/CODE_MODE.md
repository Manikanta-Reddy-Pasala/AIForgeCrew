# Fewer model calls per chat turn: batching and a script tool

Status: Phase 0 measured. Phase 1a dropped (see below). Phase 1b (`run_script`)
built and reviewed twice, off by default (`AIFORGE_CHAT_CODE_MODE=off`); bench
pending.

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
reply carries several calls, so it would rarely run.

Original plan:

- Read-only shell pipelines count as batchable reads
  (`readonly_pipeline` in the analyzer: every stage is a known read program,
  no writing redirect or flag, and `cd`/`VAR=`/`timeout` prefixes are allowed).
- The native tool descriptions and system prompt ask for every independent
  read in one reply.
- Pass: model calls drop by 15% or more, score holds on every job.

### Phase 1b: a `run_script` tool for reads only (built)

Code: `chat_agent/_tools/_script.py`, tests `tests/python/runtime/test_run_script.py`.

- The model writes short Python. The read tools are functions on `t`:
  `t.grep`, `t.read_lines`, `t.file_read`, `t.read_files`, `t.list_dir`,
  `t.find`, `t.git_*`, `t.code_search`, `t.codegraph_*`, `t.memory_lookup`,
  `t.skill_search`. `text(r)` gives a result's text. There is no shell and no
  write tool.
- Plain Python for reading: `import re`/`json`/`collections`/`itertools`/
  `math`/`os`, `open(path)` (read-only, through file_read), `os.walk`,
  `os.listdir`, `os.path`. Results read as attributes (`r.text`).
- `lib`: tested code helpers per language (Java, Kotlin, Python, Rust, Go,
  TS/JS, C/C++, C#, ...): `lib.symbol(name, path)` where it is defined,
  `lib.method(file, name)` its whole body (brace or indent matched, strings
  and comments skipped, annotations kept), `lib.callers(name, path)`,
  `lib.outline(file)`, `lib.tests_for(file)`, `lib.show(file, a, b)`. The
  source is `_tools/script_lib.py`: plain Python on the script's own names,
  sent to the child and run there, so it reads only through the tools. Other
  parts of AIForge can reuse the same helpers.
- Java dependencies: `lib.dep_find(name)` / `lib.dep_class(name)` read the
  project's jars and `~/.m2` directly (no program run): which artifact and
  version hold a class, and its fields and method signatures (generics
  kept) in the version the project's pom.xml asks for. The benchmark runs
  had spent 95 shell calls on `unzip -l`, `javap` and `jar tf` for this.
  1.7 s to index 1,355 jars once, 0.13 s per class after.
- Kept helpers: when no `lib` helper does what it needs, the model writes a
  function in its script and calls `keep(fn)`. If the script succeeds, the
  function has a docstring, passes the script checks and stands alone (reads
  only its own names, parameters, builtins, provided modules, `t`/`text`/
  `lib`/`open` or other helpers), it is saved as `<config>/script-lib/<name>.py`
  (`_tools/_script_store.py`, at most 200, oldest dropped). Every later
  script gets it as `lib.<name>`, checked again when loaded, and the system
  note lists the kept helpers with their first docstring line, so the next
  turn reuses a lookup instead of writing it again.
- A child process runs the script. Each tool call goes over JSON lines on
  stdio back to the parent and runs through `_invoke_tool`, only when the tool
  policy allows it outright and no PreToolUse hook watches it.
- Every string in a call's arguments is checked as a path (split like a
  `paths` string, resolved against the session folder and the workspace
  root, with and without `~`, case-insensitive on macOS). This is a
  deny-list of known credential locations, not a guarantee about every
  secret:
  - folders: `/proc`, `/sys`, `/dev`, `/run/secrets`, `/etc/ssl/private`,
    AIForge's config and security folders (its `chat-workspaces` and
    `chat-worktrees` stay open);
  - anywhere in a path (any user's home, a repo): `.ssh`, `.aws`, `.gnupg`,
    `.kube`, `.docker`, `.azure`, `.claude`, `.codex`, `.aiforge`,
    `.config/gh`, `.config/gcloud`, `.netrc`, `.npmrc`, `.pypirc`,
    `.git-credentials`;
  - file names: `.env*`, `*.pem`, `*.key`, `*.p12`, `*.jks`, `id_rsa` and
    the other ssh key names, `credentials`, `credentials.json`.
  grep, find and code search are refused on a folder that holds one of the
  fixed folders. Direct read tools are not limited this way; a script is,
  because the model sees only a summary of its calls. Result limits
  (`limit`, `top_k`) are capped at 500.
- The model reads the printed output (capped at 8K chars, in the child) and
  one line naming the calls made; the calls' arguments stay in the trace.
- A refused inner call raises an exception the script may catch
  (`except Exception`) and go on.
- Limits: 30 tool calls and 60 s. At the call limit, or a call asked for in
  the last 3 s, the script is told to stop and its printed output is kept.
  A script that computes past 60 s without calling a tool is killed and its
  output is lost. A tool call already running is not cut short.
- The probe guard counts every read the script made toward its read streak.
  New lines in a script's output count as progress for the turn budget. A
  script's reads are not marked as already seen, so the duplicate-read guard
  never skips a later direct read of a file the script printed only part of.
- Off by default: `AIFORGE_CHAT_CODE_MODE=off|auto|on`. `auto` decides only
  whether the tool is offered (native tool calling); a text-protocol call to
  it still runs. No model names in code.
- Pass: calls and tokens in each drop by 30% or more against main, and score
  is at least the baseline on every job.

#### How a script is kept to reading

Two layers, so a gap in one does not open the box:

1. **Operating system (required).** Before the script runs, the child takes
   away its own right to write files, run programs and open TCP connections:
   - Linux: Landlock takes away reading files and folders (the script reads
     only through `t.*`, which runs in the parent), writing, exec and device
     ioctl. A seccomp filter makes `socket()`, io_uring, `kill`/`tkill`/
     `tgkill` and any syscall of another ABI (x32, i386) fail. The child runs
     in its own session; the whole group is killed at the end.
   - macOS: a deny-by-default `sandbox-exec` profile: read files except the
     credential folders above, run this interpreter (and a framework build's
     `Python.app`), nothing else. macOS has no working address-space limit,
     so the parent kills a script over 1 GB resident.
   - Landlock needs kernel 5.13; the seccomp filter covers sockets on older
     kernels too (x86_64 and arm64). Signals to other processes are scoped
     from Landlock ABI 6.
   - Inside Docker it works when the container's seccomp profile allows the
     `landlock_*` syscalls (Docker's default does on current releases).
   - Where no sandbox can be set up the tool refuses, unless
     `AIFORGE_SANDBOX=1` (the AIForge docker box is the boundary; Landlock is
     then tried but optional) or the operator sets
     `AIFORGE_CHAT_SCRIPT_SANDBOX=off`.
   - Checked: nuc (Ubuntu 24.04, kernel 7.0, Landlock ABI 8); Landlock also
     inside Docker there. macOS 27 with a venv on a uv-managed Python and with
     Homebrew's framework Python 3.14. Apple's `/usr/bin/python3` stub (3.9,
     below AIForge's 3.11) re-executes another binary and is refused with
     "sandbox-exec failed". The child also gets no environment
   secrets, `RLIMIT_FSIZE` 0, a CPU limit, and on Linux a 1 GB address space.
2. **Language.** No imports, classes, `match`, async code, `open`/`exec`/`eval`/
   `getattr`, names or attributes starting with `_` (the bare `_` placeholder
   is allowed), frame attributes or `.format` (f-strings work). `re`, `json` and `collections` are namespaces holding only
   functions and types; `math` and `itertools` are given as they are. A
   module would lead to `sys` through its own attributes (`fnmatch.os`), so no
   module that has module attributes is handed over.

The first version had neither layer right: reviews found escapes through
allowed modules, `functools.update_wrapper` on a class, format strings, a
`t.sh` whose "read-only" shell check accepted lines that write, and later
`paths` strings and dicts past the path check, `match` patterns reading `_`
attributes, and an allow-by-default macOS profile. Each payload is a
regression test.

Inner tool calls run in the AIForge process, not in the sandbox: a script
reads what a direct read tool call could read, minus the deny-list above.
A slow inner call is not cut short by the 60 s limit; grep's own timeout is
60 s.

A third review found that the chat `grep` tool itself (not only scripts)
let a pattern such as `--pre=CMD` reach ripgrep as an option, which runs
CMD on every file searched. Fixed separately: rg gets `-e PATTERN -- PATH`,
codegraph refuses a query starting with `-`, and the Python grep fallback
skips symlinked files.

### Not now

Writes inside scripts (the same edit across N files) wait until Phase 1b has
been measured.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AIFORGE_CHAT_CODE_MODE` | `off` | `on`, or `auto` (only with native tool calling) offers `run_script` |
| `AIFORGE_CHAT_SCRIPT_MAX_CALLS` | 30 | tool calls per script |
| `AIFORGE_CHAT_SCRIPT_WALL_S` | 60 | seconds per script; no tool call starts in the last 3 s, a running one is not cut |
| `AIFORGE_CHAT_SCRIPT_OUT_CHARS` | 8000 | printed characters returned |
| `AIFORGE_SANDBOX` | unset | `1` in the AIForge docker box: scripts run even where no OS sandbox can be set up |
| `AIFORGE_CHAT_SCRIPT_SANDBOX` | `auto` | `off` runs scripts without the OS sandbox (operator choice) |

## Re-running Phase 0

```
PYTHONPATH=. python scripts/tool_chain_stats.py ~/work/bench-real/runs/*/ --json rows.json
```
