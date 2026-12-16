#!/usr/bin/env bash
# S3 probe: does `ssh -O check` on a dead control socket open a fresh connection?
# A unix socket file is bound then closed, so nothing listens on it. Host is 127.0.0.1 with an
# empty config (-F /dev/null); -v shows whether ssh tries "Connecting to". No remote host is used.
set -u
d=$(mktemp -d)
sock="$d/dead.sock"
/home/marielle/projects/myxcel/.venv/bin/python - "$sock" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.close()
PY
ls -l "$sock" | awk '{print "socket_file_type=" substr($1,1,1)}'
out=$(timeout 15 ssh -F /dev/null -v -O check -o ControlPath="$sock" 127.0.0.1 2>&1)
rc=$?
echo "ssh_rc=$rc"
echo "$out" | grep -E "Control socket|Connecting to|mux_client|No such|refused" | sed 's/^/ssh_line: /' | head -10
if echo "$out" | grep -q "Connecting to"; then echo "opened_connection=yes"; else echo "opened_connection=no"; fi
rm -rf "$d"
