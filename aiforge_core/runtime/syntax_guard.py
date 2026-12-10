"""Cheap, LANGUAGE-AGNOSTIC syntax sniff used before a generated file hits disk.

Goal: catch the model's most common failure mode — half-truncated output — for
whatever language the file is in, so a broken draft never lands and only blows
up much later at the post-merge build/test. Order of preference per file:

1. Python → in-process ``compile()`` (authoritative, no I/O).
2. A language with a cheap NON-EXECUTING syntax checker on PATH — shell
   (``bash -n``), C (``gcc -fsyntax-only``), C++ (``g++ -fsyntax-only``), Java
   (``javac``), Go (``gofmt -e``), JS (``node --check``), Ruby (``ruby -c``),
   PHP (``php -l``). None of these RUN the code; they only parse it.
3. A brace language with no checker installed (or JSX node cannot parse) →
   the brace-balance truncation heuristic (+ a Java/Kotlin Python-kwarg
   sniff). Prose, markup and config files pass; so does an empty file.

Isolation-aware: a subtask builds ONE file, so cross-file references (a missing
sibling header / symbol / package) can't resolve yet — those errors are treated
as PASS; only true SYNTAX errors fail. The real cross-file build runs post-merge.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile

from aiforge_core.config import languages as _languages

_PAIRS: tuple[tuple[str, str], ...] = (("{", "}"), ("(", ")"), ("[", "]"))

# stderr fragments that mean "a reference to another file couldn't resolve"
# (an isolation artifact when validating a single subtask's file), NOT a syntax
# error — treat these as PASS.
_ISOLATION_MARKERS = (
    "no such file", "file not found", "cannot find symbol",
    "does not exist", "undeclared", "unknown type name", "was not declared",
    "has not been declared", "package ", "fatal error:", "undefined reference",
    "cannot find module", "no such module", "expected class or module",
)

# ext → (binary, argv builder). Each command is a SYNTAX-ONLY / parse check that
# never executes the file. ``-x`` forces the language for header files.
#
# Primary per-extension entries are SOURCED from the language registry
# (aiforge_core/config/languages) — shell (bash -n), C (gcc -fsyntax-only),
# C++ (g++ -fsyntax-only), Java (javac -d). Two kinds of entry can't be
# expressed by a profile's single ``syntax_check`` and stay as literals below:
#   1. Header files (.h / .hpp) force their language via ``-x`` (the profile's
#      generic gcc/g++ form is overridden here).
#   2. Languages not modelled first-class in the registry — Go, JS, Ruby, PHP.
# Rust / Python / Kotlin expose no external checker (syntax_check is None →
# skipped), so they fall back to compile() / the brace-balance heuristic.
_CHECKERS: dict[str, tuple[str, object]] = {}
for _prof in _languages.all_profiles():
    if _prof.syntax_check:
        for _ext in _prof.extensions:
            _CHECKERS[_ext] = _prof.syntax_check
_CHECKERS.update({
    ".h":   ("gcc",   lambda b, f: [b, "-fsyntax-only", "-x", "c", f]),
    ".hpp": ("g++",   lambda b, f: [b, "-fsyntax-only", "-x", "c++", f]),
    ".go":  ("gofmt", lambda b, f: [b, "-e", f]),
    ".js":  ("node",  lambda b, f: [b, "--check", f]),
    ".mjs": ("node",  lambda b, f: [b, "--check", f]),
    ".rb":  ("ruby",  lambda b, f: [b, "-c", f]),
    ".php": ("php",   lambda b, f: [b, "-l", f]),
})


def _last_err_line(err: str) -> str:
    lines = [ln for ln in err.strip().splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "syntax error"


def _external_syntax(path: str, content: str) -> tuple[bool, str] | None:
    """Run the language's non-executing syntax checker. Returns ``(ok, err)``,
    or ``None`` when no checker applies / the tool isn't installed (→ caller
    falls back to the brace-balance heuristic)."""
    ext = os.path.splitext(path)[1].lower()
    spec = _CHECKERS.get(ext)
    if not spec:
        return None
    binary, argfn = spec
    if not shutil.which(binary):
        return None
    base = os.path.basename(path) or ("f" + ext)
    d = tempfile.mkdtemp(prefix="synchk-")
    try:
        fp = os.path.join(d, base)      # keep basename: javac needs ClassName.java
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write(content)
        try:
            proc = subprocess.run(argfn(binary, fp), capture_output=True,
                                  text=True, timeout=25)
        except Exception:  # noqa: BLE001
            return None
        if proc.returncode == 0:
            return True, ""
        err = (proc.stderr or proc.stdout or "")
        low = err.lower()
        if any(m in low for m in _ISOLATION_MARKERS):
            return True, ""             # cross-file ref, not a syntax error
        if binary == "node":
            return _node_retry(fp, content, low, ext, err)
        return False, f"{ext.lstrip('.')} syntax: {_last_err_line(err)}"
    finally:
        shutil.rmtree(d, ignore_errors=True)


# node parses a .js file as a CommonJS script with no JSX. Valid code written
# for a bundler or an ES module fails that parse: these errors mean "another
# parse mode", not "broken file".
_NODE_MODULE_ERRS = ("outside a module", "cannot use import statement",
                     "unexpected token 'export'", "import.meta",
                     "await is only valid")
_JSX_RE = re.compile(r"<\s*/?\s*[A-Za-z][\w.:-]*[^<>]*>|<>|</>")


def _node_retry(fp: str, content: str, low: str, ext: str,
                err: str) -> tuple[bool, str] | None:
    """A ``node --check`` failure on a file that may simply be in another
    parse mode. ES module syntax → checked again as a module (``.mjs``). JSX
    → no checker here (None: the caller's heuristic decides). Else the
    error stands."""
    if any(m in low for m in _NODE_MODULE_ERRS) and ext != ".mjs":
        mjs = os.path.splitext(fp)[0] + ".mjs"
        try:
            os.replace(fp, mjs)
            proc = subprocess.run(["node", "--check", mjs], capture_output=True,
                                  text=True, timeout=25)
        except Exception:  # noqa: BLE001
            return None
        if proc.returncode == 0:
            return True, ""
        err = proc.stderr or proc.stdout or ""
        low = err.lower()
    if _JSX_RE.search(content) and ("unexpected token" in low
                                    or "invalid regular expression" in low
                                    or "unterminated regular" in low):
        return None
    return False, f"{ext.lstrip('.')} syntax: {_last_err_line(err)}"


#: Brace languages, where an unbalanced ``{}``/``()``/``[]`` count means a cut
#: draft. Only these: in prose, markup and config (.md .txt .yaml .html …) a
#: lone ":)" or "[1" is normal and refused a valid write; in shell a ``case``
#: arm's ``a)`` is unpaired by design.
_BRACE_EXTS = frozenset((
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".cs", ".java", ".kt",
    ".kts", ".scala", ".groovy", ".gradle", ".go", ".rs", ".swift", ".dart",
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".php",
    ".vue", ".svelte", ".css", ".scss", ".less",
))


def _fallback_syntax_check(path, content):
    """Brace-balance truncation heuristic (+ a Java/Kotlin python-kwargs sniff)
    for brace languages with no installed syntax checker; anything else
    passes. Returns (ok, error_msg)."""
    ext = os.path.splitext(str(path))[1].lower()
    json_err = None
    if ext == ".json":
        # Strict JSON parses → fine. tsconfig/.vscode files are JSONC
        # (comments, trailing commas) and fail json.loads while valid, so a
        # parse failure is refused only when the braces are ALSO unbalanced
        # (the cut-off draft this guard exists for).
        try:
            json.loads(content)
            return True, ""
        except ValueError as exc:
            json_err = f"json syntax: {exc}"
    elif ext not in _BRACE_EXTS:
        return True, ""
    for opener, closer in _PAIRS:
        n_open = content.count(opener)
        n_close = content.count(closer)
        if n_open != n_close:
            return False, json_err or f"unbalanced {opener}{closer} ({n_open} vs {n_close})"

    if path.endswith((".java", ".kt")) and _python_kwargs_call(content):
        return False, "java/kotlin: looks like Python-style kwargs in call"

    return True, ""


# A call whose arguments are ALL ``name = value`` pairs, two or more of them:
# ``f(a = 1, b = 2)``. Not a plain assignment (``int x = y + 1;``), not a
# ``for (i = 0, j = 1; …)`` header, not an annotation (``@Bean(name = "x")``),
# not a comparison (``==``) — the old sniff refused all of those.
_KWARGS_CALL_RE = re.compile(
    r"(?<![@\w.])(?P<fn>[A-Za-z_]\w*)\s*\(\s*\w+\s*=(?!=)[^=;(){}]+?,"
    r"\s*\w+\s*=(?!=)[^=;(){}]+?\)")
_NOT_CALLS = frozenset(("for", "while", "if", "switch", "catch", "synchronized",
                        "try", "when", "return"))


def _python_kwargs_call(content: str) -> bool:
    for m in _KWARGS_CALL_RE.finditer(content):
        if m.group("fn") in _NOT_CALLS:
            continue
        start = content.rfind("\n", 0, m.start()) + 1
        if content[start:m.start()].lstrip().startswith("@"):
            continue                     # inside an annotation
        return True
    return False


def validate_syntax(path: str, content: str) -> tuple[bool, str]:
    """Return ``(ok, error_msg)`` — empty error on the happy path. Language-aware
    (see module docstring). Best-effort: a missing toolchain degrades to the
    brace-balance truncation heuristic, never a false reject."""
    if not content or not content.strip():
        # An empty file is a valid file (``__init__.py``, ``.gitkeep``, a
        # placeholder); refusing it blocked those writes outright. A rewrite
        # that would empty a real file is the truncation guard's to catch.
        return True, ""

    # 1. Python — in-process compile() is authoritative and needs no toolchain.
    #    (Don't brace-count Python: delimiters inside string literals/comments —
    #    common in lexer/parser tests like ``assert scan("(")`` — aren't real.)
    if path.endswith((".py", ".pyi")):
        try:
            compile(content, path, "exec")
        except SyntaxError as exc:
            return False, f"python syntax: {exc.msg} at line {exc.lineno}"
        return True, ""

    # 2. A real per-language syntax checker (shell/C/C++/Java/Go/JS/Ruby/PHP).
    ext_res = _external_syntax(path, content)
    if ext_res is not None:
        return ext_res

    return _fallback_syntax_check(path, content)


# Code-file extensions, sourced from the language registry (DRY — same set the
# syntax checkers cover), plus the compile()/heuristic-only languages that expose
# no external checker but are still code.
_CODE_EXTS = frozenset(
    [ext for _p in _languages.all_profiles() for ext in _p.extensions]
    + [".py", ".rs", ".kt", ".ts", ".tsx", ".jsx", ".vue", ".go", ".rb", ".php"])


def _line_cap() -> int:
    """~500-line hard cap on a single file (env AIFORGE_MAX_FILE_LINES; <=0
    disables the nudge)."""
    try:
        return int(os.environ.get("AIFORGE_MAX_FILE_LINES", "500"))
    except (TypeError, ValueError):
        return 500


def _committed_lines(path: str) -> int:
    """Lines of ``path`` where this work started: the branch's upstream, else
    its fork point from main/master, else HEAD (0 when untracked / no git).
    Not plain HEAD: a chat seals each turn as a commit, and a file AIForge
    itself grew past the cap must not be exempt from the next turn on. A
    relative path is the tools' own: under the sandbox root."""
    try:
        import subprocess
        if not os.path.isabs(path):
            from aiforge_core.runtime import sandbox
            path = str(sandbox.resolve_inside_root(path))
        d = os.path.dirname(path) or "."

        def git(*args):
            return subprocess.run(["git", "-C", d, *args], capture_output=True, timeout=10)

        base = "HEAD"
        up = git("rev-parse", "--verify", "-q", "@{upstream}")
        if up.returncode == 0 and up.stdout.strip():
            base = up.stdout.decode().strip()
        else:
            for ref in ("main", "master", "origin/main", "origin/master"):
                mb = git("merge-base", "HEAD", ref)
                if mb.returncode == 0 and mb.stdout.strip():
                    base = mb.stdout.decode().strip()
                    break
        p = git("show", f"{base}:./{os.path.basename(path)}")
        return p.stdout.count(b"\n") + 1 if p.returncode == 0 else 0
    except Exception:  # noqa: BLE001
        return 0


def oversize_warning(path: str, content: str) -> str:
    """A soft, NON-BLOCKING nudge when a written CODE file exceeds the line cap —
    the standing DRY / KISS / separation-of-concerns rule: split a growing file
    into concern-grouped modules. Returns '' when within the cap, for a non-code
    file, or when disabled. Never raises (a nudge must not break a write)."""
    try:
        cap = _line_cap()
        if cap <= 0:
            return ""
        if os.path.splitext(path)[1].lower() not in _CODE_EXTS:
            return ""
        n = (content or "").count("\n") + 1
        if n <= cap:
            return ""
        if _committed_lines(path) > cap:
            # click's core.py is ~3000 lines: every patch to it said "split",
            # and the model split the module the request named. A file that
            # was already this big is not this run's to split.
            return ""
        return (f"file is {n} lines (over the {cap}-line cap) — split into "
                f"concern-grouped modules (DRY / KISS / separation of concerns), "
                f"unless the request names this file or module: then keep it whole")
    except Exception:  # noqa: BLE001
        return ""


def attach_oversize(result: dict, path: str, content: str) -> dict:
    """Stamp ``warning`` on a successful write when the file is over the line
    cap. ONE place every write path (simple-chat file_write/patch/multi_edit,
    pipeline Doer file_write/patch, and the structured editor) calls — so the
    KISS / separation-of-concerns nudge cannot drift per surface. No-op on a
    failed write or when the file is within the cap. Never raises."""
    try:
        if not isinstance(result, dict) or not result.get("ok"):
            return result
        w = oversize_warning(path, content)
        if w:
            result["warning"] = w
    except Exception:  # noqa: BLE001 — a nudge must never break a write
        pass
    return result


__all__ = ["validate_syntax", "oversize_warning", "attach_oversize"]
