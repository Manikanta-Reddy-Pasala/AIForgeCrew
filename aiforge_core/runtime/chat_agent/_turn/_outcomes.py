"""What a test or build run proved: a green suite on this exact tree, or the
same failure again.

Two readers. The verify-on-final gate skips its own run when the agent
already ran the full suite green on the tree as it is now — "as it is now"
means file CONTENT, not the list of dirty files, and "green" means the test
runner said so, not that a pipe to ``tail`` exited 0. And the same-failure
loop rule (:mod:`aiforge_core.runtime.same_failure`) sees every failing
command result, so a run that edits something different each round while
the same test keeps failing is caught.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import subprocess

from aiforge_core.runtime import cmd_finished, same_failure
from aiforge_core.runtime.failure_signature import (
    failure_of,
    result_text,
    runner_green,
)

from .._context import (
    _run_project_verify,
    _verify_fix_message,
    _verify_max_rounds,
    _verify_on_final_enabled,
    lint_only,
)
from . import _gaming
from ._progress import _SHELL_TOOLS, _digest, _refresh_tree

_TEST_CMD = re.compile(
    r"\b(pytest|npm test|npm run test|yarn test|pnpm test|jest|vitest|"
    r"mvn\S* (?:\S+ )*?(?:test|verify)|go test|cargo test|cargo nextest|gradlew? (?:\S+ )*?test|"
    r"python -m unittest|tox|ctest|meson test|bazel test|dotnet test|"
    r"make (?:\S+ )*?(?:test|check)|\S+ --gtest_\w+)\b")
#: A narrowed run proves only the part it ran.
_NARROW = re.compile(
    r"\s-k\b|\s-m\s+(?!pytest\b|unittest\b|tox\b)|--lf\b|--last-failed\b|--deselect\b|\s-t\b|"
    r"\s-x\b|--exitfirst\b|--maxfail\b|"
    r"--testNamePattern\b|--tests\b|\s-run\b|-Dtest=|-Dit\.test=|::|--gtest_filter\b|"
    r"\sctest\b.*\s-R\s|"
    r"\s[\w./-]+\.(?:py|js|jsx|ts|tsx|java|kt|go|rs)\b")
_FULL_MODES = ("all", "full")
_UNTRACKED_MAX = 500


def _is_test_run(name, args) -> bool:
    if name == "run_tests":
        return True
    cmd = str((args or {}).get("cmd") or (args or {}).get("command") or "")
    return name in _SHELL_TOOLS and bool(_TEST_CMD.search(cmd))


def _full_and_honest(name, args) -> bool:
    """The run covered the whole suite and its exit code is the runner's:
    no pipe (``| tail`` exits 0 whatever pytest did), no ``;`` or
    ``|| true``, no ``-k``/single-file narrowing."""
    args = args or {}
    if name == "run_tests":
        return (not str(args.get("pattern") or "").strip()
                and str(args.get("mode") or "fast") in _FULL_MODES)
    cmd = " " + str(args.get("cmd") or args.get("command") or "")
    return "|" not in cmd and ";" not in cmd and not _NARROW.search(cmd)


def _git_out(cwd, *args) -> bytes | None:
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=str(cwd),
            capture_output=True, timeout=10,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except Exception:  # noqa: BLE001 — a git hiccup must never break the turn
        return None
    return out.stdout if out.returncode == 0 else None


def content_fingerprint(cwd) -> str | None:
    """A hash of the tree's CONTENT against HEAD: the diff of tracked files
    plus every untracked file's bytes. None outside a git repository (no
    signal — never "unchanged")."""
    if not cwd:
        return None
    diff = _git_out(cwd, "diff", "HEAD", "--no-ext-diff", "--binary")
    if diff is None:
        return None
    digest = hashlib.sha1(diff)  # noqa: S324 — not security
    listing = _git_out(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    if listing is None:
        return None
    for rel in sorted(p for p in listing.split(b"\0") if p)[:_UNTRACKED_MAX]:
        path = rel.decode("utf-8", "replace")
        digest.update(rel + b"\0" + _digest(os.path.join(str(cwd), path)).encode())
    return digest.hexdigest()


def _note_green_tests(st, name, args, result, cwd) -> None:
    """Remember a passing FULL test run and the content it ran against. A
    command checked on until it finished counts as its original command; one
    still running proves nothing yet."""
    from aiforge_core.runtime.cleanup_detect import JOB_TOOLS
    starts = st.__dict__.setdefault("job_start_edits", {}) if hasattr(st, "__dict__") else {}
    if name not in JOB_TOOLS and isinstance(result, dict) and result.get("id") \
            and (result.get("running") or result.get("background")):
        starts[str(result["id"])] = getattr(st, "edits_made", 0)   # handed off
    job = str((args or {}).get("id") or "") if name in JOB_TOOLS else ""
    # a job checked on after edits landed tested the code as it was then
    stale = bool(job) and starts.get(job, getattr(st, "edits_made", 0)) \
        != getattr(st, "edits_made", 0)
    run = cmd_finished.as_run(name, args, result)
    if run is None:
        return
    name, args, result = run
    if not isinstance(result, dict) or not _is_test_run(name, args):
        return
    if stale:
        return                        # tested the code as it was before the edits
    st.last_test_cmd = (name, dict(args or {}))      # any test run: its interpreter
    try:                                              # the turn's best failure count so far
        _txt = result_text(result)
        if _TESTS_RAN.search(_txt or ""):
            from aiforge_core.runtime.parallel_subtasks import _fail_count
            from ._limits import note_test_fails
            _fails = (0 if result.get("ok") is True and not _RED_TEXT.search(_txt)
                      else max(1, _fail_count(_txt)) if result.get("ok") is not True
                      else _fail_count(_txt))
            from aiforge_core.runtime.shell_writes import command_of
            _cmd = command_of(args or {}) or ""
            try:
                from .._shell import test_identity
                _key = test_identity(_cmd)
            except Exception:  # noqa: BLE001
                _key = _cmd
            note_test_fails(st, _fails, _key)
            from . import _best_state
            _best_state.note(st, _cmd, _fails, cwd)
    except Exception:  # noqa: BLE001
        pass
    # The turn's own test command ended with exit 0 and no failure in its
    # output, on exactly this code: the finish check reads this when its own
    # guessed runner cannot run the project at all (see _project_verify).
    try:
        st.own_test_ok_fp = (content_fingerprint(cwd)
                             if result.get("ok") is True
                             and not _RED_TEXT.search(result_text(result)) else None)
    except Exception:  # noqa: BLE001
        st.own_test_ok_fp = None
    if result.get("ok") is not True or _RED_TEXT.search(result_text(result) or ""):
        # tests that never started for a missing dependency (tomlkit: yaml).
        # Also a run that "passed" only because a pipe hid the exit code: a
        # real Java service run piped every `mvn test` through `| tail -50`
        # (exit 0) while the output said "package org.junit… does not exist";
        # no note fired, the dependency was never added, the tests scored 0.
        try:
            from . import _env_guard
            from ._notes import hold
            _env = _env_guard.note(st, name, args, result_text(result), cwd)
            if _env:
                hold(st, _env)
            from aiforge_core.runtime.shell_writes import command_of as _cmd_of
            from ._base_reds import early_note
            _old = early_note(st, cwd, _cmd_of(args or {}) or "", result_text(result))
            if _old:
                hold(st, _old)
        except Exception:  # noqa: BLE001 — a hint never breaks a step
            pass
    known = _only_known_failures(st, result)
    _gaming.note_test_result(st, True if known else result.get("ok"))
    if result.get("ok") is not True and not known:
        st.last_green_fp = None
        st.narrow_green_fp = None             # a red run: nothing may skip the suite
        if _full_and_honest(name, args):
            st.last_full_test = (name, dict(args or {}))
            st.last_full_green = False
        return
    if not _full_and_honest(name, args):
        # proves nothing about the whole suite — but a green narrow run with
        # real tests is what lets a small change skip the end-of-turn suite
        if _no_pipe(name, args) and runner_green(result_text(result)) \
                and _RAN.search(result_text(result)):
            try:
                st.narrow_green_fp = content_fingerprint(cwd)
                st.narrow_green_cmd = str((args or {}).get("cmd") or (args or {}).get("command")
                                          or (args or {}).get("pattern") or "")
            except Exception:  # noqa: BLE001
                st.narrow_green_fp = None
        return
    st.last_full_test = (name, dict(args or {}))
    # a narrow green run after a red full one leaves the suite red: the
    # board-done check reads this, not tests_green (click t5 closed on a
    # green single-file run 4 s after the full suite failed)
    st.last_full_green = True
    text = result_text(result)
    if not (known or (runner_green(text) and _RAN.search(text))):
        return                        # a build with no test count ran no tests
    try:
        st.last_green_fp = content_fingerprint(cwd)
        st.green_at_edits = getattr(st, "edits_made", 0)
    except Exception:  # noqa: BLE001
        st.last_green_fp = None


_RAN = re.compile(r"\b[1-9]\d* passed\b")
#: The guessed runner could not use this machine's toolchain for the project:
#: a JDK/compiler release it does not support, a too-old rustc/CMake/Node, a
#: missing tool. That is the environment the harness ran in, not the work.
_TOOLCHAIN_MISMATCH = re.compile(
    r"release version \d+ not supported|invalid target release|invalid source release|"
    r"Unsupported class file major version|has been compiled by a more recent version of the Java|"
    r"requires rustc \S+ or newer|is not supported by the following package|"
    r"package `[^`]+` cannot be built because it requires rustc|"
    r"CMake \S+ or higher is required|Unsupported engine|engine \"node\" is incompatible|"
    r"command not found|No such file or directory: '(?:mvn|gradle|cargo|cmake|ctest|go|npm)'",
    re.I)
#: A runner's output that shows tests actually ran (any toolchain's counts).
_TESTS_RAN = re.compile(r"Tests run:\s*\d+|\b\d+% tests passed|^\[==========\] \d+ tests?|^Ok:\s+\d+|\b\d+ (?:passed|failed|failing)\b|^--- (?:FAIL|PASS)|"
                        r"^(?:ok|FAIL)\s+\S+|test result:|^Tests:\s", re.M)
#: Failure words in any runner's output (pytest, maven, gradle, jest, go, cargo).
_RED_TEXT = re.compile(r"\b[1-9]\d* (?:failed|errors?|failing)\b|\bFAILED\b|"
                       r"\bBUILD FAILURE\b|\bBUILD FAILED\b|^FAIL\b|\[ERROR\]|"
                       r"Failures:\s*[1-9]|Errors:\s*[1-9]|test result: FAILED", re.M)


_FAILED_ID = re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+)", re.M)


_KNOWN_WORDS = re.compile(r"already fail|known (?:failure|to fail|issue)|ignore it|"
                          r"flaky|pre-?existing|expected to fail|xfail", re.I)
#: The sentence asks for the test to be fixed: it is not one to ignore.
_FIX_WORDS = re.compile(r"\b(?:fix|repair|make (?:it|them|\S+) pass|should pass|must pass|"
                        r"don'?t ignore|do not ignore|not (?:a )?(?:flaky|known)|isn'?t flaky|"
                        r"regression|investigate|remove the xfail|un-?xfail)\b", re.I)


def _said_known(goal: str, name: str) -> bool:
    """The request names ``name`` (as a whole word) as already failing — not
    "fix it so `test_x` passes"."""
    for m in re.finditer(rf"(?<![\w]){re.escape(name)}(?![\w])", goal):
        # the sentence that names it, not the one before or after
        start = max(goal.rfind(". ", 0, m.start()), goal.rfind("\n\n", 0, m.start()))
        ends = [i for i in (goal.find(". ", m.end()), goal.find("\n\n", m.end())) if i >= 0]
        near = goal[start + 1 if start >= 0 else 0:min(ends) if ends else len(goal)]
        if _KNOWN_WORDS.search(near) and not _FIX_WORDS.search(near):
            return True
    return False


def _only_known_failures(st, result) -> bool:
    """Every failing test is one the request itself says already fails
    ("`test_lazy_load` already fails in this environment; ignore it"): the
    suite is as green as it can be. Needs the failing ids printed."""
    try:
        text = result_text(result)
        ids = _FAILED_ID.findall(text)
        goal = str(getattr(st, "goal", "") or "")
        if not ids or not goal or not re.search(r"\b\d+ failed\b", text) \
                or re.search(r"\b\d+ errors?\b", text):
            return False
        n_failed = int(re.findall(r"\b(\d+) failed\b", text)[-1])
        if n_failed != len(set(ids)):
            return False
        return all(_said_known(goal, i.rsplit("::", 1)[-1]) for i in ids)
    except Exception:  # noqa: BLE001
        return False


# ── the same failure, fix after fix ──────────────────────────────────────

def _state_key(st) -> str:
    if getattr(st, "tree_pending", False):
        with contextlib.suppress(OSError, ValueError, TypeError):
            _refresh_tree(st)         # a shell edit is a new state too
    return str(getattr(st, "state_fp", "") or "")


def note_failure(st, name, args, result):
    """Feed a failing test/build/command result to the same-failure rule.
    Returns None, ``("nudge", text)`` or ``("stop", text)``. A command
    checked on until it finished is judged on its whole output, as its
    original command; partial output of one still running never is."""
    run = cmd_finished.as_run(name, args, result)
    if run is None:
        return None
    name, args, result = run
    if name != "run_tests" and name not in _SHELL_TOOLS:
        return None
    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    if result.get("timed_out") or result.get("stopped") or result.get("blocked"):
        return None                   # not the code's failure
    fail = failure_of(result_text(result))
    return _judge(st, fail)


def _judge(st, fail):
    track = getattr(st, "same_fail", None)
    if track is None or not fail.signature:
        return None
    return same_failure.judge(track, fail, _state_key(st))


# ── verify on FINAL ──────────────────────────────────────────────────────

def _verify_on_final(st, step, cwd, plan_mode, builder):
    """Verify->fix on FINAL, then — tests green — the test-gaming check
    (:mod:`._gaming`). Returns continue or None."""
    sig = yield from _verify_fix(st, step, cwd, plan_mode, builder)
    if sig == "continue":
        return sig
    return (yield from _gaming.gate(st, step, cwd, plan_mode, builder))


def _verify_fix(st, step, cwd, plan_mode, builder):
    """Progress-gated verify->fix on FINAL: only an act-mode run that edited
    files with a real suite; loop while failures drop, else accept honestly.
    Returns continue or None."""
    # A + B: enforced verify→fix on FINAL (progress-gated). Only for an
    # act-mode run that actually EDITED files with a real test suite —
    # a Q&A turn (0 edits) or read-only plan mode is untouched. Up to
    # _verify_max_rounds() fix rounds (1 by default) while the failure count
    # drops; then the HONEST still-failing final is accepted rather than
    # churn. Opt out: AIFORGE_CHAT_VERIFY_ON_FINAL=0.
    # The agent already ran the whole suite green and the tree's content
    # has not changed since: running it again is the triple test run.
    if (getattr(st, "last_green_fp", None)
            and content_fingerprint(cwd) == st.last_green_fp):
        return None
    if plan_mode or builder or st.edits_made <= 0 or not _verify_on_final_enabled():
        return None
    if _small_and_tested(st, cwd):
        yield {"type": "thought", "role": "system",
               "text": "✓ small change, its own tests passed after the last edit — "
                       "skipping the full suite"}
        return None
    if st.verify_rounds >= _verify_max_rounds():
        # Out of fix rounds: no more send-backs, but the answer still says
        # what the checks show (a run improving 9 → 5 → 2 used all its rounds
        # and then answered "all tests pass" with 2 red).
        # once per code state: a later answer after more edits (a gaming
        # send-back, say) is checked again; the same tree never twice
        here = content_fingerprint(cwd) or f"edits:{st.edits_made}"
        if getattr(st, "verify_capped_at", None) == here:
            return None
        st.verify_capped_at = here
        _vok, _vout = _verify_known_ok(st, *_project_verify(st, cwd))
        _gaming.note_test_result(st, _vok)
        if _vok is not None:
            st.last_full_green = _vok     # a whole-tree verdict
        if _vok is False:
            try:
                from aiforge_core.runtime.parallel_subtasks import _fail_count
                _fails = _fail_count(_vout)
            except Exception:  # noqa: BLE001
                _fails = 1
            yield {"type": "thought", "role": "system",
                   "text": f"⚠ tests still failing ({_fails}) after "
                           f"{st.verify_rounds} fix rounds — stopping with the honest state."}
            step["text"] = still_failing_note(_fails, _vout) + (step.get("text") or "")
        elif _vok is None:
            step["text"] = not_checked_note(_vout) + (step.get("text") or "")
        return None
    yield {"type": "thought", "role": "system",
           "text": "⧗ running the project's checks before finishing…"}
    _vok, _vout = _verify_known_ok(st, *_project_verify(st, cwd))
    _gaming.note_test_result(st, _vok)
    if _vok is not None:
        st.last_full_green = _vok         # a whole-tree verdict
    if _vok is None:
        step["text"] = not_checked_note(_vout) + (step.get("text") or "")
    if _vok is not False:
        return None
    try:
        from aiforge_core.runtime.parallel_subtasks import _fail_count
        _fails = _fail_count(_vout)
    except Exception:  # noqa: BLE001
        _fails = 1
    if st.verify_prev_fails is not None and _fails >= st.verify_prev_fails:
        st.verify_stalls += 1
    else:
        st.verify_stalls = 0
    st.verify_prev_fails = _fails
    seen = _judge(st, failure_of(_vout))
    if st.verify_stalls < 2 and not (seen and seen[0] == same_failure.STOP):
        st.verify_rounds += 1
        if step.get("text"):        # the streamed answer, set aside
            yield {"type": "thought", "text": step["text"]}
        what = ("tests pass, lint found new undefined names" if lint_only(_vout)
                else f"tests failing ({_fails})")
        yield {"type": "thought", "role": "system",
               "text": f"✗ {what} — fixing "
                       f"(verify round {st.verify_rounds}/"
                       f"{_verify_max_rounds()})…"}
        msg = _verify_fix_message(_vout)
        if seen:
            msg += "\n\n" + seen[1]
        st.convo.append({"role": "user", "content": msg})
        return "continue"
    what = ("lint still finds new undefined names" if lint_only(_vout)
            else f"tests still failing ({_fails})")
    yield {"type": "thought", "role": "system",
           "text": f"⚠ {what} after "
                   f"{st.verify_rounds} fix rounds — stopping with "
                   "the honest state."}
    # The state is only honest if the ANSWER says so. Live: the run stopped
    # here with one test failing and the answer sent was "Done. pytest →
    # 1 passed". The harness ran the checks itself, so it says what it saw.
    step["text"] = still_failing_note(_fails, _vout) + (step.get("text") or "")
    return None


#: A change this size or smaller, tested green after its last edit, skips the
#: end-of-turn suite (``AIFORGE_CHAT_SMALL_SKIP=0`` turns that off).
_SMALL_FILES, _SMALL_LINES = 3, 120


def _no_pipe(name, args) -> bool:
    """The run's exit code is the test runner's (no pipe, ``;`` or ``||``)."""
    if name == "run_tests":
        return True
    cmd = str((args or {}).get("cmd") or (args or {}).get("command") or "")
    cmd = re.sub(r"^\s*cd\s+\S+\s*&&\s*", "", cmd)    # a leading cd is fine
    return not re.search(r"[|;&\n`]|\$\(", cmd)


def _run_covers(cmd: str, changed: list) -> bool:
    """The green run's command names a changed test file, or a test file named
    after a changed module (``helper.py`` -> ``test_helper.py``): it tested
    this change, not some unrelated part of the suite."""
    words = str(cmd or "")
    for f in changed:
        base = os.path.basename(f)
        stem = os.path.splitext(base)[0]
        if base.startswith("test_") or base.endswith("_test.py"):
            if base in words:
                return True
        elif stem and (f"test_{stem}" in words or f"{stem}_test" in words):
            return True
    return False


def _small_and_tested(st, cwd) -> bool:
    """The turn changed at most ``_SMALL_FILES`` files and ``_SMALL_LINES``
    lines since the work began, and a test run with passing tests ran on the
    code exactly as it is now, with no red whole-suite run on record.

    uc-feature (11-08): of an 89-s turn, 43 s were this end check running
    the whole sqlglot suite after the model's own test file had passed on
    the final code; OpenCode answers the same task in 32-53 s. A bigger
    change keeps the full check: there it is a small share of the turn and
    catches breakage elsewhere."""
    if os.environ.get("AIFORGE_CHAT_SMALL_SKIP", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    fp = getattr(st, "narrow_green_fp", None)
    if not fp or getattr(st, "last_full_green", None) is False \
            or getattr(st, "tests_green", True) is not True:
        return False
    try:
        if content_fingerprint(cwd) != fp:
            return False
        import subprocess
        from ._contract_gate import work_base
        base = work_base(st)
        if not base:
            return False
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), "diff",
                            "--numstat", base], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return False
        rows = [ln.split("\t") for ln in r.stdout.splitlines() if ln.strip()]
        new = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), "ls-files",
                              "--others", "--exclude-standard"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        changed = 0
        for row in rows:
            if len(row) < 3 or row[0] == "-":
                return False                  # a binary change: not small
            changed += int(row[0]) + int(row[1])
        for f in new:
            try:
                with open(os.path.join(str(cwd), f), encoding="utf-8", errors="replace") as fh:
                    changed += sum(1 for _ in fh)
            except OSError:
                return False
        if not (0 < len(rows) + len(new) <= _SMALL_FILES and changed <= _SMALL_LINES):
            return False
        return _run_covers(getattr(st, "narrow_green_cmd", ""),
                           [row[2] for row in rows] + new)
    except Exception:  # noqa: BLE001 — unsure: run the full check
        return False


def _project_python(st, cwd) -> "str | None":
    """The interpreter the turn's own test command ran the tests with (an
    absolute path that exists — the one proven to have the project's deps);
    never the runner's own .aiforge-venv. None: the runner builds its own."""
    import os
    try:
        from aiforge_core.runtime._report_pytest import _AIFORGE_VENV
        from aiforge_core.runtime.shell_writes import command_of
        from ._done_watch import _interpreter
        for last in (getattr(st, "last_test_cmd", None), getattr(st, "last_full_test", None)):
            if last:
                py = _interpreter(command_of(last[1]) or "")
                if py and os.path.isabs(py) and os.path.exists(py) and _AIFORGE_VENV not in py:
                    return py
        # The project's own environment, by the usual names: tomlkit's tests
        # need pyyaml, the box blocks system pip, the turn made a .venv with
        # it; the finish check still ran another python and said "1 error".
        from aiforge_core.runtime import repo_ident
        top = repo_ident.git_toplevel(cwd) or cwd
        for env in (".venv", "venv", "env"):
            for py in (os.path.join(top, env, "bin", "python"),
                       os.path.join(top, env, "Scripts", "python.exe")):
                if os.path.isfile(py) and os.access(py, os.X_OK):
                    return py
    except Exception:  # noqa: BLE001 — the runner builds its own
        return None
    return None


#: Display pipes after a test command: they cut the runner's own summary.
_DISPLAY_PIPE = re.compile(r"\s*(?:2>&1\s*)?\|\s*(?:tail|head|grep|egrep|less|more|cat|tee|sed|awk)\b.*$")


_LEAD_CD_RE = re.compile(r"^(\s*cd\s+\S+\s*&&\s*)")
_FIRST_CUT = re.compile(r"\s*(?:\d?>>?|&>|\|\|?|;|&&)")


def _bare_test_command(cmd: str) -> str:
    """The test command as the runner runs it: a leading ``cd X &&`` and env
    prefix kept, cut at the first redirect, pipe, ``;`` or ``&&`` after it.
    Re-run as typed, `mvn test 2>&1 > /tmp/o.txt; grep BUILD /tmp/o.txt` gave
    back grep's line and exit code: no test counts, the check fell back to a
    compile, and a real Java service turn finished with a test it broke."""
    m = _LEAD_CD_RE.match(cmd or "")
    head, rest = (m.group(1), (cmd or "")[m.end():]) if m else ("", cmd or "")
    return (head + _FIRST_CUT.split(rest, maxsplit=1)[0]).strip()


#: A JVM test filter naming one fully qualified class (Gradle --tests, Maven -Dtest).
_ONE_CLASS = re.compile(r"""(--tests[ =]|-Dtest=)(["']?)((?:[a-z_][\w]*\.)+)([A-Z][\w$]*)(?:[#.][\w*]+)?\2""")


def _widen_to_package(cmd: str) -> str:
    """The finish check runs the whole package of a single-class test filter:
    a real Kotlin run tested only the class it wrote (45 runs), and its change
    broke 10 tests of the existing class next to it that it never ran.
    AIFORGE_CHAT_FINISH_PACKAGE_TESTS=0 keeps the command as it was."""
    if os.environ.get("AIFORGE_CHAT_FINISH_PACKAGE_TESTS", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return cmd
    hits = list(_ONE_CLASS.finditer(cmd))
    if len(hits) != 1:
        return cmd                       # none, or several filters: keep as written
    m = hits[0]
    pkg = m.group(3).rstrip(".")
    return cmd[:m.start()] + f"{m.group(1)}{m.group(2)}{pkg}.*{m.group(2)}" + cmd[m.end():]


def _rerun_own_test(st, cwd) -> "tuple[bool, str] | None":
    """The turn's own last test command, run again on the final code, for a
    project the harness's guessed runner cannot run (a toolchain the command
    sets up and the guess does not). ``(green, output)``, or None when there
    is no such command or it ran no tests.

    A real Java service turn re-keyed accounts, broke an existing test
    in the very class it worked on, and finished: the guessed "mvn -q test"
    could not run on the system JDK and the regression watch only knows
    pytest, so nothing re-ran the class. Its own command
    (JAVA_HOME=<jdk24> mvn -o -q test -Dtest=<Class>) runs it."""
    try:
        from aiforge_core.runtime.shell_writes import command_of
        from aiforge_core.runtime.parallel_subtasks import _fail_count
        from ._done_watch import _run
        last = getattr(st, "last_test_cmd", None) or getattr(st, "last_full_test", None)
        cmd = command_of(last[1]) if last else ""
        cmd = _bare_test_command(_DISPLAY_PIPE.sub("", cmd or "").strip())
        if not cmd or not _TEST_CMD.search(cmd):
            return None
        cmd = _widen_to_package(cmd)
        try:
            limit = int(os.environ.get("AIFORGE_CHAT_FINISH_RERUN_S", "600"))
        except ValueError:
            limit = 600
        code, out = _run(cmd, str(getattr(st, "cwd", "") or cwd), timeout=limit)
        from aiforge_core.runtime.failure_signature import _ANSI
        out = _ANSI.sub("", out or "")    # Maven colours split "Tests run:" apart
        if not _TESTS_RAN.search(out):
            return None
        fails = _fail_count(out)
        green = code == 0 and fails == 0
        if not green:
            from ._base_reds import same_reds_at_base
            if same_reds_at_base(st, str(getattr(st, "cwd", "") or cwd), cmd, out, limit):
                st.base_reds_note = (f"{fails} failing test(s) fail the same way on the "
                                     "original code (not caused by this change)")
                return True, out
        return green, out
    except Exception:  # noqa: BLE001 — the finish check must never break a turn
        return None


def _python_project(cwd) -> bool:
    """The project at ``cwd`` is a Python one (by its marker files)."""
    try:
        from aiforge_core.runtime import git_target
        from aiforge_core.runtime.integration_report import _detect_lang
        return _detect_lang(git_target.command_base(cwd) or cwd) == "python"
    except Exception:  # noqa: BLE001
        return True                   # unknown: keep the full check


#: Compile code AND tests, no test run: marker file -> command.
_COMPILE_CMDS = (
    ("pom.xml", "mvn -q -o test-compile"),
    ("build.gradle", "./gradlew -q --offline testClasses"),
    ("build.gradle.kts", "./gradlew -q --offline testClasses"),
    ("Cargo.toml", "cargo test --no-run --quiet"),
    ("go.mod", "go vet ./..."),
)


def _compile_check(st, cwd) -> "tuple[bool | None, str] | None":
    """``(ok, output)`` of compiling the project's code and tests; a JDK that
    is too old is retried once with an installed one that fits. None when the
    project has no known compile command; ``(None, out)`` when the toolchain
    still cannot build it (no verdict)."""
    try:
        from aiforge_core.runtime import git_target
        from aiforge_core.runtime.failure_signature import _ANSI
        from ._done_watch import _run
        from ._env_guard import _JDK_TOO_OLD, installed_jdks
        root = git_target.command_base(getattr(st, "cwd", "") or cwd) or cwd
        cmd = next((c for marker, c in _COMPILE_CMDS
                    if os.path.isfile(os.path.join(root, marker))), None)
        if not cmd:
            return None
        try:
            limit = int(os.environ.get("AIFORGE_CHAT_FINISH_COMPILE_S", "300"))
        except ValueError:
            limit = 300
        code, out = _run(cmd, root, timeout=limit)
        out = _ANSI.sub("", out or "")
        m = _JDK_TOO_OLD.search(out)
        if code != 0 and m:
            raw = int(next(g for g in m.groups() if g))
            need = raw - 44 if raw >= 45 else raw
            fit = [h for v, h in installed_jdks() if v >= need]
            if not fit:
                return None, out
            home = fit[-1]                      # the oldest one that is new enough
            code, out = _run(f"JAVA_HOME={home} PATH={home}/bin:$PATH {cmd}", root,
                             timeout=limit)
            out = _ANSI.sub("", out or "")
            if code != 0 and _JDK_TOO_OLD.search(out):
                return None, out
        if code == 0:
            return None, out                    # it builds; no test ran, so no verdict
        if _TOOLCHAIN_MISMATCH.search(out) and "error:" not in out.lower():
            return None, out
        return False, ("[the code or its tests do not compile]\n" + out[-6000:])
    except Exception:  # noqa: BLE001 — the finish check must never break a turn
        return None


def _project_verify(st, cwd):
    """``(ok, output)`` of the finish check: the harness's own project runner,
    unless it could not run the tests at all (no counts, a collection error)
    while the turn has a full test command that does (``own_test_verdict``).
    click: the runner's guessed command failed to collect a suite the model
    ran green ("(999) failing", two false fix rounds). The runner's verdict
    stands whenever it ran tests: it covers the whole tree and the lint legs."""
    py = _project_python(st, cwd)
    # A non-Python project the turn tested itself: its own command is the check
    # (the toolchain it set up, the classes it touched). The guessed runner ran
    # the WHOLE Java service suite ("mvn -q test", every class, online) for
    # 10+ minutes at the end of a real job, against the user's own rule to run
    # only the touched classes.
    if not py and not _python_project(cwd):
        own = _rerun_own_test(st, cwd)
        if own is not None:
            return own
        if getattr(st, "last_test_cmd", None) or getattr(st, "last_full_test", None):
            # The turn ran tests, and re-running them gave no counts: a compile
            # that passes is not a test verdict (it vouched for a broken test).
            return None, ""
        # No test command of its own: compile the code and the tests instead of
        # guessing the whole suite (which ran 13+ minutes on a Java service,
        # twice). A broken build is what this catches: two real jobs ended with
        # code or a new test that did not compile (0/18, 0/8).
        built = _compile_check(st, cwd)
        if built is not None:
            return built
    ok, out = _run_project_verify(cwd, python=py) if py else _run_project_verify(cwd)
    try:
        from aiforge_core.runtime.parallel_subtasks import _fail_count
        if ok is not False or lint_only(out) or _fail_count(out) != 999:
            return ok, out
        from aiforge_core.runtime.shell_writes import command_of
        from ._done_watch import _interpreter, own_test_verdict
        last = getattr(st, "last_full_test", None)
        cmd = command_of(last[1]) if last else ""
        from aiforge_core.runtime import git_target
        base = git_target.command_base(getattr(st, "cwd", None) or cwd) or cwd
        # Not a Python tree and the runner never got to the tests because of
        # its toolchain (seen twice on a real Java service chain: the
        # guessed "mvn -q test" on the system JDK 21, the repo needs 24): no
        # verdict, whatever the turn ran last.
        if not py and not _TESTS_RAN.search(out or "") and _TOOLCHAIN_MISMATCH.search(out or ""):
            own = _rerun_own_test(st, cwd)
            return own if own is not None else (None, out)
        if not _whole_suite(cmd or "", base):
            # Not a Python tree, the guessed runner ran no test at all, and the
            # turn's own test command passed on this very code: the runner's
            # failure is its environment, not the work. A real Java service
            # job: "mvn -q test" ran on the system JDK 21 where the repo needs 24
            # ("release version 24 not supported"), the model was told its tests
            # fail, rewrote pom.xml to chase it, and the false "checks still
            # FAIL" note was saved into memory.
            if not py and not _TESTS_RAN.search(out or "") \
                    and getattr(st, "own_test_ok_fp", None) \
                    and st.own_test_ok_fp == content_fingerprint(cwd):
                return None, out
            # a narrower run cannot stand for the tree; a runner that cannot
            # run this suite on the original code either has no verdict
            return (None, out) if _runner_broken_at_base(st, cwd, py) else (ok, out)
        own = own_test_verdict(st)
    except Exception:  # noqa: BLE001 — the runner's verdict stands
        return ok, out
    if own is None:
        return (None, out) if _runner_broken_at_base(st, cwd, py) else (ok, out)
    green, own_out = own
    if not green:
        return False, own_out
    try:
        from aiforge_core.runtime.integration_report import _static_lint_python
        py = _interpreter(cmd)
        if py:
            lint_ok, lint = _static_lint_python(cwd, py, None)
            if not lint_ok:
                return False, own_out + lint
    except Exception:  # noqa: BLE001 — the lint leg is best effort
        pass
    # (the python runner it stands in for runs this lint leg only, no
    # tsc / go vet gate)
    return True, own_out


_BROKEN_AT_BASE: dict = {}


def _runner_broken_at_base(st, cwd, py=None) -> bool:
    """The harness's project runner cannot run this repo's tests on the
    original code either (no counts, a collection error there too): its
    'could not run' says nothing about the turn's edits, so the finish has no
    verdict instead of a false "checks still FAIL" (sqlglot: a pytest
    deprecation warning breaks the runner's collection; a 6/6 feature answer
    went out with that note). Checked once per repo and base commit on a
    throwaway git worktree that reuses the repo's runner venv (no install:
    an install failure must not read as a broken base); a broken conftest the
    turn wrote still fails. No check without the turn's recorded base commit
    or an existing runner venv."""
    import shutil
    import subprocess
    import tempfile
    from aiforge_core.runtime import repo_ident
    from aiforge_core.runtime._report_pytest import _AIFORGE_VENV
    top = repo_ident.git_toplevel(cwd)
    base = getattr(st, "dw_base_rev", None)
    venv = os.path.join(top, _AIFORGE_VENV) if top else ""
    # the same interpreter as the turn's run: the project's own, else the venv
    if not top or not base or (not py and not os.path.isdir(venv)):
        return False
    try:
        rev = subprocess.run(["git", "-C", top, "rev-parse", "--verify", f"{base}^{{commit}}"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if not rev:
        return False
    key = (top, rev)
    if key in _BROKEN_AT_BASE:
        return _BROKEN_AT_BASE[key]
    broken = False
    tmp = tempfile.mkdtemp(prefix="af-runner-base-")
    added = False
    try:
        r = subprocess.run(["git", "-C", top, "worktree", "add", "--detach", tmp, rev],
                           capture_output=True, text=True, timeout=60)
        added = r.returncode == 0
        if added:
            from aiforge_core.runtime.parallel_subtasks import _fail_count
            if py:
                ok, out = _run_project_verify(tmp, python=py)
            else:
                os.symlink(venv, os.path.join(tmp, _AIFORGE_VENV))
                ok, out = _run_project_verify(tmp)
            broken = ok is False and _fail_count(out) == 999 and not lint_only(out)
    except Exception:  # noqa: BLE001 — unknown: keep the runner's verdict
        broken = False
    finally:
        if added:
            subprocess.run(["git", "-C", top, "worktree", "remove", "--force", tmp],
                           capture_output=True, text=True, timeout=60)
        shutil.rmtree(tmp, ignore_errors=True)
        subprocess.run(["git", "-C", top, "worktree", "prune"],
                       capture_output=True, text=True, timeout=30)
    _BROKEN_AT_BASE[key] = broken
    return broken


_TOP_TESTS = frozenset({"tests", "test", "testing", "."})
#: pytest options that take a value as the next word.
_VALUE_OPTS = frozenset({"-p", "--rootdir", "--basetemp", "-W", "--junitxml",
                         "--log-level", "--tb", "-r", "--durations"})
#: options that narrow what is collected or skip conftests / passed tests
_NOT_WHOLE = ("--ignore", "--deselect", "--noconftest", "--sw", "--stepwise",
              "--confcutdir", "-c", "--config-file", "--lf", "--last-failed",
              "--ff", "--pyargs")


def _whole_suite(cmd: str, base: str = "") -> bool:
    """A pytest run over the whole suite: no paths after ``pytest``, or only
    the top-level test folder (``tests``), from the folder the shell starts
    in (``base``) or a repo root (a leading ``cd``, resolved against
    ``base``), with nothing that narrows collection (--ignore, --noconftest,
    -o testpaths=, stepwise...). ``pytest tests/unit`` or ``cd backend &&
    pytest`` inside a repo is not: a conftest broken elsewhere would not show."""
    import os
    import re
    import shlex
    m = re.match(r"\s*cd\s+(\S+)\s*&&\s*", cmd or "")
    if m:
        if not base:
            return False
        target = os.path.realpath(os.path.join(base, os.path.expanduser(m.group(1))))
        if target != os.path.realpath(base):
            from aiforge_core.runtime.repo_ident import git_toplevel
            top = git_toplevel(target)
            if not top or os.path.realpath(top) != target:
                return False      # a folder inside a repo, not its root
        cmd = cmd[m.end():]
    if re.search(r"&&|\|\||[;|`]|\$\(", cmd or ""):
        return False
    try:
        words = shlex.split(cmd)
    except ValueError:
        return False
    at = next((i for i, w in enumerate(words) if w == "pytest" or w.endswith("/pytest")), None)
    if at is None:
        return False
    skip = False
    for w in words[at + 1:]:
        if skip:
            skip = False
            continue
        if w.startswith(_NOT_WHOLE) and w.split("=")[0] in _NOT_WHOLE:
            return False
        if w in ("-o", "--override-ini") or w.startswith(("-o", "--override-ini=")):
            return False          # can reset testpaths / python_files
        if w in _VALUE_OPTS:
            skip = True
            continue
        if w.startswith("-"):
            continue
        if w.rstrip("/") not in _TOP_TESTS:
            return False
    return True


def _verify_known_ok(st, ok, out):
    """``(ok, out)`` with a run whose only failures the request itself calls
    known (``_only_known_failures``) counted as passing — the same verdict
    the green fingerprint, the done watch and the item log give it."""
    if ok is False and _only_known_failures(st, {"ok": False, "stdout": out}):
        return True, out
    if ok is False and not lint_only(out):
        # Red only for tests the original code fails too: the turn's own full
        # test command, run again, with each failure checked on a worktree of
        # the starting commit (uc-feature: 3 failures already in the repo,
        # two fix rounds and 4 of the run's 6 minutes spent on them).
        green = _own_green(st)
        if green is None:
            green = _ids_green(st, out)
        if green is not None:
            return True, green
    return ok, out


def _ids_green(st, out) -> "str | None":
    """The harness's red run when every test it names as failing fails the
    same way on the commit the work started from: those tests alone, run with
    the turn's own pytest interpreter (uc-feature: the turn only ran
    tests/test_helper.py, so no whole-suite command could vouch; 3 tests the
    repo already failed cost two fix rounds and three 80-s suite runs)."""
    import re as _re
    last = getattr(st, "last_test_cmd", None)
    text = out or ""
    from ._done_watch import failing_ids
    got = failing_ids(text)
    if got is None:
        return None                       # no summary: the list may be cut
    fails, errs = got
    ids = sorted(fails | errs)
    if not last or not ids or len(ids) > 40 or getattr(st, "own_red_at", None):
        return None
    # every failure named: the summary's counts are the listed ids, and no
    # collection error (no ::) hides among them
    n_f = _re.findall(r"\b(\d+) failed\b", text)
    n_e = _re.findall(r"\b(\d+) errors?\b", text)
    if (n_f and int(n_f[-1]) != len(fails)) or (n_e and int(n_e[-1]) != len(errs)) \
            or _re.search(r"^ERROR\s+(?!\S+::)\S+", text, _re.M):
        return None
    try:
        from aiforge_core.runtime import git_target
        from aiforge_core.runtime.shell_writes import command_of
        from ._contract_gate import work_base
        from ._done_watch import _interpreter, pre_existing
        py = _interpreter(command_of(last[1]) or "")
        base = work_base(st)
        if not py or not base:
            return None
        cwd = str(getattr(st, "cwd", "") or ".")
        here = git_target.command_base(cwd) or cwd
        key = (content_fingerprint(cwd) or f"edits:{getattr(st, 'edits_made', 0)}", tuple(ids))
        cached = getattr(st, "ids_green_at", None)
        if cached and cached[0] == key:
            return cached[1]
        import shlex
        cmd = f"{shlex.quote(py)} -m pytest -q -p no:cacheprovider " + " ".join(
            shlex.quote(i) for i in ids)
        # only the named tests: the suite's error total cannot match a rerun of three
        verdict = out if pre_existing(here, cmd, text, base, only_failing=True) else None
        st.ids_green_at = (key, verdict)
        return verdict
    except Exception:  # noqa: BLE001 — the runner's verdict stands
        return None


def _own_green(st) -> "str | None":
    """The output of the turn's own full test command when it is green or
    red only for failures the original code has (``own_test_verdict``).
    Only a whole-suite command stands for the tree, and only against the
    commit the work started from (never a HEAD that may hold the turn's own
    commit); once per code state and command."""
    last = getattr(st, "last_full_test", None)
    try:
        from aiforge_core.runtime import git_target
        from aiforge_core.runtime.shell_writes import command_of
        from ._contract_gate import work_base
        cmd = command_of(last[1]) if last else ""
        cwd = str(getattr(st, "cwd", "") or ".")
        if not cmd or not _whole_suite(cmd, git_target.command_base(cwd) or cwd):
            return None
        base = work_base(st)
        if not base:
            return None
    except Exception:  # noqa: BLE001
        return None
    here = (content_fingerprint(cwd) or f"edits:{getattr(st, 'edits_made', 0)}", cmd)
    cached = getattr(st, "own_green_at", None)
    if cached and cached[0] == here:
        return cached[1]
    out = None
    try:
        from ._done_watch import own_test_verdict
        if not getattr(st, "dw_base_rev", None):
            st.dw_base_rev = base         # pre_existing compares against this
        v = own_test_verdict(st)
        if v and v[0]:
            out = v[1]
        elif v is not None:
            st.own_red_at = here           # the turn's own whole suite says red
    except Exception:  # noqa: BLE001 — the runner's verdict stands
        out = None
    st.own_green_at = (here, out)
    return out


def not_checked_note(output: str) -> str:
    """The line put in front of an answer when the harness could not run the
    project's checks because its tools could not be installed; empty otherwise.
    A C++ repo on a box with no compiler got "checks still FAIL (toolchain
    install failed)" and fix rounds, with no file of it ever compiled."""
    from aiforge_core.runtime.tools.project_runner import TOOLCHAIN_MISSING
    first = (str(output or "").strip().splitlines() or [""])[0]
    if not first.startswith(TOOLCHAIN_MISSING):
        return ""
    return (f"⚠ AIForge could not run the project's checks here: {first[:400]}. "
            "They did not fail, they did not run; any test result below is from "
            "the agent's own runs.\n\n")


def still_failing_note(fails, output: str) -> str:
    """The line put in front of an answer when the project's own checks, run
    by the harness as the turn ends, still fail."""
    rows = [ln.strip() for ln in str(output or "").splitlines() if ln.strip()]
    detail = (rows[-1].strip("= ")[:160] if rows
              else (f"{fails} failing" if fails else ""))
    return ("⚠ The project's checks still FAIL as this turn ends"
            + (f" ({detail})" if detail else "")
            + ". What follows is not a verified result.\n\n")
