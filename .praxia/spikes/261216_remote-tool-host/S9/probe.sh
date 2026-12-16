#!/usr/bin/env bash
# S9 probe (A5 recount, grep -cF): with a LIVE ControlMaster to a loopback sshd, do calls through the remote-mode shim
# (ControlMaster=no, ProxyCommand=false, BatchMode=yes) run over the master without new TCP
# connections, including rsync? After the master exits, do they fail without a new connection?
# Loopback only: an unprivileged sshd on 127.0.0.1 with throwaway keys.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
d=$(mktemp -d)
P=$((20000 + RANDOM % 20000))
mkdir -p "$d/shim"; cp "$HERE/shim_ssh" "$d/shim/ssh"; chmod +x "$d/shim/ssh"
ssh-keygen -q -t ed25519 -N '' -f "$d/hostkey"
ssh-keygen -q -t ed25519 -N '' -f "$d/userkey"
cp "$d/userkey.pub" "$d/authorized_keys"
cat > "$d/sshd_config" <<EOF
Port $P
ListenAddress 127.0.0.1
HostKey $d/hostkey
AuthorizedKeysFile $d/authorized_keys
PidFile $d/sshd.pid
UsePAM no
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
LogLevel VERBOSE
EOF
cat > "$d/ssh_config" <<EOF
Host sim
  HostName 127.0.0.1
  Port $P
  User $(id -un)
  IdentityFile $d/userkey
  IdentitiesOnly yes
  UserKnownHostsFile $d/known_hosts
  StrictHostKeyChecking no
  ControlMaster auto
  ControlPath $d/cm.sock
  ControlPersist 60
EOF
/usr/sbin/sshd -f "$d/sshd_config" -E "$d/sshd.log" || { echo "sshd_start=failed"; exit 0; }
sleep 0.5
conns() { /usr/bin/grep -cF "Connection from 127.0.0.1" "$d/sshd.log" 2>/dev/null; true; }
echo "conns_before_master=$(conns)"
/usr/bin/ssh -F "$d/ssh_config" -o ControlMaster=yes -fN sim; echo "master_rc=$?"
sleep 0.3
echo "conns_after_master=$(conns)"
export SHIM_SSH_CONFIG="$d/ssh_config" SHIM_LOG="$d/shim.log"
for i in 1 2 3; do
  out=$(PATH="$d/shim:$PATH" ssh sim echo via-mux-$i 2>&1); echo "shim_call_$i rc=$? out=$out"
done
echo "payload" > "$d/src.txt"
PATH="$d/shim:$PATH" rsync -a "sim:$d/src.txt" "$d/dst.txt" >/dev/null 2>&1; echo "shim_rsync_rc=$? copied=$( [ -f "$d/dst.txt" ] && cat "$d/dst.txt")"
echo "conns_after_shim_calls=$(conns)"
/usr/bin/ssh -F "$d/ssh_config" -O exit sim >/dev/null 2>&1; sleep 0.3
out=$(PATH="$d/shim:$PATH" ssh sim echo after-exit 2>&1); echo "shim_after_master_exit rc=$? out=$(echo "$out" | tail -1)"
echo "conns_final=$(conns)"
echo "shim_spawns=$(wc -l < "$d/shim.log")"
kill "$(cat "$d/sshd.pid")" 2>/dev/null
rm -rf "$d"
