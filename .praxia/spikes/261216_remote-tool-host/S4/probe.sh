#!/usr/bin/env bash
# S4 probe: a "mux-only" ssh call. With a dead control socket and ProxyCommand=false, does ssh
# fail without any TCP connect? Host 127.0.0.1, empty config. No remote host is contacted.
set -u
d=$(mktemp -d)
sock="$d/dead.sock"
/home/marielle/projects/myxcel/.venv/bin/python - "$sock" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.close()
PY
for cm in no auto; do
  out=$(timeout 15 ssh -F /dev/null -v -o BatchMode=yes -o ControlMaster=$cm -o ControlPath="$sock" \
        -o ProxyCommand=false 127.0.0.1 true 2>&1)
  rc=$?
  echo "controlmaster=$cm ssh_rc=$rc"
  echo "$out" | rg -e "Control socket|Connecting to|proxy command|mux_client|Connection closed|kex_exchange" \
    | sed "s/^/  ssh_line[$cm]: /" | head -8
  if echo "$out" | rg -q "Connecting to 127.0.0.1 \[127.0.0.1\] port"; then
    echo "  tcp_connect[$cm]=yes"
  else
    echo "  tcp_connect[$cm]=no"
  fi
done
rm -rf "$d"
