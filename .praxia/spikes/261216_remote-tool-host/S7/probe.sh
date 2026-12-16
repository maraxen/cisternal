#!/usr/bin/env bash
# S7 probe (C3): real OpenSSH through the remote-mode shim, with a titanix-like config that has
# ProxyJump and ControlMaster auto and no live master. A loopback TCP listener counts accept().
# Positive control: the same call WITHOUT the shim must reach the listener.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
d=$(mktemp -d)
mkdir -p "$d/shim"; cp "$HERE/shim_ssh" "$d/shim/ssh"; chmod +x "$d/shim/ssh"
PY=/home/marielle/projects/myxcel/.venv/bin/python
"$PY" - "$d" <<'PY' &
import socket, sys, time, os
d = sys.argv[1]
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 0)); s.listen(16); s.settimeout(0.2)
open(os.path.join(d, "port"), "w").write(str(s.getsockname()[1]))
n = 0; end = time.time() + 25
while time.time() < end and not os.path.exists(os.path.join(d, "stop")):
    try:
        c, _ = s.accept(); n += 1; c.close()
        open(os.path.join(d, "accepts"), "w").write(str(n))
    except socket.timeout:
        pass
open(os.path.join(d, "accepts"), "w").write(str(n))
PY
for _ in $(seq 50); do [ -f "$d/port" ] && break; sleep 0.1; done
P=$(cat "$d/port")
cat > "$d/ssh_config" <<EOF
Host jumpsim
  HostName 127.0.0.1
  Port $P
  ControlMaster auto
  ControlPath $d/cm-%r@%h:%p
  ControlPersist 8h
Host engagingsim
  HostName 127.0.0.1
  Port $P
  ProxyJump jumpsim
  ControlMaster auto
  ControlPath $d/cm-%r@%h:%p
  ControlPersist 8h
  ConnectTimeout 3
EOF
acc() { cat "$d/accepts" 2>/dev/null || echo 0; }
export SHIM_SSH_CONFIG="$d/ssh_config" SHIM_LOG="$d/shim.log"
for i in 1 2 3; do
  PATH="$d/shim:$PATH" timeout 10 ssh engagingsim true >/dev/null 2>&1; echo "shim_call_$i rc=$?"
done
PATH="$d/shim:$PATH" timeout 10 rsync -a "engagingsim:/tmp/x" "$d/x" >/dev/null 2>&1; echo "shim_rsync_rc=$?"
sleep 0.5; echo "accepts_through_shim=$(acc)"
echo "shim_spawns=$(wc -l < "$d/shim.log")"
# Positive control: real ssh, same config, no shim.
timeout 10 /usr/bin/ssh -F "$d/ssh_config" -o BatchMode=yes engagingsim true >/dev/null 2>&1; echo "control_rc=$?"
sleep 0.5; echo "accepts_after_control=$(acc)"
touch "$d/stop"; wait
rm -rf "$d"
