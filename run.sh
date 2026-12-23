#!/usr/bin/env bash
# run.sh — one-command boot for AIForge.
#
#   git clone … && cd AIForgeCrew && ./run.sh
#
# Needs: git + python 3.12. Everything else is a package.
#
# First run installs what the project DECLARES, at its lockfiles' versions —
# uv.lock (uv and Node included — the `toolchain` extra), web/package-lock.json
# and scripts/codegraph/package-lock.json — from the internal Artifactory only,
# as wheels only. Later runs install nothing unless a lock changed. Nothing fetches a source and executes it — no installer piped into a
# shell, no Node tarball, no managed CPython, no browser binary from a CDN, no
# npm install scripts.
#
# DOCKER MODE by default: an Ubuntu 24.04 sandbox where the agent has full
# rights, sees only ~/.aiforge from the host, and has open outbound network
# (see docker-compose.yml). There is no host mode to choose: AIForge always
# runs in the sandbox. Storage is embedded SQLite + Markdown memory. UI on
# http://localhost:8799/ui/.
#
# Flags:
#   --port N     listen port (default 8799)
#   --host H     bind host (default 127.0.0.1)
#   --dev        uvicorn --reload
#   --docker     accepted and ignored: the sandbox is the only mode
#   --stop | --logs | --shell   stop / follow / open a shell in the sandbox
#   --repos DIR  mount YOUR projects folder into the sandbox (same path) as its
#                project root; default ~/.aiforge/repos (or AIFORGE_REPOS_DIR)
#   --mount DIR  also mount DIR into the sandbox (same path); repeatable, and
#                remembered in ~/.aiforge/mounts.list — the list Settings edits
#   (default)    GUARDED: the box shares this machine's network (localhost,
#                LAN, your model all work); the INTERNET only for hosts on
#                Settings → Egress allowlist (web, git, ssh, scp, rsync, pip…)
#   --host-access  the agent may use THIS machine's docker and terminal: reads
#                run at once, changes follow the chat's approval switch. The socket
#                is root-equivalent; only where you trust the agent fully. Off
#                again on the next start without it. Not with --isolated.
#   --isolated   strict: an internal docker network — no host, no LAN either
#                (AIFORGE_NETWORK=guarded|isolated does the same). There is no
#                unlimited mode: run.sh always limits the internet.
#   --skip-web   don't (re)build the web UI
#   --rebuild-web  build the web UI now even if it looks up to date
#   --test       probe the configured model endpoint, then exit
#   --admin      this box is THE memory admin (exactly one per fleet); it
#                merges every machine's knowledge and serves the result back
#   --spoke      give up the admin role (how you MOVE the admin)
#   --admin-url <url>   name the admin this box syncs with
#   --admin-page open the loopback-only sync page, claim nothing
#   --group <name>      preselect the sync group (headless boxes only)
#   --reset-config      wipe the saved agent config (backed up)
#   --install-model2vec also install semantic memory (the embed-static extra)
#   --with-graphify     print the command that adds the `graphify` CLI
#   --with-langfuse     bring up the self-hosted trace UI (needs Docker)
#   --stop-langfuse     stop it again (traces are ephemeral)
#   --migrate           force a re-converge of a prior install
#   --dedupe | --recompact-all | --migrate-okf | --purge-code
#   --repair-memory [--dry-run]   retire captures that are not facts (CLI
#                                 fragments, headings, raw chat turns) and
#                                 collapse duplicate/truncated claims. Runs
#                                 inside every compaction too — this is for
#                                 seeing (--dry-run) or forcing it now.
#                       memory maintenance, then exit
#   (--lite/--hybrid/--no-build are legacy no-ops)
#
# Settings live in `aiforge.env` — fixed, committed, identical everywhere and
# never written to by this script. Anything per-box goes in the real
# environment, which overrides the file:
#   AIFORGE_LM_BASE_URL    https://your-box:1234/v1
#   AIFORGE_CA_BUNDLE      /path/to/ca.pem     (keeps verification ON)
#                          or drop the file your PKI gave you — .pem/.crt/.cer/
#                          .cert/.der — into ~/.aiforge/security/ca/
#   AIFORGE_ROLE=admin     on exactly one machine in a fleet
#   AIFORGE_EXTRAS=structured,crawl,chunking,embed-static   optional extras
#   AIFORGE_SKIP_DEPS=1    trust the .venv as built (uv sync, a wheel install);
#                          only honoured when it already imports aiforge_core
#   UV_DEFAULT_INDEX       PyPI-type index (default: pyproject's Artifactory)
#   npm_config_registry    npm registry (default: AIFORGE_NPM_REGISTRY, Artifactory)
#
# ⚠️  The agent has FULL filesystem + shell access here (no sandbox).
#     Set AIFORGE_WORKSPACE_DIR=/path to clamp the chat file scope.
set -euo pipefail

# Export before spawning anything: the rate ceiling and the settings store are
# keyed on this path, and a supervisor with its own HOME otherwise puts the API
# and the runner on two different rate windows.
export AIFORGE_CONFIG_DIR="${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}"

cd "$(dirname "$0")"

# ── the fixed env file ────────────────────────────────────────────────────
# ONE file, committed, identical on every box. run.sh READS it and never writes
# to it: a script that edits its own configuration means two sources of truth
# and a machine whose behaviour depends on what a previous run happened to
# append. Per-box differences come from the real environment — a systemd unit,
# `docker -e`, a shell export — which is why the environment WINS over the file
# rather than the other way round (`set -a; . file` would clobber it).
ENV_FILE="aiforge.env"

_load_env_file() {                       # KEY=VALUE only; no eval, no override
  local f="$1" line key val
  [[ -r "$f" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"                 # a file edited on Windows (WSL)
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    key="${line%%=*}"; val="${line#*=}"
    key="${key#"${key%%[![:space:]]*}"}"; key="${key%"${key##*[![:space:]]}"}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    [[ -n "${!key+x}" ]] && continue      # already in the environment — it wins
    val="${val#"${val%%[![:space:]]*}"}"
    case "$val" in
      \"*\") val="${val#\"}"; val="${val%\"}" ;;
      \'*\') val="${val#\'}"; val="${val%\'}" ;;
    esac
    export "$key=$val"
  done < "$f"
}

if [[ -f "$ENV_FILE" ]]; then
  echo "==> loading env from $ENV_FILE (the environment overrides it)"
  _load_env_file "$ENV_FILE"
fi
# A leftover .env from before the fixed-file move is NOT read — silently
# honouring one would be exactly the per-box drift this replaced.
[[ -f .env ]] && echo "==> note: .env is ignored; settings come from $ENV_FILE" \
                      "and the environment. Delete it to stop this notice." >&2

# Storage is SQLite. Drop Postgres/Neo4j pointers a stale .env may still set,
# or everything run.sh spawns spams "Postgres unreachable". converge supplies
# its own PG url when it actually migrates.
if [[ "${AIFORGE_KEEP_PG:-0}" != "1" ]]; then
  unset AIFORGE_PG_URL AIFORGE_DSN AIFORGE_FORCE_PG \
        AIFORGE_NEO4J_URI NEO4J_URI AIFORGE_REQUIRE_DATA_BACKEND || true
  [[ "${AIFORGE_MEMORY_BACKEND:-}" == "neo4j" ]] && export AIFORGE_MEMORY_BACKEND=sqlite
fi

# ~/.aiforge/runtime.env is deliberately NOT sourced — that would execute any
# shell metacharacter in a value. The API parses it as plain KEY=VALUE.

export AIFORGE_LLM_SSL_VERIFY="${AIFORGE_LLM_SSL_VERIFY:-true}"
[[ -n "${AIFORGE_LLM_CA_BUNDLE:-}" ]] && export AIFORGE_LLM_CA_BUNDLE

# ── corporate CA, for the installs below ──────────────────────────────────
# net/ca.py publishes the bundle from a startup hook — i.e. after this script
# has finished installing everything — so without this the app trusted the
# operator's CA and pip/npm/git did not. Same resolution order as net/ca.py.
#
# SSL_CERT_FILE REPLACES the trust store, it does not add to it. Publishing a
# corporate-root-only file therefore fixes the internal hosts and breaks every
# public one: uv died with `invalid peer certificate: UnknownIssuer` fetching
# pypi.org, because the proxy does not re-sign pypi and the public roots were
# gone. So we publish root(s) PLUS the platform's own bundle, merged.
_system_ca_file() {
  local c
  for c in /etc/ssl/certs/ca-certificates.crt \
           /etc/pki/tls/certs/ca-bundle.crt \
           /etc/ssl/ca-bundle.pem \
           /etc/ssl/cert.pem; do
    [[ -r "$c" ]] && { printf '%s' "$c"; return 0; }
  done
  # macOS framework builds ship no readable bundle; certifi is a dependency.
  .venv/bin/python -c 'import certifi; print(certifi.where())' 2>/dev/null
}

# A corporate root arrives as whatever the PKI handed out: .crt from an
# internal CA page, .cer from a Windows export, .pem from openssl. Only
# custom-ca.pem used to be read, so a dropped .crt sat in the folder being
# ignored while every https call still failed. Take any of them, and when there
# are several (an estate issues a root AND intermediates) merge the chain.
_dropped_ca() {
  local dir out n=0 f
  dir="${AIFORGE_SECURITY_DIR:-${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}/security}/ca"
  [[ -d "$dir" ]] || return 0
  out="$dir/dropped-chain.pem"
  : > "$out.tmp" 2>/dev/null || return 0
  for f in "$dir"/*.pem "$dir"/*.crt "$dir"/*.cer "$dir"/*.cert "$dir"/*.der; do
    [[ -r "$f" ]] || continue
    # Skip what WE generate: run.sh's own system-merged bundle lives in this
    # folder, and folding it back in would re-add every public root as if the
    # operator had dropped it.
    case "$(basename "$f")" in
      dropped-chain.pem|bundle.pem|bundle-with-system.pem) continue ;;
    esac
    if grep -q -- "-----BEGIN CERTIFICATE-----" "$f" 2>/dev/null; then
      cat "$f" >> "$out.tmp"; printf '\n' >> "$out.tmp"; n=$((n+1))
    elif command -v openssl >/dev/null 2>&1 \
         && openssl x509 -inform DER -in "$f" -outform PEM >> "$out.tmp" 2>/dev/null; then
      # A DER .cer concatenated raw reads as an EMPTY bundle — same symptom as
      # installing nothing at all, which is the worst way to fail.
      printf '\n' >> "$out.tmp"; n=$((n+1))
    else
      echo "==> WARN: $(basename "$f") is not a certificate we can read — NOT trusted" >&2
    fi
  done
  if [[ $n -eq 0 ]]; then rm -f "$out.tmp"; return 0; fi
  mv "$out.tmp" "$out" && chmod 600 "$out" 2>/dev/null
  printf '%s' "$out"
}


_ca_bootstrap() {
  local ca="" v var sys merged
  for v in AIFORGE_CA_BUNDLE SSL_CERT_FILE REQUESTS_CA_BUNDLE; do
    [[ -n "${!v:-}" ]] && { ca="${!v}"; break; }
  done
  [[ -z "$ca" ]] && ca="$(_dropped_ca)"
  [[ -r "$ca" ]] || return 0
  export AIFORGE_CA_BUNDLE="$ca"

  # Merge, and rebuild whenever either input is newer than the result.
  sys="$(_system_ca_file)"
  merged="$(dirname "$ca")/bundle-with-system.pem"
  if [[ -r "$sys" ]]; then
    if [[ ! -s "$merged" || "$ca" -nt "$merged" || "$sys" -nt "$merged" ]]; then
      if cat "$sys" "$ca" > "$merged.tmp" 2>/dev/null && mv "$merged.tmp" "$merged"; then
        chmod 644 "$merged" 2>/dev/null || true
      else
        rm -f "$merged.tmp"; merged="$ca"
        echo "==> WARN: could not merge the CA with the system bundle — public" >&2
        echo "    hosts (PyPI, npm) may fail with UnknownIssuer" >&2
      fi
    fi
  else
    merged="$ca"
    echo "==> WARN: no system CA bundle found; trusting ONLY $ca. Public hosts" >&2
    echo "    such as PyPI will fail unless your proxy re-signs them too." >&2
  fi

  for var in GIT_SSL_CAINFO CURL_CA_BUNDLE SSL_CERT_FILE REQUESTS_CA_BUNDLE \
             NODE_EXTRA_CA_CERTS; do
    [[ -z "${!var:-}" ]] && export "$var=$merged"   # never overrule the operator
  done
  export NPM_CONFIG_CAFILE="${NPM_CONFIG_CAFILE:-$merged}"
  # NOT UV_NATIVE_TLS: measured on uv 0.11.26 — SSL_CERT_FILE is honoured with
  # or without it, and setting it only prints a deprecation warning.
  echo "==> CA: $ca (+ system roots → $merged)"
}
_ca_bootstrap
# A CA installed in the OS trust store — the usual corporate box — has to work
# without AIFORGE_CA_BUNDLE too: uv and Node carry their own root lists and
# ignore the OS store unless told (pip 24.2+ already uses it).
export UV_SYSTEM_CERTS="${UV_SYSTEM_CERTS:-true}"
export NODE_USE_SYSTEM_CA="${NODE_USE_SYSTEM_CA:-1}"

# Mirror proxy vars across cases — tools read one or the other — and keep
# loopback direct so the local model endpoint never goes through a proxy.
for _p in http_proxy https_proxy no_proxy; do
  _P="$(echo "$_p" | tr '[:lower:]' '[:upper:]')"
  if [[ -n "${!_p:-}" && -z "${!_P:-}" ]]; then export "$_P=${!_p}"
  elif [[ -n "${!_P:-}" && -z "${!_p:-}" ]]; then export "$_p=${!_P}"; fi
done
if [[ -n "${http_proxy:-}${https_proxy:-}" ]]; then
  export no_proxy="${no_proxy:-127.0.0.1,localhost,::1}"
  export NO_PROXY="${NO_PROXY:-$no_proxy}"
fi
unset _p _P

# A plain ssh is safe and the deploy case runs sudo remotely, which would
# otherwise prompt every time. Dangerous remote commands still gate.
export AIFORGE_ALLOW_SSH="${AIFORGE_ALLOW_SSH:-1}"

# Memory sync is hub-and-spoke: every machine compacts locally, ONE machine
# (the admin) runs the cross-machine merge. Unset AIFORGE_ADMIN_URL means this
# box is the admin, which is also what a standalone install is.
[[ -n "${AIFORGE_ADMIN_URL:-}" ]] && export AIFORGE_ADMIN_URL
[[ -n "${AIFORGE_ROLE:-}" ]] && export AIFORGE_ROLE
_ROLE_FROM_ENV="${AIFORGE_ROLE:-}"       # before any flag touches it

PORT=8799
HOST=127.0.0.1
DEV=0
ADMIN=0
ADMIN_PAGE=0
UNADMIN=0
ADMIN_URL_SET=""
GROUP_SET=""
SKIP_WEB=0
REBUILD_WEB=0

# The printed URL looks like a working address from anywhere, but the default
# bind is loopback: from a phone, another laptop, or a Windows browser pointed
# at a WSL box, the page simply never connects and nothing says why. Say which
# machine can reach it, and how to widen it — including the token the boot
# guard requires, so the obvious next try (--host 0.0.0.0) does not just get
# refused at startup.
_say_reachability() {
  case "$HOST" in
    127.0.0.1|localhost|::1)
      echo "  reachable: from THIS machine only (bound to $HOST)."
      echo "    from another machine, either tunnel:"
      echo "      ssh -L ${PORT}:127.0.0.1:${PORT} $(whoami)@$(hostname -s 2>/dev/null || echo this-host)"
      echo "    or bind wider — a non-loopback bind needs a token, or it refuses to boot:"
      echo "      AIFORGE_API_TOKEN=\$(openssl rand -hex 24) ./run.sh --host 0.0.0.0"
      ;;
    0.0.0.0|::|"")
      echo "  reachable: from any machine that can route to this host."
      ;;
    *)
      echo "  reachable: on $HOST (and this machine)."
      ;;
  esac
}

TEST=0
# There is no mode to choose. Run from a host and you get the sandbox; run
# INSIDE the box (docker/entrypoint.sh execs this script there) and you get the
# app itself. That is detected, not configured — a flag or an env var for it was
# only ever a way to get the answer wrong. AIFORGE_IN_SANDBOX forces the inner
# behaviour for a host service that deliberately IS the process (see
# scripts/runtime/nuc/aiforge-api.service).
# Three states on purpose. Detection alone is wrong for anything that runs the
# tests (or a build) INSIDE a container while meaning to exercise the host path:
# /.dockerenv is there, so every call would look like the inner one. An explicit
# 0 forces the host behaviour, 1 forces the inner, and unset detects.
_in_box() {
  case "${AIFORGE_IN_SANDBOX:-}" in
    1|true|yes|on)  return 0 ;;
    0|false|no|off) return 1 ;;
  esac
  [[ -f /.dockerenv || -f /run/.containerenv ]]
}
DOCKER_ACTION=up
NET=""                                   # guarded | isolated: flags or AIFORGE_NETWORK
_NET_FLAG=0
_from_note=0                             # isolated only because of the fallback note
# Host-only notes, outside everything mounted into the box (~/.aiforge is).
_HOST_CFG="${XDG_CONFIG_HOME:-$HOME/.config}/aiforge"
_NET_FALLBACK="$_HOST_CFG/network-fallback"   # set when guarded cannot be enforced here
_MOUNT_ARGS=()
HOST_ACCESS=0                            # --host-access: this start only
_ORIG_ARGS=("$@")
WITH_GRAPHIFY=0
WITH_LANGFUSE="${AIFORGE_LANGFUSE:-0}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --docker) : ;;                                   # legacy no-op: always the sandbox
    --stop) DOCKER_ACTION=stop ;;
    --logs) DOCKER_ACTION=logs ;;
    --shell) DOCKER_ACTION=shell ;;
    --repos) AIFORGE_REPOS_DIR="${2:-}"; shift ;;
    --host-access) HOST_ACCESS=1 ;;
    --mount) _MOUNT_ARGS+=("${2:-}"); shift ;;
    --guarded) NET=guarded; _NET_FLAG=1 ;;                     # the default: host network, internet via the allowlist
    --isolated) NET=isolated; _NET_FLAG=1 ;;                   # strict: no route out at all except the allowlist
    --open) echo "!! --open is gone: run.sh always limits the internet to Settings → Egress allowlist." >&2
            echo "!! Allow what the box needs there (or use --isolated for stricter)." >&2
            exit 1 ;;
    --lite|--hybrid|--no-build) : ;;                 # legacy no-ops
    --migrate) MIGRATE=1 ;;
    --dedupe) MAINT=dedupe ;;
    --recompact-all) MAINT=recompact ;;
    --migrate-okf) MAINT=migrateokf ;;
    --purge-code) MAINT=purge ;;
    --repair-memory) MAINT=repair ;;
    --dry-run) MAINT_DRY=1 ;;
    --install-model2vec|--install-semantic) SHOW_MODEL2VEC=1 ;;
    --dev) DEV=1 ;;
    --admin) ADMIN=1; ADMIN_PAGE=1 ;;
    --admin-url) ADMIN_URL_SET="${2:-}"; shift ;;
    --group) GROUP_SET="${2:-}"; shift ;;
    --admin-page) ADMIN_PAGE=1 ;;
    --spoke) UNADMIN=1 ;;
    --skip-web) SKIP_WEB=1 ;;
    --rebuild-web) REBUILD_WEB=1 ;;
    --test) TEST=1 ;;
    --with-graphify) WITH_GRAPHIFY=1 ;;
    --with-langfuse) WITH_LANGFUSE=1 ;;
    --stop-langfuse) STOP_LANGFUSE=1 ;;
    --reset-config) RESET_CONFIG=1 ;;
    --port) PORT="$2"; shift ;;
    --host) HOST="$2"; shift ;;
    # End-anchored, so new flags in the header are never dropped from --help.
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done

# ── what may be fetched ───────────────────────────────────────────────────
# There is no offline switch, because there is nothing left for one to protect.
# What was dangerous was run.sh fetching a SOURCE and executing it — astral.sh's
# uv installer piped into a shell, a Node tarball unpacked onto PATH, uv's
# managed CPython, a browser binary off a CDN. All four are gone: uv and Node
# are ordinary wheels (the `toolchain` extra), resolved from the same index,
# lockfile, private mirror and CA as every other dependency. So there is no
# code path a setting could re-enable, and a switch would only ever have
# stopped a box from installing its own declared dependencies — which on a
# fresh clone means it cannot run at all.
#
# The one thing still refused outright: playwright's browser build comes from a
# CDN, not a package index. crawl4ai falls back to a plain fetch without it; a
# box that wants rendering points PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH at a
# chromium its package manager installed.
export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD="${PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD:-1}"
_fatal() {                               # a missing requirement, with its fix
  echo "!! $1" >&2
  [[ -n "${2:-}" ]] && echo "!! $2" >&2
  exit 1
}

# uv must never install a second interpreter, offline or not.
export UV_PYTHON_DOWNLOADS="${UV_PYTHON_DOWNLOADS:-never}"

# ── memory role (--admin / --spoke / --admin-url / --group) ───────────────
# The role is PERSISTED, not just exported: the systemd unit starts run.sh with
# no flags, and a machine that stops being the admin retires the fleet's merged
# fold — so a restart would delete it. --spoke is the way back out.

if [[ $ADMIN -eq 1 && $UNADMIN -eq 1 ]]; then
  echo "error: --admin and --spoke are opposites; pass one." >&2
  exit 2
fi
if [[ $ADMIN -eq 1 && -n "${AIFORGE_ADMIN_URL:-}" ]]; then
  # Refused, not overridden: silently promoting a spoke gives the fleet two
  # admins, both stamping `derived: mesh`.
  echo "error: --admin, but AIFORGE_ADMIN_URL=$AIFORGE_ADMIN_URL says this box is a spoke." >&2
  echo "       A machine cannot be both. To just open the sync page: ./run.sh --admin-page" >&2
  echo "       To make THIS box the admin: remove AIFORGE_ADMIN_URL from ${ENV_FILE:-.env} first." >&2
  exit 2
fi

if [[ -n "$ADMIN_URL_SET" ]]; then
  if [[ $ADMIN -eq 1 || "${AIFORGE_ROLE:-}" == "admin" ]]; then
    echo "error: --admin-url, but this box holds the admin role. A machine" >&2
    echo "       cannot be both. Run ./run.sh --spoke here first." >&2
    exit 2
  fi
  export AIFORGE_ADMIN_URL="$ADMIN_URL_SET"
  echo "  memory: spoke of $ADMIN_URL_SET for THIS run."
  echo "          To keep it, put AIFORGE_ADMIN_URL=$ADMIN_URL_SET in the environment"
  echo "          (systemd unit / docker -e) or in $ENV_FILE."
fi

if [[ -n "$GROUP_SET" ]]; then
  # The name becomes a directory component on the admin, so refuse rather than
  # repair it into some other group's name.
  if [[ ! "$GROUP_SET" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "error: '$GROUP_SET' is not a usable group name — it takes [A-Za-z0-9_-]." >&2
    exit 2
  fi
  export AIFORGE_SYNC_GROUP="$GROUP_SET"
  echo "  memory: group $GROUP_SET for THIS run."
  echo "          To keep it, set AIFORGE_SYNC_GROUP=$GROUP_SET in the environment."
fi

if [[ $UNADMIN -eq 1 ]]; then
  unset AIFORGE_ROLE
  echo "  memory: NOT the admin for this run."
  echo "          Remove AIFORGE_ROLE=admin from the environment (and from"
  echo "          $ENV_FILE if it is there) or the next start claims it again."
fi

if [[ $ADMIN -eq 1 ]]; then
  # The flag claims the role for THIS process only. Nothing is written, so the
  # environment has to carry it — and a restart WITHOUT it is not neutral: a
  # machine that stops being the admin retires its own mesh fold
  # (okf/tiers._retire_own_mesh) and propagates that deletion to every spoke.
  # So say it loudly rather than let a reboot delete the fleet's memory.
  if [[ "${_ROLE_FROM_ENV:-}" != "admin" ]]; then
    echo "  memory: WARNING — --admin claims the role for THIS RUN ONLY." >&2
    echo "          AIFORGE_ROLE=admin is not in the environment, so a restart" >&2
    echo "          without --admin comes back as a NON-admin, which RETIRES" >&2
    echo "          this box's merged fold and tombstones it to every spoke." >&2
    echo "          Put AIFORGE_ROLE=admin in the unit/env that starts run.sh." >&2
  fi
  export AIFORGE_ROLE=admin
fi

if _in_box; then
  if [[ "${AIFORGE_ROLE:-}" == "admin" ]]; then
    echo "  memory: ADMIN — merges every machine's knowledge and serves the result back"
    if [[ -n "${AIFORGE_ADMIN_URL:-}" ]]; then
      # The persisted role wins over the url, so this box ignores an admin it
      # looks configured to follow — usually a half-finished handover.
      echo "  memory: WARNING — AIFORGE_ADMIN_URL=$AIFORGE_ADMIN_URL is IGNORED while"
      echo "          this box holds the admin role. Moving the admin? Run"
      echo "          ./run.sh --spoke here once, then --admin on the new box."
    fi
  elif [[ -n "${AIFORGE_ADMIN_URL:-}" ]]; then
    if [[ -n "${AIFORGE_SYNC_GROUP:-}" ]]; then
      echo "  memory: spoke of $AIFORGE_ADMIN_URL, group $AIFORGE_SYNC_GROUP (pinned)"
    else
      echo "  memory: spoke of $AIFORGE_ADMIN_URL (group discovered from the admin)"
    fi
  elif [[ "${AIFORGE_ROLE:-}" == "spoke" ]]; then
    echo "  memory: WARNING — AIFORGE_ROLE=spoke but no AIFORGE_ADMIN_URL: this box"
    echo "          neither syncs nor merges. Set the url, or drop the role."
  else
    echo "  memory: standalone — merges only its own knowledge"
  fi
fi

# ── --stop-langfuse ───────────────────────────────────────────────────────
if [[ "${STOP_LANGFUSE:-0}" == "1" ]]; then
  if docker compose version >/dev/null 2>&1; then DC=(docker compose)
  else DC=(docker-compose); fi
  docker info >/dev/null 2>&1 || DC=(sudo "${DC[@]}")
  # --remove-orphans: a renamed service leaves containers holding the network
  # open ("Resource is still in use").
  "${DC[@]}" -p aiforge-langfuse --env-file "${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}/langfuse.env" \
    -f scripts/compose/langfuse-compose.yml down --remove-orphans \
    && echo "==> langfuse stopped (ephemeral — traces do not persist)" \
    || echo "==> langfuse was not running (or docker unreachable)" >&2
  exit 0
fi

# ── --reset-config ────────────────────────────────────────────────────────
if [[ "${RESET_CONFIG:-0}" == "1" ]]; then
  _cfg_dir="${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}"
  _cfg_file="${AIFORGE_SECURITY_DIR:-$_cfg_dir/security}/agent_config.json"
  [[ -f "$_cfg_file" ]] || _cfg_file="$_cfg_dir/agent_config.json"   # pre-move installs
  if [[ -f "$_cfg_file" ]]; then
    mv -f "$_cfg_file" "$_cfg_file.bak.$(date +%s)" 2>/dev/null \
      && echo "==> agent config reset (backed up): $_cfg_file" \
      || { rm -f "$_cfg_file"; echo "==> agent config reset: $_cfg_file"; }
  else
    echo "==> no saved agent config to reset ($_cfg_file)"
  fi
fi

# AIForge listens on plain HTTP; the banner must say https when the operator
# fronts it with TLS, or they copy a URL that will not connect.
# The image is built on Docker's default build network: a build that asks for the
# host's network needs the "network.host" entitlement, which newer Docker
# (BuildKit / Bake) refuses without --allow=network.host. On a machine whose
# resolver is a local stub (systemd-resolved's 127.0.0.53) build containers
# cannot use it, so Docker falls back to public DNS, which some networks block:
# the build then fails on name resolution. Say how to fix that, once, instead
# of a bare "compose failed".
_build_dns_hint() {
  local log="$1" up=""
  grep -qiE "Temporary failure in name resolution|Could not resolve host|Name or service not known|getaddrinfo|no such host" "$log" 2>/dev/null || return 0
  if command -v resolvectl >/dev/null 2>&1; then
    up="$(resolvectl dns 2>/dev/null | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}' | head -1)"
  fi
  if [[ -z "$up" && -r /run/systemd/resolve/resolv.conf ]]; then
    up="$(awk '/^nameserver/ && $2 !~ /^127\./ {print $2; exit}' /run/systemd/resolve/resolv.conf)"
  fi
  echo ""
  echo "  The image build could not resolve host names. Docker's build containers"
  echo "  cannot use this machine's local DNS stub, and the public DNS Docker falls"
  echo "  back to looks blocked here. Fix it once, then run ./run.sh again:"
  echo "    1. put  {\"dns\": [\"${up:-<the DNS server of this network>}\"]}  in /etc/docker/daemon.json"
  echo "       (merge it with anything already in that file)"
  echo "    2. sudo systemctl restart docker"
  echo ""
}

_ui_scheme() {
  if   [[ -n "${AIFORGE_PUBLIC_SCHEME:-}" ]]; then printf '%s' "${AIFORGE_PUBLIC_SCHEME}"
  elif [[ -n "${AIFORGE_TLS:-}" ]]; then           printf 'https'
  else                                             printf 'http'
  fi
}

# ── the sandbox ───────────────────────────────────────────────────────────
# run.sh on the host only starts the box; the run.sh INSIDE it does the rest
# (install on first start, API, runner, memory sync) with the flags passed
# through. The box sees ~/.aiforge and nothing else of this machine.
if ! _in_box; then
  command -v docker >/dev/null 2>&1 \
    || _fatal "AIForge runs in a Docker sandbox, and Docker was not found." \
              "Install Docker, then run ./run.sh again."
  if docker compose version >/dev/null 2>&1; then DC=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then DC=(docker-compose)
  else _fatal "docker mode needs Docker Compose (the 'docker compose' plugin)."; fi
  docker info >/dev/null 2>&1 \
    || _fatal "cannot talk to the Docker daemon as $(id -un 2>/dev/null || id -u)." \
              "Add yourself to the docker group (sudo usermod -aG docker \$USER, then log in again)."
  DC_BASE=("${DC[@]}")                    # compose without our -f files (mode switch)

  # Config for --isolated: the proxy that IS the egress boundary, and the UI
  # proxy that publishes the port the box itself cannot. Written from the same
  # AIFORGE_EGRESS_ALLOW_HOSTS the app reads, so Settings and the network can
  # never disagree about what is allowed.
  # A folder mounted into the box that contains THIS checkout (or the host's
  # aiforge config) lets the agent edit run.sh, the compose files and the
  # isolation's own config — taking effect on the next start, on this host.
  _refuse_box_sees_checkout() {
    local here cfg m why="" _ms=()
    here="$(pwd -P)"; cfg="${XDG_CONFIG_HOME:-$HOME/.config}/aiforge"
    # Split on ':' only (paths may hold spaces); no globbing.
    IFS=: read -r -a _ms <<< "${AIFORGE_MOUNTS:-}"
    for m in "$AIFORGE_CONFIG_DIR" ${AIFORGE_REPOS_DIR:+"$AIFORGE_REPOS_DIR"} ${_ms[@]+"${_ms[@]}"}; do
      [[ -n "$m" && -d "$m" ]] || continue
      m="$(cd "$m" && pwd -P)"; m="${m%/}"
      if [[ -z "$m" ]]; then why="/ (the whole filesystem) is mounted into the box"; break; fi
      case "$here/" in "$m"/*) why="$m contains this checkout ($here)" ;; esac
      case "$m/" in "$here"/*) why="$m is inside this checkout ($here)" ;; esac
      case "$cfg/" in "$m"/*) why="$m contains $cfg (the host's aiforge settings)" ;; esac
      [[ -n "$why" ]] && break
    done
    [[ -z "$why" ]] && return 0
    [[ "${1:-}" == check ]] && { echo "$why"; return 1; }
    if [[ "${1:-}" == warn ]]; then
      echo "!! the box can edit this checkout: $why — it could change what runs on" \
           "this machine at the next start. Run AIForge from a checkout outside every" \
           "mounted folder." >&2
      return 0
    fi
    _fatal "--isolated: the box would see its own boundary: $why." \
           "Run AIForge from a checkout OUTSIDE every folder mounted into the box (~/.aiforge, --repos, --mount)."
  }

  # After `up`: the network really is what the isolation assumes — an
  # existing network of the same name from an older setup is reused by
  # compose and could keep a host address, IPv6 or another subnet.
  _verify_isolated() {
    local net problems="" i
    for i in $(seq 1 30); do
      net="$(docker inspect aiforge --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' 2>/dev/null | awk '{print $1}')"
      [[ -n "$net" ]] && break; sleep 1
    done
    [[ -n "$net" ]] || problems+=" the box has no network;"
    if [[ -n "$net" ]]; then
      [[ "$(docker network inspect "$net" --format '{{.Internal}}')" == true ]] || problems+=" $net is not internal;"
      [[ "$(docker network inspect "$net" --format '{{index .Options "com.docker.network.bridge.inhibit_ipv4"}}')" == true ]] \
        || problems+=" $net gives this machine an address (old network? docker network rm $net);"
      [[ "$(docker network inspect "$net" --format '{{.EnableIPv6}}')" == false ]] || problems+=" $net has IPv6;"
      [[ "$(docker network inspect "$net" --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}')" == "${AIFORGE_BOX_SUBNET:-10.251.250.0/24}" ]] \
        || problems+=" $net is not on ${AIFORGE_BOX_SUBNET:-10.251.250.0/24};"
    fi
    local up=0
    for i in $(seq 1 30); do
      [[ "$(docker exec aiforge sh -c 'echo box-up' 2>/dev/null)" == box-up ]] && { up=1; break; }
      sleep 2
    done
    if (( up )); then
      # Explicit answers, so a failed exec can never read as "fine".
      case "$(docker exec aiforge sh -c 'getent hosts example.com >/dev/null 2>&1 && echo DNS-LEAK || echo DNS-NONE' 2>/dev/null)" in
        DNS-NONE) ;;
        DNS-LEAK) problems+=" the box resolves internet names (DNS leaks out — update Docker);" ;;
        *) problems+=" could not check the box's DNS;" ;;
      esac
      case "$(docker exec aiforge sh -c 'if [ -s /proc/net/if_inet6 ]; then echo V6-YES; else echo V6-NO; fi' 2>/dev/null)" in
        V6-NO) ;;
        V6-YES) problems+=" the box has IPv6 addresses;" ;;
        *) problems+=" could not check the box's IPv6;" ;;
      esac
    else
      problems+=" the box is not running, so its isolation could not be checked (./run.sh --logs);"
    fi
    [[ -z "$problems" ]] && { echo "==> isolated network verified (no route, no host address, no IPv6, no outside DNS)"; return 0; }
    "${DC[@]}" down >/dev/null 2>&1 || true
    _fatal "--isolated: NOT isolated, stopped:$problems" \
           "Fix the above (an old network: ${DC[*]} down, then docker network rm it) and start again."
  }

  # The model URLs stored in Settings → Models (chat role first), one per line.
  _stored_models() {
    command -v python3 >/dev/null 2>&1 || return 0
    python3 - "$AIFORGE_CONFIG_DIR/security/agent_config.json" <<'PY' 2>/dev/null || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
order = ["chat", "_default"] + [k for k in d if k not in ("chat", "_default")]
seen = []
for k in order:
    r = d.get(k)
    u = r.get("base_url") if isinstance(r, dict) else None
    if u and u not in seen:
        seen.append(u)
print("\n".join(seen))
PY
  }

  # First start of an allowlist (guarded or isolated): what this install
  # already talks to — the package registries run.sh installs from, model hosts
  # not on this machine, the memory admin, integrations set by env. Once:
  # after that Settings owns the list.
  _seed_allowlist() {
    local _models="${1:-$(_stored_models)}"
    if [[ -z "${AIFORGE_EGRESS_ALLOW_HOSTS:-}" ]]; then
      local _r _h _seed=""
      local _idx="${UV_DEFAULT_INDEX:-$(sed -n '/^\[\[tool\.uv\.index\]\]/,/^\[/s/^url *= *"\(.*\)"/\1/p' pyproject.toml 2>/dev/null | head -1)}"
      while IFS= read -r _r; do
        _h="${_r#*://}"; _h="${_h%%/*}"; _h="${_h##*@}"
        if [[ "$_h" == \[* ]]; then _h="${_h%%]*}"; _h="${_h#[}"; else _h="${_h%%:*}"; fi
        case "$_h" in ""|127.*|localhost|0.0.0.0|::1|host.docker.internal) continue ;; esac
        [[ ",$_seed," != *",$_h,"* ]] && _seed="${_seed:+$_seed,}$_h"
      done <<EOF_SEED
${npm_config_registry:-${AIFORGE_NPM_REGISTRY:-}}
$_idx
$_models
${AIFORGE_ADMIN_URL:-}
${JIRA_BASE_URL:-${JIRA_URL:-}}
${CONFLUENCE_BASE_URL:-${CONFLUENCE_URL:-}}
${GITLAB_URL:-${GITLAB_BASE_URL:-}}
${AIFORGE_APT_MIRROR:-}
EOF_SEED
      export AIFORGE_EGRESS_ALLOW_HOSTS="$_seed"
    fi
  }

  # After `up` in guarded mode: the firewall keeper runs and the box really
  # cannot open a connection to the internet itself (only via the proxy).
  _verify_guarded() {
    local i ok=0 probe=""
    for i in $(seq 1 40); do
      [[ "$(docker inspect aiforge-egress-guard --format '{{.State.Health.Status}}' 2>/dev/null)" == healthy ]] && { ok=1; break; }
      sleep 1
    done
    (( ok )) || { _guard_fallback "the firewall keeper (aiforge-egress-guard) did not become healthy"; }
    # The box's own probe (docker/guard-probe.py): only an immediate refusal —
    # the guard's reject — counts as blocked; a timeout means the packet left.
    # The guard is healthy before the box exists and adds the box's rule on its
    # next loop (~2 s), so an early "open" is not final: retry until blocked.
    # A refusal must also be the GUARD's: its reject counters have to move (a
    # firewall further on may reset 1.1.1.1:443 too, which proves nothing).
    local st c0 c1
    for i in $(seq 1 "${AIFORGE_GUARD_PROBE_TRIES:-20}"); do
      c0="$(_guard_rejects)"
      probe="$(docker exec aiforge sh -c '"$(command -v python3 || command -v python3.12)" /opt/aiforge-src/docker/guard-probe.py' 2>/dev/null)" || probe=""
      if [[ "$probe" == NET-BLOCKED ]]; then
        c1="$(_guard_rejects)"
        (( ${c1:-0} > ${c0:-0} )) && break
        probe="NET-OPEN refused by something other than the guard"
      fi
      if [[ -z "$probe" ]]; then
        # The box restarts itself while it cannot confirm the block (entrypoint).
        st="$(docker inspect aiforge --format '{{.State.Status}}' 2>/dev/null)" || st=""
        [[ "$st" == exited || "$st" == restarting ]] && probe=EXITED
      fi
      sleep 2
    done
    probe="$(printf '%s' "$probe" | tr -cd 'A-Za-z0-9.:,_ -' | cut -c1-120)"   # box output: plain text only
    case "$probe" in
      NET-BLOCKED)
        rm -f "$_NET_FALLBACK"
        echo "==> guarded network verified (the internet only through the allowlist)" ;;
      NET-NOROUTE) echo "!! guarded network: this machine has no route to the internet right now —" \
                        "nothing to test; checked again at the next start." >&2 ;;
      NET-OPEN*) _guard_fallback "the box reached the internet directly (${probe#NET-OPEN })" ;;
      EXITED) _guard_fallback "the box could not confirm the firewall blocks it (it keeps restarting)" ;;
      *) echo "!! guarded network: could not probe the box (still starting?) — check: docker logs aiforge-egress-guard" >&2 ;;
    esac
  }

  _guard_rejects() {   # packets the guard has refused so far (IPv4 + IPv6)
    docker exec aiforge-egress-guard sh -c \
      'for t in iptables ip6tables; do $t -L AIFORGE_EGRESS -v -n -x 2>/dev/null; done | awk "/REJECT/{s+=\$1} END{print s+0}"' \
      2>/dev/null | tr -cd 0-9 || true
  }

  # Guarded mode cannot be enforced on this machine (some kernels / WSL /
  # Docker setups do not let the guard's rule catch the box). Never leave the
  # box unguarded: take the stack down and start the stricter isolated network
  # instead — remembered, so later runs here go straight to it. Asked for
  # explicitly (--guarded / AIFORGE_NETWORK=guarded): stop with the reason.
  _guard_fallback() {
    local diag="$_HOST_CFG/guard-check.log" iso_block="" a args=()
    if [[ ! -L "$_HOST_CFG" ]] && mkdir -p "$_HOST_CFG" 2>/dev/null; then
      rm -f "$diag.tmp"
      { echo "== $(date '+%F %T') $1"; uname -a; wslinfo --networking-mode 2>/dev/null || true
        docker info --format 'driver={{.CgroupDriver}} cgroup=v{{.CgroupVersion}} os={{.OperatingSystem}}'
        docker exec aiforge-egress-guard sh -c 'iptables -V; iptables -S OUTPUT | grep AIFORGE; iptables -L AIFORGE_EGRESS -v -n'
        docker logs aiforge-egress-guard --tail 30; docker logs aiforge --tail 30
      } >"$diag.tmp" 2>&1 || true
      mv -f "$diag.tmp" "$diag" 2>/dev/null || true
    fi
    "${DC[@]}" down >/dev/null 2>&1 || "${DC[@]}" stop >/dev/null 2>&1 || true
    if docker inspect aiforge >/dev/null 2>&1; then
      docker rm -f aiforge >/dev/null 2>&1 || true
      docker inspect aiforge >/dev/null 2>&1 && _fatal \
        "guarded network: $1 — and the box could NOT be stopped. Stop it now: docker rm -f aiforge"
    fi
    # Isolated would refuse here anyway (the box would see this checkout).
    iso_block="$(_refuse_box_sees_checkout check)" || true
    if [[ "$_NET_FLAG" == 1 || "${AIFORGE_NETWORK:-}" == guarded || -n "${COMPOSE_FILE:-}" || -n "$iso_block" ]]; then
      _fatal "guarded network: $1 — the box was stopped (details: $diag)." \
             "${iso_block:+The isolated network cannot start either: $iso_block. }${COMPOSE_FILE:+COMPOSE_FILE is set, which --isolated cannot use. }Without these, run.sh switches to --isolated by itself."
    fi
    if [[ ! -L "$_NET_FALLBACK" && ! -L "$_HOST_CFG" ]]; then
      printf '%s %s\n' "$(date '+%F %T')" "$1" > "$_NET_FALLBACK" 2>/dev/null || true
    fi
    echo "!! guarded network: $1 — this machine cannot keep the box off the internet that way." >&2
    echo "==> switching to the isolated network (stricter); later runs here use it too." \
         "Details: $diag. Retry guarded: ./run.sh --guarded" >&2
    for a in ${_ORIG_ARGS[@]+"${_ORIG_ARGS[@]}"}; do [[ "$a" == --guarded ]] || args+=("$a"); done
    # This re-run is isolated whatever happens to the note (it only drives later runs).
    export AIFORGE_NETWORK=isolated
    exec bash "$PWD/run.sh" ${args[@]+"${args[@]}"}
  }

  _write_isolated_conf() {
    # The proxy's shape is docker/tinyproxy.conf and its POLICY (which hosts)
    # belongs to the egress controller outside the box: seeded once from
    # AIFORGE_EGRESS_ALLOW_HOSTS, then changed in Settings. Nothing about the
    # boundary is written into ~/.aiforge any more — the box can write there.
    # (Not through a .sandbox the box replaced with a symlink to a host folder.)
    [[ -L "$AIFORGE_CONFIG_DIR/.sandbox" ]] || \
      rm -f "$AIFORGE_CONFIG_DIR/.sandbox/tinyproxy.conf" "$AIFORGE_CONFIG_DIR/.sandbox/allow.txt"
    # The model is reached through the `model` relay, never the proxy: the box
    # gets http://model:PORT/..., the relay gets your real endpoint. A loopback
    # endpoint is this machine's, which the relay reaches as host.docker.internal.
    # The model the box will really use: the one set in Settings → Models
    # (stored per role; the chat role first), else AIFORGE_LM_BASE_URL.
    local _models; _models="$(_stored_models)"
    local u="${_models%%$'\n'*}"; [[ -n "$u" ]] || u="${AIFORGE_LM_BASE_URL:-http://127.0.0.1:1234/v1}"
    local scheme rest hostport path host port
    scheme="${u%%://*}"; [[ "$scheme" == "$u" ]] && scheme=http
    scheme="$(printf '%s' "$scheme" | tr '[:upper:]' '[:lower:]')"
    rest="${u#*://}"; hostport="${rest%%/*}"; hostport="${hostport%%\?*}"
    hostport="${hostport%%#*}"; hostport="${hostport##*@}"
    if [[ "$rest" == */* ]]; then path="/${rest#*/}"; else path=""; fi
    if [[ "$hostport" == \[*\]* ]]; then                  # [v6] or [v6]:port
      host="${hostport%%]*}"; host="${host#[}"; port="${hostport##*]}"; port="${port#:}"
    elif [[ "$hostport" == *:* ]]; then
      host="${hostport%:*}"; port="${hostport##*:}"
    else
      host="$hostport"; port=""
    fi
    [[ -n "$port" ]] || { [[ "$scheme" == https ]] && port=443 || port=80; }
    case "$host" in
      127.*|localhost|0.0.0.0|::1|::)
        host=host.docker.internal
        echo "==> isolated network: the model at $u is on this machine — it must" \
             "also listen where docker can reach it (0.0.0.0 or the docker bridge)." >&2 ;;
    esac
    [[ "$host" == *:* ]] && host="[$host]"
    AIFORGE_MODEL_TLS=0; [[ "$scheme" == https ]] && AIFORGE_MODEL_TLS=1
    # The relay runs unprivileged: it listens on the same port number when
    # that is above 1023, else on 18080.
    local listen="$port"; (( port < 1024 )) && listen=18080
    export AIFORGE_MODEL_UPSTREAM="$host:$port" AIFORGE_MODEL_LISTEN="$listen" AIFORGE_MODEL_TLS
    export AIFORGE_BOX_LM_URL="http://model:$listen$path"
    # The names the UI is opened by (the allowlist route refuses others).
    if [[ -z "${AIFORGE_UI_HOSTS:-}" ]]; then
      AIFORGE_UI_HOSTS="localhost,127.0.0.1,::1"
      case "$HOST" in
        0.0.0.0|::|"[::]")
          # Reachable from the LAN: the names and addresses it is opened by.
          local _n
          for _n in "$(hostname 2>/dev/null)" "$(hostname -f 2>/dev/null)" \
                    $( (hostname -I 2>/dev/null || ipconfig getifaddr en0 2>/dev/null) ); do
            [[ -n "$_n" && ",$AIFORGE_UI_HOSTS," != *",$_n,"* ]] && AIFORGE_UI_HOSTS+=",$_n"
          done
          echo "==> isolated network: the allowlist can be edited from the UI opened as" \
               "$AIFORGE_UI_HOSTS (another name or a public URL: add it to AIFORGE_UI_HOSTS)" ;;
        127.0.0.1|localhost) ;;
        *) AIFORGE_UI_HOSTS+=",$HOST" ;;
      esac
      export AIFORGE_UI_HOSTS
    fi
    # First start: the box must be able to install itself, so the package
    # registries run.sh installs from seed the allowlist (once — after that
    # Settings owns it, and they can be removed there).
    _seed_allowlist "$_models"
    # Models on THIS machine on another port than the relay cannot be reached.
    local _m _mp
    while IFS= read -r _m; do
      [[ -n "$_m" && "$_m" != "$u" ]] || continue
      case "$_m" in
        *://127.*|*://localhost*|*://host.docker.internal*)
          _mp="${_m#*://}"; _mp="${_mp%%/*}"; _mp="${_mp##*:}"
          [[ "$_mp" == "$listen" ]] || echo "!! isolated network: model $_m is on this machine" \
            "on another port than $u — the sandbox reaches only that one." >&2 ;;
      esac
    done <<< "$_models"
    echo "==> isolated network (strict):" \
         "model via relay -> $host:$port; anything else only to hosts on the allowlist" \
         "(Settings → Egress allowlist; first start: ${AIFORGE_EGRESS_ALLOW_HOSTS:-none})"
  }

  # The box is built for YOU: files the agent writes into ~/.aiforge stay yours.
  export AIFORGE_UID AIFORGE_GID AIFORGE_USER AIFORGE_HOME
  AIFORGE_UID="$(id -u)"; AIFORGE_GID="$(id -g)"
  AIFORGE_USER="$(id -un 2>/dev/null || echo aiforge)"; AIFORGE_HOME="$HOME"
  mkdir -p "$AIFORGE_CONFIG_DIR/repos"
  # Your own projects folder: mounted at the same path, it becomes the box's
  # project root (docker/compose.repos.yml). Nothing else of the host is added.
  # Compose files: COMPOSE_FILE (a site override) or the default, plus ours.
  # Passing any -f makes compose ignore COMPOSE_FILE, so it is folded in here.
  # The network mode. GUARDED is the default: the box shares this machine's
  # network (localhost, LAN, a model on 127.0.0.1 all work), and only the
  # INTERNET is limited to the Settings allowlist. --isolated: no route out at
  # all except the allowlist (no host, no LAN). There is no unlimited mode.
  _running_mode=""
  if [[ "$(docker inspect aiforge --format '{{.HostConfig.NetworkMode}}' 2>/dev/null)" == host ]]; then
    if docker inspect aiforge-egress-guard >/dev/null 2>&1; then _running_mode=guarded
    else _running_mode=unguarded; fi     # an older open-network box: guarded from now on
  elif docker inspect aiforge >/dev/null 2>&1; then
    # Isolated = the isolated stack (its ui front door). Any other non-host box
    # is an older open start from a site file: treated as unguarded.
    if docker inspect aiforge-ui >/dev/null 2>&1; then _running_mode=isolated
    else _running_mode=unguarded; fi
  fi
  if [[ -z "$NET" ]]; then
    case "${AIFORGE_NETWORK:-}" in
      guarded|isolated) NET="$AIFORGE_NETWORK" ;;
      open)
        # Starting is refused; stop / logs / shell still work, so the box an
        # old unit started that way can still be stopped.
        [[ "$DOCKER_ACTION" != up ]] || _fatal \
          "AIFORGE_NETWORK=open is gone: run.sh always limits the internet to Settings → Egress allowlist." \
          "Remove it from the environment / aiforge.env / the systemd unit."
        if [[ "$_running_mode" == isolated ]]; then NET=isolated; else NET=guarded; fi ;;
      *)
        [[ -z "${AIFORGE_NETWORK:-}" ]] || echo "!! AIFORGE_NETWORK=$AIFORGE_NETWORK is not" \
          "'guarded' or 'isolated' — using the default (guarded)." >&2
        if [[ "$DOCKER_ACTION" != up || $TEST -eq 1 || -n "${MAINT:-}" ]] \
           && [[ "$_running_mode" == isolated ]]; then
          NET=isolated                    # stop / logs / shell / one-offs: the box that runs
        elif [[ "$DOCKER_ACTION" != up || $TEST -eq 1 || -n "${MAINT:-}" ]] \
           && [[ "$_running_mode" == guarded ]]; then
          NET=guarded                     # the guarded box that runs (even with a note)
        elif [[ -f "$_NET_FALLBACK" && ! -L "$_HOST_CFG" && -z "${COMPOSE_FILE:-}" ]]; then
          NET=isolated; _from_note=1      # guarded could not be enforced here (remembered)
          [[ "$DOCKER_ACTION" != up ]] || echo "==> isolated network: guarded mode could not be" \
            "enforced on this machine ($(cut -c1-160 "$_NET_FALLBACK")). Retry: ./run.sh --guarded" >&2
        else
          NET=guarded
        fi ;;
    esac
  fi
  _net_asked=0
  [[ "$_NET_FLAG" == 1 || "${AIFORGE_NETWORK:-}" == isolated ]] && _net_asked=1
  ISOLATED=0; GUARDED=0
  [[ "$NET" == isolated ]] && ISOLATED=1
  [[ "$NET" == guarded ]] && GUARDED=1
  export AIFORGE_SRC="$PWD"     # the guard overlay's build contexts (a site file elsewhere)
  # The container's clock follows the HOST's timezone: without it the box ran
  # on UTC and every local-hour schedule (the 18:00 evening memory compaction)
  # fired hours late. An explicit TZ wins.
  if [[ -z "${TZ:-}" ]]; then
    TZ="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
    [[ -z "$TZ" && -r /etc/timezone ]] && TZ="$(head -1 /etc/timezone)"
    if [[ -z "$TZ" && -L /etc/localtime ]]; then        # macOS and most Linux
      TZ="$(readlink /etc/localtime | sed -n 's#.*/zoneinfo/##p')"
    fi
  fi
  [[ -n "${TZ:-}" ]] && export TZ
  _cfiles=()
  if [[ "${ISOLATED:-0}" == 1 ]]; then _cfiles=(docker-compose.isolated.yml)
  elif [[ -n "${COMPOSE_FILE:-}" ]]; then
    # A site compose file is the base; the guard still goes on top of it.
    IFS=':' read -ra _cfiles <<< "$COMPOSE_FILE"; _cfiles+=("$PWD/docker-compose.guard.yml")
  else _cfiles=(docker-compose.yml docker-compose.guard.yml); fi
  if [[ "${GUARDED:-0}" == 1 ]]; then
    if [[ "$DOCKER_ACTION" == up ]]; then _seed_allowlist
    else _seed_allowlist >/dev/null 2>&1; fi
    echo "==> guarded network (the default): this machine and the LAN are free; the" \
         "internet only for hosts on Settings → Egress allowlist (first start:" \
         "${AIFORGE_EGRESS_ALLOW_HOSTS:-none}). --isolated: stricter (no host / LAN)." \
         | { [[ "$DOCKER_ACTION" == up ]] && cat || cat >/dev/null; }
  fi
  # --isolated REPLACES the base rather than overlaying one: compose cannot take
  # `network_mode: host` back off (declaring `networks:` beside it is an error),
  # so the isolated shape has to be the base file itself.
  if [[ "${ISOLATED:-0}" == 1 ]]; then
    # Asked for: refused. Inferred from the running isolated box (stop, logs,
    # a one-off): its own files are used and COMPOSE_FILE is left out.
    [[ -z "${COMPOSE_FILE:-}" || "$_net_asked" == 0 ]] || _fatal \
      "--isolated cannot be combined with COMPOSE_FILE: both are base files."
    if [[ "$DOCKER_ACTION" == up ]]; then _write_isolated_conf
    else _write_isolated_conf >/dev/null 2>&1; fi    # stop/logs/shell: no setup chatter
    export AIFORGE_HOST="$HOST" AIFORGE_PORT="$PORT"
  fi
  _extra=0
  if [[ -n "${AIFORGE_REPOS_DIR:-}" ]]; then
    [[ -d "$AIFORGE_REPOS_DIR" ]] || _fatal "--repos: '$AIFORGE_REPOS_DIR' is not a folder."
    AIFORGE_REPOS_DIR="$(cd "$AIFORGE_REPOS_DIR" && pwd -P)"
    export AIFORGE_REPOS_DIR
    _cfiles+=(docker/compose.repos.yml); _extra=1
  fi
  # Host access: the docker socket and the helper's token go into the box. Only
  # for a real start; the helper itself starts once the box is up.
  export AIFORGE_HOST_BRIDGE_PORT="${AIFORGE_HOST_BRIDGE_PORT:-18797}"
  export AIFORGE_HOST_TOKEN_FILE="$_HOST_CFG/host-bridge.token"
  if [[ "$HOST_ACCESS" == 1 && "$DOCKER_ACTION" == up && $TEST -eq 0 && -z "${MAINT:-}" ]]; then
    [[ "${ISOLATED:-0}" == 0 ]] || _fatal \
      "--host-access cannot be combined with the isolated network: it opens the machine that network closes off." \
      "Drop one of them (to retry the default network: ./run.sh --guarded --host-access)."
    command -v python3 >/dev/null 2>&1 || _fatal "--host-access needs python3 on this machine (its helper is a python script)."
    [[ -S /var/run/docker.sock ]] || _fatal "--host-access: /var/run/docker.sock is not there on this machine."
    mkdir -p "$_HOST_CFG"
    # Written in place: the running box has this very file mounted.
    ( umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$AIFORGE_HOST_TOKEN_FILE" )
    chmod 600 "$AIFORGE_HOST_TOKEN_FILE"
    _cfiles+=(docker/compose.host.yml); _extra=1
    echo "!! host access is ON: the agent can use this machine's docker and terminal. The docker" \
         "socket is root-equivalent, and approvals prevent mistakes, not a determined attack." >&2
  fi
  # Extra folders. The LIST is ~/.aiforge/mounts.list (Settings and the chat's
  # mount_folder add to it) — but ~/.aiforge is inside the box, so the box could
  # write its own host access into it. A folder is mounted only once THIS host
  # approved it: `--mount DIR` here, or a "y" at the prompt below. Approvals are
  # kept outside everything the box can see.
  _mounts_file="$AIFORGE_CONFIG_DIR/mounts.list"
  _approved="${XDG_CONFIG_HOME:-$HOME/.config}/aiforge/approved-mounts"
  mkdir -p "$(dirname "$_approved")" && touch "$_approved" && chmod 600 "$_approved"
  _norm_mount() {            # absolute, no trailing slash, as typed (no -P)
    local m="${1/#\~/$HOME}"
    [[ "$m" == /* ]] || m="$PWD/$m"
    while [[ "$m" == */ && "$m" != / ]]; do m="${m%/}"; done
    printf '%s' "$m"
  }
  _mount_refused() {         # a reason, or nothing when the path may be mounted
    case "$1" in *[:\#\"\\\$]*) echo "needs a path without : # \" \\ or \$"; return ;; esac
    [[ "$1" == /* ]] || { echo "needs an absolute path"; return; }
    [[ "$1" == / ]] && { echo "is the whole filesystem — too broad"; return; }
    [[ "$HOME/" == "$1/"* ]] && { echo "is your home folder (or above it) — too broad"; return; }
    [[ -d "$1" ]] || echo "is not a folder on this machine"
  }
  for _m in ${_MOUNT_ARGS[@]+"${_MOUNT_ARGS[@]}"}; do
    [[ -n "$_m" ]] || continue
    _m="$(_norm_mount "$_m")"
    grep -qxF "$_m" "$_mounts_file" 2>/dev/null || printf '%s\n' "$_m" >> "$_mounts_file"
    grep -qxF "$_m" "$_approved" || printf '%s\n' "$_m" >> "$_approved"
  done
  # ~/.aiforge is always mounted, at $HOME/.aiforge inside the box.
  _mounted=("$AIFORGE_HOME/.aiforge")
  [[ -n "${AIFORGE_REPOS_DIR:-}" ]] && _mounted+=("$AIFORGE_REPOS_DIR")
  # The overlay compose reads is written OUTSIDE everything the box can see:
  # in ~/.aiforge the box could swap it between this write and `up` (a
  # privileged container, the host's / mounted) or plant the .tmp as a
  # symlink to a host file this script would then overwrite.
  _mount_yml="$(dirname "$_approved")/mounts.compose.yml"
  [[ -L "$AIFORGE_CONFIG_DIR/.sandbox" ]] || \
    rm -f "$AIFORGE_CONFIG_DIR/.sandbox/mounts.compose.yml" "$AIFORGE_CONFIG_DIR/.sandbox/mounts.compose.yml.tmp"
  rm -f "$_mount_yml.tmp"
  printf 'services:\n  aiforge:\n    volumes:\n' > "$_mount_yml.tmp"
  _n=0
  while IFS= read -r _m || [[ -n "$_m" ]]; do
    [[ "$_m" =~ ^[[:space:]]*(#|$) ]] && continue
    _m="$(_norm_mount "$(printf '%s' "$_m" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')")"
    _why="$(_mount_refused "$_m")"
    if [[ -n "$_why" ]]; then echo "!! mount skipped: '$_m' $_why" >&2; continue; fi
    case "$_m/" in "$AIFORGE_CONFIG_DIR"/*|"${AIFORGE_REPOS_DIR:-/nonexistent}"/*) continue ;; esac
    if ! grep -qxF "$_m" "$_approved"; then
      if [[ -t 0 ]]; then
        read -r -p "==> mount '$_m' into the sandbox (the agent gets full access to it)? [y/N] " _ans
        [[ "$_ans" == [yY]* ]] || { echo "   not mounted (still listed in Settings)"; continue; }
        printf '%s\n' "$_m" >> "$_approved"
      else
        echo "!! mount waiting for approval: '$_m' — run ./run.sh in a terminal to approve it" >&2
        continue
      fi
    fi
    printf '      - "%s:%s"\n' "$_m" "$_m" >> "$_mount_yml.tmp"
    _mounted+=("$_m"); _n=$((_n + 1))
  done < <(cat "$_mounts_file" 2>/dev/null)
  if (( _n > 0 )); then
    mv "$_mount_yml.tmp" "$_mount_yml"; _cfiles+=("$_mount_yml"); _extra=1
  else
    rm -f "$_mount_yml.tmp" "$_mount_yml"
  fi
  # What the box actually has mounted — Settings shows it (and what is waiting
  # for a restart).
  export AIFORGE_MOUNTS
  AIFORGE_MOUNTS="$(IFS=:; echo "${_mounted[*]}")"
  # -f is needed whenever the file set is not compose's own default: extra
  # overlays, a site COMPOSE_FILE, or --isolated. Omitting it under --isolated
  # silently ran docker-compose.yml instead — `network_mode: host`, no proxy,
  # no internal network: the box looked isolated and was not.
  if (( _extra )) || [[ -n "${COMPOSE_FILE:-}" ]] || [[ "${ISOLATED:-0}" == 1 || "${GUARDED:-0}" == 1 ]]; then
    for _f in "${_cfiles[@]}"; do DC+=(-f "$_f"); done
  fi

  _pass=()                              # everything but the docker-only flags
  _skip=0
  for _a in ${_ORIG_ARGS[@]+"${_ORIG_ARGS[@]}"}; do
    if (( _skip )); then _skip=0; continue; fi
    case "$_a" in
      --docker|--stop|--logs|--shell|--host-access) ;;
      --repos|--mount) _skip=1 ;;
      *) _pass+=("$_a") ;;
    esac
  done
  export AIFORGE_RUN_ARGS="${_pass[*]:-}"
  # Compose only sees env vars that exist at `up` time. Bind host must be
  # exported so the sandbox boot guard observes the same address `--host` set.
  export AIFORGE_BIND_HOST="$HOST"

  # Host half of keep-awake (scripts/awake-bridge.sh): the box cannot hold
  # this machine's power assertion itself, so a run in flight writes a
  # heartbeat file into the mounted config dir and this holds it for the box.
  # Its pid and log are kept host-side (~/.aiforge is the box's to write).
  _AWAKE_PID="$_HOST_CFG/awake-bridge.pid"; _AWAKE_LOG="$_HOST_CFG/awake-bridge.log"
  _stop_awake_bridge() {
    local _f _p
    # The pid file, and the one an older run.sh kept in ~/.aiforge/run.
    for _f in "$_AWAKE_PID" "$AIFORGE_CONFIG_DIR/run/awake-bridge.pid"; do
      [[ -f "$_f" && ! -L "$_f" ]] || continue
      _p="$(cat "$_f" 2>/dev/null)" || _p=""
      # Only our bridge: a pid file it left behind when it exited on its own
      # may name an unrelated process by now.
      if [[ "$_p" =~ ^[0-9]+$ ]] && ps -ww -p "$_p" -o command= 2>/dev/null | grep -q awake-bridge; then
        kill "$_p" 2>/dev/null || true
      fi
      rm -f "$_f"
    done
  }
  _start_awake_bridge() {
    [[ "${AIFORGE_KEEP_AWAKE:-1}" =~ ^(0|false|no)$ ]] && return 0
    _stop_awake_bridge
    mkdir -p "$AIFORGE_CONFIG_DIR/run" "$_HOST_CFG"
    nohup "$PWD/scripts/awake-bridge.sh" "$AIFORGE_CONFIG_DIR/run/keep-awake" aiforge \
      >>"$_AWAKE_LOG" 2>&1 </dev/null &
    echo $! >"$_AWAKE_PID"
  }

  # Host half of --host-access (scripts/host-bridge.py), same bookkeeping.
  _HOST_PID="$_HOST_CFG/host-bridge.pid"; _HOST_LOG="$_HOST_CFG/host-commands.log"
  _stop_host_bridge() {
    local _p i
    [[ -f "$_HOST_PID" && ! -L "$_HOST_PID" ]] || return 0
    _p="$(cat "$_HOST_PID" 2>/dev/null)" || _p=""
    if [[ "$_p" =~ ^[0-9]+$ ]] && ps -ww -p "$_p" -o command= 2>/dev/null | grep -q host-bridge; then
      kill "$_p" 2>/dev/null || true
      for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$_p" 2>/dev/null || break; sleep 0.2; done
    fi
    rm -f "$_HOST_PID"
  }
  _start_host_bridge() {
    local out="$_HOST_CFG/host-bridge.log" i
    nohup python3 "$PWD/scripts/host-bridge.py" "$AIFORGE_HOST_TOKEN_FILE" "$_HOST_LOG" \
      "$AIFORGE_HOST_BRIDGE_PORT" >"$out" 2>&1 </dev/null &
    echo $! >"$_HOST_PID"
    for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
      grep -q 'listening on' "$out" 2>/dev/null && return 0
      kill -0 "$(cat "$_HOST_PID")" 2>/dev/null || break
      sleep 0.2
    done
    rm -f "$_HOST_PID"
    echo "!! host access: the terminal helper did not start ($(tail -1 "$out" 2>/dev/null))." \
         "Port $AIFORGE_HOST_BRIDGE_PORT taken? Set AIFORGE_HOST_BRIDGE_PORT. Host docker still works." >&2
  }

  case "$DOCKER_ACTION" in
    # stop, not down: the container keeps what the agent installed in it
    # (apt, npm -g …) until the image is rebuilt.
    stop)  _stop_awake_bridge; _stop_host_bridge; exec "${DC[@]}" stop ;;
    logs)  exec "${DC[@]}" logs -f aiforge ;;
    # By name, not uid:gid: docker then adds the user's groups (the host's
    # docker group). You type here yourself, so a host change is approved.
    shell) exec docker exec -it -u "$AIFORGE_USER" -e AIFORGE_HOST_APPROVED=1 \
             -w "${AIFORGE_REPOS_DIR:-$AIFORGE_HOME/.aiforge/repos}" aiforge bash ;;
  esac
  if [[ $TEST -eq 1 || -n "${MAINT:-}" ]]; then
    # a one-off inside a throwaway box sharing the same state, then exit —
    # in the sandbox WITH its way out (proxy, model relay, ssh exit)
    if [[ "${GUARDED:-0}" == 1 ]]; then
      # Not dependencies of the box (only the guard is): start them so the
      # one-off has its allowlist proxy and ssh exit. The policy volume's owner
      # is fixed first, as on a normal start.
      "${DC[@]}" run --rm --no-deps --user 0 --cap-add CHOWN --entrypoint chown egress-ctl -R 65534:65534 /policy \
        >/dev/null 2>&1 || true
      "${DC[@]}" up -d --build egress-guard egress egress-ctl ssh-egress >/dev/null \
        || _fatal "could not start the egress services for the one-off run."
    fi
    exec "${DC[@]}" run --rm aiforge
  fi
  if [[ "${ISOLATED:-0}" == 1 ]]; then
    if [[ "$_from_note" == 1 ]] && ! _why="$(_refuse_box_sees_checkout check)"; then
      # Isolated only because of the note, and it cannot start here (the box
      # would see this checkout): try guarded instead — it is verified again
      # and stops with the reason if it still cannot hold.
      echo "==> the isolated network cannot start here ($_why) — trying the guarded network" >&2
      exec bash "$PWD/run.sh" --guarded ${_ORIG_ARGS[@]+"${_ORIG_ARGS[@]}"}
    fi
    _refuse_box_sees_checkout
  else
    _refuse_box_sees_checkout warn
  fi
  # Switching mode: the box that runs now was started from other compose
  # files — take that stack down first (its proxy/ui/guard would keep a port
  # or linger). Volumes and ~/.aiforge are kept.
  if [[ -n "$_running_mode" && "$_running_mode" != "$NET" ]]; then
    if [[ "$_running_mode" == unguarded ]]; then
      echo "==> the running box has no network limits (an older start): recreating it guarded"
    else
      echo "==> switching the network from $_running_mode to $NET: stopping the $_running_mode stack"
    fi
    case "$_running_mode" in
      isolated) "${DC_BASE[@]}" -f docker-compose.isolated.yml down >/dev/null 2>&1 || true ;;
      guarded)  "${DC_BASE[@]}" -f docker-compose.yml -f docker-compose.guard.yml down >/dev/null 2>&1 || true ;;
      # Removed outright: its compose project may differ (a site file), and a
      # leftover would keep the name "aiforge" — and its open internet.
      unguarded) docker rm -f aiforge >/dev/null 2>&1 || true ;;
    esac
  fi
  _stop_host_bridge                     # an earlier start's; started again below
  echo "==> docker mode: building the sandbox image (first time: a few minutes)…"
  if [[ "${ISOLATED:-0}" == 1 || "${GUARDED:-0}" == 1 ]]; then
    # The allowlist's volume belongs to the controller's unprivileged user
    # (an older version wrote it as root, and the controller would then
    # crash-loop on its first save). Idempotent.
    "${DC[@]}" run --rm --no-deps --user 0 --cap-add CHOWN --entrypoint chown egress-ctl -R 65534:65534 /policy \
      >/dev/null 2>&1 || true
  fi
  _build_log="$(mktemp "${TMPDIR:-/tmp}/aiforge-build.XXXXXX")"
  # tee keeps the output on screen; pipefail keeps compose's exit status
  if ! ( set -o pipefail; "${DC[@]}" up -d --build 2>&1 | tee "$_build_log" ); then
    _build_dns_hint "$_build_log"
    # Guarded: the box waits for a healthy guard; a guard that never gets there
    # (no cgroup matching on this kernel) fails `up` — that is the fallback case.
    if [[ "${GUARDED:-0}" == 1 && \
          "$(docker inspect aiforge-egress-guard --format '{{.State.Health.Status}}' 2>/dev/null)" == unhealthy ]]; then
      _guard_fallback "the firewall keeper (aiforge-egress-guard) never became healthy"
    fi
    rm -f "$_build_log"
    _fatal "docker compose up failed (see the output above)."
  fi
  rm -f "$_build_log"
  [[ "${ISOLATED:-0}" == 1 ]] && _verify_isolated
  [[ "${GUARDED:-0}" == 1 ]] && _verify_guarded
  _start_awake_bridge
  [[ "$HOST_ACCESS" != 1 ]] || _start_host_bridge
  echo ""
  echo "  AIForge sandbox → $(_ui_scheme)://${HOST}:${PORT}/ui/"
  echo "  sees from this machine: ${AIFORGE_MOUNTS//:/, }"
  echo "  projects: ${AIFORGE_REPOS_DIR:-$AIFORGE_CONFIG_DIR/repos}   (full rights inside the box)"
  [[ "$HOST_ACCESS" != 1 ]] || echo "  host access: ON (docker + terminal) — commands logged in $_HOST_LOG"
  echo "  first start installs its dependencies — follow it: ./run.sh --logs"
  echo "  stop: ./run.sh --stop   ·   shell inside: ./run.sh --shell"
  # The other two ways in talk to this same box.
  if command -v aiforge >/dev/null 2>&1 && aiforge --version 2>/dev/null | grep -q '^aiforge '; then
    echo "  terminal: aiforge   ·   VS Code: packages/aiforge_vscode (make vscode)"
  else
    echo "  terminal: pip install -e packages/aiforge_cli, then aiforge   ·   VS Code: make vscode"
  fi
  exit 0
fi

# ── local access bootstrap ────────────────────────────────────────────────
# Journald/docker access, once, through a sudo that will NOT prompt. Never
# blocks startup. Opt out: AIFORGE_FIX_PERMS=0.
_ensure_access() {
  [[ "${AIFORGE_FIX_PERMS:-1}" == "0" ]] && return 0
  command -v usermod >/dev/null 2>&1 || return 0
  # No passwd entry (`docker run --user 1000`) makes `id -un` fail, and under
  # set -e that ended run.sh right here with no message at all.
  local u; u="$(id -un 2>/dev/null)" || return 0
  [[ "$u" == "root" ]] && return 0
  local SUDO=""
  if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then SUDO="sudo -n"
  else return 0; fi
  local want=(adm systemd-journal)
  [[ -S /var/run/docker.sock ]] && ! docker info >/dev/null 2>&1 && want+=(docker)
  local added=() g
  for g in "${want[@]}"; do
    getent group "$g" >/dev/null 2>&1 || continue
    id -nG "$u" 2>/dev/null | tr ' ' '\n' | grep -qx "$g" && continue
    $SUDO usermod -aG "$g" "$u" 2>/dev/null && added+=("$g")
  done
  command -v loginctl >/dev/null 2>&1 && $SUDO loginctl enable-linger "$u" >/dev/null 2>&1 || true
  (( ${#added[@]} )) && echo "==> access: added '$u' to ${added[*]} — log out/in for it to take effect" >&2
  return 0
}
_ensure_access

# ── prerequisites ─────────────────────────────────────────────────────────
# What only the OS can provide (python, tmux) is never installed here: run.sh
# prints the command for THIS machine instead. An operator told "deps install
# failed" has to go and find out what to type; one told what to type does not.
_os_kind() {
  case "$(uname -s 2>/dev/null)" in
    Darwin)                  echo "macos" ;;
    FreeBSD|OpenBSD|NetBSD)  echo "bsd" ;;
    MINGW*|MSYS*|CYGWIN*)    echo "windows" ;;
    Linux)
      if grep -qiE "microsoft|wsl" /proc/version 2>/dev/null; then echo "wsl"
      else echo "linux"; fi ;;
    *)                       echo "unknown" ;;
  esac
}
_OS="$(_os_kind)"

# The command that installs $1 on this box. Empty when there is no manager we
# can name, so the caller can fall back to a URL.
_install_hint() {                        # $1 = python | node | tmux
  local what="$1"
  case "$_OS" in
    macos)
      case "$what" in
        python) echo "python.org installer (https://www.python.org/downloads/macos/)" ;;
        node)   echo "brew install node" ;;
        tmux)   echo "brew install tmux" ;;
      esac ;;
    windows)
      # Git Bash / MSYS2. winget is the one manager a stock Windows has.
      case "$what" in
        python) echo "winget install Python.Python.3.12    (or use WSL)" ;;
        node)   echo "winget install OpenJS.NodeJS.LTS" ;;
        tmux)   echo "not available natively — use WSL, or MSYS2: pacman -S tmux" ;;
      esac ;;
    linux|wsl|bsd|unknown)
      if command -v apt-get >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo apt install -y python3.12 python3.12-venv" ;;
          node)   echo "sudo apt install -y nodejs npm" ;;
          tmux)   echo "sudo apt install -y tmux" ;;
        esac
      elif command -v dnf >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo dnf install -y python3.12" ;;
          node)   echo "sudo dnf install -y nodejs npm" ;;
          tmux)   echo "sudo dnf install -y tmux" ;;
        esac
      elif command -v pacman >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo pacman -S --needed python" ;;
          node)   echo "sudo pacman -S --needed nodejs npm" ;;
          tmux)   echo "sudo pacman -S --needed tmux" ;;
        esac
      elif command -v apk >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo apk add python3" ;;
          node)   echo "sudo apk add nodejs npm" ;;
          tmux)   echo "sudo apk add tmux" ;;
        esac
      elif command -v zypper >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo zypper install -y python312" ;;
          node)   echo "sudo zypper install -y nodejs npm" ;;
          tmux)   echo "sudo zypper install -y tmux" ;;
        esac
      elif command -v pkg >/dev/null 2>&1; then
        case "$what" in
          python) echo "sudo pkg install -y python312" ;;
          node)   echo "sudo pkg install -y node npm" ;;
          tmux)   echo "sudo pkg install -y tmux" ;;
        esac
      fi ;;
  esac
}

# Collected so the operator sees EVERY missing thing at once, rather than
# fixing one, re-running, and being told about the next.
_MISSING=()
_need() {                                # $1 = label, $2 = tool key
  local hint; hint="$(_install_hint "$2")"
  _MISSING+=("$(printf '  %-14s %s' "$1" "${hint:-install it from your package manager}")")
}

_report_missing() {
  (( ${#_MISSING[@]} )) || return 0
  echo "" >&2
  echo "!! Missing prerequisites on this $_OS box. run.sh installs nothing —" >&2
  echo "!! run these, then ./run.sh again:" >&2
  echo "" >&2
  printf '%s\n' "${_MISSING[@]}" >&2
  echo "" >&2
  exit 1
}

_ensure_tmux() {
  [[ "${AIFORGE_INSTALL_TMUX:-1}" == "0" ]] && return 0
  command -v tmux >/dev/null 2>&1 && return 0
  # Not fatal: without it the Doer's bash tool runs stateless (no cd/export
  # persistence between calls), which degrades the agent but boots fine.
  echo "==> tmux not found — the Doer's bash tool will run STATELESS." >&2
  echo "    $(_install_hint tmux)" >&2
}
_ensure_tmux

# ── node (a python dependency) ────────────────────────────────────────────
_NODE_MIN_MAJOR=18                       # vite 5 refuses to run below this

_node_ok() {
  command -v npm >/dev/null 2>&1 || return 1
  command -v node >/dev/null 2>&1 || return 1
  local maj; maj="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null)"
  [[ "$maj" =~ ^[0-9]+$ ]] && (( maj >= _NODE_MIN_MAJOR ))
}

# Node comes from the nodejs-wheel-binaries wheel — a declared dependency, so
# it arrives with `uv pip install -e '.[toolchain]'` and nothing is fetched
# here. The wheel's own bin/npm resolves '../lib/cli.js' against the wrong root
# and dies with MODULE_NOT_FOUND, so we write shims pointing node at npm-cli.js.
_ensure_node() {
  _node_ok && return 0
  [[ -x .venv/bin/python ]] || return 1
  .venv/bin/python -c "import nodejs_wheel" >/dev/null 2>&1 || return 1

  local root tool
  root="$(.venv/bin/python -c 'import nodejs_wheel, pathlib; print(pathlib.Path(nodejs_wheel.__file__).parent)' 2>/dev/null)" || return 1
  [[ -x "$root/bin/node" ]] || return 1
  ln -sf "$root/bin/node" .venv/bin/node
  for tool in npm npx; do
    printf '#!/bin/sh\nexec "%s/bin/node" "%s/lib/node_modules/npm/bin/%s-cli.js" "$@"\n' \
      "$root" "$root" "$tool" > ".venv/bin/$tool"
    chmod +x ".venv/bin/$tool"
  done
  hash -r 2>/dev/null || true
  _node_ok && echo "==> node $(node -v) + npm $(npm -v) (from the nodejs-wheel-binaries wheel)"
}

# `npm ci` from a committed lockfile. --ignore-scripts: an install script from
# the registry is code nobody reviewed, and neither vite nor codegraph needs
# one (their native parts are per-platform optional packages). The registry is
# Artifactory's npm remote (AIFORGE_NPM_REGISTRY in aiforge.env; an exported
# npm_config_registry wins). The locks record registry.npmjs.org, and npm
# swaps that host for the configured registry, so they install unchanged.
# Credentials: ~/.npmrc (`//host/:_authToken=…`).
_npm_ci() {                              # $1 = dir holding package-lock.json
  local reg="${npm_config_registry:-${AIFORGE_NPM_REGISTRY:-}}"
  [[ -n "$reg" ]] || { echo "!! no npm registry: set AIFORGE_NPM_REGISTRY (aiforge.env)." >&2; return 1; }
  ( cd "$1" && npm_config_update_notifier=false npm_config_registry="$reg" \
      npm ci --ignore-scripts --no-audit --no-fund --loglevel=error )
}


# ── network posture ───────────────────────────────────────────────────────
# Web fetch is code-default OFF and forced ON here (SSRF-guarded) — do not
# delete that line thinking it is redundant. There is no web SEARCH tool.
# Fully offline box: AIFORGE_ALLOW_WEB_FETCH=0, or the hard-off
# AIFORGE_WEB_FETCH_DISABLE=1. Both are read in net/egress.py.
export AIFORGE_EXTERNAL_INGEST="${AIFORGE_EXTERNAL_INGEST:-0}"
export AIFORGE_DOCS_INDEX="${AIFORGE_DOCS_INDEX:-0}"
export AIFORGE_ALLOW_WEB_FETCH="${AIFORGE_ALLOW_WEB_FETCH:-1}"
export AIFORGE_BROWSER_ALLOWLIST="${AIFORGE_BROWSER_ALLOWLIST:-127.0.0.1,localhost}"
export DO_NOT_TRACK="${DO_NOT_TRACK:-1}"
export HF_HUB_DISABLE_TELEMETRY="${HF_HUB_DISABLE_TELEMETRY:-1}"
export LITELLM_TELEMETRY="${LITELLM_TELEMETRY:-False}"
# litellm fetches a model cost map from raw.githubusercontent.com on every
# import; the fallback it uses on failure ships inside the wheel anyway.
export LITELLM_LOCAL_MODEL_COST_MAP="${LITELLM_LOCAL_MODEL_COST_MAP:-True}"

# ── maintenance commands (existing venv, then exit) ───────────────────────
if [[ -n "${MAINT:-}" ]]; then
  if [[ ! -x .venv/bin/python ]]; then
    echo "==> no .venv yet — run ./run.sh once before a maintenance command" >&2
    exit 1
  fi
  if [[ -n "${MAINT_DRY:-}" && "$MAINT" != repair ]]; then
    # --dry-run is honoured ONLY by --repair-memory. Accepting it silently
    # elsewhere would run a REAL recompact while the operator reads "dry run".
    echo "==> --dry-run applies to --repair-memory only" >&2
    exit 2
  fi
  case "$MAINT" in
    dedupe)     echo "==> dedupe: removing duplicate OKR nodes + chat sessions…"
                .venv/bin/python -m aiforge_core.memory.migrations --dedupe; exit $? ;;
    recompact)  echo "==> recompact-all: re-LLM every brief + rebuild (minutes)…"
                .venv/bin/python -m aiforge_core.memory.migrations --recompact-all; exit $? ;;
    migrateokf) echo "==> migrate-okf: converting memory to OKF frontmatter…"
                .venv/bin/python -m aiforge_core.memory.migrations --migrate-okf; exit $? ;;
    purge)      echo "==> purge-code: dropping code-as-learnings…"
                .venv/bin/python -m aiforge_core.memory.migrations --purge-code; exit $? ;;
    repair)     echo "==> repair-memory: retiring captures that are not facts +"
                echo "    collapsing duplicate claims${MAINT_DRY:+ (dry run)}…"
                .venv/bin/python -m aiforge_core.memory.migrations --repair \
                  ${MAINT_DRY:+--dry-run}; exit $? ;;
  esac
fi

# ── python env ────────────────────────────────────────────────────────────
# uv may be installed but off a non-interactive PATH.
if ! command -v uv >/dev/null 2>&1; then
  for _d in "$HOME/.local/bin" "$HOME/.cargo/bin"; do
    [[ -x "$_d/uv" ]] && export PATH="$_d:$PATH" && break
  done
fi

# Pin the interpreter: left to itself uv grabs the newest python on the box,
# and on a fresh mac that is 3.14, for which scipy/numpy ship no wheels.
AIFORGE_PYTHON="${AIFORGE_PYTHON:-3.12}"

_pick_python() {
  local c
  for c in "python$AIFORGE_PYTHON" "python3.12" "python3" "python"; do
    command -v "$c" >/dev/null 2>&1 && { command -v "$c"; return 0; }
  done
  return 1
}

# Creating the venv downloads nothing — it is the local interpreter and the
# stdlib.
if [[ ! -d .venv ]]; then
  if ! _PY="$(_pick_python)"; then
    _need "python $AIFORGE_PYTHON" python
    _report_missing
  fi
  echo "==> creating .venv ($_PY)"
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$AIFORGE_PYTHON" .venv || uv venv .venv
  elif ! "$_PY" -m venv .venv; then
    echo "!! python -m venv failed with $_PY." >&2
    [[ "$_OS" != "macos" && "$_OS" != "windows" ]] \
      && echo "!! On Debian/Ubuntu the venv module is a separate package:" >&2 \
      && echo "!!   sudo apt install -y python3-venv" >&2
    exit 1
  fi
fi

# ── package index ─────────────────────────────────────────────────────────
# ── package index: the internal Artifactory, and nothing else ─────────────
# pyproject's [[tool.uv.index]] names it; UV_DEFAULT_INDEX overrides per box.
# There is NO public fallback: the estate cannot reach pypi.org, and a box
# that silently switched to it would install from somewhere nobody vetted. So
# an index that does not resolve stops the install, with what to check.
# Credentials: ~/.netrc (pip and uv both read it).
_pyproject_index() {                     # never fails: set -e + pipefail
  [[ -r pyproject.toml ]] || return 0
  sed -n '/^\[\[tool\.uv\.index\]\]/,/^\[/s/^url *= *"\(.*\)"/\1/p' pyproject.toml | head -1 || true
}
_resolves() {                            # $1 = host; DNS only, no request
  .venv/bin/python -c 'import socket, sys; socket.getaddrinfo(sys.argv[1], 443)' \
    "$1" >/dev/null 2>&1
}
_INDEX=""
_pick_index() {                          # only when something is installed
  [[ -n "$_INDEX" ]] && return 0
  _INDEX="${UV_DEFAULT_INDEX:-${UV_INDEX_URL:-$(_pyproject_index)}}"
  [[ -n "$_INDEX" ]] || _fatal "no package index: pyproject names none and UV_DEFAULT_INDEX is unset."
  local host="${_INDEX#*://}"; host="${host%%[:/]*}"; host="${host##*@}"
  # The second line names WHERE to set it, because in docker mode exporting it
  # and re-running changes nothing: compose bakes the environment into the
  # container when it is CREATED, so a box that already exists keeps the index
  # it was born with until it is recreated.
  # In the isolated sandbox only the egress proxy resolves names; pip and uv
  # reach the index through it, so a DNS check here would always fail.
  [[ "${AIFORGE_ISOLATED:-0}" == 1 ]] || \
  _resolves "$host" || _fatal "the package index host '$host' does not resolve from this box." \
    "AIForge installs only from $_INDEX — check DNS/VPN, or set UV_DEFAULT_INDEX. In the sandbox it must be set BEFORE the container is created (compose bakes the env at creation): docker rm -f aiforge, then UV_DEFAULT_INDEX=… ./run.sh."
  echo "==> index: $_INDEX"
}

# ── uv ────────────────────────────────────────────────────────────────────
# A TLS failure against the index reads as a VERSION error ("No matching
# distribution found for uv==0.12.11"), because pip reports "no versions" when
# it could not read the index at all. Say what actually happened instead, and
# which of the two fixes applies.
_tls_diagnose() {                        # $1 = index url
  local url="$1" host port
  [[ "$url" == https://* ]] || return 0
  host="$(printf '%s' "$url" | sed -E 's#^[a-zA-Z]+://([^/:]+).*#\1#')"
  port="$(printf '%s' "$url" | sed -nE 's#^[a-zA-Z]+://[^/:]+:([0-9]+).*#\1#p')"
  [[ -n "$host" ]] || return 0
  # In-repo script, not an inline heredoc: the diagnosis has to be the same on
  # every box and testable on its own (scripts/net/tls_probe.py).
  [[ -r scripts/net/tls_probe.py ]] || return 0
  .venv/bin/python scripts/net/tls_probe.py "$host" "${port:-443}" || true
}


# uv is a wheel: pip puts the version uv.lock pins into .venv, from the index.
_lock_version() {                        # $1 = package name in uv.lock
  sed -n "/^name = \"$1\"\$/{n;s/^version = \"\(.*\)\"/\1/p;}" uv.lock 2>/dev/null | head -1 || true
}
UV="$(command -v uv 2>/dev/null || true)"
[[ -z "$UV" && -x .venv/bin/uv ]] && UV="$PWD/.venv/bin/uv"
if [[ -z "$UV" ]]; then
  _pick_index
  _uvv="$(_lock_version uv)"
  echo "==> installing the uv wheel into .venv (uv${_uvv:+==$_uvv})"
  _pip_index=()
  [[ -z "${PIP_INDEX_URL:-}" ]] && _pip_index=(--index-url "$_INDEX")
  # --no-input: on a 401 pip otherwise PROMPTS, and dies in an EOFError.
  .venv/bin/python -m pip install -q --no-input --disable-pip-version-check --only-binary=:all: \
      ${_pip_index[@]+"${_pip_index[@]}"} "uv${_uvv:+==$_uvv}" \
    || { _tls_diagnose "$_INDEX"
         _fatal "pip could not install uv into .venv from $_INDEX." \
                "Check ~/.netrc credentials and the CA (AIFORGE_CA_BUNDLE)."; }
  UV="$PWD/.venv/bin/uv"
fi
export UV
echo "==> uv: $UV ($("$UV" --version 2>/dev/null || echo unknown))"

# WSL /mnt/c: uv's cache and .venv are on different filesystems, so hardlinking
# fails and can leave broken venv scripts.
export UV_LINK_MODE="${UV_LINK_MODE:-copy}"

# Absolute, so job/Doer shells in another cwd still resolve `aiforge-tool`.
export PATH="$PWD/.venv/bin:$PATH"

# ── python deps: uv.lock's versions, from the index ───────────────────────
# The lock is exported as exact pins and installed from the configured index.
# Not `uv sync`: that downloads the file URLs RECORDED in uv.lock, and a lock
# resolved against another registry would send the box there. Pins carry only
# names and versions, so the lock is the version truth and Artifactory the
# only source. uv.lock is never rewritten. --override as well as -r: google-adk
# caps starlette <1 and only an override beats that (it is how the lock got
# 1.6.0). --no-config: in this directory uv pip would read pyproject's
# override-dependencies, and an override REPLACES a pin.
# Wheels only: --no-build for every index package; then this checkout's own
# two packages, --no-deps. Re-run only when pyproject, the lock or the extras
# change, so an installed box boots with no network.
_venv_ready() { .venv/bin/python -c "import aiforge_core, pydantic_core" >/dev/null 2>&1; }

[[ "${SHOW_MODEL2VEC:-0}" == "1" ]] && AIFORGE_EXTRAS="${AIFORGE_EXTRAS:+$AIFORGE_EXTRAS,}embed-static"
# A semantic memory backend needs the vector index (sqlite-vec; model2vec rides
# in the same extra): install it with the backend instead of leaving recall on
# a brute-force scan — or on hash, when the backend's own package is missing.
case "${AIFORGE_EMBED_BACKEND:-}" in
  model2vec|static)          # the sidecar/api backends embed elsewhere: no extra
    [[ ",${AIFORGE_EXTRAS:-}," == *",embed-static,"* ]] \
      || AIFORGE_EXTRAS="${AIFORGE_EXTRAS:+$AIFORGE_EXTRAS,}embed-static" ;;
esac
_EXTRAS=(--extra toolchain)
_BASE_EXTRAS=(--extra toolchain)        # the set the box cannot run without
IFS=',' read -ra _extras <<< "${AIFORGE_EXTRAS:-}"
for _e in ${_extras[@]+"${_extras[@]}"}; do
  _e="${_e//[[:space:]]/}"; [[ -n "$_e" ]] && _EXTRAS+=(--extra "$_e")
done
_STAMP=".venv/.aiforge-deps"
_want="$(cat pyproject.toml uv.lock 2>/dev/null | cksum) ${_EXTRAS[*]}"
# AIFORGE_SKIP_DEPS=1 — take the venv as it stands, for a box that built it by
# some other honest route: `uv sync` (which is what CI does) populates .venv but
# writes no stamp, so run.sh saw "deps stale", reached for the index, and either
# reinstalled everything from the network mid-run or refused to start on a box
# that cannot resolve it. Guarded by _venv_ready, so it can only skip work that
# is genuinely already done — a venv that cannot import aiforge_core is still
# installed, toggle or no toggle.
if _venv_ready && [[ "${AIFORGE_SKIP_DEPS:-0}" == "1" ]]; then
  echo "==> deps: AIFORGE_SKIP_DEPS=1 and .venv imports — left as built"
elif ! _venv_ready || [[ "$(cat "$_STAMP" 2>/dev/null)" != "$_want" ]]; then
  _pick_index
  echo "==> installing python deps: uv.lock versions from the index (${_EXTRAS[*]})"
  _pins=".venv/.aiforge-pins.txt"
  _pip=("$UV" pip install --python .venv/bin/python --no-config --default-index "$_INDEX")
  _install_set() {                       # $@ = --extra flags
    "$UV" export --frozen --no-dev --no-hashes --no-emit-project --no-emit-local --quiet \
        "$@" -o "$_pins" \
      && "${_pip[@]}" --no-build -r "$_pins" --override "$_pins" \
      && "${_pip[@]}" --no-deps -e ./packages/aiforge_memory -e .
  }
  if _install_set "${_EXTRAS[@]}"; then
    printf '%s' "$_want" > "$_STAMP"
  elif [[ "${_EXTRAS[*]}" != "${_BASE_EXTRAS[*]}" ]] && _install_set "${_BASE_EXTRAS[@]}"; then
    # An OPTIONAL extra could not be fetched (the egress allowlist, a mirror
    # without it): run without it rather than crash-loop the service over a
    # nice-to-have. No stamp, so the next start tries the full set again.
    echo "!! optional extras (${_EXTRAS[*]}) could not be installed — running with" >&2
    echo "!! the base set only. Allow the package index's file host in" >&2
    echo "!! Settings → Network (the index alone is not enough), then restart." >&2
  elif _venv_ready; then
    # Nothing could be installed (an index or its file host unreachable), but
    # the venv from the last good install still imports: run on it rather
    # than crash-loop the service. No stamp, so the next start tries again.
    echo "!! installing the python deps failed — running on the existing .venv." >&2
    echo "!! Fix the index access (see above), then restart." >&2
  else
    _fatal "installing the python deps failed — see the error above." \
           "Check ~/.netrc credentials and the CA (AIFORGE_CA_BUNDLE) for $_INDEX."
  fi
  _venv_ready || _fatal "install finished but .venv cannot import aiforge_core."
fi
echo "==> deps: .venv is ready"
_ensure_node || true                     # .venv/bin/{node,npm,npx} from the wheel

# ── converge a prior install (once, marker-guarded) ───────────────────────
# Detects a dockerized Postgres/Neo4j install, moves its data into SQLite/OKF
# and removes the DB infra. Portable — the whole flow is one Python module.
# Opt out: AIFORGE_AUTO_MIGRATE=0. Do NOT `systemctl stop aiforge-api` here:
# run.sh IS the service's ExecStart.
_cfgdir="${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}"
if [[ "${AIFORGE_AUTO_MIGRATE:-1}" != "0" || "${MIGRATE:-0}" == "1" ]]; then
  _cvg=()
  [[ "${MIGRATE:-0}" == "1" ]] && _cvg=(--force)
  # ${arr[@]+"${arr[@]}"} expands to nothing when empty; a bare "${arr[@]}"
  # trips `set -u` on macOS bash 3.2.
  .venv/bin/python -m aiforge_core.deploy.converge ${_cvg[@]+"${_cvg[@]}"} || true
fi

# A leftover okr/ folder is the signal that this install predates OKF; once
# it is gone this never scans again. By hand: ./run.sh --migrate-okf
_okf_memdir="${AIFORGE_MEMORY_MD_DIR:-$_cfgdir/memory}"
if [[ "${AIFORGE_MIGRATE_OKF:-1}" != "0" && -x .venv/bin/python \
      && -d "$_okf_memdir/okr" ]]; then
  echo "==> legacy okr/ folder present → converging memory to OKF…"
  .venv/bin/python -m aiforge_core.memory.migrations --migrate-okf || true
fi

# ── RepoMap ───────────────────────────────────────────────────────────────
# Vendored in-tree; its grammars are a declared dependency. On import failure
# the agent falls back to the regex symbol map.
if [[ "${AIFORGE_SKIP_AIDER:-0}" != "1" ]]; then
  .venv/bin/python -c "import aiforge_core.indexing.repomap" >/dev/null 2>&1 \
    && echo "==> RepoMap ready (tree-sitter + PageRank)" \
    || echo "==> RepoMap unavailable (falling back to regex symbol map)"
fi

# ── optional extras + embed backend ───────────────────────────────────────
# Every seam has a built-in fallback. Skip with AIFORGE_SKIP_INTEGRATIONS=1.
if [[ "${AIFORGE_SKIP_INTEGRATIONS:-0}" != "1" ]]; then
  if ! .venv/bin/python -c "import instructor, crawl4ai, chonkie" >/dev/null 2>&1; then
    echo "==> integration extras absent (built-in fallbacks active). To add them:"
    echo "    AIFORGE_EXTRAS=structured,crawl,chunking ./run.sh"
  fi

  # An explicit backend always wins; otherwise pick the lightest installed one.
  if [[ -n "${AIFORGE_EMBED_BACKEND:-}" ]]; then
    export AIFORGE_EMBED_BACKEND
    echo "==> embed backend: ${AIFORGE_EMBED_BACKEND} (explicit)"
  elif .venv/bin/python -c "import model2vec, sqlite_vec" >/dev/null 2>&1; then
    export AIFORGE_EMBED_BACKEND=model2vec
    echo "==> embed backend: model2vec (auto — static semantic, no torch)"
  else
    export AIFORGE_EMBED_BACKEND=hash
    echo "==> embed backend: hash (keyword). For semantic recall:"
    echo "    ./run.sh --install-model2vec      # or AIFORGE_EXTRAS=embed-static"
  fi
fi

# ── graphify (--with-graphify) ─────────────────────────────────────────────
# ISOLATED install only — graphify pins its OWN pydantic, so putting it in
# .venv breaks the app's boot. Hence `uv tool`, and hence the operator runs it.
if [[ $WITH_GRAPHIFY -eq 1 ]] && ! command -v graphify >/dev/null 2>&1; then
  echo "==> graphify not installed. Install it yourself (NEVER into .venv):"
  echo "    $UV tool install graphifyy      # or: pipx install graphifyy"
fi

# ── --test ────────────────────────────────────────────────────────────────
if [[ $TEST -eq 1 ]]; then
  exec .venv/bin/python -m aiforge_core.cli.connectivity_test
fi

# ── web UI ────────────────────────────────────────────────────────────────
# node_modules is (re)installed only when package-lock.json changed — npm
# keeps its own copy of the lock it installed in node_modules/.package-lock.json.
_lock_changed() {                        # $1 = dir
  [[ ! -f "$1/node_modules/.package-lock.json" \
     || "$1/package-lock.json" -nt "$1/node_modules/.package-lock.json" ]]
}
if [[ $SKIP_WEB -eq 0 ]]; then
  # Stale = the CONTENT of the UI sources differs from what web/dist was built
  # from (a hash kept in web/dist/.src-hash). Not file times: `git checkout`
  # of an older commit, a copy into the box, or a clock skew all left
  # web/dist "newer" than the sources, so an old or new UI kept being served.
  # vite.config.ts is in the set because it copies the on-device speech
  # runtime into dist/speech/.
  _web_src_hash() {
    find web/src web/index.html web/vite.config.ts web/package.json \
      web/package-lock.json -type f -print0 2>/dev/null | LC_ALL=C sort -z \
      | xargs -0 cat 2>/dev/null \
      | { sha256sum 2>/dev/null || shasum -a 256; } | cut -c1-16
  }
  _web_stale() {
    [[ $REBUILD_WEB -eq 1 ]] && return 0
    [[ -f web/dist/index.html ]] || return 0
    [[ "$(cat web/dist/.src-hash 2>/dev/null)" != "$(_web_src_hash)" ]]
  }
  _web_old_warning() {
    if [[ -f web/dist/index.html ]]; then
      echo "!! The web UI you will see is the OLD build (from $(date -r web/dist/index.html '+%F %T' 2>/dev/null || echo 'an earlier run'))." >&2
      echo "!! Fix the error above, then: ./run.sh --rebuild-web" >&2
    fi
  }
  if ! command -v npm >/dev/null 2>&1; then
    echo "!! No npm — the web UI cannot be built. Node normally comes with the" >&2
    echo "!! toolchain extra; on a platform with no nodejs wheel: $(_install_hint node)" >&2
    _web_old_warning
  elif _lock_changed web && { echo "==> installing web deps (npm ci)"; ! _npm_ci web; }; then
    echo "!! npm ci failed in web/ — the UI is not built. The API still runs." >&2
    _web_old_warning
  elif _web_stale; then
    echo "==> building web UI$([[ $REBUILD_WEB -eq 1 ]] && echo ' (--rebuild-web)')"
    _wh="$(_web_src_hash)"
    if ( cd web && npm run build --silent ); then
      printf '%s\n' "$_wh" > web/dist/.src-hash
      echo "==> web UI built ($_wh)"
    else
      echo "!! web UI build failed — see above. The API still runs." >&2
      _web_old_warning
    fi
    unset _wh
  else
    echo "==> web UI up to date ($(cat web/dist/.src-hash 2>/dev/null); --rebuild-web forces a build)"
  fi
fi

# ── langfuse (--with-langfuse) ────────────────────────────────────────────
# Secrets are generated once into ~/.aiforge/langfuse.env and the project is
# provisioned on first boot; the app-side LANGFUSE_* env is exported after.
if [[ "$WITH_LANGFUSE" == "1" ]]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "==> --with-langfuse needs Docker (not installed) — skipped" >&2
  else
    _lf_env="${AIFORGE_CONFIG_DIR:-$HOME/.aiforge}/langfuse.env"
    if [[ ! -f "$_lf_env" ]]; then
      echo "==> generating langfuse secrets (once) → $_lf_env"
      mkdir -p "$(dirname "$_lf_env")"
      _rand() { openssl rand -hex "${1:-16}" 2>/dev/null || head -c 64 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-"$(( ${1:-16} * 2 ))"; }
      {
        echo "LF_PORT=${AIFORGE_LANGFUSE_PORT:-3005}"
        echo "LF_PG_PASSWORD=$(_rand 12)"
        echo "LF_CLICKHOUSE_PASSWORD=$(_rand 12)"
        echo "LF_MINIO_PASSWORD=$(_rand 12)"
        echo "LF_NEXTAUTH_SECRET=$(_rand 24)"
        echo "LF_SALT=$(_rand 24)"
        echo "LF_ENCRYPTION_KEY=$(_rand 32)"       # must be 64 hex chars
        echo "LF_PUBLIC_KEY=pk-lf-$(_rand 16)"
        echo "LF_SECRET_KEY=sk-lf-$(_rand 16)"
        echo "LF_ADMIN_PASSWORD=$(_rand 8)"
      } > "$_lf_env"
      chmod 600 "$_lf_env"
    fi
    set -a; . "$_lf_env"; set +a
    if [[ -z "${DC[*]:-}" ]]; then
      if docker compose version >/dev/null 2>&1; then DC=(docker compose)
      else DC=(docker-compose); fi
      docker info >/dev/null 2>&1 || DC=(sudo "${DC[@]}")
    fi
    echo "==> starting langfuse (trace UI) on http://localhost:${LF_PORT}"
    # --env-file, not the sourced shell env: `sudo docker compose` strips the
    # exported LF_* vars and postgres then boots with an EMPTY password.
    if "${DC[@]}" -p aiforge-langfuse --env-file "$_lf_env" \
         -f scripts/compose/langfuse-compose.yml up -d --quiet-pull --remove-orphans; then
      export LANGFUSE_HOST="http://127.0.0.1:${LF_PORT}"
      export LANGFUSE_PUBLIC_KEY="$LF_PUBLIC_KEY"
      export LANGFUSE_SECRET_KEY="$LF_SECRET_KEY"
      echo "    langfuse login: admin@aiforge.local / ${LF_ADMIN_PASSWORD}  (keys in $_lf_env)"
    else
      echo "==> WARN: langfuse bring-up failed — tracing stays off" >&2
    fi
  fi
fi

# ── launch ────────────────────────────────────────────────────────────────
export PATH="$PWD/.venv/bin:$PATH"

# Everything AIForge starts — the agent's own `pip`/`uv`/`npm install` in a
# shell, a build's managed venv, the ticket runner — installs from the SAME
# internal registries as AIForge itself. Only this script's install used them;
# every child fell back to pypi.org / registry.npmjs.org, which an offline
# estate cannot reach (a build's test gate installed no pytest and went blind).
# The operator's own PIP_INDEX_URL / UV_DEFAULT_INDEX / npm_config_registry win.
_app_index="${UV_DEFAULT_INDEX:-${UV_INDEX_URL:-${PIP_INDEX_URL:-$(_pyproject_index)}}}"
if [[ -n "$_app_index" ]]; then
  export UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX:-$_app_index}"
  export PIP_INDEX_URL="${PIP_INDEX_URL:-$_app_index}"
fi
[[ -n "${AIFORGE_NPM_REGISTRY:-}" ]] \
  && export npm_config_registry="${npm_config_registry:-$AIFORGE_NPM_REGISTRY}"

# CodeGraph: the Doer's codegraph_* calls are enforced, and the indexer is an
# npm package pinned in scripts/codegraph/package-lock.json. It goes into
# .venv/codegraph (no global prefix, no sudo) and is linked into .venv/bin,
# which is on PATH for the API. Each repo is indexed on first use; see below to
# pre-index. AIFORGE_SKIP_CODEGRAPH=1 skips it; AIFORGE_CODEGRAPH_BIN overrides.
#
# The link targets the per-platform package's own launcher (it carries its own
# Node), NOT the package's `bin` shim: when that platform package is missing,
# the shim downloads a bundle from GitHub Releases and executes it.
export CODEGRAPH_TELEMETRY="${CODEGRAPH_TELEMETRY:-0}"
export CODEGRAPH_NO_DOWNLOAD="${CODEGRAPH_NO_DOWNLOAD:-1}"
_codegraph_launcher() {
  local f
  for f in .venv/codegraph/node_modules/@colbymchenry/codegraph-*/bin/codegraph; do
    [[ -x "$f" ]] && { printf '%s' "${f#.venv/}"; return 0; }
  done
  return 1
}
_ensure_codegraph() {
  [[ "${AIFORGE_SKIP_CODEGRAPH:-0}" == "1" || -n "${AIFORGE_CODEGRAPH_BIN:-}" ]] && return 0
  local dir=.venv/codegraph src=scripts/codegraph launcher
  [[ -f "$src/package-lock.json" ]] || return 0
  if ! cmp -s "$src/package-lock.json" "$dir/package-lock.json" || ! _codegraph_launcher >/dev/null; then
    if ! command -v npm >/dev/null 2>&1; then
      echo "==> codegraph needs npm (none found) — the codegraph_* tools stay off." >&2
      return 0
    fi
    echo "==> installing codegraph (npm ci, pinned)"
    mkdir -p "$dir" && cp "$src/package.json" "$src/package-lock.json" "$dir/"
    if ! _npm_ci "$dir"; then
      rm -f "$dir/package-lock.json"     # retried next run, not marked done
      echo "!! codegraph install failed — the codegraph_* tools stay off." >&2
      return 0
    fi
  fi
  if ! launcher="$(_codegraph_launcher)"; then
    echo "!! codegraph has no package for this platform — the codegraph_* tools stay off." >&2
    return 0
  fi
  ln -sf "../$launcher" .venv/bin/codegraph
}
_ensure_codegraph

# Pre-index repos so the first Doer turn does not pay for it. First run → init
# (~20s for 1200 files), thereafter → sync. Both in the background.
#   AIFORGE_CODEGRAPH_REPOS  comma-separated repo paths (empty = on first use)
_CG_BIN="${AIFORGE_CODEGRAPH_BIN:-codegraph}"
[[ "$_CG_BIN" != */* ]] && _CG_BIN="$(command -v "$_CG_BIN" 2>/dev/null || true)"
if [[ -n "$_CG_BIN" && -x "$_CG_BIN" && -n "${AIFORGE_CODEGRAPH_REPOS:-}" ]]; then
  IFS=',' read -ra _CG_REPOS <<< "$AIFORGE_CODEGRAPH_REPOS"
  for _r in "${_CG_REPOS[@]}"; do
    _r="$(echo "$_r" | xargs)"; [[ -d "$_r" ]] || continue
    if [[ -d "$_r/.codegraph" ]]; then
      ( "$_CG_BIN" sync "$_r" >/dev/null 2>&1 & )
      echo "  codegraph: sync $_r (incremental, background)"
    else
      ( "$_CG_BIN" init "$_r" >/dev/null 2>&1 & )
      echo "  codegraph: init $_r (first full index, background ~20s)"
    fi
  done
fi

echo ""
echo "  AIForge → $(_ui_scheme)://${HOST}:${PORT}/ui/   storage: SQLite + scoped-OKF memory"
_say_reachability
echo "  code context: RepoMap + CodeGraph"
[[ -n "${AIFORGE_WORKSPACE_DIR:-}" ]] \
  && echo "  chat fs scope: ${AIFORGE_WORKSPACE_DIR}" \
  || echo "  chat fs scope: UNRESTRICTED (set AIFORGE_WORKSPACE_DIR to clamp)"
echo ""

( while true; do .venv/bin/python -m aiforge_core.runtime.adk_runner || true; sleep "${AIFORGE_RUNNER_POLL_SEC:-2}"; done ) &
RUNNER_PID=$!
echo "  runner: host pid $RUNNER_PID (polls every ${AIFORGE_POLL_IDLE_S:-2}s)"

# Always on: with no approved peers a cycle touches no network at all.
( while true; do .venv/bin/python -m aiforge_core.memory.sync.loop || true; sleep 30; done ) &
SYNC_PID=$!
trap 'kill $RUNNER_PID $SYNC_PID 2>/dev/null' EXIT INT TERM
echo "  memory sync: host pid $SYNC_PID (peer pull every 30m)"

RELOAD=()
[[ $DEV -eq 1 ]] && RELOAD=(--reload)
# Lets the boot guard refuse a non-loopback bind with no AIFORGE_API_TOKEN.
export AIFORGE_BIND_HOST="$HOST"

ADMIN_URL="http://127.0.0.1:$PORT/admin"
if [[ $ADMIN_PAGE -eq 1 ]]; then
  echo "  admin: $ADMIN_URL  (loopback-only; tunnel with ssh -L $PORT:127.0.0.1:$PORT)"
  # Wait for the port in the background so uvicorn still runs in the foreground.
  (
    for _ in $(seq 1 60); do
      (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null && break
      sleep 1
    done
    if command -v open >/dev/null 2>&1; then open "$ADMIN_URL"
    elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$ADMIN_URL"
    fi
  ) >/dev/null 2>&1 &
fi

# `python -m uvicorn`, not the console script: on WSL over /mnt/c the wrapper
# fails with "cannot execute: required file not found".
# NOT `exec`: exec would replace this shell and take the trap with it, orphaning
# the runner and the sync loop whenever the API is stopped by PID.
.venv/bin/python -m uvicorn aiforge_core.api.api:app --host "$HOST" --port "$PORT" ${RELOAD[@]+"${RELOAD[@]}"} &
UVICORN_PID=$!
trap 'kill $UVICORN_PID $RUNNER_PID $SYNC_PID 2>/dev/null' EXIT INT TERM
wait "$UVICORN_PID"
