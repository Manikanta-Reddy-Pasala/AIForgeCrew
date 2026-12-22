#!/usr/bin/env bash
# Can AIForge READ mail here (Actions inbox)? Looks for an IMAP server and for
# Exchange's web service (EWS). Sends no login and changes nothing.
#
#     bash tools/email-read-check.sh                    # server from the saved settings
#     bash tools/email-read-check.sh corp.com           # another mail domain
#     bash tools/email-read-check.sh corp.com HOST ...  # and extra server names to try
set -uo pipefail
case "${1:-}" in -*) sed -n '2,8s/^# \{0,1\}//p' "$0"; exit 2 ;; esac
command -v curl >/dev/null || { echo "curl is needed: sudo apt install curl"; exit 1; }

smtp=""; domain="${1:-}"; shift || true
if [[ -z "$domain" ]]; then
  smtp="$(curl -s -m 5 --noproxy '*' "http://127.0.0.1:${AIFORGE_PORT:-8799}/api/integrations/email" \
          | sed -n 's/.*"smtp_host": *"\([^"]*\)".*/\1/p')"
  domain="${smtp#*.}"
  [[ "$domain" == *.* ]] || domain="$smtp"
fi
[[ "$domain" =~ ^[A-Za-z0-9.-]+$ ]] \
  || { echo "No saved mail server found. Run: bash tools/email-read-check.sh YOUR-MAIL-DOMAIN"; exit 1; }

hosts=("$@"); [[ -n "$smtp" ]] && hosts+=("$smtp")
for n in imap mail outlook webmail owa exchange autodiscover smtp; do hosts+=("$n.$domain"); done
mapfile -t hosts < <(printf '%s\n' "${hosts[@]}" | awk '!seen[$0]++')

imap_greets() {   # $1 host, $2 port: the server's "* OK" greeting, no login
  local out
  if [[ "$2" == 993 ]]; then
    out="$(curl -sk -m 6 --noproxy '*' -v "imaps://$1:993/" -X NOOP 2>&1)"
  else
    out="$(curl -s -m 6 --noproxy '*' -v "imap://$1:143/" -X NOOP 2>&1)"
  fi
  grep -q '^< \* OK' <<<"$out"
}

echo "Checking how mail can be read at $domain (a minute or two)..."
imap=(); ews=()
for h in "${hosts[@]}"; do
  if ! getent hosts "$h" >/dev/null 2>&1; then echo "  $h: no such name"; continue; fi
  found=""
  for p in 993 143; do
    imap_greets "$h" "$p" && { imap+=("$h port $p"); found+=" IMAP:$p"; }
  done
  # 401 = the service is there and asks for a login.
  head="$(curl -skI -m 6 --noproxy '*' "https://$h/EWS/Exchange.asmx" 2>/dev/null | tr -d '\r')"
  if grep -qE '^HTTP/[0-9.]+ 401' <<<"$head"; then
    auth="$(sed -n 's/^[Ww][Ww][Ww]-[Aa]uthenticate: *\([A-Za-z]*\).*/\1/p' <<<"$head" | sort -u | paste -sd, -)"
    ews+=("https://$h/EWS/Exchange.asmx (login: ${auth:-unknown})"); found+=" EWS"
  fi
  echo "  $h:${found:- exists, no IMAP or EWS}"
done

echo; echo "================ RESULT ================"
((${#imap[@]})) && printf 'IMAP FOUND: %s\n' "${imap[@]}"
((${#ews[@]})) && printf 'EWS FOUND: %s\n' "${ews[@]}"
if ((${#imap[@]} + ${#ews[@]} == 0)); then
  echo "NOTHING FOUND under the usual names. In Outlook on Windows: hold Ctrl, right-click"
  echo "the Outlook icon near the clock, 'Test E-mail AutoConfiguration', and look for the"
  echo "EWS / Availability Service URL. Then: bash tools/email-read-check.sh $domain THAT-SERVER"
  exit 1
fi
