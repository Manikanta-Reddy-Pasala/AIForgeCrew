#!/usr/bin/env bash
# Why does email not work? Checks every step — code version, containers,
# settings, DNS, ports, allowlist, encryption, login — and says what to fix.
# Run it on the machine where you run ./run.sh (on Windows: inside WSL):
#
#     bash tools/email-doctor.sh                     # the saved settings
#     bash tools/email-doctor.sh smtp.corp.com 25    # another server / port
#
# Changes nothing, sends no mail, never prints a password. The report is also
# written to /tmp/aiforge-email-report.txt (it does name your mail server).
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
PY=tools/email_doctor.py
REPORT="${AIFORGE_EMAIL_REPORT:-/tmp/aiforge-email-report.txt}"
HOST_ARG="${1:-}"; PORT_ARG="${2:-}"
[[ "$HOST_ARG" == -* || ( -n "$PORT_ARG" && ! "$PORT_ARG" =~ ^[0-9]+$ ) ]] \
  && { sed -n '2,11s/^# \{0,1\}//p' "$0"; exit 2; }

say() { echo "  [$1] $2"; }
fix() { echo "  FIX: $1"; }
marks() { sed -n "s/^@@$1 //p" "$OUT" | tail -1; }     # facts the probes left
val() { marks "$1" | tr ' ' '\n' | sed -n "s/^$2=//p"; }

D=()
find_docker() {
  command -v docker >/dev/null 2>&1 || return 1
  docker info >/dev/null 2>&1 && { D=(docker); return 0; }
  sudo docker info >/dev/null 2>&1 && { D=(sudo docker); return 0; }
  return 1
}
running() { [[ "$("${D[@]}" inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" == true ]]; }
same_file() {   # $1 container, $2 path in it, $3 file here
  "${D[@]}" exec "$1" cat "$2" 2>/dev/null | cmp -s - "$3"
}

check_all() {
  echo "AIForge email doctor — $(date '+%F %T %Z')"
  echo; echo "== 1. code"
  echo "  commit: $(git log -1 --format='%h %cd %s' --date=short 2>/dev/null || echo unknown) (branch $(git branch --show-current 2>/dev/null))"
  if [[ ! -f aiforge_core/net/mail_exit.py ]]; then
    fix "this checkout is older than the email fix: git checkout main && git pull && ./run.sh"
  fi
  local remote
  remote="$(GIT_TERMINAL_PROMPT=0 timeout 15 git ls-remote origin refs/heads/main 2>/dev/null | cut -f1)"
  if [[ -z "$remote" ]]; then say "!!" "could not ask the remote for the latest version"
  elif git merge-base --is-ancestor "$remote" HEAD 2>/dev/null; then say OK "up to date with main"
  else fix "this checkout is behind main: git checkout main && git pull && ./run.sh"; fi

  echo; echo "== 2. containers"
  local box=0
  if ! find_docker; then
    say XX "docker is not usable from this shell"
    fix "start Docker (on Windows run this inside WSL), then ./run.sh"
  elif ! running aiforge; then
    say XX "the 'aiforge' container is not running"
    fix "./run.sh"
  else
    box=1
    "${D[@]}" ps -a --filter name=aiforge --format '  {{.Names}}: {{.Status}}'
    if same_file aiforge /opt/aiforge-src/aiforge_core/runtime/tools/email_tool.py aiforge_core/runtime/tools/email_tool.py \
       && same_file aiforge /opt/aiforge-src/aiforge_core/net/mail_exit.py aiforge_core/net/mail_exit.py; then
      say OK "the box runs this checkout's email code"
    else
      say XX "the box runs different email code than this checkout"
      fix "rebuild and restart the box: ./run.sh"
    fi
    if "${D[@]}" exec aiforge grep -rqs "internal relay without login" /var/lib/aiforge/app/web/dist; then
      say OK "the web page is the new one"
    else
      say XX "the web page is an OLD build (no 'No encryption' checkbox)"
      fix "./run.sh --rebuild-web, then reload the page with Ctrl+Shift+R"
    fi
    if running aiforge-ssh-egress; then
      if same_file aiforge-ssh-egress /app/ssh-egress.py docker/isolated/ssh-egress.py; then
        say OK "the mail exit is the new one"
      else
        say XX "the mail exit (aiforge-ssh-egress) is an old build"
        fix "./run.sh (it rebuilds the exit)"
      fi
      echo "  mail ports open in the exit: $("${D[@]}" exec aiforge-ssh-egress printenv AIFORGE_MAIL_PORTS 2>/dev/null || echo default)"
    else
      say "!!" "no mail exit is running (needed in guarded / isolated mode)"
    fi
  fi

  if [[ $box == 1 ]]; then
    echo; echo "== 3. inside the box"
    local py=/var/lib/aiforge/app/.venv/bin/python
    "${D[@]}" exec aiforge test -x "$py" || py=python3
    # As the app's own user: root would leave root-owned files in ~/.aiforge.
    "${D[@]}" exec -i -u "$("${D[@]}" exec aiforge sh -c 'echo "$AIFORGE_APP_UID:$AIFORGE_APP_GID"')" \
      aiforge "$py" - box < "$PY" 2>&1
  fi

  sleep 1    # what was printed reaches $OUT through tee
  local host="${HOST_ARG:-$(val conf host)}" port="${PORT_ARG:-$(val conf port)}"
  [[ "$host" == - ]] && host=""
  port="${port:-25}"
  if [[ -z "$host" ]]; then
    echo; say "!!" "no mail server known: run  bash tools/email-doctor.sh SMTP_HOST PORT"
    return
  fi
  echo; echo "== 4. from this machine: $host"
  if command -v python3 >/dev/null 2>&1; then python3 "$PY" probe machine "$host" "$port" 2>&1
  else say "!!" "no python3 here — skipped"; fi
  if [[ $box == 1 ]] && running aiforge-ssh-egress; then
    echo; echo "== 5. from the mail exit container: $host"
    "${D[@]}" exec -i aiforge-ssh-egress python3 - probe exit "$host" "$port" < "$PY" 2>&1
  fi
  echo; echo "== 6. where it breaks"
  compare "$host"
}

compare() {   # the host's view against the exit's
  local host="$1" m_dns m_smtp e_dns e_smtp
  sleep 1
  m_dns="$(val machine dns)"; m_smtp="$(val machine smtp)"
  e_dns="$(val exit dns)"; e_smtp="$(val exit smtp)"
  if grep -q '^@@test ok' "$OUT"; then
    say OK "AIForge connects to the mail server"
  elif [[ "$m_dns" == fail && "$e_dns" != ok ]]; then
    fix "$host does not resolve on this machine: check the spelling, connect the VPN, or ask IT for the server name. On WSL, also try in Windows PowerShell: Resolve-DnsName $host — if that works, WSL's DNS is the problem (set nameserver in /etc/resolv.conf)."
  elif [[ "$m_smtp" == no && "$e_smtp" != yes ]]; then
    fix "$host resolves but no mail port (25/465/587) answers: a firewall or VPN blocks it, or it is not the mail server. Ask IT which host and port this machine may use."
  elif [[ "$m_dns" == ok && "$e_dns" == fail ]]; then
    fix "docker cannot resolve $host but this machine can: put your company DNS server in /etc/docker/daemon.json — {\"dns\": [\"<DNS server IP>\"]} — restart docker, then ./run.sh"
  elif [[ "$m_smtp" == yes && "$e_smtp" == no ]]; then
    fix "this machine reaches the mail server but docker containers do not: VPN routing or a firewall blocks docker. Use the default guarded mode (./run.sh --guarded), or ask IT."
  else
    say OK "the mail server is reachable; what remains is in the FIX lines above"
  fi
}

OUT="$(mktemp)" || exit 1
trap 'rm -f "$OUT"' EXIT
check_all > >(tee "$OUT" | grep --line-buffered -v '^@@') 2>&1
sleep 1      # let tee finish
summary() {
  echo; echo "================ RESULT ================"
  if grep -q '^  FIX: ' "$OUT"; then
    echo "Do these in order, then run this again:"
    sed -n 's/^  FIX: //p' "$OUT" | awk '!seen[$0]++ {printf "  %d. %s\n", ++n, $0}'
  elif grep -q '^@@test ok' "$OUT"; then
    echo "Email works: connection, login and sender were accepted."
  else
    echo "No cause found — send the report."
  fi
}
summary | tee -a "$OUT"
( umask 077; rm -f "$REPORT"; grep -v '^@@' "$OUT" > "$REPORT" ) \
  && echo "Report: $REPORT (names your mail server; no passwords)"
! grep -q '^  FIX: ' "$OUT"
