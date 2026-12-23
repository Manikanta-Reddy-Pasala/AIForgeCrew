# AIForge — advanced guide

Everything the short [README](../README.md), [INSTALL.md](../INSTALL.md),
[QUICKSTART.md](../QUICKSTART.md) and the [CLI guide](../packages/aiforge_cli/README.md)
leave out. Not needed to get started.

- **Part 1 — Installing and running:** the binary in detail, running from a
  checkout with `./run.sh`, what gets installed, credentials, environment,
  isolated network, air-gapped and corporate-CA setups, security, memory backends.
- **Part 2 — How AIForge works:** `run.sh` flags, features, agents, tools,
  configuration, memory details, project layout, security rails.

More: [SYSTEM_OVERVIEW.md](SYSTEM_OVERVIEW.md) · [TOOLS.md](TOOLS.md) ·
[OKR_MEMORY.md](OKR_MEMORY.md) · [OKF.md](OKF.md) · [DECISIONS.md](DECISIONS.md)

---

**Part 1 — Installing and running**

Two ways to run the same sandbox:

- **The `aiforge` binary** — one file, nothing but Docker needed. The normal way.
- **A checkout + `./run.sh`** — for working on AIForge itself.

## Prerequisites

**Docker with Compose.** A checkout also needs `git`. Python, Node and tmux
live inside the box; the image installs them.

| | macOS | Debian/Ubuntu | Fedora/RHEL | Windows |
|---|---|---|---|---|
| Docker | [Docker Desktop](https://www.docker.com/products/docker-desktop/) or `brew install --cask docker` | Ubuntu: `sudo apt install -y docker.io docker-compose-v2`. Debian: [Docker's repo](https://docs.docker.com/engine/install/debian/) → `docker-ce docker-compose-plugin` (Debian's own `docker-compose` is v1, which the binary does not use) | [Docker's repo](https://docs.docker.com/engine/install/fedora/) → `docker-ce docker-compose-plugin`, then `sudo systemctl enable --now docker` | Docker Desktop (WSL 2 backend) |

On Linux: `sudo usermod -aG docker $USER`, then log in again.

The Linux binary built by CI runs on glibc 2.39 or newer (Ubuntu 24.04,
Debian 13, Fedora 40+). For an older Linux, build it there: `make aiforge`.

## The `aiforge` binary

Build or download the binary for your OS (`make aiforge` → `dist/cli/aiforge`,
see [installer/README.md](../installer/README.md)), then:

```bash
./aiforge install        # Windows: aiforge.exe install
```

That is the whole installation: the CLI goes on your PATH, the sandbox image is
built from the AIForge source the binary carries (first time: a few minutes)
and started, and the sandbox serves the web UI at `http://127.0.0.1:8799/ui/`.
Then set the model on the web UI's home page, and run `aiforge` in any project
folder to chat there. Re-running `install` from a newer binary updates both.

The binary always uses the source it carries, even when run inside a checkout
(set `AIFORGE_REPO=<checkout>` to make it drive that checkout's `run.sh`
instead).

- **What the box sees** — `~/.aiforge` (settings, memory, tickets, chat
  workspaces), at `/home/aiforge/.aiforge` inside, and folders you approve, each
  at its own path: `aiforge mount add <folder>`, or answer `y` when `aiforge`
  asks in an unmounted folder.
- **Network** — on native Linux docker the box shares the host's network with
  the API bound to `127.0.0.1`, so a model server on this machine is at
  `http://127.0.0.1:<port>/v1` as usual. On Docker Desktop (macOS, Windows) and
  rootless docker the API port is published on `127.0.0.1` only, and a model
  server on this machine is `http://host.docker.internal:<port>/v1` (rootless:
  the model server must listen on the machine's LAN address, not only on
  127.0.0.1 — rootlesskit does not forward the host's loopback). A docker on
  another machine (`DOCKER_HOST=tcp://…`, `ssh://…`) is refused.
- **Environment** — exported before `aiforge` / `aiforge install` starts the
  box, these reach it: `AIFORGE_LM_BASE_URL`, `AIFORGE_ROLE`,
  `AIFORGE_ADMIN_URL`, `AIFORGE_SYNC_GROUP`, `AIFORGE_EXTRAS`,
  `AIFORGE_EMBED_BACKEND`, `AIFORGE_RUNNER_POLL_SEC`, `AIFORGE_NPM_REGISTRY`,
  `AIFORGE_APT_MIRROR`, `UV_DEFAULT_INDEX`, `npm_config_registry` and the proxy
  variables. They are read every time the box is (re)created — `aiforge box
  restart`, `aiforge mount add`, a start after `box down` — so put the exports
  in your shell profile, or a later terminal without them drops them.
- **Off the corporate network** — the box installs from the internal
  Artifactory by default. Elsewhere, export `UV_DEFAULT_INDEX=https://pypi.org/simple`
  and `AIFORGE_NPM_REGISTRY=https://registry.npmjs.org/` (and, for the image
  build, `AIFORGE_BASE_REGISTRY` / `AIFORGE_APT_MIRROR` if Docker Hub or the
  Ubuntu archive are not reachable) — in your shell profile, before
  `aiforge install`.
- **Box commands** — `aiforge box status|up|down|restart|logs|shell`.
- **Uninstall** — `aiforge uninstall` stops the box and removes the binary,
  its PATH lines, its tab completion and the source it unpacked. Your data in
  `~/.aiforge` stays; it prints the three `docker` commands that remove the
  container, its state volume (`aiforge_aiforge-state`) and the images.

## How it runs

The sandbox is an Ubuntu 24.04 container. That is the only mode.

- **Command** — `aiforge`, or `./run.sh` from a checkout
- **What the agent can touch** — everything **inside** the box; of this machine only `~/.aiforge` plus folders you approve
- **Rights** — full: your uid + passwordless sudo, no workspace jail
- **Network** — guarded by default: the box shares this machine's network (localhost, the LAN, your model all work), and the INTERNET is limited to Settings → Egress allowlist — for everything the agent runs. `--isolated`: also no host / LAN. There is no unlimited mode

## First run: what gets installed

Only what the project declares, at its lockfiles' versions, from the internal
Artifactory. Later runs install nothing unless a lock changed.

| What | Versions from | Fetched from | Into |
|---|---|---|---|
| `uv` | `uv.lock` | Artifactory PyPI remote (`pip install uv==…`, once) | `.venv` |
| python deps, incl. `node`/`npm` (`toolchain` extra) | `uv.lock`, exported as pins | Artifactory PyPI remote (`uv pip install --no-build`) | `.venv` |
| web UI deps | `web/package-lock.json` | Artifactory npm remote (`npm ci --ignore-scripts`) | `web/node_modules` → `web/dist` |
| CodeGraph indexer | `scripts/codegraph/package-lock.json` | Artifactory npm remote (`npm ci --ignore-scripts`) | `.venv/codegraph` |

- **Artifactory only, wheels only.** No public fallback — the estate reaches
  neither pypi.org nor registry.npmjs.org, and run.sh stops and names the host
  if the index does not resolve. `--no-build` means nothing from an index is
  ever built from source; only this checkout's own two packages are built. The
  locks supply **versions, not sources**: the Python lock installs as exact
  pins from the index, npm swaps the public host for the configured registry,
  and uv.lock is never rewritten.
- **Nothing from GitHub, nothing fetched-and-executed** — no installer piped
  into a shell, no Node tarball, no managed CPython, no CDN browser binary, no
  npm install scripts. CodeGraph runs from its per-platform package with
  `CODEGRAPH_NO_DOWNLOAD=1` (its npm shim otherwise runs a GitHub bundle) and
  `CODEGRAPH_TELEMETRY=0`.

| | Default (committed) | Override per box | Credentials |
|---|---|---|---|
| PyPI | pyproject `[[tool.uv.index]]` | `UV_DEFAULT_INDEX` | `~/.netrc` (`machine artifactory.internal login … password …`) |
| npm | `AIFORGE_NPM_REGISTRY` in `aiforge.env` | `npm_config_registry` | `~/.npmrc` (`//artifactory.internal/:_authToken=…`) |

Optional extras (`structured`, `crawl`, `chunking`, `embed-static`, `xlsx`):

```bash
AIFORGE_EXTRAS=structured,crawl,chunking ./run.sh   # richer tools
./run.sh --install-model2vec                        # semantic memory (adds embed-static)
uv tool install graphifyy                           # the graphify CLI — NEVER into .venv
```

## From a checkout: `./run.sh`

```bash
git clone https://github.com/Manikanta-Reddy-Pasala/AIForgeCrew.git && cd AIForgeCrew
./run.sh                  # build the box (first time: a few minutes), start it
./run.sh --logs           # follow it — the first start installs its dependencies
./run.sh --shell          # a shell inside the box
./run.sh --stop           # stop it (keeps what the agent installed, until a rebuild)
./run.sh --repos ~/code   # mount YOUR projects folder as the box's project root
./run.sh --mount /srv/x   # also mount /srv/x (repeatable)
./run.sh                  # guarded (default): host network, internet only via the allowlist
./run.sh --isolated       # strict: no host, no LAN, internet only via the allowlist
./run.sh --port 9000      # any other flag is passed to the run.sh inside the box
```

- **The box** — Ubuntu 24.04 + OS packages (python 3.12, git, tmux, curl,
  rsync, sudo) + this checkout; no Python or npm packages at build time. On
  first start the entrypoint installs the internal CA, links your credentials,
  then runs this checkout's `run.sh` natively inside the box — the same
  lockfile-pinned, Artifactory-only, wheels-only install into `aiforge-state`.
- **What it sees** — `~/.aiforge` at the same path (settings, memory, tickets,
  chat workspaces, and `~/.aiforge/repos` where projects live by default), and
  nothing else of this machine unless you mount it.
- **What it may do** — anything inside the box, and it is told to **install
  every tool a task needs** (`sudo apt-get install maven`, `npm i -g …`) rather
  than stop. Box-local actions run without approval; actions reaching outside —
  `git push`, opening a PR, deleting data — still ask. Files it writes into
  `~/.aiforge` stay yours; installed tools survive `--stop`, a rebuild is fresh.
- **Network** — the host's stack; UI on `127.0.0.1:8799/ui/`.

### Mounting your own folders

`--repos DIR` mounts DIR at the same path and makes it the box's project root
(`AIFORGE_REPO_ROOT`); `--mount DIR` adds any other folder at its own path,
repeatable. Both are **host actions**: requested folders live in
`~/.aiforge/mounts.list`, which Settings and the chat's `mount_folder` tool
append to — but `~/.aiforge` is inside the box, so an entry there is a
*request, never a grant*. A folder is mounted only once this host approved it
(`--mount DIR`, or a `y` at the prompt on the next start); approvals live where
the box cannot reach them (`~/.config/aiforge/approved-mounts`). A
non-interactive run skips unapproved folders; `/`, your home folder and
non-folders are refused.

### Host access: this machine's docker and terminal

Off by default. `./run.sh --host-access` turns it on for that start; the next
start without the flag turns it off. It is a host action: nothing in the box,
Settings or the chat can enable it. Refused together with `--isolated`.

The box then has:

- **`docker`** (with compose and buildx) on this machine's docker socket.
  Folders given to `-v` or a compose file are paths on this machine.
- **`on-host '<command>'`**, and the chat's `host_command` tool: a shell command
  on this machine, run as the user who started `run.sh`. A small helper on the
  host (`scripts/host-bridge.py`, `127.0.0.1` only, needs a token) runs it.

Commands that only read (`docker ps`, `docker logs`, `on-host 'df -h'`) run at
once. Anything else (and reading a credentials file) follows the chat's approval
switch: **on**, it waits for your Approve; **off**, it runs without asking.
Tickets have no chat, so there a change is refused. A scheduled job that runs in
a chat follows that chat's switch.
`./run.sh --shell` is you typing, so nothing asks there.

Every `on-host` command is logged in `~/.config/aiforge/host-commands.log`.

> **This is not a security boundary.** The docker socket is root-equivalent on a
> Linux host: code in the box can open it directly, start a container that reads
> any file on the machine, or reach the internet past the allowlist. The
> approvals prevent mistakes. Use it only where you trust the agent fully.

After a reboot docker brings the box back by itself, but the terminal helper
starts only with `./run.sh --host-access`. Port taken? Set
`AIFORGE_HOST_BRIDGE_PORT` (default 18797).

### Credentials

In `~/.aiforge/security/`, linked where every tool looks. Tokens entered in
Settings (GitLab, Jira, the model key) land here too.

| File | Used by |
|---|---|
| `security/netrc` | pip, uv |
| `security/npmrc` | npm |
| `security/gitconfig`, `security/ssh/` | git (identity, SSH keys) |
| `security/ca/` | your internal CA — any `.pem`/`.crt`/`.cer`/`.cert`/`.der`; merged and installed into the box's trust store (`custom-ca.pem` is what Settings writes) |

### Environment

Set in the shell that runs `./run.sh`; compose passes them through, and they
reach the box (the binary passes the shorter list above). `aiforge.env` holds what is identical on every box
and is never written to — the environment wins. Catalogue: `.env.example`.

| Var | Default | Purpose |
|---|---|---|
| `AIFORGE_LM_BASE_URL` | `aiforge.env` | the model endpoint |
| `AIFORGE_CONFIG_DIR` | `~/.aiforge` | state, settings, credentials (host side) |
| `AIFORGE_REPOS_DIR` | `~/.aiforge/repos` | project root (same as `--repos`) |
| `AIFORGE_WORKSPACE_DIR` | — | clamps the chat agent's file scope |
| `AIFORGE_PROJECT_ROUTES` | `~/.aiforge/project_routes.yaml` if present | routing file that picks the repo for a ticket with no project ([PROJECT_ROUTES.md](PROJECT_ROUTES.md)); `off` disables |
| `AIFORGE_APT_MIRROR` | archive.ubuntu.com | Ubuntu mirror (e.g. Artifactory's ubuntu remote) for the box's apt. Passed as the `APT_MIRROR` build arg **and** re-applied at every start, so the agent's own `apt-get` uses it too |
| `AIFORGE_BASE_REGISTRY` | Docker Hub | prefix for the `ubuntu:24.04` base image (`BASE_REGISTRY` build arg) |
| `AIFORGE_EGRESS_ALLOW_HOSTS` | — | CSV allowlist; in the sandbox (default) it SEEDS the network allowlist on first start (with the package registries, model hosts and configured integrations), after that Settings owns it |
| `AIFORGE_BOX_SUBNET`, `AIFORGE_OUT_SUBNET`, `AIFORGE_EGRESS_IP` | `10.251.250.0/24`, `10.251.251.0/24`, `10.251.251.250` | sandbox networks (the allowlist route refuses the box subnet and the proxy address) |
| `AIFORGE_UI_HOSTS` | `localhost,127.0.0.1` (+ `--host`) | sandbox: the names the UI is opened by; the allowlist route refuses any other Host/Origin (DNS rebinding). Add your public name if you open the UI through one |
| `AIFORGE_SSH_EGRESS`, `AIFORGE_SSH_PORTS` | `allowlist`, `22` | sandbox: SSH out (ssh/scp/rsync/git@) — only to allowlisted hosts (default), any host (`any`) or none (`off`), on these ports |
| `AIFORGE_MAIL_PORTS` | `25,465,587,993` | sandbox: ports the Email integration (SMTP/IMAP) may use, only to allowlisted hosts; add e.g. `143` or `2525` if your server needs it, `off` closes mail |
| `AIFORGE_EMAIL_SAVE_SENT` | `1` | `0` = no copy of sent mail in the Sent folder (Gmail and Microsoft 365 save their own) |
| `AIFORGE_SMTP_PLAIN` | — (off) | `1` = SMTP without encryption or login, for an internal relay (often port 25) |
| `AIFORGE_EGRESS_ADMIN_TOKEN` | — (off) | sandbox: when set, changing the allowlist needs it |
| `AIFORGE_EXTRAS` | — | optional Python extras |
| `AIFORGE_CA_BUNDLE` | — | internal CA, PEM |
| `AIFORGE_CODEGRAPH_REPOS` | — | CSV repo paths to pre-index (else on first use) |
| `AIFORGE_ROLE`, `AIFORGE_ADMIN_URL`, `AIFORGE_SYNC_GROUP` | `aiforge.env` | memory sync hub/spoke |
| `UV_DEFAULT_INDEX`, `npm_config_registry` | Artifactory | registry overrides |
| `http_proxy`/`https_proxy`/`no_proxy` | — | passed through (upper and lower case) |

`docker volume rm <project>_aiforge-state` (`<project>` is the checkout's folder name; `aiforge` for the binary's box) only forces a reinstall — your data
is in `~/.aiforge`, never in a volume.

## Guarded network (the default)

`./run.sh` keeps the box on this machine's network — 127.0.0.1 is this
machine, the LAN is the LAN, a model on 127.0.0.1:1234 works as before — and
gates only the INTERNET (docker-compose.guard.yml on top of
docker-compose.yml):

- **egress-guard** keeps one firewall rule (iptables, IPv4 + IPv6) for the
  box's processes only (matched by its cgroup): this machine, private and LAN
  ranges are free; any other destination is refused. It follows the box when
  it is recreated and after a reboot. Needs Linux iptables with cgroup
  matching and NET_ADMIN.
- **Checked every start**: the box (before it starts anything) and run.sh
  (after `up`) try 1.1.1.1:443 directly. Only an immediate refusal — the
  guard's reject — counts as blocked; a timeout means the packet left. If the
  guard cannot keep the box in (some WSL / kernel / Docker setups), run.sh
  never leaves it running: it takes the stack down and starts `--isolated`
  instead, and remembers that in `~/.config/aiforge/network-fallback` (details
  in `~/.config/aiforge/guard-check.log` — kept outside ~/.aiforge, which the
  box can write). A refusal counts only when the guard's own reject counter
  moved. `./run.sh --guarded` retries — and, when
  asked for like that, stops with the reason instead of switching.
- **egress** (allowlist proxy) and **ssh-egress** on 127.0.0.1: web, git over
  https/ssh, pip, npm, curl, ssh/scp/rsync reach the hosts on Settings →
  Egress allowlist through them, and so does internet SMTP/IMAP (the Email
  integration); LAN hosts go direct.
- **egress-ctl** keeps the list; Settings edits it through the box's API.
  With no admin token (the current choice) the agent can reach it too — the
  strict mode below is the one where it cannot.
- DNS still resolves through this machine.

## Isolated network (`--isolated`)

The strict mode puts the box on an internal network: no host, no LAN. The first start seeds the allowlist with the package registries run.sh
installs from (npm, PyPI index), so the box can install itself; everything else
is yours to add in Settings. **Upgrading an install that ran open:** move the
checkout out of any folder mounted into the box (isolated refuses to start
otherwise) and make sure the model listens where docker can reach it — or keep
the default guarded mode until then. The first start seeds the allowlist with what the
install already uses (registries, model hosts not on this machine, the memory
admin, Jira/Confluence/GitLab set by env); integrations configured only in
Settings show as one-click "+ host" buttons on the allowlist card. Services
on this machine other than the model (Langfuse, an MCP server, a second
model port) are NOT reachable from the sandbox. The `aiforge` binary's own
box still uses the open network.

- **Replaces the compose base**, not an overlay: it selects
  `docker-compose.isolated.yml` *instead of* `docker-compose.yml`, because
  compose cannot take `network_mode: host` back off. **Cannot be combined with
  `COMPOSE_FILE`** — both are base files, and run.sh refuses rather than
  silently running the un-isolated one.
- **box** on an `internal` network with no route out; its
  `http_proxy`/`https_proxy` are fixed to the proxy in the compose file itself.
- **egress**: tinyproxy 1.11.2 (current Alpine), **default-deny**, the box's
  only way out for the web. CONNECT only to port 443.
- **egress-ctl**: owns the allowlist, OUTSIDE the box, on a network only the
  UI front door shares. **Edit it in Settings → Egress allowlist**; a save
  applies within 2 seconds. Each entry (a host, `*.host` or a URL — a URL
  allows its whole host: an https path cannot be seen by the proxy) allows
  that host and its subdomains — anchored, so `pypi.org` never matches
  `evilpypi.org`. Refused as entries: this machine (loopback, link-local /
  cloud metadata, `*.docker.internal`, `localhost`) and the setup's own
  networks. The first start seeds it from `AIFORGE_EGRESS_ALLOW_HOSTS`. The
  agent cannot change it: the front door refuses the box's network and the
  proxy on that route, and any Host/Origin not in `AIFORGE_UI_HOSTS`. No admin
  token by default (`AIFORGE_EGRESS_ADMIN_TOKEN` adds one) — so a box-served
  Settings page could in principle make your browser submit a change.
- **ssh-egress**: the box's SSH exit. `ssh`, `scp`, `rsync` and `git@host:`
  go through it automatically (a ProxyCommand the box's entrypoint writes):
  SSH ports only (`AIFORGE_SSH_PORTS`, 22), and only to hosts on the same
  allowlist as the web (`AIFORGE_SSH_EGRESS=allowlist`, the default; `any` /
  `off` exist). End-to-end SSH; nothing decrypted. **One list governs
  everything the box reaches: web, git (https or ssh), ssh, scp, rsync.**
  The Email integration's SMTP/IMAP uses the same exit (`AIFORGE_MAIL_PORTS`,
  25/465/587/993), always limited to allowlisted hosts: **add your SMTP and IMAP
  hosts to the allowlist**.
  Email not working? `bash tools/email-doctor.sh` checks every step and says
  what to fix.
- **model**: a relay to the model endpoint and nothing else. run.sh points the
  box's model URL at it (`http://model:PORT/...`) and the relay at your real
  `AIFORGE_LM_BASE_URL` (TLS to an https endpoint); a loopback endpoint is
  reached as `host.docker.internal`, so it must also listen where docker can
  reach it (0.0.0.0 or the docker bridge) — or use the model's LAN address.
- **ui**: nginx (unprivileged) publishes the UI on
  `${AIFORGE_HOST}:${AIFORGE_PORT}` — a container on an internal network
  cannot publish a port itself.

Every boundary container is built locally from `docker/isolated/`, runs as an
unprivileged user with no capabilities, a read-only filesystem and
no-new-privileges. The box's network gives this machine no address
(`inhibit_ipv4`), IPv6 is off, NET_RAW is dropped. After start run.sh checks
all of it (and that the box cannot resolve internet names) and stops the
stack if anything is off. It also refuses to start when a folder mounted into
the box contains this checkout (the agent could edit the isolation's own
files): run AIForge from a checkout outside every mounted folder.

**What to allow before switching:** your package registries (pip/npm —
e.g. your Artifactory), and the hosts of integrations the agent uses (Jira,
GitLab, …). Without the registries the box cannot finish its first start.

**Do not allowlist `host.docker.internal`:** that opens every port on this
machine to the box (its own UI and API included), not just the model.



## What the first run does

Inside the box, `run.sh` creates `.venv` (with `python -m venv` when `uv` is not
yet present), installs `uv` and the locked deps into it, builds the UI, installs
CodeGraph, starts the API. CodeGraph indexes each repo on first use; the
vendored RepoMap needs only its tree-sitter grammars, which arrive with the
python deps.

```bash
./run.sh --skip-web          # don't rebuild the UI
./run.sh --dev               # uvicorn --reload
./run.sh --test              # probe the configured model endpoint, then exit
```

### Air-gapped

After the first run nothing is fetched. For a box that never had a network,
pre-seed `.venv`, `web/node_modules` (or `web/dist`) and `.venv/codegraph` from
a box of the same OS/arch.

### Behind a corporate CA or proxy

One CA answer (the folder below, Settings → *Local certificate authority*, or
`AIFORGE_CA_BUNDLE=/path/ca.pem`) covers the model endpoint, Jira/Confluence/GitLab,
`git`, `npm` and the installs. The file name does not matter, the extension does
(`.pem .crt .cer .cert .der`; a DER `.cer` is the usual Windows export). Copy the
**root** plus intermediates, not the server's own certificate.

**On a first run, use the folder.** Settings needs a running app, and the
install that fails is the one that gets you there — so the pre-UI answer is to
drop the file in and re-run:

```bash
mkdir -p ~/.aiforge/security/ca
cp whatever-your-pki-gave-you.crt ~/.aiforge/security/ca/
./run.sh
```

* **The filename is irrelevant.** The extension is not: `.pem`, `.crt`, `.cer`,
  `.cert`, `.der` are read, anything else is ignored.
* **A `.cer` is usually DER** — binary. It is converted; concatenating one into
  a bundle raw makes openssl read the whole file as empty, which looks exactly
  like having installed nothing.
* **Several files are merged** into one chain, because an estate issues a root
  *and* intermediates and a client needs both.
* **Copy the root, not the leaf.** `artifactory.internal`'s own certificate is
  the leaf; you need what signed it. If your server does not serve the root,
  get it from IT or your OS trust store — `openssl s_client -showcerts` only
  shows what the server chooses to send.
* A file that is not a readable certificate is **named in a warning** and left
  out of the bundle.

`.key` is deliberately not accepted: a private key has no place in a trust
store.

**When the install still fails, read which failure it is.** `pip` reports any
unreadable index as `No matching distribution found for uv==0.12.11`, which
sends you hunting a version that was never the problem. `run.sh` now probes the
index host and says which of the three it actually is:

```
==> CA:  <host> presents a certificate this machine does not trust   → cert
==> NET: cannot reach <host>                                         → proxy/DNS
==> TLS to <host> verifies — the failure is NOT the CA               → ~/.netrc
```

The third one matters most: it rules the certificate out entirely, and the
remaining causes are credentials or a mirror that does not carry the package.

Alternatively paste the root **and its intermediates** into Settings → *Local
certificate authority*, or set `AIFORGE_CA_BUNDLE` before the first run. `run.sh` publishes
it to `git`, `curl`, `npm`, `uv` and every subprocess before the first install,
**merged with the platform's own root bundle** — `SSL_CERT_FILE` *replaces* the
trust store rather than adding to it, so a corporate-root-only file fixes the
internal hosts and takes every public root with it (`invalid peer certificate:
UnknownIssuer`). A root alone is not enough when your server presents a bare
leaf: load the intermediates too, or you get `unable to get local issuer
certificate`. Verification is never disabled. `http_proxy`/`https_proxy` are
mirrored across upper/lower case with loopback kept direct.

## Security

The API runs shell commands and edits files over HTTP, and binds **loopback**
by default.

- **Off-loopback needs a token.** `./run.sh --host 0.0.0.0` (exported as
  `AIFORGE_BIND_HOST`) requires `AIFORGE_API_TOKEN=<secret>`; the app **raises
  on startup** otherwise, reading the **real listening sockets** rather than
  the env var, so `uvicorn --host 0.0.0.0` is refused too. One escape hatch:
  `AIFORGE_ALLOW_UNAUTH_NONLOOPBACK=1`, for an operator who fronts the API
  themselves (Cloudflare Access, a WireGuard-only proxy).
- **Behind a same-host reverse proxy, set `AIFORGE_TRUST_LOOPBACK=0`.** A
  loopback caller is otherwise trusted without a token, and with
  nginx/Cloudflared in front *every* request arrives from `127.0.0.1` and
  inherits that trust — an auth bypass. The flag makes the token mandatory for
  everyone (`/api/health` and the UI shell stay open).
- **`/admin` and `/api/admin/*` are loopback-only.** They follow the same
  loopback-or-token rule as the rest of the API, and on top of it refuse a
  remote caller with 403 *even with a valid token*, so a stolen token does not
  open the admin page from another machine.

The agent has full rights inside its box but sees only `~/.aiforge` and the
folders you approved. There is no host mode.

## Memory recall backends

| Backend | What it does | Cost |
|---|---|---|
| **hash** (default) | keyword / exact-id / spell-correction. Fully works — briefs, migration, chat, contradiction-resolve, seed-index, lint, hot-cache. | none — no heavy download |
| **model2vec** (opt-in) | adds meaning/paraphrase vector KNN ("how do we ship a release" → the deploy brief, zero shared words) | static embeddings, ~30 MB model, **no torch** |
| **api** (opt-in) | semantic from an OpenAI-compatible `/v1/embeddings` endpoint you already run (LM Studio / Ollama) | no local model at all |

Enable semantic **once** (installs model2vec, then starts with it active):
```bash
./run.sh --install-model2vec
```
Afterwards every plain `./run.sh` auto-detects it. Force hash:
`AIFORGE_EMBED_BACKEND=hash ./run.sh`. Or the API backend:
`AIFORGE_EMBED_BACKEND=api AIFORGE_EMBED_API_MODEL=<embed-model> ./run.sh`.

All `./run.sh` flags: see *Flags* in Part 2.

---

**Part 2 — How AIForge works**

## Settings file

Settings live in **`aiforge.env`** — one committed file, identical on every box, which
run.sh reads and never writes. Per-box values (model endpoint, memory role, API keys) go
in the real environment, which **overrides** the file. `.env` is not read.

## `./run.sh` flags

| Flag | What it does |
|---|---|
| `--port N` / `--host H` | change the bind (off-loopback needs `AIFORGE_API_TOKEN`) |
| `--dev` | uvicorn hot reload |
| (default) | guarded: host network, internet only via the allowlist |
| `--isolated` | internal network: no host, no LAN, internet only via the allowlist |
| `--stop` / `--logs` / `--shell` | stop, follow, or open a shell in the sandbox |
| `--repos DIR` | mount your projects folder (default `~/.aiforge/repos`) |
| `--mount DIR` | approve and mount another host folder; repeatable |
| `--host-access` | let the agent use this machine's docker and terminal, for this start (see [Host access](#host-access-this-machines-docker-and-terminal)) |
| `--skip-web` | don't rebuild the web UI |
| `--test` | probe the configured model endpoint, then exit |
| `--install-model2vec` | add semantic recall (static embeddings, no torch) |
| `--with-langfuse` / `--stop-langfuse` | the optional self-hosted trace UI |
| `--admin` / `--spoke` / `--admin-url URL` / `--group NAME` | memory-fleet role (exactly one admin) |
| `--migrate` / `--reset-config` | re-converge a prior install; wipe saved agent config (backed up) |
| `--dedupe` / `--recompact-all` / `--migrate-okf` / `--purge-code` | memory maintenance, then exit |

(`--lite` / `--hybrid` / `--no-build` are accepted but do nothing.)

Recall is **keyword + spell-correction** by default, no download. Add vector KNN with
`--install-model2vec`, or an embeddings endpoint you already run:
`AIFORGE_EMBED_BACKEND=api AIFORGE_EMBED_API_MODEL=<model>`.

## Features

- **Ticket → PR pipeline** — a ticket runs a multi-agent flow (triage → enhance → plan →
  verify → doer-loop → learn → validate) and opens a PR. Multi-file builds decompose into
  **parallel per-subtask runs** (default on, 4 workers), each in its own fresh context and
  git worktree, all built against a shared **SPEC.md**.
- **Chat coding agent** — **simple** (one agent; a multi-file *build* auto-routes through
  the pipeline; multi-part asks get a live checklist), **plan** (read-only), **team** (the
  full pipeline, ticketless). Answers **stream** in every mode, over a plain-text ReAct
  protocol — so any OpenAI-compatible backend works, with or without native tool-calling.
- **Self-provisioning sandbox** — the box installs what a task needs instead of failing:
  apt tools (tmux, chromium, xvfb, …) via `ensure_runtime`, and a missing Chromium build is
  fetched on first browser launch.
- **Integrations** — a broad **Jira** suite (issues, transitions, time tracking,
  boards/sprints, dashboards), **Confluence**, **GitLab**, **email**, **web fetch/crawl** (a
  URL you supply — there is no web *search* tool), **browser**, **MCP**. `context_gather` builds
  a cached cross-entity **dossier**; all of it callable from shell scripts via the
  **`aiforge-tool`** CLI (read-only by default).
- **Context workspaces** — durable work gets a folder shared across sessions: `~/.aiforge/work/{jira,confluence,repo,web}/<key>/`.
- **Skills, workflows & rules** — reusable playbooks + always-on rules, relevance-matched
  and auto-injected; rules and matched workflows are **mandatory**, and workflow scripts
  pass a hard run-before-save gate. A chat turn that *did* something is **auto-captured**
  into a skill or workflow (LLM-verified as reusable, deduped before writing), and a
  scheduled sweep **merges near-duplicates** across all three — archiving, never destroying.
- **Human-in-the-loop** — per-tool **allow/ask/deny** policy + a command risk classifier;
  risky actions and external writes pause for **Approve/Reject** with a diff preview.
  Autonomous ticket runs never block.
- **Memory** — scoped Markdown **briefs** (one shared, one per repo, one per topic),
  compacted hourly, plus a session **execution ledger**, over vector+text+graph recall in
  SQLite (see *Memory details* below). The older typed node-DAG is off by default
  (`AIFORGE_OKR_DAG=0`; [OKR_MEMORY.md](OKR_MEMORY.md)). Details: **[SYSTEM_OVERVIEW.md](SYSTEM_OVERVIEW.md#4-memory--knowledge)**.
- **Context engineering** — auto-compaction near the window limit, fresh per-turn memory
  recall + repo-map injection, **Cave mode** (lean context for small local models).
- **Observability** — optional self-hosted **Langfuse v2** trace mirror (SDK-free REST; one app
  container + Postgres, no ClickHouse): every LLM call and memory recall/write, with sessions and
  a per-turn score. `--with-langfuse` hosts it (UI :3005, keys auto-generated, traces pruned to
  1 day). On-disk traces under `~/.aiforge/` regardless.
- **Providers** — automatic cloud escalation, and a model registry with per-model vision + context window.
- **Resilient streaming** — navigate away and back mid-turn; cancel/abort; workspace
  checkpoints with one-click restore; attachments (image/pdf/xlsx/docx) with vision captioning.

## Agents

A ticket (or team chat) flows through specialized agents, each on the model you pick:

- **Triage** → **Enhancer** → **Architect** → **Planner** → **Verifier** (multi-axis plan
  critic: correctness / scope / risk) → **Doer ↔ Refiner ↔ Feedback** (build loop in an
  isolated worktree) → **Validator** → **Live-verifier** (runs the real recipe) →
  **Learner** (writes memory back).
- **Context gatherers** run in parallel: Researcher, Repo-map (AST PageRank), Conventions.
- Per-agent allowlists (and which stages are tool-less) are in
  **[docs/TOOLS.md](TOOLS.md#which-agent-gets-which-tools)**.

## Coding agent tools (summary)

| Group | Tools |
|-------|-------|
| **Files** | `file_read` · `file_write` · `file_create` · `file_patch` · **`editor`** (syntax-checked, undo) · **`multi_edit`** (atomic batch) · `list_dir` |
| **Search / code** | `grep` · `find` · **`lsp`** · `rename_symbol` · `codegraph_*` · `run_command` · **`run_tests`** · `typecheck` · `format` · `execute_ipython_cell` · `project` · `serve` |
| **VCS** | `git_status` / `git_diff` / `git_log` / `git_blame` · **`github_pr`** · `gitlab_mr_create` |
| **Integrations** | `jira_*` · `confluence_*` · `gitlab_*` · `email_*` · `web_fetch` / `web_crawl` (URL you supply — no web search) · `browse` · `mcp` · **`context_gather`** · resolvers |
| **Sandbox** | `ensure_runtime` · `mount_folder` / `unmount_folder` · `save_secret` |
| **Memory / learning** | `memory_lookup` / `memory_write` · `remember_rule` · `skill_search` / `learn_skill` · `workflow_search` / `learn_workflow` |
| **Progress** | **`plan_progress`** (live checklist for multi-part asks) |

Every tool with args, gating and per-agent access: **[docs/TOOLS.md](TOOLS.md)**.

Writes show a **diff**; risky commands and external writes are **approval-gated** by
default; blanket `git add -A` is refused; destructive deletes need confirmation.

## Configuration

Everything is configurable from the UI; env vars override at read time. Full annotated
list: **[.env.example](../.env.example)**. Quick hits:

```
AIFORGE_<ROLE>_PROVIDER / _MODEL / _BASE_URL   per-role model routing
AIFORGE_WORKSPACE_DIR            clamp file/exec to one dir (security)
AIFORGE_TOOL_POLICY              e.g. "run_command=ask,file_write=deny"
AIFORGE_EGRESS_ALLOW_HOSTS       CSV; seeds the sandbox's network allowlist on first start
AIFORGE_CAVE_MODE                1 = lean context for small local models
AIFORGE_PARALLEL_SUBTASKS(_MAX)  pipeline fan-out (default on, 4)
AIFORGE_PROJECT_ROUTES           routing file for tickets with no project (docs/PROJECT_ROUTES.md)
AIFORGE_ARTIFACT_MERGE=0         turn off the duplicate-merge sweep
AIFORGE_API_TOKEN                required to bind off loopback
JIRA_BASE_URL / JIRA_TOKEN       Jira (also in UI → Settings → Integrations)
CONFLUENCE_BASE_URL / _TOKEN     Confluence (same pattern; _USER ⇒ Basic auth)
```

Jira/Confluence **writes** are approval-gated; reads never prompt. Unconfigured tools degrade
cleanly (`*_not_configured` + a hint), never crash.

## Memory details

Memory is **scoped OKR briefs** — human-readable Markdown files under
`~/.aiforge/memory/`:

```
~/.aiforge/memory/
├── compacted/          the briefs — one per scope (OKR envelope:
│   ├── compacted-shared.md          Objective / Key Results / Facts / Links / Learnings)
│   ├── compacted-<repo>.md          · shared = global (cross-project)
│   └── compacted-<topic>.md         · <repo> = one project · <topic> = a theme
├── archive/            raw captures, folded + archived (reversible)
└── okf/                (marker only — the old node-DAG is consolidated out)
```

**How it fills:**
- The **Memory** page → **Add source** indexes a repo/docs folder (tree-sitter
  symbols + code/doc chunks + facts) for code context.
- Agents write learnings during runs; each chat **session** distils into briefs
  when it goes idle.
- **Seed a fresh machine** from agent-instruction files — a committed, repeatable
  command (works on hash **or** semantic; no CLAUDE.md needed on other boxes,
  their briefs come from migrated memory):
  ```bash
  # inside the sandbox (aiforge box shell), with the api stopped:
  aiforge-memory-instructions --clear --root <repos-dir>   # CLAUDE.md / AGENTS.md / GEMINI.md
  ```

**Recall** is hybrid + self-maintaining:
- **Search** (Memory page or the agents' `memory_lookup`) fuses semantic vector
  KNN (if installed) + keyword/BM25 + spell-correction, and **follows brief
  Links** to pull related briefs' full text. The API/UI split results into
  **vector** vs **markdown** groups.
- A **seed index** (TOC of every brief) is injected into the chat prompt so the
  agent knows what memory exists to query.
- Housekeeping runs nightly (02:00 local) + hourly: consolidation, **contradiction
  resolve** (a newer fact overwrites a stale contradicting one in any scope),
  cross-scope link mapping, and a graph-health **lint** (dangling links / orphans).
- A **hot cache** surfaces just-written facts immediately, before compaction.

The chat/coding agents recall this memory automatically ("memory-first") before
searching files.

## Project layout

```
aiforge_core/
  agents/         archetypes + agents.yaml (per-role tools / scopes / contracts)
  runtime/        chat agent, tools, memory wiring, guards, skills + rules
  orchestrator/   the ADK pipeline
  api/            FastAPI app + routes (port 8799)
  memory/         unified_query (vector + full-text + graph) + decay + store
  integrations/   optional lib adapters — thin seams, graceful without the lib
  net/ config/    egress allowlist + CA handling; providers, env, roles
  jobs/ recipes/ tickets/ workflows/ indexing/ observability/ llm/ cli/
packages/aiforge_memory/   standalone memory package (chunking, embeddings)
packages/aiforge_cli/      the `aiforge` terminal client (install + run: its README)
packages/aiforge_vscode/   the VS Code extension (build + install: its README)
web/              React UI
```

## Security rails

- **Workspace clamp** — `AIFORGE_WORKSPACE_DIR` confines file/exec to one dir.
- **Network** — `./run.sh` always enforces the egress allowlist for the internet (guarded by default; `--isolated` also cuts the host and LAN).
- **Mount approval** — widening the box's view of the host needs host-side approval.
- **Approval gate** — risky / `ask`-policy actions pause for Approve/Reject.
- **Delete guard** — destructive deletes refused unless explicitly confirmed.
- **Scope guard** — Doer edits blocked outside the ticket's `scope_allowlist_globs`.
- **Plan mode** — read-only; proposes a plan before any write.

### Off-loopback binds, reverse proxies and `/admin`

Binding non-loopback (`--host 0.0.0.0`) requires `AIFORGE_API_TOKEN` (or the explicit
`AIFORGE_ALLOW_UNAUTH_NONLOOPBACK=1` opt-out when you front it with your own
auth/tunnel); the check reads the real socket, so a bare `uvicorn --host 0.0.0.0` is
refused too. **If a reverse proxy on the same host fronts the API, also set
`AIFORGE_TRUST_LOOPBACK=0`** — otherwise every proxied request looks like `127.0.0.1`
and skips the token. `/admin` follows the same loopback-or-token rule; a remote caller
is refused even with a valid token.
