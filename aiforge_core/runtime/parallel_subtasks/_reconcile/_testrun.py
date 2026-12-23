"""Test/build execution, output collection, steering, and failure classification.

Split from ``parallel_subtasks._reconcile`` (mechanical move, behaviour identical)."""
from __future__ import annotations

import os
import re
import subprocess

from pydantic import BaseModel


def _reconcile_rounds() -> int:
    try:
        return max(0, min(16, int(os.environ.get("AIFORGE_RECONCILE_ROUNDS", "12"))))
    except ValueError:
        return 12


def _escalation_model() -> "str | None":
    """The model to hand a STUCK residual to (F: escalation ladder). Priority:
    1. AIFORGE_ESCALATION_MODEL (explicit),
    2. a stronger reasoning role's configured model (reasoner/reviewer/critic/
       architect) when it DIFFERS from the reconcile default — so a deploy that
       assigns a bigger model to reasoning roles auto-escalates without extra
       env. Returns None when no distinct stronger model exists (nothing to
       escalate to — don't pretend). Config-driven, no hardcoded model id."""
    env = os.environ.get("AIFORGE_ESCALATION_MODEL", "").strip()
    if env:
        return env
    try:
        from aiforge_core.config import agent_config as _ac
        cfg = _ac.load_all() or {}
        base = ((cfg.get("doer") or {}).get("model")
                or (cfg.get("_default") or {}).get("model") or "").strip()
        for role in ("reasoner", "reviewer", "critic", "architect", "planner"):
            m = ((cfg.get(role) or {}).get("model") or "").strip()
            if m and m != base:
                return m
    except Exception:  # noqa: BLE001
        pass
    return None


def _collect_run_output(res: dict) -> str:
    """Gather the run output from ANY key project_runner might use — a compiled
    build puts the compile error under stdout/stderr, not just output/error.

    CRITICAL for compiled languages: ``project()`` buries each command's real
    output under ``results[].output`` (a Maven/Gradle/Go/Rust compile error is
    there, NOT at the top level), so without digging into ``results`` the
    reconcile sees an EMPTY error and can't fix a javac/rustc/go error it never
    saw. Pull both the top-level keys AND every failing sub-result's output."""
    parts = [str(res.get(k) or "") for k in
             ("error", "output", "stdout", "stderr", "logs", "details", "message")]
    for r in (res.get("results") or []):
        if isinstance(r, dict):
            parts.append(str(r.get("output") or r.get("error") or ""))
    return "\n".join(p for p in parts if p).strip()


def _raw_build_test_output(cwd: str, _stacks: list) -> str:
    """Fallback: run the toolchain test/build command directly, capturing COMBINED
    stdout+stderr, so a maven/gradle compile error is never lost to the reconciler."""
    if os.path.exists(os.path.join(cwd, "pom.xml")):
        cmd = ["mvn", "-q", "test"]
    elif (os.path.exists(os.path.join(cwd, "build.gradle"))
          or os.path.exists(os.path.join(cwd, "build.gradle.kts"))):
        cmd = ["gradle", "test", "-q", "--console=plain"]
    else:
        return ""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=300)
        return f"{p.stdout or ''}\n{p.stderr or ''}".strip()
    except Exception:  # noqa: BLE001
        return ""


def _prewarm_deps(cwd: str, stacks: list) -> None:
    """Pre-warm dependencies for a compiled stack (maven/gradle/rust/go) ONCE so
    the FIRST real test run isn't a cold download — a hiccup while fetching
    JUnit/crates on the cold run otherwise flags a FALSE failure on code that
    actually passes (observed: a green Java build verdict'd NOTCLEAN).
    Best-effort + cached; skip with AIFORGE_RECONCILE_PREWARM=0."""
    from aiforge_core.runtime.tools.project_runner import project
    if os.environ.get("AIFORGE_RECONCILE_PREWARM", "1") in ("0", "false"):
        return
    if not any(s in ("maven", "gradle", "rust", "go") for s in stacks):
        return
    try:
        project(action="install", cwd=cwd)
    except Exception:  # noqa: BLE001 — warm-up is best-effort
        pass


def _static_check_gate(cwd: str, ok: bool, out: str) -> tuple[bool, str]:
    """LINT/TYPECHECK gate (multi-language, native tools) — when the build+test
    otherwise passes, run each stack's own static checker (tsc/go vet/clippy/
    ruff) for real bugs the tests may miss. Compiled langs are already
    typechecked by their build, so this mostly covers the loose/interpreted
    ones. Any missing tool is skipped."""
    if not ok:
        return ok, out
    try:
        from aiforge_core.runtime.integration_report import run_static_checks
        lint_ok, lint_out = run_static_checks(cwd)
        if not lint_ok:
            return False, out + lint_out
    except Exception:  # noqa: BLE001
        pass
    return ok, out


def _run_project_tests(cwd: str) -> "tuple[bool | None, str]":
    """``(ok, output)``; ok is None when the tools to build or test the project
    could not be installed here: nothing ran, so nothing failed either."""
    from aiforge_core.runtime.tools.project_runner import _has_tests, detect, project
    stacks = (detect(cwd) or {}).get("stacks") or []
    if not stacks:
        return True, ""
    _prewarm_deps(cwd, stacks)
    res = project(action=("test" if _has_tests(cwd, stacks) else "build"),
                  cwd=cwd) or {}
    if res.get("toolchain_missing"):
        return None, str(res.get("error") or "")
    out = _collect_run_output(res)
    # A compiled-language build (maven/gradle) can fail with the error under
    # stdout/stderr, not `output`/`error` — if we lost it, re-run the raw command
    # capturing combined output so the reconciler sees the compile error (else it
    # thinks 0 are failing and gives up).
    if not res.get("ok") and not out.strip():
        out = _raw_build_test_output(cwd, stacks) or out
    return _static_check_gate(cwd, bool(res.get("ok")), out)


def _project_test_output(cwd: str, python: "str | None" = None) -> "tuple[bool | None, str]":
    """Run the project's tests and return ``(ok, raw_output)`` — the RAW build/
    test output (not the formatted report), so the reconciler sees exact errors.
    ``ok`` True when there's no project / no tests (nothing to reconcile), None
    when the project's tools are missing here (no verdict)."""
    try:
        from aiforge_core.runtime.integration_report import run_bare_python_tests
        # PREFER the managed-venv pytest for any Python tree with tests: it
        # pip-installs the third-party deps (pygame, numpy, …) that a plain
        # project(action=test) misses — otherwise pytest fails to import and the
        # captured output is EMPTY, so the reconciler gets no errors to act on.
        bare = run_bare_python_tests(cwd, python=python) if python else run_bare_python_tests(cwd)
        if bare is not None:
            return bare
        return _run_project_tests(cwd)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _route_steering(txt: str, subs: list) -> dict:
    """Classify a mid-run user comment against the running subtasks. Returns
    ``{"target": <slug|"global"|"new">, "note": <=15-word plan}``. LLM-classified
    with a keyword-overlap fallback, so a comment about one file lands on that
    subtask, a whole-build change goes global, and a brand-new ask is flagged new."""
    slugs = {s.get("slug") for s in subs if s.get("slug")}
    idx = "\n".join(f"- {s.get('slug')}: {s.get('path','')} — "
                    f"{(s.get('goal') or '')[:70]}" for s in subs)
    try:
        from aiforge_core.llm.structured import structured_complete

        class _SteerTarget(BaseModel):
            target: str
            note: str = ""

        prompt = (
            f"A build is running with these subtasks:\n{idx}\n\n"
            f"The user just commented mid-run:\n\"{txt[:500]}\"\n\n"
            f"Classify the comment. Reply ONE line of JSON only:\n"
            f'{{"target":"<a slug above, or global, or new>","note":"<what to do, <=15 words>"}}\n'
            f"Rules: target=<slug> if it's about that ONE subtask/file; "
            f"global if it changes the whole spec/all subtasks; "
            f"new if it's a requirement not covered by any subtask.")
        d = structured_complete(
            "chat", [{"role": "user", "content": prompt}], _SteerTarget,
            max_retries=1)
        target = (d.target or "").strip()
        note = (d.note or "").strip()[:120]
        if target in slugs or target in ("global", "new"):
            return {"target": target, "note": note}
    except Exception:  # noqa: BLE001
        pass
    # Fallback: match the comment to a subtask by path/goal token overlap.
    low = txt.lower()
    best, score = None, 0
    for s in subs:
        toks = re.findall(r"[a-zA-Z_]\w{2,}",
                          f"{s.get('path','')} {s.get('goal','')}".lower())
        hits = sum(1 for t in set(toks) if t in low)
        if hits > score:
            best, score = s.get("slug"), hits
    return {"target": best if score >= 1 else "global", "note": ""}


def _is_hard_residual(output: str) -> bool:
    """True when the failing output is a CROSS-FILE structural mismatch (a bad
    import, a wrong signature, a missing attribute/name) — the class the reasoning
    model resolves better than repeated coder patches. Drives early escalation."""
    return bool(re.search(
        r"cannot import name|no module named|has no attribute|is not defined|"
        r"unexpected keyword argument|missing \d+ required (?:positional |keyword )?"
        r"argument|takes \d+ positional argument|"
        r"ImportError|ModuleNotFoundError|AttributeError|NameError|"
        r"cannot find symbol|package .* does not exist",  # java
        output or "", re.I))


def _java_package_hint(pkg: str) -> str:
    if pkg.startswith("javax."):
        return (f"Java: `{pkg}` not found — this project is on Spring Boot 3 / "
                f"Jakarta, so change EVERY `javax.` import to `jakarta.` "
                f"(e.g. javax.persistence→jakarta.persistence, "
                f"javax.validation→jakarta.validation) across all files. Keep the "
                f"pom's Spring Boot version and the imports consistent.")
    if pkg.startswith("jakarta."):
        return (f"Java: `{pkg}` not found — add the matching starter dependency to "
                f"the build file (e.g. spring-boot-starter-data-jpa / "
                f"-validation), or the code/pom versions disagree — align them.")
    return (f"Java: package `{pkg}` doesn't exist — fix the import to the real "
            f"package, or add its dependency to the build file.")


# (pattern, formatter) per language. The formatter receives the regex GROUPS —
# one arg for a single group, the tuple for several — and returns the hint.
_HINT_RULES: list[tuple[str, object]] = [
    # ── Python ──────────────────────────────────────────────────────────
    (r"cannot import name ['\"](\w+)['\"] from ['\"]([\w.]+)['\"]",
     lambda name, mod: (f"`{mod}` is missing `{name}`: open it, see what it "
                        f"ACTUALLY defines, then add/rename to `{name}` there "
                        f"OR fix the import to the real name.")),
    (r"No module named ['\"]([\w.]+)['\"]",
     lambda mod: f"module `{mod}` is imported but missing — create it or fix the path."),
    (r"module ['\"]?([\w.]+)['\"]? has no attribute ['\"](\w+)['\"]",
     lambda mod, attr: f"`{mod}` has no `{attr}` — define it there or fix the caller."),
    (r"NameError: name ['\"](\w+)['\"] is not defined",
     lambda name: f"`{name}` is used but never defined/imported — add it."),
    # ── Java / Kotlin ───────────────────────────────────────────────────
    (r"cannot find symbol[^\n]*?symbol:\s*\w+\s+(\w+)",
     lambda sym: (f"Java: symbol `{sym}` not found — it's referenced but not "
                  f"defined/imported with that exact name; reconcile the two sides.")),
    (r"package ([\w.]+) does not exist", _java_package_hint),
    # ── Go ──────────────────────────────────────────────────────────────
    (r"undefined:\s*([\w.]+)",
     lambda sym: (f"Go: `{sym}` is undefined — define it or fix the reference to "
                  f"the real identifier (one canonical name across files).")),
    # ── C / C++ ─────────────────────────────────────────────────────────
    (r"undefined reference to [`']?([\w:]+)",
     lambda sym: (f"C/C++: undefined reference to `{sym}` — the declaration and "
                  f"definition disagree, or the defining file isn't linked/named right.")),
    (r"['\"]?(\w+)['\"]? was not declared",
     lambda sym: f"C/C++: `{sym}` not declared — include the right header / fix the name."),
    (r"no member named ['\"](\w+)['\"]",
     lambda sym: f"C/C++: no member `{sym}` — align the struct/class with its usage."),
    # ── Node / JS / TS ──────────────────────────────────────────────────
    (r"Cannot find module ['\"]([^'\"]+)['\"]",
     lambda mod: f"JS/TS: cannot find module `{mod}` — fix the import path or create it."),
    (r"(\w+) is not defined",
     lambda name: f"JS: `{name}` is not defined — import/define it (one canonical name)."),
    (r"(\w+) is not a function",
     lambda name: f"JS: `{name}` is not a function — the export/shape disagrees with the call."),
    # ── Rust ────────────────────────────────────────────────────────────
    (r"cannot find (?:value|function|type) `(\w+)` in",
     lambda sym: f"Rust: `{sym}` not found in scope — define it or fix the `use`/name."),
    (r"unresolved import `([\w:]+)`",
     lambda imp: f"Rust: unresolved import `{imp}` — fix the module path or add the item."),
    # ── missing attribute / method (Python), incl. hasattr() assertions ──
    (r"'(\w+)' object has no attribute '(\w+)'",
     lambda cls, attr: (f"class `{cls}` is missing `{attr}` — ADD that "
                        f"attribute/method to `{cls}` (a caller/test needs it; "
                        f"check the test for the expected type/behaviour).")),
    (r"hasattr\([^,]+,\s*['\"](\w+)['\"]\)",
     lambda attr: (f"a test asserts an object HAS `{attr}` but it doesn't — open "
                   f"the test to see which class is built, then add "
                   f"attribute/method `{attr}` to that class (initialise it in "
                   f"__init__ / implement the method).")),
    (r"module '([\w.]+)' has no attribute '(\w+)'",
     lambda name, attr: f"`{name}` is missing top-level `{attr}` — define it there."),
]

# Ordered AFTER the HTTP status rules: an HTTP mismatch also matches
# `assert X == Y`, and the status-specific hint is the one that names the root
# cause — it must reach the model first, since the list is capped.
_GENERIC_HINT_RULES: list[tuple[str, object]] = [
    # ── assertion VALUE mismatches — a logic bug to fix in the impl ──────
    (r"assert (\S{1,40}) == (\S{1,40})",
     lambda got, exp: (f"assertion `{got} == {exp}` failed — the impl returns the "
                       f"wrong value; fix the logic so it produces what the test "
                       f"expects.")),
    # ── generic call/type mismatches (any language) ─────────────────────
    (r"(TypeError|AttributeError|incompatible types)[:\s]+([^\n]{0,110})",
     lambda typ, msg: f"{typ}: {msg.strip()} — align the call site with the definition."),
]

# Applied AFTER the shared-state check, which is where this rule sat before:
# a run whose real problem is an unreset store should lead with that.
_POST_STATE_RULES: list[tuple[str, object]] = [
    # ── response/dict missing an expected key ───────────────────────────
    (r"KeyError:\s*['\"](\w+)['\"]",
     lambda key: (f"KeyError `{key}`: the response/dict the test reads is MISSING "
                  f"key `{key}` — the handler must include `{key}` in what it "
                  f"returns (e.g. `return jsonify({{'{key}': ...}})`); read the "
                  f"test to see the exact expected shape.")),
]

_STATE_LEAK_HINT = (
    "Tests ERROR with 'already exists' (not a plain assert-fail): the in-memory "
    "store/DB KEEPS STATE BETWEEN TESTS, so the 2nd test's setup collides with "
    "the 1st. Reset it between tests — add a pytest AUTOUSE fixture that calls "
    "the store's reset()/clear() (and the auth/token store) before each test, "
    "e.g. `@pytest.fixture(autouse=True)\\ndef _reset(): store.reset(); yield`. "
    "Put it in conftest.py or each test module. This fixes a whole BATCH of "
    "errors at once.")

# HTTP / web-framework status mismatches (Flask/FastAPI/Django/etc.). These fall
# through the generic "assert X==Y" rule with no root-cause, so a local model
# patches blindly — each names the ACTUAL cause for its status code.
_HTTP_STATUS_RULES: list[tuple[str, str]] = [
    (r"assert 308 ==|308 PERMANENT REDIRECT|\b308\b.*[Rr]edirect",
     "HTTP 308 (permanent redirect) where the test expects a real status: the "
     "route's TRAILING SLASH doesn't match the request path. The app defines the "
     "route WITH a trailing slash (e.g. `/books/`) but the test calls it WITHOUT "
     "(`/books`), so the framework 308-redirects. FIX in the ROUTES: define the "
     "collection route to match the test exactly (drop the trailing slash), or "
     "set `strict_slashes=False` (Flask: on the blueprint/route; or "
     "`app.url_map.strict_slashes=False`). Do NOT change the tests — align the "
     "routes to the paths the tests call."),
    (r"assert 405 ==|405 METHOD NOT ALLOWED",
     "HTTP 405 (method not allowed): the route exists but doesn't accept the "
     "HTTP method the test uses — add the method to the route's `methods=[...]` "
     "(e.g. POST/PUT/DELETE) on the correct path."),
    (r"assert 404 ==\s*[2344]\d\d|404 NOT FOUND",
     "HTTP 404 where a real status is expected: the route the test calls isn't "
     "MATCHING. Check, in order: (1) ID-TYPE MISMATCH — if a route uses a typed "
     "converter like `<int:id>` but the store assigns a different type (e.g. "
     "`uuid.uuid4()` strings, or vice-versa), the URL never matches → 404. Make "
     "the id type CONSISTENT across models + store + route converter (all int, or "
     "use `<string:id>`/no converter). This is the #1 cause of 404 on nested "
     "resources like /projects/<pid>/tasks/<tid>. (2) a missing blueprint "
     "url_prefix or a singular/plural path mismatch. (3) the lookup returns None "
     "because the item was stored under a different key than it's fetched by."),
    (r"assert 5\d\d ==|500 INTERNAL SERVER ERROR",
     "HTTP 5xx where a client status is expected: the handler raises before "
     "returning — read the traceback in the body/log, fix the unhandled error "
     "(often a missing key, None deref, or wrong return shape)."),
]


def _count_before(output: str, words: tuple[str, ...]) -> int | None:
    r"""The number pytest printed immediately before one of ``words``.

    Tokens rather than `(\d+)\s+failed`: the summary line is arbitrary
    subprocess output, and a quantifier over it is the denial-of-service shape
    a scanner asks about. Splitting is one pass and reads as what it is.
    ``None`` when the word never appears (which is not the same as zero).
    """
    tokens = output.split()
    seen = None
    for i, tok in enumerate(tokens[1:], start=1):
        if tok.strip(",.:;") in words and tokens[i - 1].isdigit():
            seen = int(tokens[i - 1])
    return seen


def _leaked_state(output: str) -> bool:
    """Shared state leaking across tests (an in-memory store never reset)."""
    return bool(
        re.search(r"(ValueError|Exception|IntegrityError)[^\n]*already exists", output)
        or re.search(r"errors?\b.*\n.*already exists", output, re.I)
        or (_count_before(output, ("error", "errors")) is not None
            and "already exists" in output))


def _directed_hints(output: str) -> list[str]:
    """Turn common cross-file link errors — in ANY language — into CONCRETE,
    actionable fixes. The difference between the reconciler editing files vs
    narrating a plan. Covers Python / Java / Kotlin / Go / C / C++ / Node / Rust /
    TS — whichever produced the failing build/test output."""
    hints = _match_rules(_HINT_RULES, output)
    if _leaked_state(output):
        hints.append(_STATE_LEAK_HINT)
    hints += _match_rules(_POST_STATE_RULES, output)
    hints += [hint for pattern, hint in _HTTP_STATUS_RULES
              if re.search(pattern, output)]
    hints += _match_rules(_GENERIC_HINT_RULES, output)
    return _dedupe_keep_order(hints)[:20]


def _match_rules(rules, output: str) -> list[str]:
    out: list[str] = []
    for pattern, fmt in rules:
        for m in re.findall(pattern, output):
            out.append(fmt(*m) if isinstance(m, tuple) else fmt(m))
    return out


def _dedupe_keep_order(hints: list[str]) -> list[str]:
    seen: set = set()
    return [h for h in hints if not (h in seen or seen.add(h))]


def _failure_signature(output: str) -> str:
    """What the run failed on: the failing test ids of any runner, or the
    compiler errors, or the first error line (see failure_signature). Empty
    when the output names no failure.

    The repair loop uses this to stop when a fix leaves the SAME failure.
    A count that wobbles (3 fails, then 2, then 3) used to reset the stall
    counter and rewrite the same code for the whole round budget; reading
    only pytest FAILED lines made a Java, JS or compile failure never match.
    """
    from aiforge_core.runtime.failure_signature import signature
    return signature(output)


#: A run that never finished: the whole-run time limit, or pytest-timeout's
#: per-test cut ("Timeout >20.0s", "+++ Timeout +++").
_HUNG = re.compile(r"did not finish in \d+\s*s|a test hangs|\btimed out after\b|"
                   r"\+{3,} Timeout \+{3,}|^E\s+Failed: Timeout >", re.I | re.M)


_MVN_SUMMARY = re.compile(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+)")
_CTEST_SUMMARY = re.compile(r"\b\d+% tests passed,\s*(\d+) tests? failed out of (\d+)")
_GTEST_SUMMARY = re.compile(r"^\s*(\d+) FAILED TESTS?\b", re.M)
_GTEST_RAN = re.compile(r"^\[==========\] \d+ tests? from .* ran\.", re.M)
_MESON_SUMMARY = re.compile(r"^Fail:\s+(\d+)\s*$", re.M)


def _runner_counts(out: str) -> "int | None":
    """Failures from a non-pytest runner's own summary (Maven/Surefire, ctest,
    googletest, meson), or None when none is there. Maven's green
    "Tests run: 5, Failures: 0, Errors: 0" read as 999 (the word "Errors"
    with no pytest count), and a failing googletest run read as 0."""
    m = _MVN_SUMMARY.findall(out)
    if m:
        _run, f, e = m[-1]                      # the last line is the total
        return int(f) + int(e)
    m = _CTEST_SUMMARY.findall(out)
    if m:
        return int(m[-1][0])
    m = _GTEST_SUMMARY.findall(out)
    if m:
        return int(m[-1])
    if _GTEST_RAN.search(out) and "[  FAILED  ]" not in out:
        return 0
    m = _MESON_SUMMARY.findall(out)
    if m:
        return int(m[-1])
    return None


def _fail_count(output: str) -> int:
    """Number of unhealthy tests from the build/test output (for the regression
    guard + reconcile progress signal). Sums pytest FAILED **and** ERRORS — a
    setup/fixture error (e.g. 'ValueError: Username already exists' from a store
    not reset between tests) shows as 'N errors', NOT 'failed', so counting only
    'failed' made the loop stop early thinking it was nearly done. 999 =
    couldn't-run/collection-error (worst); 0 = all green."""
    out = output or ""
    if _HUNG.search(out):
        # a run cut off by its time limit counted 0: no counts, no error word
        # ("the test run did not finish in 300 s — a test hangs")
        return 999
    own = _runner_counts(out)
    if own is not None:
        return own
    failed_n = _count_before(out, ("failed",))
    errored_n = _count_before(out, ("error", "errors"))
    n = (failed_n or 0) + (errored_n or 0)
    if n:
        return n
    if failed_n is not None or errored_n is not None:
        return 0                      # explicit "0 failed" style — all green
    low = out.lower()
    if any(w in low for w in ("error", "traceback", "interrupted")):
        return 999                    # a raw error with no pytest counts → worst
    return 0


def _broken_project_config(cwd: str) -> str | None:
    """Deterministic parse check of the project's build/test config files —
    a syntactically broken one blocks EVERY test/build run with an error the
    fail-count parser reads as '0 failing'. Returns '<file>: <error>' or
    None."""
    import json as _json
    py = os.path.join(cwd, "pyproject.toml")
    if os.path.isfile(py):
        try:
            import tomllib
            with open(py, "rb") as fh:
                tomllib.load(fh)
        except Exception as exc:  # noqa: BLE001
            return f"pyproject.toml: {str(exc)[:200]}"
    pj = os.path.join(cwd, "package.json")
    if os.path.isfile(pj):
        try:
            with open(pj, encoding="utf-8") as fh:
                _json.load(fh)
        except Exception as exc:  # noqa: BLE001
            return f"package.json: {str(exc)[:200]}"
    # Maven: a malformed pom.xml makes mvn die at ModelParse — 0 parsed TEST
    # failures, so without this the pre-existing gate mis-rules the whole Java
    # build "not your fault" and skips the repair loop. XML well-formedness is a
    # cheap, deterministic gate (semantic pom errors still surface via mvn).
    pom = os.path.join(cwd, "pom.xml")
    if os.path.isfile(pom):
        try:
            import xml.etree.ElementTree as _ET
            _ET.parse(pom)
        except Exception as exc:  # noqa: BLE001
            return f"pom.xml: {str(exc)[:200]}"
    return None
