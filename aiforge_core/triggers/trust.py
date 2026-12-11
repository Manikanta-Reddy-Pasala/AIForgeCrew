"""Who may put the agent to work by @mention on a GitHub / GitLab issue.

A mention becomes a ticket the agent runs and pushes, so only people who
could push to the project themselves count:

* GitHub: ``author_association`` OWNER is enough. MEMBER (org member) and
  COLLABORATOR (may be read-only) are checked against the repo permission
  API — admin / maintain / write. Anything else (CONTRIBUTOR, NONE, …) no.
* GitLab: project access level Developer (30) or above, inherited group
  membership included (``/members/all/:id``).

A source's ``allowed_authors`` still overrides all of this (see
``detect.author_allowed``). A failed lookup is untrusted and not cached, so
the next poll asks again; a definite answer is cached for a few minutes so a
busy issue does not cost one API call per comment per poll.
"""
from __future__ import annotations

import threading
import time

GH_OWNER = frozenset({"OWNER"})
GH_CHECK = frozenset({"MEMBER", "COLLABORATOR"})
GH_WRITE = frozenset({"admin", "maintain", "write"})
GL_MIN_ACCESS = 30

_TTL_S = 600.0
_MAX = 5000
_lock = threading.Lock()
_cache: "dict[tuple, tuple[bool, float]]" = {}


def _cached(key: tuple) -> "bool | None":
    with _lock:
        hit = _cache.get(key)
    if hit and time.monotonic() - hit[1] < _TTL_S:
        return hit[0]
    return None


def _store(key: tuple, value: bool) -> bool:
    with _lock:
        if len(_cache) >= _MAX:
            _cache.clear()
        _cache[key] = (value, time.monotonic())
    return value


def clear() -> None:
    with _lock:
        _cache.clear()


def _definite_no(r: dict) -> bool:
    """A 404 / 403 answer means "not a member / no access", not a glitch."""
    err = str(r.get("error") or "")
    return any(code in err for code in ("404", "403"))


def github_can_write(req, base: str, repo: str, login: str,
                     association: str) -> bool:
    """``req`` = the source's ``_req(method, path, params=)``."""
    assoc = (association or "").upper()
    if assoc in GH_OWNER:
        return True
    if assoc not in GH_CHECK or not login or not repo:
        return False
    key = ("github", base, repo.lower(), login.lower())
    hit = _cached(key)
    if hit is not None:
        return hit
    import urllib.parse
    r = req("GET", f"/repos/{repo}/collaborators/"
                   f"{urllib.parse.quote(login, safe='')}/permission")
    if not r.get("ok"):
        return _store(key, False) if _definite_no(r) else False
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    perm = str(data.get("permission") or "").lower()
    role = str(data.get("role_name") or "").lower()
    return _store(key, perm in GH_WRITE or role in GH_WRITE)


def gitlab_can_write(req, base: str, project_path: str, enc_project: str,
                     user_id) -> bool:
    if user_id in (None, "") or not enc_project:
        return False
    key = ("gitlab", base, str(project_path).lower(), str(user_id))
    hit = _cached(key)
    if hit is not None:
        return hit
    r = req("GET", f"/projects/{enc_project}/members/all/{user_id}")
    if not r.get("ok"):
        return _store(key, False) if _definite_no(r) else False
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    try:
        level = int(data.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    return _store(key, level >= GL_MIN_ACCESS)


__all__ = ["github_can_write", "gitlab_can_write", "clear",
           "GH_OWNER", "GH_CHECK", "GH_WRITE", "GL_MIN_ACCESS"]
