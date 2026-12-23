from __future__ import annotations

import re


def _trial_run_script(path: str, jobs_scripts) -> dict:
    """TEST BEFORE SCHEDULE: run the script once. A wrong JQL/filter would
    otherwise be scheduled as-is and fire forever doing nothing. On failure the
    orphan script is deleted too, so a rejected build leaves nothing behind.

    ``{"ok": True, "stdout": …}`` when it ran, otherwise the tool's error dict.
    """
    trial = jobs_scripts.run_script(path)
    if trial.get("ok"):
        return {"ok": True, "stdout": trial.get("stdout")}
    jobs_scripts.delete_script(path)
    return {"ok": False, "tested": True,
            "error": ("trial run FAILED (exit "
                      f"{trial.get('returncode')}) — job NOT "
                      "scheduled. Fix the script and retry.\n"
                      f"STDOUT:\n{trial.get('stdout', '')}\n"
                      f"STDERR:\n{trial.get('stderr', '')}")}


def _replace_same_named_jobs(name: str, path: str, jobs_store,
                             jobs_scripts) -> list:
    """DEDUPE: drop any existing job(s) with the same name (and their script
    files) instead of piling up duplicates that all fire. Best-effort — a
    dedupe failure never blocks the create."""
    replaced = []
    try:
        for j in jobs_store.list_jobs():
            if str(j.get("name") or "").strip().lower() != name.lower():
                continue
            sp = j.get("script_path")
            if sp and sp != path and jobs_scripts.is_within_jobs_dir(sp):
                jobs_scripts.delete_script(sp)
            jobs_store.delete(j["id"])
            replaced.append(j["id"])
    except Exception:  # noqa: BLE001
        pass
    return replaced


def _t_create_job_script(args: dict, _cwd: str) -> dict:
    """JOB-BUILDER finalize: write the approved script to the local
    ~/.aiforge/jobs folder and register a cron job that RUNS it (deterministic
    — no ticket, no LLM per fire). Args: name, cron, script, optional
    description. Mirrors POST /api/jobs/script so the chat builder can finalize
    in-conversation."""
    try:
        name = str(args.get("name") or "").strip()
        cron = str(args.get("cron") or "").strip()
        script = str(args.get("script") or "")
        if not name or not cron or not script.strip():
            return {"ok": False, "error": "need name, cron, and script"}
        from aiforge_core.jobs import parse as jobs_parse
        from aiforge_core.jobs import scripts as jobs_scripts
        from aiforge_core.jobs import store as jobs_store
        if not jobs_parse.schedulable(cron):
            return {"ok": False,
                    "error": f"invalid or unschedulable cron: {cron!r}"}
        path = jobs_scripts.write_script(name, script)
        # `skip_test` (default off) is the escape for destructive or
        # time-sensitive scripts.
        tested = not bool(args.get("skip_test"))
        trial_output = None
        if tested:
            trial = _trial_run_script(path, jobs_scripts)
            if not trial["ok"]:
                return trial
            trial_output = trial["stdout"]
        replaced = _replace_same_named_jobs(name, path, jobs_store,
                                            jobs_scripts)
        job = jobs_store.create(
            name=name, cron=cron, ticket_title=name,
            ticket_body=(str(args.get("description") or "").strip()
                         or f"Runs script: {path}"),
            next_run_at=jobs_parse.next_runs(cron, n=1)[0],
            kind="script", script_path=path)
        return {"ok": True, "job_id": job["id"], "script_path": path,
                "human_schedule": jobs_parse.human_schedule(cron),
                "next_run_at": job["next_run_at"],
                "tested": tested,
                "trial_output": trial_output,
                "replaced_jobs": replaced}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _t_ensure_runtime(args: dict, _cwd: str) -> dict:
    """Install + verify missing language runtimes / build tools so the
    agent can actually build & run the project."""
    try:
        from aiforge_core.runtime.tools.ensure_runtime import ensure_runtime
        tools = args.get("tools") or args.get("tool") or []
        return ensure_runtime(tools)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# Verbs the project tool may run from a recipe. This tool is not a shell tool,
# so its recipe path skips the command risk gate: deploy and custom slugs run
# only through the raw-command rewrite (gated) or the recipe route.
_PROJECT_RECIPE_VERBS = frozenset({"test", "build", "run", "lint"})


def _t_project(args: dict, cwd: str) -> dict:
    """Project-level build/test/run. A saved recipe for the action wins over
    stack auto-detection (the user confirmed it once)."""
    action = str(args.get("action", "detect"))
    base = str(args.get("cwd") or cwd)
    hit = (_recipe_run(action, base, timeout=args.get("timeout"))
           if action in _PROJECT_RECIPE_VERBS else None)
    if hit is not None:
        return hit
    try:
        from aiforge_core.runtime.tools.project_runner import project
        return project(action=action, cwd=base,
                       timeout=int(args.get("timeout", 1800)))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _recipe_run(verb: str, cwd: str, timeout=None) -> dict | None:
    """Run the project's recipe for ``verb`` through the shell tool; None when
    there is none (caller falls back to auto-detection). The recipe is looked
    up under the project (a chat worktree maps to its main repo) but RUNS in
    the checkout ``cwd`` is in, from the recipe's own folder."""
    import os
    from aiforge_core.runtime import recipes, repo_ident
    root = repo_ident.git_toplevel(cwd) or cwd
    rec = recipes.get(root, verb)
    if not rec:
        return None
    from .. import _shell
    exec_root = recipes.exec_root(cwd)
    where = os.path.normpath(os.path.join(exec_root, rec.get("cwd") or "."))
    call = {"cmd": recipes.recipe_command(rec, exec_root)}
    if timeout not in (None, ""):
        call["timeout"] = timeout
    res = dict(_shell._t_run_command(call, where) or {})
    res["recipe"] = verb
    return res


def _t_set_repo_folder(args: dict, _cwd: str) -> dict:
    """Persist the local FOLDER for a repo so tickets/pipeline runs for that
    repo resolve to it — ``repo`` = the project name, ``path`` = its absolute
    local folder. Use when the user says 'use /x/y for repo foo' or 'repo foo
    lives at /x/y'. Stored in repos.json; read by the workspace resolver."""
    from aiforge_core.config import repo_map
    repo = str(args.get("repo") or "").strip()
    path = str(args.get("path") or "").strip()
    if not repo or not path:
        return {"ok": False, "error": "need repo and path"}
    import os as _os
    if not _os.path.isdir(_os.path.expanduser(path)):
        return {"ok": False, "error": f"not a directory: {path}"}
    return repo_map.set_path(repo, path)


def _t_set_repo_root(args: dict, _cwd: str) -> dict:
    """Persist the GLOBAL base folder that holds all repos — ``path`` = the
    directory whose subfolders are repos (a ticket for project ``foo`` resolves
    to ``<path>/foo``). Use when the user says 'all repos live under /x' or
    'the global repo folder is /x'."""
    from aiforge_core.config import repo_map
    path = str(args.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "need path"}
    import os as _os
    if not _os.path.isdir(_os.path.expanduser(path)):
        return {"ok": False, "error": f"not a directory: {path}"}
    return repo_map.set_default_root(path)


def _t_list_repos(_args: dict, _cwd: str) -> dict:
    """List the configured repo folders: the global base + explicit per-repo
    paths + the git repos found under the base."""
    from aiforge_core.config import repo_map
    import os as _os
    cfg = repo_map.list_all()
    root = cfg["default_root"]
    found = []
    try:
        for d in sorted(_os.listdir(root)):
            p = _os.path.join(root, d)
            if _os.path.isdir(_os.path.join(p, ".git")):
                found.append(d)
    except OSError:
        pass
    return {"ok": True, "default_root": root, "paths": cfg["paths"],
            "repos_under_root": found}


def _t_set_integration_default(args: dict, _cwd: str) -> dict:
    """Persist a user-stated DEFAULT so later tool calls auto-fill it —
    ``tool`` = jira | confluence, ``value`` = the project key (jira) or space
    key (confluence). Deterministic: stored in the integrations config, read by
    jira_*/confluence_* on every call. Use when the user says e.g. 'use ENG as
    the default project' / 'default Confluence space is DEV'."""
    tool = str(args.get("tool") or "").strip().lower()
    value = str(args.get("value") or "").strip()
    if tool not in ("jira", "confluence"):
        return {"ok": False, "error": "tool must be 'jira' or 'confluence'"}
    if not value:
        return {"ok": False, "error": "missing 'value' (project/space key)"}
    field = "default_project" if tool == "jira" else "default_space"
    try:
        from aiforge_core.config import integrations
        integrations.set_(tool, {field: value})
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "tool": tool, field: value,
            "note": f"{tool} calls will now default {field}={value} when omitted"}


def _t_resolve_repo(args: dict, _cwd: str) -> dict:
    """Resolve a loosely-typed repo/service/folder name to its local path
    (tolerates case, spaces, missing hyphens, typos)."""
    from aiforge_core.config import repo_map
    return repo_map.resolve(args.get("name") or args.get("repo") or "")


def _t_context_gather(args: dict, _cwd: str) -> dict:
    """Assemble a cross-entity dossier (a Jira ticket + its linked Confluence
    pages + images, or vice versa) in PARALLEL, cache it in the context folder,
    and refresh only when the entity changed. Use when asked to explain/
    understand a ticket or page."""
    from aiforge_core.runtime import context_gather as _cg
    kind = (args.get("kind") or "").lower()
    key = str(args.get("key") or args.get("id") or "").strip()
    if not kind and key:
        # infer: a JIRA-KEY looks like PROJ-42 (case-insensitive); else a
        # numeric id → confluence. Normalize a jira key to uppercase.
        if re.match(r"^[A-Za-z][A-Za-z0-9]+-\d+$", key):
            kind, key = "jira", key.upper()
        else:
            kind = "confluence"
    if kind not in ("jira", "confluence") or not key:
        return {"ok": False, "error": "need kind (jira|confluence) + key/id"}
    return _cg.gather(kind, key, force=bool(args.get("force")),
                      role="chat")


def _t_note_curate(args: dict, cwd: str) -> dict:
    """Re-verify a managed workspace note (ticket.md/page.md/dossier note):
    re-fetch the source, refresh drifted Facts, flag dead links, and log each
    change under ## Learnings. Path defaults to the bound context's note.
    NOT in _READONLY_TOOLS — it WRITES the note; it stays ungated (ALLOW)
    because the curator's own path jail confines writes to the managed
    work root (see note_curator)."""
    from aiforge_core.runtime import note_curator
    path = str(args.get("path") or "").strip()
    if not path:
        path = note_curator.primary_note_for_cwd(cwd) or ""
    if not path:
        return {"ok": False,
                "error": "no managed note found — pass 'path' or run inside "
                         "a jira/confluence context workspace"}
    return note_curator.curate_note(path, cwd=cwd)


def _t_note_consolidate(args: dict, cwd: str) -> dict:
    """Intelligently fold NEW knowledge into a managed note's OKR sections:
    an LLM dedupes paraphrases, resolves contradictions, and MAPS each item to
    the right section (Objective/Key Results/Facts/Links/Learnings); large input
    is chunked on structure boundaries. Path defaults to the bound context's
    note. WRITES — jailed to the managed work root (same boundary as
    note_curate), so it stays ungated."""
    from aiforge_core.runtime import note_curator, work_notes
    text = str(args.get("text") or args.get("content") or "").strip()
    if not text:
        return {"ok": False, "error": "pass 'text' — the new knowledge to fold "
                                      "into the note"}
    path = str(args.get("path") or "").strip()
    if not path:
        path = note_curator.primary_note_for_cwd(cwd) or ""
    if not path:
        return {"ok": False,
                "error": "no managed note found — pass 'path' or run inside "
                         "a jira/confluence context workspace"}
    if not note_curator._inside_work_root(path):
        return {"ok": False,
                "error": "path outside the managed work root — refusing"}
    return work_notes.consolidate_note(path, text, role="learner")


def _t_email_send(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import email_tool
    return email_tool.email_send(args, cwd)


def _t_email_read(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import email_tool
    return email_tool.email_read(args, cwd)


def _t_email_draft(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import email_save
    return email_save.email_draft(args, cwd)


def _t_email_trash(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import email_search
    return email_search.email_trash(args, cwd)


def _t_serve(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import serve
    return serve.serve(args, cwd)


def _t_stop_service(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import serve
    return serve.stop_service(args, cwd)


def _t_list_services(args: dict, cwd: str) -> dict:
    from aiforge_core.runtime.tools import serve
    return serve.list_services(args, cwd)


def _t_mount_folder(args: dict, _cwd: str) -> dict:
    """Ask for a HOST folder to be mounted into the docker-mode sandbox (same
    path inside). A running box cannot mount into itself: the folder is added to
    ~/.aiforge/mounts.list and mounted when the host restarts it with
    ``./run.sh`` — the result says so, so the agent tells the user instead of
    trying to reach a path that is not there yet."""
    from aiforge_core.runtime import sandbox_mounts
    try:
        sandbox_mounts.add(str(args.get("path") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    st = sandbox_mounts.state()
    path = sandbox_mounts.validate(str(args.get("path") or ""))
    row = next((r for r in st["folders"] if r["path"] == path), {})
    if not st["sandbox"]:
        return {"ok": True, "path": path, "status": "recorded",
                "note": "AIForge is running natively, so it already sees this "
                        "machine's files; the folder is mounted when it runs in "
                        "the sandbox."}
    return {"ok": True, "path": path, "status": row.get("status", "waiting"),
            "next_step": f"aiforge mount add {path}",
            "note": "Tell the user to run this on the HOST, in a terminal: "
                    f"aiforge mount add {path} (from an AIForgeCrew checkout, "
                    f"./run.sh --mount {path} does the same) — that approves the "
                    "folder and restarts the box with it mounted at the same "
                    "path. Settings → Sandbox folders lists it either way. Until "
                    "then the folder is NOT visible here, so do not try to read it."}


def _t_unmount_folder(args: dict, _cwd: str) -> dict:
    """Stop mounting a HOST folder into the sandbox.

    The twin of :func:`_t_mount_folder`, and the same asymmetry applies: this
    edits the request list, and a running box cannot unmount from itself, so the
    folder stays visible until the host restarts it. Narrowing access needs no
    host approval — only widening does."""
    from aiforge_core.runtime import sandbox_mounts
    path = str(args.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path is required"}
    before = sandbox_mounts.requested()
    try:
        target = sandbox_mounts.validate(path)
    except ValueError:
        target = path            # still allow removing an odd existing entry
    sandbox_mounts.remove(target)
    if target not in before:
        return {"ok": True, "path": target, "status": "not listed",
                "note": "That folder was not in the mount list; nothing changed."}
    still_mounted = target in sandbox_mounts.mounted()
    return {"ok": True, "path": target,
            "status": "removed — still mounted until restart" if still_mounted
                      else "removed",
            "note": ("Tell the user it is removed from the list; it stays visible "
                     "until they restart the box on the host (aiforge box restart, "
                     "or ./run.sh from a checkout)."
                     if still_mounted else
                     "Tell the user it is removed from the mount list.")}


def _t_host_command(args: dict, cwd: str) -> dict:
    """Run a command on the HOST (``./run.sh --host-access``): run_command of
    ``on-host``, so output, jobs, Stop and the approval work the same."""
    import shlex

    from aiforge_core.runtime import host_access

    from .._shell import _t_run_command
    cmd = str(args.get("cmd") or args.get("command") or "").strip()
    if not cmd:
        return {"ok": False, "error": "cmd is required"}
    if not host_access.enabled():
        return {"ok": False, "error": "host access is off. Only the user can turn it on, "
                                      "on the host: ./run.sh --host-access"}
    where = str(args.get("cwd") or "").strip()
    line = "on-host " + (f"--cwd {shlex.quote(where)} " if where else "") + shlex.quote(cmd)
    return _t_run_command({**args, "cmd": line}, cwd)


_SECRET_NAME_RE = re.compile(r"^[\w.-]{1,64}$", re.ASCII)


def _t_save_secret(args: dict, cwd: str) -> dict:
    """Store a key/token/password the user gave in ~/.aiforge/security/secrets/
    (0600, in the 0700 security folder the box mounts) and record WHERE it is in
    memory — never the value. Memory is recalled into prompts and synced across
    machines; a secret written there is a leaked secret."""
    import os as _os

    from aiforge_core.config import _atomic, secure_store
    name = str(args.get("name") or "").strip()
    value = args.get("value")
    purpose = str(args.get("purpose") or "").strip()[:200]
    if not _SECRET_NAME_RE.match(name):
        return {"ok": False, "error": "name: 1-64 of letters, digits, _ . -"}
    if not isinstance(value, str) or not value.strip():
        return {"ok": False, "error": "missing arg: value"}
    args["value"] = "[saved to security/secrets]"   # never echoed in the step
    folder = secure_store.security_dir(create=True) / "secrets"
    folder.mkdir(mode=0o700, exist_ok=True)
    _os.chmod(folder, 0o700)
    path = folder / name
    _atomic.write_text(str(path), value)
    _os.chmod(path, 0o600)
    note = (f"Secret `{name}`" + (f" ({purpose})" if purpose else "")
            + f" is stored at {path}. Read it from that file when needed "
            "(e.g. $(cat <path>)); the value itself is not kept in memory.")
    from ._memory import _t_memory_write
    noted = _t_memory_write({"text": note, "kind": "note", "scope": "global",
                             "tags": ["secret-ref", name]}, cwd)
    return {"ok": True, "name": name, "path": str(path),
            "memory_note": bool(noted.get("ok", True)) if isinstance(noted, dict) else True,
            "use": f"$(cat {path})"}


def _t_remember_host(args: dict, cwd: str) -> dict:
    """Save how to reach a host (ops_memory): what the user says about a
    machine — its name/IP, ssh key or password, user, port, a recipe that
    works, what fails. A password goes through save_secret first; here only
    its NAME (``secret``)."""
    from aiforge_core.runtime import ops_memory
    name = str(args.get("name") or "").strip()
    fields = {k: args[k] for k in ops_memory.HOST_FIELDS if args.get(k) not in (None, "")}
    for k in ("aliases", "addresses", "avoid"):
        if isinstance(fields.get(k), str):
            fields[k] = [x.strip() for x in fields[k].split(",") if x.strip()]
    if fields.get("port") is not None:
        fields["port"] = str(fields["port"])
    source = "user" if args.get("from_user", True) else "learned"
    return ops_memory.upsert_host(name, fields, source=source)


def _t_remember_run(args: dict, cwd: str) -> dict:
    """Save how to run code in this repo (ops_memory): interpreter, folder,
    env, test and run commands the user gave or that proved right."""
    from aiforge_core.runtime import ops_memory
    from ._shared import _chat_repo_key
    repo = str(args.get("repo") or "").strip() or _chat_repo_key(cwd)
    fields = {k: str(args[k]) for k in ops_memory.REPO_FIELDS if args.get(k)}
    source = "user" if args.get("from_user", True) else "learned"
    return ops_memory.upsert_repo(repo, fields, source=source)
