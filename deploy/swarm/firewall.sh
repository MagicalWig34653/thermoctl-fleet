#!/usr/bin/env bash
# Closes Fleet's published port for everyone but the reverse proxy (the port speaks plain HTTP).
# Not part of Todolino's deploy template: Fleet-specific. It touches only that port, never SSH.
#
#   deploy/swarm/firewall.sh apply --proxy IP[,IP/Netz]|lokal [--port N[,N]]   set the rule (kept after a reboot)
#                              if that fails, the rule from before stays in force
#   deploy/swarm/firewall.sh status     is it set, and how many packets were turned away
#   deploy/swarm/firewall.sh remove     open the port again
#   deploy/swarm/firewall.sh proxy      the address the rule lets through
#   deploy/swarm/firewall.sh port       the port(s) the rule closes (two while PUBLISHED_PORT changes)
#   deploy/swarm/firewall.sh dropped    number of packets turned away
#
# Each swarm node needs it: run `apply` on every node. `lokal` = the proxy runs on this machine.
set -euo pipefail

SBIN="${FLEET_FIREWALL_SBIN:-/usr/local/sbin}"
UNITS="${FLEET_FIREWALL_UNITS:-/etc/systemd/system}"
SYSTEMD="${FLEET_FIREWALL_SYSTEMD:-/run/systemd/system}"
NAME=thermoctl-fleet-firewall
SCRIPT="$SBIN/$NAME"
UNIT="$UNITS/$NAME.service"
CHAIN=FLEET-FIREWALL
export PATH="$PATH:/usr/sbin:/sbin"

die() { echo "Fehler: $*" >&2; exit 1; }
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }

command="${1:-}"; [ $# = 0 ] || shift
PROXY=""; PORT=28000
while [ $# -gt 0 ]; do
  case "$1" in
    --proxy) [ $# -ge 2 ] || die "--proxy braucht eine Adresse"; PROXY="$2"; shift 2 ;;
    --port) [ $# -ge 2 ] || die "--port braucht eine Zahl"; PORT="$2"; shift 2 ;;
    *) die "unbekannte Option: $1" ;;
  esac
done

installed() { # key -> value from the header of the installed script
  [ -f "$SCRIPT" ] || return 0
  sed -n "s/^# $1=//p" "$SCRIPT"
}

case "$command" in
  proxy|port) installed "$command"; exit 0 ;;
  -h|--help|help) usage; exit 0 ;;
  apply|status|remove|dropped) ;;
  *) usage >&2; exit 64 ;;
esac

if [ "$command" = apply ]; then
  [[ "$PORT" =~ ^[0-9]{1,5}(,[0-9]{1,5})*$ ]] || die "Port 1-65535, nicht '$PORT'"
  for port in ${PORT//,/ }; do
    { [ "$port" -ge 1 ] && [ "$port" -le 65535 ]; } || die "Port 1-65535, nicht '$port'"
  done
  [[ "$PROXY" == lokal || "$PROXY" == local || "$PROXY" =~ ^[0-9a-fA-F.:/,]+$ ]] ||
    die "Proxy als IP-Adresse oder Netz (mehrere mit Komma) oder 'lokal' angeben: --proxy 192.168.1.5"
  [[ ! "$PROXY" =~ /(0+|0\.0\.0\.0|::)(,|$) ]] || die "Ein Netz mit /0 lässt alle durch; die Adresse des Proxys angeben."
  [ "$PROXY" != local ] || PROXY=lokal
fi

# Firewall rules need root; `dropped` too (the counters are not readable otherwise).
if [ "${FLEET_FIREWALL_AS_ROOT:-}" != 1 ] && [ "$(id -u)" != 0 ]; then
  command -v sudo >/dev/null 2>&1 || die "Root-Rechte nötig: als root ausführen."
  args=("$command"); [ "$command" != apply ] || args+=(--proxy "$PROXY" --port "$PORT")
  flags=(); [ -t 0 ] || flags=(-n) # without a terminal never wait for a password
  exec sudo ${flags[@]+"${flags[@]}"} -- bash "$0" "${args[@]}"
fi
command -v iptables >/dev/null 2>&1 || die "iptables fehlt auf diesem Rechner."

families() { # the tools that work here
  local ipt
  for ipt in iptables ip6tables; do
    if command -v "$ipt" >/dev/null 2>&1 && "$ipt" -w -nL >/dev/null 2>&1; then echo "$ipt"; fi
  done
}
unhook() { # ipt target: remove every jump into that chain (any port from earlier runs)
  local ipt="$1" chain rule
  for chain in DOCKER-USER INPUT; do
    while IFS= read -r rule; do
      case "$rule" in
        *"-j $2") read -ra parts <<< "${rule#-A }"; "$ipt" -w -D "${parts[@]}" ;;
      esac
    done < <("$ipt" -w -S "$chain" 2>/dev/null || true)
  done
}
dropped() {
  local ipt n total=0
  for ipt in $(families); do
    n="$("$ipt" -w -nvxL "$CHAIN" 2>/dev/null | awk '$3 == "DROP" { s += $1 } END { print s + 0 }')"
    total=$((total + n))
  done
  echo "$total"
}
swap() { # ipt: the finished chain $CHAIN-NEW takes the place of $CHAIN
  unhook "$1" "$CHAIN"
  "$1" -w -F "$CHAIN" 2>/dev/null || true
  "$1" -w -X "$CHAIN" 2>/dev/null || true
  "$1" -w -E "$CHAIN-NEW" "$CHAIN"
}
adopt() { # ipt: $CHAIN-NEW gets every jump $CHAIN still has, so removing $CHAIN then opens nothing
  local chain rule
  for chain in DOCKER-USER INPUT; do
    while IFS= read -r rule; do
      case "$rule" in
        *"-j $CHAIN") read -ra parts <<< "${rule#-A }"; parts[${#parts[@]}-1]="$CHAIN-NEW"; "$1" -w -I "${parts[@]}" ;;
      esac
    done < <("$1" -w -S "$chain" 2>/dev/null || true)
  done
}
interrupted() { # ipt: a run stopped between hooking the new chain (only ever a complete one) and renaming it
  { "$1" -w -S DOCKER-USER; "$1" -w -S INPUT; } 2>/dev/null | grep -q -- "-j $CHAIN-NEW\$"
}
hooked() { iptables -w -S DOCKER-USER 2>/dev/null | grep -q -- "-j $CHAIN"; }

case "$command" in
  dropped) dropped ;;
  status)
    if [ -f "$SCRIPT" ] && hooked; then
      echo "Regel aktiv: Port $(installed port) nur für den Proxy ($(installed proxy)) und diesen Rechner."
      echo "Seit dem Setzen abgewiesen: $(dropped) Pakete (abgewiesen: $(dropped))."
    else
      echo "Auf diesem Rechner ist keine Regel für Fleet aktiv."; exit 1
    fi ;;
  remove)
    for ipt in $(families); do
      for chain in "$CHAIN" "$CHAIN-NEW"; do
        unhook "$ipt" "$chain"
        "$ipt" -w -F "$chain" 2>/dev/null || true
        "$ipt" -w -X "$chain" 2>/dev/null || true
      done
    done
    if [ -d "$SYSTEMD" ] && [ -f "$UNIT" ]; then systemctl disable "$NAME.service" >/dev/null 2>&1 || true; fi
    rm -f -- "$SCRIPT" "$UNIT"
    echo "Regel entfernt: der Port ist wieder offen." ;;
  apply)
    iptables -w -nL DOCKER-USER >/dev/null 2>&1 ||
      die "Die Docker-Kette DOCKER-USER fehlt. Läuft Docker auf diesem Rechner mit iptables?"
    mkdir -p "$SBIN"
    # shellcheck disable=SC2016 # the lines are written into the installed script as they are
    {
      printf '#!/usr/bin/env bash\n# Written by deploy/swarm/firewall.sh; change it there.\n'
      printf '# port=%s\n# proxy=%s\n' "$PORT" "$PROXY"
      printf 'set -eu\nexport PATH="$PATH:/usr/sbin:/sbin"\nCHAIN=%s\n' "$CHAIN"
      declare -f families unhook swap adopt interrupted
      # A new chain is built next to the one in force; only when it is complete for IPv4 and IPv6 does it take
      # over. So a rule that cannot be set (`set -e`) leaves the port as closed as it was.
      echo 'for ipt in $(families); do'
      echo '  ! interrupted "$ipt" || { adopt "$ipt"; swap "$ipt"; }'
      echo '  "$ipt" -w -N "$CHAIN-NEW" 2>/dev/null || "$ipt" -w -F "$CHAIN-NEW"'
      # this machine and its containers (the health check, a proxy running here)
      echo '  for i in lo docker0 docker_gwbridge br-+; do "$ipt" -w -A "$CHAIN-NEW" -i "$i" -j RETURN; done'
      if [ "$PROXY" != lokal ]; then
        IFS=, read -ra addresses <<< "$PROXY"
        for address in "${addresses[@]}"; do
          [ -n "$address" ] || continue
          case "$address" in *:*) family=ip6tables ;; *) family=iptables ;; esac
          printf '  [ "$ipt" != %s ] || "$ipt" -w -A "$CHAIN-NEW" -s %s -j RETURN\n' "$family" "$address"
        done
      fi
      echo '  "$ipt" -w -A "$CHAIN-NEW" -j DROP'
      echo 'done'
      echo 'for ipt in $(families); do'
      # published by Docker (DNAT, hence the original port) or listening on the host itself
      for port in ${PORT//,/ }; do
        printf '  ! "$ipt" -w -nL DOCKER-USER >/dev/null 2>&1 ||\n'
        printf '    "$ipt" -w -I DOCKER-USER -p tcp -m conntrack --ctorigdstport %s --ctdir ORIGINAL -j "$CHAIN-NEW"\n' "$port"
        printf '  "$ipt" -w -I INPUT -p tcp --dport %s -j "$CHAIN-NEW"\n' "$port"
      done
      echo '  swap "$ipt"'
      echo 'done'
    } > "$SCRIPT.new"
    chmod 755 "$SCRIPT.new"
    # Installed (and so run after a reboot) only once it has worked.
    if ! "$SCRIPT.new"; then
      rm -f -- "$SCRIPT.new"
      [ ! -f "$SCRIPT" ] || die "Die Regel ließ sich nicht setzen (Meldung darüber); die bisherige Regel bleibt in Kraft."
      die "Die Regel ließ sich nicht setzen (Meldung darüber); es ist keine Regel gesetzt."
    fi
    mv -- "$SCRIPT.new" "$SCRIPT"
    if [ -d "$SYSTEMD" ]; then
      mkdir -p "$UNITS"
      cat > "$UNIT" <<EOF
[Unit]
Description=thermoctl fleet: port $PORT only for the reverse proxy
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$SCRIPT

[Install]
WantedBy=multi-user.target docker.service
EOF
      systemctl daemon-reload
      systemctl enable "$NAME.service" >/dev/null 2>&1 && systemctl restart "$NAME.service" ||
        echo "WARNUNG: die Regel ist gesetzt, aber der Dienst $NAME ließ sich nicht einschalten; nach einem Neustart fehlt sie." >&2
    else
      echo "WARNUNG: ohne systemd fehlt die Regel nach einem Neustart; dann $SCRIPT erneut ausführen." >&2
    fi
    echo "Regel gesetzt: Port $PORT nur noch für den Proxy ($PROXY) und diesen Rechner." ;;
esac
