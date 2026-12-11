"""Diff-scope guard (standards gap C6).

Reject Doer edits that fall outside the ticket's
``scope_allowlist_globs``. The field already lives on
``agents.yaml`` Doer ``contract.inputs`` but nothing enforces it —
this module is the enforcement.

KISS: one function builds an ADK ``before_tool_callback`` for the
Doer LlmAgent. The callback inspects ``editor`` / ``file_write`` /
``file_patch`` calls, extracts the target path(s), checks each
against the glob allowlist, and rejects with a tool-error when any
path falls outside.

KNOWN LIMIT: ``bash`` / ``run_shell`` / ``execute_ipython_cell`` are
NOT inspected — a shell ``sed -i`` can write outside scope. Catching
that requires command parsing; the Validator's scope_ok check is the
backstop for shell-side drift.

Empty allowlist → allow everything (back-compat for tickets that
don't carry the field yet).
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

log = logging.getLogger("aiforge.scope_guard")


def _ticket_scope_globs(state: dict) -> list[str]:
    raw = state.get("scope_allowlist_globs") or []
    if isinstance(raw, str):
        raw = [p.strip() for p in raw.split(",") if p.strip()]
    return [g for g in raw if isinstance(g, str) and g]


def _editor_paths(args: dict) -> list[str]:
    if (args.get("command") or "") in {"view"}:
        return []  # read-only, no scope hit
    p = args.get("path") or ""
    return [p] if p else []


def _write_paths(args: dict) -> list[str]:
    p = args.get("path") or args.get("file") or ""
    return [p] if p else []


def _multi_edit_paths(args: dict) -> list[str]:
    # batch edit: {"edits": [{"path", ...}, ...]} — every path counts. An
    # edit without its own path takes the call's top-level ``path`` /
    # ``file_path``, exactly as multi_edit applies it — so the jail and the
    # scope allowlist see every file the call writes.
    shared = str(args.get("path") or args.get("file_path") or "").strip()
    out: list[str] = []
    for e in (args.get("edits") or []):
        if isinstance(e, dict):
            p = str(e.get("path") or "").strip() or shared
            if p and p not in out:
                out.append(p)
    return out


def _rename_symbol_paths(args: dict) -> list[str]:
    # Mass word-boundary rewrite across every code file under `path` (default
    # "."). Scope it by its base path so an autonomous run can't rewrite files
    # outside the ticket's allowlist.
    return [str(args.get("path") or ".")]


# tool → paths extractor. Tools absent here (git_commit, reads) hit no scope:
# git_commit touches the whole tree we already approved file by file.
_PATH_EXTRACTORS = {
    "editor": _editor_paths,
    "file_write": _write_paths,
    "file_create": _write_paths,
    "file_patch": _write_paths,
    "multi_edit": _multi_edit_paths,
    "rename_symbol": _rename_symbol_paths,
    # The training aliases (doer_tools._tools) write through file_write /
    # file_patch: an alias call must not be the way around the allowlist.
    "write": _write_paths,
    "patch": _write_paths,
    "edit": _write_paths,
    "str_replace": _write_paths,
    # notebooks: an edit, and a run that writes outputs back into the file
    "notebook_edit": _write_paths,
    "notebook_run": _write_paths,
}


def _path_from_args(tool_name: str, args: dict) -> list[str]:
    """Return every filesystem path the call wants to touch."""
    extractor = _PATH_EXTRACTORS.get(tool_name)
    return extractor(args) if extractor else []


def _repo_root_prefixes(cwd: str | None = None) -> tuple[str, ...]:
    """Repo-root prefixes to strip when normalizing an absolute path to
    repo-relative — workspace / repo env vars, plus the session ``cwd``
    (chat Simple/Team often edit via absolute paths under the session
    folder without setting those env vars). Symlinks are resolved so
    macOS ``/tmp`` vs ``/private/tmp`` still matches."""
    out: list[str] = []
    for raw in (cwd, os.environ.get("AIFORGE_WORKSPACE_DIR"),
                os.environ.get("AIFORGE_REPO_ROOT")):
        if not raw:
            continue
        try:
            root = os.path.realpath(str(raw)).replace("\\", "/").rstrip("/")
        except OSError:
            root = str(raw).replace("\\", "/").rstrip("/")
        if root and root not in out:
            out.append(root)
    return tuple(out)


def _norm_path(path: str, cwd: str | None = None) -> str:
    """Normalize a target path to repo-relative, forward-slashed form.

    Strips a leading workspace / repo-root / session-cwd prefix (so an
    absolute editor path matches a repo-relative glob), then any leading
    ``./`` and ``/``.
    """
    p = str(path or "").replace("\\", "/").strip()
    if p and os.path.isabs(p):
        try:
            p = os.path.realpath(p).replace("\\", "/")
        except OSError:
            pass
    for root in _repo_root_prefixes(cwd):
        if root and p.startswith(root + "/"):
            p = p[len(root) + 1:]
            break
        if root and p == root:
            p = ""
            break
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _norm_glob(glob: str) -> str:
    g = str(glob or "").replace("\\", "/").strip()
    while g.startswith("./"):
        g = g[2:]
    return g.lstrip("/")


def _glob_to_regex(glob: str) -> str:
    """Translate a glob to an anchored regex with SEGMENT-aware semantics:
    ``**/`` optionally spans nested dirs, ``**`` spans anything, ``*`` /
    ``?`` stay within a single path segment (never cross ``/``)."""
    i, n, out = 0, len(glob), []
    while i < n:
        if glob[i:i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
        elif glob[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return "^" + "".join(out) + "$"


def _one_glob_matches(path: str, glob: str) -> bool:
    """True if repo-relative ``path`` matches ``glob``, treating a bare
    directory glob (``src`` / ``src/``) as "everything under it". Mirrors the
    leniency ``parallel_subtasks._in_scope`` had (``g`` + ``g + '/*'``) but
    with proper ``**`` / directory handling so the two matchers agree."""
    g = _norm_glob(glob)
    if not g:
        return False
    stripped = g.rstrip("/")
    # ``g``: exact / file / **-glob match.
    # ``stripped + '/**'``: directory glob → any file under the dir (direct
    # AND nested), since ``**`` → ``.*`` spans ``/``.
    for pat in (g, stripped + "/**"):
        try:
            if re.match(_glob_to_regex(pat), path):
                return True
        except re.error:
            continue
    return False


def _path_candidates(path: str, globs, cwd: str | None = None) -> set[str]:
    """Repo-relative forms of ``path`` worth matching against ``globs``.

    Includes the cwd-stripped form and, when an absolute path still could
    not be rooted (env/cwd missing), any trailing segment that equals a
    concrete allowlist entry — so ``…/dialect/tokens.py`` matches
    ``dialect/tokens.py`` instead of false-blocking a planned edit.
    """
    raw = str(path or "").replace("\\", "/")
    norm = _norm_path(path, cwd)
    out = {norm, raw.lstrip("/")}
    if raw.startswith("./"):
        out.add(raw[2:])
    for g in globs or ():
        gg = _norm_glob(str(g) if g is not None else "")
        if not gg or any(ch in gg for ch in "*?["):
            continue
        for cand in (norm, raw):
            if cand == gg or cand.endswith("/" + gg):
                out.add(gg)
    return {c for c in out if c}


def _matches_any(path: str, globs, cwd: str | None = None) -> bool:
    """True if ``path`` matches ANY allowlist glob. Empty/None → allow all.

    Robust against the shapes the planner commonly emits: directory globs,
    ``**`` globs, and absolute paths under the repo / session cwd
    (normalized to repo-relative first). Soft-fail: any internal error →
    allow (never block the Doer on a matcher bug)."""
    try:
        if not globs:
            return True
        candidates = _path_candidates(path, globs, cwd)
        for g in globs:
            for c in candidates:
                if _one_glob_matches(c, g):
                    return True
        return False
    except Exception as exc:  # noqa: BLE001 — never block on a matcher error
        log.debug("scope_guard matcher error (allow): %s", exc)
        return True


def make_scope_guard_callback():
    """Return an ADK ``before_tool_callback`` that enforces scope.

    Returning a dict from the callback short-circuits the tool with
    that dict as the response — ADK propagates it as the tool result
    without invoking the real function.
    """
    if not _guard_on():
        return None

    def _cb(*, tool, args, tool_context, **_kw):
        return scope_refusal(getattr(tool, "name", "") or "", args,
                             tool_context)

    return _cb


def _guard_on() -> bool:
    return os.environ.get("AIFORGE_SCOPE_GUARD", "1") not in {"0", "false", ""}


def check_call(tool_name: str, args: dict, tool_context) -> "dict | None":
    """The scope refusal for a call ADK never ran through the callback (a
    training alias the phantom-tool guard dispatches itself); None when it
    is allowed or the guard is off."""
    if not _guard_on():
        return None
    return scope_refusal(tool_name, args, tool_context)


def scope_refusal(tool_name: str, args, tool_context) -> "dict | None":
    """The refusal dict when ``tool_name(args)`` writes outside the ticket's
    ``scope_allowlist_globs``; None when it may run."""
    try:
        state = getattr(tool_context, "state", None) or {}
        globs = _ticket_scope_globs(state)
        if not globs:
            return None  # no allowlist → no enforcement
        paths = _path_from_args(tool_name, args or {})
        cwd = (state.get("cwd") or state.get("workspace_dir")
               or state.get("repo_root") or None)
        if not cwd:
            try:
                from aiforge_core.runtime import request_context as _rc
                cwd = _rc.get_workspace_dir() or _rc.get_repo_root()
            except Exception:  # noqa: BLE001
                cwd = None
        offenders = [p for p in paths
                     if not _matches_any(p, globs, cwd=cwd)]
        if offenders:
            log.warning(
                "scope_guard.block tool=%s paths=%s globs=%s",
                tool_name, offenders, globs,
            )
            return {
                "ok": False,
                "error": "scope_violation",
                "blocked_paths": offenders,
                "scope_allowlist_globs": globs,
                "hint": (
                    "Edit refused: path is outside the ticket's "
                    "scope_allowlist_globs. Edit only files inside "
                    "an allowed glob; if the fix genuinely needs a "
                    "wider scope, say so in your verdict rationale "
                    "so the operator can widen the allowlist."
                ),
            }
    except Exception as exc:  # noqa: BLE001
        log.debug("scope_guard internal error (allow): %s", exc)
    return None


# ── chat workspace jail ────────────────────────────────────────────────────
# A chat session's cwd is a DEFAULT, not a sandbox: a mutating file tool given
# an absolute path writes wherever it points. That is how a session opened to
# ask about one thing ended up editing an unrelated repo it had only READ about
# (in recall). ON by default: mutating file tools may only write inside the
# session's own cwd, folders the user named, and folders the user allowed when
# the chat asked (chat_write_grants). AIFORGE_CHAT_WORKSPACE_JAIL=0 is an
# operator switch (the docker sandbox sets it: the box itself is the boundary),
# never something to hand a user mid-chat.
_JAIL_ENV = "AIFORGE_CHAT_WORKSPACE_JAIL"
_JAIL_OFF = ("0", "false", "no", "off")


def workspace_jail_on() -> bool:
    """True when the chat workspace jail is enabled (the default)."""
    val = (os.environ.get(_JAIL_ENV, "1") or "").strip().lower()
    # Explicit empty ("JAIL=") reads as unset, not as off — an env var cleared
    # by a wrapper script must not silently drop the guard.
    return (val or "1") not in _JAIL_OFF


# An absolute (or ~) path in the user's own words: POSIX, or a Windows drive.
_USER_PATH_RE = re.compile(r"""(?<![\w.:/])(~?/[^\s'"`<>|;,()]+|[A-Za-z]:\\[^\s'"`<>|;,()]+)""")


def user_named_roots(texts) -> list[str]:
    """Folders the USER named in their own chat messages — the jail treats a
    path the user typed as consent to write there.

    The jail exists so that a repo the user never brought into this chat (one
    the agent only saw in recall) is never edited. A folder the user named is
    the opposite case: "put validate.py in /home/me/code/proj" was refused as
    outside_workspace, and the agent then wrote it anyway through the shell —
    three wasted steps and no protection. Each path counts as: itself when it
    is a directory; else its parent when that exists (a file to create, or one
    that exists). Pass ONLY user-authored text — never recall or tool output.
    """
    roots: list[str] = []
    for text in texts or ():
        for raw in _USER_PATH_RE.findall(str(text or "")):
            p = raw.rstrip(".:!?*_`")
            try:
                real = os.path.realpath(os.path.expanduser(p))
            except Exception:  # noqa: BLE001
                continue
            root = real if os.path.isdir(real) else os.path.dirname(real)
            if root in ("", os.sep) or not os.path.isdir(root) or root in roots:
                continue
            roots.append(root)
    return roots


def outside_workspace(tool_name: str, args: dict, cwd: str | None,
                      extra_roots=(), include_shell: bool = False) -> list[str]:
    """The paths ``tool_name`` wants to WRITE that resolve outside ``cwd`` and
    outside every folder in ``extra_roots`` (see :func:`user_named_roots`).

    Empty when the jail is off (AIFORGE_CHAT_WORKSPACE_JAIL=0), when there is
    no cwd, or when every target is inside it. A session with no cwd is NOT
    jailed — there is nothing to jail it to; the guard is the cwd, so a caller
    that wants the boundary must give the session one.

    Only the mutating file tools in :data:`_PATH_EXTRACTORS` are
    inspected — reads elsewhere stay allowed (looking at another repo is fine;
    editing it unasked is the bug). Relative paths resolve against ``cwd``, so
    they are inside by construction; an absolute path is what gets caught.
    Symlinks are resolved, so a link inside the workspace pointing out is
    blocked too. Soft-fail: any error → [] (never block on a matcher bug).

    ``include_shell`` also reads a shell tool's command for the paths it
    writes (runtime/shell_writes — best effort; temp dirs never count). Only
    interactive chats pass it: there the answer is an Allow prompt, while an
    unattended run is already fenced by its worktree and scope allowlist.
    """
    if not cwd or not workspace_jail_on():
        return []
    try:
        root = os.path.realpath(str(cwd))
    except Exception as exc:  # noqa: BLE001
        log.debug("workspace jail: bad cwd %r (allow): %s", cwd, exc)
        return []
    allowed = [root] + [os.path.realpath(r) for r in (extra_roots or ()) if r]
    out: list[str] = []
    targets = list(_path_from_args(tool_name, args or {}))
    if include_shell:
        from . import shell_writes
        if tool_name in shell_writes.SHELL_TOOLS:
            targets += shell_writes.shell_write_targets(
                shell_writes.command_of(args), root)
    for raw in targets:
        try:
            target = os.path.realpath(os.path.join(root, str(raw)))
        except Exception:  # noqa: BLE001
            continue
        if not any(target == a or target.startswith(a.rstrip(os.sep) + os.sep)
                   for a in allowed):
            out.append(str(raw))
    return out


__all__ = ["make_scope_guard_callback", "outside_workspace", "user_named_roots",
           "workspace_jail_on"]
