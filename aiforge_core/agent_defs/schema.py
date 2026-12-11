"""Agent definition files: ``.aiforge/agents/<name>.yaml``.

Loading is strict: every unknown key, wrong type, unknown tool name, bad cron
or undeclared ``{{placeholder}}`` is reported, all at once, as
``<file>: <path>: <message>`` lines (:class:`DefError`). A definition that
loads is safe to run headless.

See docs/AGENTS_AS_CODE.md for the format.
"""
from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
RESERVED_NAMES = frozenset({"runs", "evals", "validate"})
INPUT_TYPES = ("string", "integer", "number", "boolean")
MODES = ("act", "plan")
APPROVALS = ("refuse_dangerous", "refuse_all")

_TOP_KEYS = {"name", "description", "instructions", "instructions_file", "model",
             "tools", "mode", "workspace", "limits", "approvals", "inputs",
             "outputs", "triggers", "version"}
_MODEL_KEYS = {"role", "name"}
_TOOLS_KEYS = {"allow", "deny"}
_WS_KEYS = {"repo", "worktree", "keep_worktree"}
WEBHOOK_SECRET_ENV_PREFIX = "AIFORGE_AGENT_SECRET_"
_LIMIT_KEYS = {"max_minutes", "max_steps", "max_fresh_starts"}
_INPUT_KEYS = {"type", "description", "required", "default", "enum", "pattern"}
_OUTPUT_KEYS = {"schema", "repair"}
_TRIGGER_KEYS = {"manual", "cron", "webhook"}
_WEBHOOK_KEYS = {"secret_env"}

DEFAULT_LIMITS = {"max_minutes": 30, "max_steps": 200, "max_fresh_starts": 0}


class DefError(ValueError):
    """A definition (or its inputs) did not validate. ``errors`` lists every
    problem; ``str()`` is one line per problem."""

    def __init__(self, source: str, errors: list[str]):
        self.source = source
        self.errors = list(errors)
        super().__init__("\n".join(f"{source}: {e}" for e in self.errors))


@dataclass
class InputSpec:
    name: str
    type: str = "string"
    description: str = ""
    required: bool = False
    default: Any = None
    enum: list | None = None
    pattern: str | None = None

    def as_dict(self) -> dict:
        d = {"type": self.type, "required": self.required}
        if self.description:
            d["description"] = self.description
        if self.default is not None:
            d["default"] = self.default
        if self.enum is not None:
            d["enum"] = list(self.enum)
        if self.pattern:
            d["pattern"] = self.pattern
        return d


@dataclass
class AgentDef:
    name: str
    description: str
    instructions: str
    source: str
    base_dir: str                    # the repo root the def belongs to ("" = global)
    instructions_file: str | None = None
    model_role: str = "chat"
    model_name: str | None = None
    tools_allow: tuple[str, ...] | None = None
    tools_deny: tuple[str, ...] = ()
    mode: str = "act"
    workspace_repo: str | None = None
    worktree: bool = False
    keep_worktree: bool = False      # keep the per-run worktree after the run
    max_minutes: int = DEFAULT_LIMITS["max_minutes"]
    max_steps: int = DEFAULT_LIMITS["max_steps"]
    max_fresh_starts: int = DEFAULT_LIMITS["max_fresh_starts"]
    approvals: str = "refuse_dangerous"
    inputs: dict[str, InputSpec] = field(default_factory=dict)
    output_schema: dict | None = None
    output_repair: bool = True
    manual: bool = True
    cron: list[str] = field(default_factory=list)
    webhook: dict | None = None

    def summary(self) -> dict:
        return {
            "name": self.name, "description": self.description,
            "source": self.source, "scope": "repo" if self.base_dir else "global",
            "mode": self.mode, "model": {"role": self.model_role, "name": self.model_name},
            "tools": {"allow": list(self.tools_allow) if self.tools_allow is not None else None,
                      "deny": list(self.tools_deny)},
            "workspace": {"repo": self.workspace_repo, "worktree": self.worktree,
                          "keep_worktree": self.keep_worktree},
            "limits": {"max_minutes": self.max_minutes, "max_steps": self.max_steps,
                       "max_fresh_starts": self.max_fresh_starts},
            "approvals": self.approvals,
            "inputs": {k: v.as_dict() for k, v in self.inputs.items()},
            "outputs": {"schema": self.output_schema, "repair": self.output_repair},
            "triggers": {"manual": self.manual, "cron": list(self.cron),
                         "webhook": dict(self.webhook) if self.webhook is not None else None},
        }


# ── tool names ─────────────────────────────────────────────────────────────

def known_tools() -> set[str]:
    """Every name the chat agent can dispatch (registry + native schemas +
    the loop's own bookkeeping tools)."""
    from aiforge_core.runtime.chat_agent._registry import TOOLS
    from aiforge_core.runtime.chat_agent._tools._schemas import NATIVE_TOOL_NAMES

    from .policy import ALWAYS_ALLOWED
    return set(TOOLS) | set(NATIVE_TOOL_NAMES) | set(ALWAYS_ALLOWED)


def _is_pattern(name: str) -> bool:
    return any(c in name for c in "*?[")


def _check_tool_list(path: str, raw, known: set[str], errors: list[str]) -> tuple | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        errors.append(f"{path}: must be a list of tool names")
        return None
    import fnmatch
    out = []
    for name in raw:
        name = name.strip()
        if _is_pattern(name):
            if not any(fnmatch.fnmatchcase(k, name) for k in known):
                errors.append(f"{path}: pattern '{name}' matches no tool")
        elif name not in known:
            near = difflib.get_close_matches(name, sorted(known), n=3)
            hint = f" (did you mean: {', '.join(near)}?)" if near else ""
            errors.append(f"{path}: unknown tool '{name}'{hint}")
        out.append(name)
    return tuple(out)


# ── field helpers ─────────────────────────────────────────────────────────

def _unknown(path: str, d: dict, allowed: set[str], errors: list[str]) -> None:
    for k in d:
        if k not in allowed:
            near = difflib.get_close_matches(str(k), sorted(allowed), n=1)
            hint = f" (did you mean '{near[0]}'?)" if near else ""
            errors.append(f"{path}{'.' if path else ''}{k}: unknown key{hint}")


def _int_field(path: str, v, lo: int, hi: int, errors: list[str]) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int):
        errors.append(f"{path}: must be an integer")
        return None
    if not lo <= v <= hi:
        errors.append(f"{path}: must be between {lo} and {hi}")
        return None
    return v


def _cron_ok(expr: str) -> bool:
    try:
        from croniter import croniter
    except Exception:  # noqa: BLE001 — no croniter: accept a 5-field shape
        return len(expr.split()) == 5 or expr.startswith("@")
    try:
        return bool(croniter.is_valid(expr))
    except Exception:  # noqa: BLE001
        return False


def _check_json_schema(path: str, schema, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        errors.append(f"{path}: must be a JSON Schema object")
        return
    try:
        import jsonschema
        cls = jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
    except ImportError:
        if "type" not in schema:
            errors.append(f"{path}: needs a 'type'")
    except Exception as exc:  # noqa: BLE001 — SchemaError
        errors.append(f"{path}: invalid JSON Schema: {getattr(exc, 'message', exc)}")


# ── loading ───────────────────────────────────────────────────────────────

def parse(data: Any, *, source: str = "<def>", base_dir: str = "",
          def_dir: str | None = None, known: set[str] | None = None) -> AgentDef:
    """Validate a parsed YAML mapping into an :class:`AgentDef` or raise
    :class:`DefError` listing every problem."""
    errors: list[str] = []
    if not isinstance(data, dict):
        raise DefError(source, ["the file must be a YAML mapping"])
    known = known if known is not None else known_tools()
    _unknown("", data, _TOP_KEYS, errors)

    name = data.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        errors.append("name: required; lowercase letters, digits, '-' or '_' (max 64)")
        name = str(name or "")
    elif name in RESERVED_NAMES:
        errors.append(f"name: '{name}' is reserved (it is an API path)")
    stem = Path(source).name
    for suf in (".yaml", ".yml"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
    if source and not source.startswith("<") and name and stem != name:
        errors.append(f"name: '{name}' must match the file name '{stem}'")
    desc = data.get("description", "")
    if not isinstance(desc, str):
        errors.append("description: must be a string")
        desc = ""

    instr = data.get("instructions")
    ifile = data.get("instructions_file")
    text = ""
    if instr is not None and ifile is not None:
        errors.append("instructions: give either 'instructions' or 'instructions_file', not both")
    elif ifile is not None:
        if not isinstance(ifile, str) or not ifile.strip():
            errors.append("instructions_file: must be a path")
        else:
            p = Path(ifile)
            if not p.is_absolute():
                p = Path(def_dir or ".") / p
            try:
                text = p.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"instructions_file: cannot read {p}: {exc.strerror or exc}")
    elif isinstance(instr, str) and instr.strip():
        # `instructions: prompts/x.md` (a path, one line, ending .md) is read too.
        one = instr.strip()
        if "\n" not in one and one.endswith((".md", ".txt")):
            p = Path(one) if Path(one).is_absolute() else Path(def_dir or ".") / one
            if p.is_file():
                ifile = one
                text = p.read_text(encoding="utf-8")
            else:
                text = instr
        else:
            text = instr
    else:
        errors.append("instructions: required (a prompt, or a path to a .md file)")

    model = data.get("model") or {}
    role, mname = "chat", None
    if isinstance(model, str):
        mname = model
    elif isinstance(model, dict):
        _unknown("model", model, _MODEL_KEYS, errors)
        role = model.get("role", "chat")
        mname = model.get("name")
        if not isinstance(role, str) or not role.strip():
            errors.append("model.role: must be a role name (chat, doer, ...)")
            role = "chat"
        if mname is not None and (not isinstance(mname, str) or not mname.strip()):
            errors.append("model.name: must be a model id")
            mname = None
    else:
        errors.append("model: must be a mapping {role, name} or a model id")

    tools = data.get("tools") or {}
    allow, deny = None, ()
    if isinstance(tools, list):
        allow = _check_tool_list("tools", tools, known, errors)
    elif isinstance(tools, dict):
        _unknown("tools", tools, _TOOLS_KEYS, errors)
        allow = _check_tool_list("tools.allow", tools.get("allow"), known, errors)
        deny = _check_tool_list("tools.deny", tools.get("deny"), known, errors) or ()
    else:
        errors.append("tools: must be a list (allowlist) or {allow, deny}")

    mode = data.get("mode", "act")
    if mode not in MODES:
        errors.append(f"mode: must be one of {', '.join(MODES)}")
        mode = "act"

    ws = data.get("workspace") or {}
    ws_repo, worktree, keep_wt = None, False, False
    if not isinstance(ws, dict):
        errors.append("workspace: must be a mapping {repo, worktree}")
    else:
        _unknown("workspace", ws, _WS_KEYS, errors)
        r = ws.get("repo")
        if r is not None:
            if not isinstance(r, str) or not r.strip():
                errors.append("workspace.repo: must be a path")
            else:
                rp = Path(os.path.expanduser(r))
                if not rp.is_absolute():
                    rp = Path(base_dir or def_dir or ".") / rp
                ws_repo = str(rp.resolve())
        wt = ws.get("worktree", False)
        if not isinstance(wt, bool):
            errors.append("workspace.worktree: must be true or false")
        else:
            worktree = wt
        if worktree and ws_repo is None:
            errors.append("workspace.worktree: needs workspace.repo")
        kw_ = ws.get("keep_worktree", False)
        if not isinstance(kw_, bool):
            errors.append("workspace.keep_worktree: must be true or false")
        else:
            keep_wt = kw_
        if keep_wt and not worktree:
            errors.append("workspace.keep_worktree: needs workspace.worktree: true")

    lim = data.get("limits") or {}
    limits = dict(DEFAULT_LIMITS)
    if not isinstance(lim, dict):
        errors.append("limits: must be a mapping")
    else:
        _unknown("limits", lim, _LIMIT_KEYS, errors)
        bounds = {"max_minutes": (1, 24 * 60), "max_steps": (1, 5000),
                  "max_fresh_starts": (0, 20)}
        for k, (lo, hi) in bounds.items():
            if k in lim:
                v = _int_field(f"limits.{k}", lim[k], lo, hi, errors)
                if v is not None:
                    limits[k] = v

    approvals = data.get("approvals", "refuse_dangerous")
    if approvals not in APPROVALS:
        errors.append(f"approvals: must be one of {', '.join(APPROVALS)}")
        approvals = "refuse_dangerous"

    inputs: dict[str, InputSpec] = {}
    raw_inputs = data.get("inputs") or {}
    if not isinstance(raw_inputs, dict):
        errors.append("inputs: must be a mapping of name -> {type, ...}")
        raw_inputs = {}
    for iname, spec in raw_inputs.items():
        p = f"inputs.{iname}"
        if isinstance(iname, bool):
            errors.append(f"inputs.{str(iname).lower()}: YAML reads this key (on/off/yes/no) "
                          "as a boolean; quote it or pick another name")
            continue
        if not isinstance(iname, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", iname):
            errors.append(f"{p}: input names are identifiers (letters, digits, _)")
            continue
        if spec is None:
            spec = {}
        if isinstance(spec, str):
            spec = {"type": spec}
        if not isinstance(spec, dict):
            errors.append(f"{p}: must be a mapping")
            continue
        _unknown(p, spec, _INPUT_KEYS, errors)
        itype = spec.get("type", "string")
        if itype not in INPUT_TYPES:
            errors.append(f"{p}.type: must be one of {', '.join(INPUT_TYPES)}")
            itype = "string"
        req = spec.get("required", False)
        if not isinstance(req, bool):
            errors.append(f"{p}.required: must be true or false")
            req = False
        enum = spec.get("enum")
        if enum is not None and (not isinstance(enum, list) or not enum):
            errors.append(f"{p}.enum: must be a non-empty list")
            enum = None
        pat = spec.get("pattern")
        if pat is not None:
            try:
                re.compile(str(pat))
            except re.error as exc:
                errors.append(f"{p}.pattern: invalid regex: {exc}")
                pat = None
        ispec = InputSpec(name=iname, type=itype, description=str(spec.get("description") or ""),
                          required=req, default=spec.get("default"), enum=enum,
                          pattern=str(pat) if pat is not None else None)
        if ispec.default is not None:
            _v, err = coerce_input(ispec, ispec.default)
            if err:
                errors.append(f"{p}.default: {err}")
        inputs[iname] = ispec

    for ph in sorted(set(PLACEHOLDER_RE.findall(text or ""))):
        if ph not in inputs:
            errors.append(f"instructions: placeholder {{{{{ph}}}}} is not declared under inputs")

    out = data.get("outputs") or {}
    oschema, orepair = None, True
    if not isinstance(out, dict):
        errors.append("outputs: must be a mapping {schema, repair}")
    else:
        _unknown("outputs", out, _OUTPUT_KEYS, errors)
        if "schema" in out:
            _check_json_schema("outputs.schema", out["schema"], errors)
            oschema = out["schema"] if isinstance(out["schema"], dict) else None
        rep = out.get("repair", True)
        if not isinstance(rep, bool):
            errors.append("outputs.repair: must be true or false")
        else:
            orepair = rep

    trig = data.get("triggers") or {}
    manual, crons, hook = True, [], None
    if not isinstance(trig, dict):
        errors.append("triggers: must be a mapping {manual, cron, webhook}")
    else:
        _unknown("triggers", trig, _TRIGGER_KEYS, errors)
        manual = trig.get("manual", True)
        if not isinstance(manual, bool):
            errors.append("triggers.manual: must be true or false")
            manual = True
        c = trig.get("cron")
        if c is not None:
            clist = [c] if isinstance(c, str) else c
            if not isinstance(clist, list) or not all(isinstance(x, str) for x in clist):
                errors.append("triggers.cron: must be a cron string or a list of them")
            else:
                for i, expr in enumerate(clist):
                    if not _cron_ok(expr.strip()):
                        errors.append(f"triggers.cron[{i}]: invalid cron expression '{expr}'")
                    else:
                        crons.append(expr.strip())
        w = trig.get("webhook")
        if w is True:
            hook = {}
        elif isinstance(w, dict):
            _unknown("triggers.webhook", w, _WEBHOOK_KEYS, errors)
            se = w.get("secret_env")
            # Only a dedicated prefix: the file is repo content, and naming
            # any env var (an API key, a cloud credential) would turn the
            # webhook into an oracle for that value. AIFORGE_AGENT_SECRET_
            # (not AIFORGE_AGENT_) so config vars such as
            # AIFORGE_AGENT_RUNS_DIR can never be named.
            if se is not None and (not isinstance(se, str)
                                   or not re.match(r"^AIFORGE_AGENT_SECRET_[A-Z0-9_]+$", se)):
                errors.append("triggers.webhook.secret_env: must be an env var name "
                              f"starting with {WEBHOOK_SECRET_ENV_PREFIX} "
                              "(A-Z, 0-9, _)")
            hook = {"secret_env": se} if se else {}
        elif w not in (None, False):
            errors.append("triggers.webhook: must be true or {secret_env: NAME}")
        # A literal `secret:` is an unknown key above: secrets never live in the file.

    if errors:
        raise DefError(source, errors)
    return AgentDef(
        name=name, description=desc, instructions=text, source=source,
        base_dir=base_dir, instructions_file=ifile, model_role=role.strip(),
        model_name=mname.strip() if mname else None, tools_allow=allow,
        tools_deny=tuple(deny), mode=mode, workspace_repo=ws_repo, worktree=worktree,
        keep_worktree=keep_wt,
        max_minutes=limits["max_minutes"], max_steps=limits["max_steps"],
        max_fresh_starts=limits["max_fresh_starts"], approvals=approvals,
        inputs=inputs, output_schema=oschema, output_repair=orepair,
        manual=manual, cron=crons, webhook=hook)


def load_file(path: str | os.PathLike, *, base_dir: str | None = None,
              known: set[str] | None = None) -> AgentDef:
    """Read and validate one definition file."""
    import yaml
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise DefError(str(p), [f"cannot read: {exc.strerror or exc}"]) from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}: " if mark is not None else ""
        raise DefError(str(p), [f"{where}not valid YAML: {getattr(exc, 'problem', exc)}"]) from exc
    if base_dir is None:
        base_dir = repo_root_of(p) or ""
    return parse(data, source=str(p), base_dir=base_dir, def_dir=str(p.parent), known=known)


def repo_root_of(def_path: Path) -> str | None:
    """``<repo>/.aiforge/agents/x.yaml`` -> ``<repo>``; None for a global def."""
    parts = def_path.resolve().parts
    for i in range(len(parts) - 2, 0, -1):
        if parts[i] == ".aiforge" and i + 1 < len(parts) and parts[i + 1] == "agents":
            root = Path(*parts[:i])
            if (root / ".aiforge" / "agents").resolve() == global_dir().resolve():
                return None
            return str(root)
    return None


# ── inputs ────────────────────────────────────────────────────────────────

_TRUE = {"true", "yes", "1", "on"}
_FALSE = {"false", "no", "0", "off"}


def coerce_input(spec: InputSpec, value) -> tuple[Any, str | None]:
    """``(value, None)`` or ``(None, error)``: CLI strings become the type."""
    v = value
    try:
        if spec.type == "string":
            if isinstance(v, (dict, list)):
                return None, "must be a string"
            v = str(v)
        elif spec.type == "integer":
            if isinstance(v, bool):
                return None, "must be an integer"
            if isinstance(v, str):
                v = int(v.strip())
            elif isinstance(v, float) and v.is_integer():
                v = int(v)
            elif not isinstance(v, int):
                return None, "must be an integer"
        elif spec.type == "number":
            if isinstance(v, bool):
                return None, "must be a number"
            v = float(v) if isinstance(v, str) else v
            if not isinstance(v, (int, float)):
                return None, "must be a number"
        elif spec.type == "boolean":
            if isinstance(v, str):
                low = v.strip().lower()
                if low in _TRUE:
                    v = True
                elif low in _FALSE:
                    v = False
                else:
                    return None, "must be true or false"
            elif not isinstance(v, bool):
                return None, "must be true or false"
    except (TypeError, ValueError):
        return None, f"must be {'an' if spec.type == 'integer' else 'a'} {spec.type}"
    if spec.enum is not None and v not in spec.enum:
        return None, f"must be one of {', '.join(map(str, spec.enum))}"
    if spec.pattern and isinstance(v, str) and not re.fullmatch(spec.pattern, v):
        return None, f"must match /{spec.pattern}/"
    return v, None


def resolve_inputs(defn: AgentDef, given: dict | None) -> dict:
    """Defaults + coercion + required/unknown checks, or :class:`DefError`."""
    given = dict(given or {})
    errors, out = [], {}
    for k in given:
        if k not in defn.inputs:
            errors.append(f"inputs.{k}: not an input of '{defn.name}'"
                          + (f" (inputs: {', '.join(defn.inputs)})" if defn.inputs else ""))
    for k, spec in defn.inputs.items():
        if k in given and given[k] is not None:
            v, err = coerce_input(spec, given[k])
            if err:
                errors.append(f"inputs.{k}: {err}")
            else:
                out[k] = v
        elif spec.default is not None:
            out[k] = coerce_input(spec, spec.default)[0]
        elif spec.required:
            errors.append(f"inputs.{k}: required")
    if errors:
        raise DefError(defn.name, errors)
    return out


def render(text: str, values: dict) -> str:
    """Substitute ``{{name}}``; an input left unset renders empty."""
    def _one(m):
        v = values.get(m.group(1))
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        return str(v)
    return PLACEHOLDER_RE.sub(_one, text or "")


def parse_kv(pairs: list[str] | None) -> dict:
    """``["a=1", "b=x=y"]`` -> ``{"a": "1", "b": "x=y"}``; DefError on a bad pair."""
    out, errors = {}, []
    for p in pairs or []:
        if "=" not in p:
            errors.append(f"--input {p!r}: expected key=value")
            continue
        k, v = p.split("=", 1)
        out[k.strip()] = v
    if errors:
        raise DefError("--input", errors)
    return out


# ── discovery ─────────────────────────────────────────────────────────────

def global_dir() -> Path:
    from aiforge_core.config.paths import config_dir
    return config_dir() / "agents"


def repo_dir(repo: str | os.PathLike) -> Path:
    return Path(repo) / ".aiforge" / "agents"


def _def_files(d: Path) -> list[Path]:
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        n = p.name
        if not p.is_file() or n.startswith("."):
            continue
        if n.endswith((".evals.yaml", ".evals.yml")):
            continue
        if n.endswith((".yaml", ".yml")):
            out.append(p)
    return out


def discover(repo: str | None = None) -> dict[str, Path]:
    """name -> file. A repo definition shadows a global one of the same name."""
    found: dict[str, Path] = {}
    for p in _def_files(global_dir()):
        found[_stem(p)] = p
    if repo:
        for p in _def_files(repo_dir(repo)):
            found[_stem(p)] = p
    return found


def _stem(p: Path) -> str:
    n = p.name
    for suf in (".yaml", ".yml"):
        if n.endswith(suf):
            return n[: -len(suf)]
    return n


def find(name: str, repo: str | None = None) -> Path:
    if not NAME_RE.match(name or ""):
        raise DefError(name or "<name>", ["not a valid agent name"])
    hit = discover(repo).get(name)
    if hit is None:
        where = f"{repo_dir(repo)} or {global_dir()}" if repo else str(global_dir())
        raise FileNotFoundError(f"no agent definition '{name}' in {where}")
    return hit


def load(name: str, repo: str | None = None) -> AgentDef:
    p = find(name, repo)
    base = str(Path(repo).resolve()) if repo and p.parent == repo_dir(repo) else None
    return load_file(p, base_dir=base if base is not None else (repo_root_of(p) or ""))


def evals_path(defn: AgentDef) -> Path:
    p = Path(defn.source)
    return p.with_name(f"{defn.name}.evals.yaml")
