#!/usr/bin/env bash
# S8 probe (C7): a ControlMaster whose path to the host hangs. The loopback sshd's session
# processes are frozen with SIGSTOP. With ServerAliveInterval=1 and ServerAliveCountMax=3, does the
# master exit by itself within ~10 s so that `ssh -O check` then fails? What does a mux call do
# while the path hangs (before the master gives up)? Loopback only.
set -u
d=$(mktemp -d)
P=$((20000 + RANDOM % 20000))
ssh-keygen -q -t ed25519 -N '' -f "$d/hostkey"; ssh-keygen -q -t ed25519 -N '' -f "$d/userkey"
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
  ServerAliveInterval 1
  ServerAliveCountMax 3
EOF
/usr/sbin/sshd -f "$d/sshd_config" || { echo "sshd_start=failed"; exit 0; }
sleep 0.5
/usr/bin/ssh -F "$d/ssh_config" -o ControlMaster=yes -fN sim 2>/dev/null; echo "master_rc=$?"
/usr/bin/ssh -F "$d/ssh_config" -O check sim >/dev/null 2>&1; echo "check_before_hang_rc=$?"
lp=$(cat "$d/sshd.pid")
kids=$(pgrep -P "$lp" | tr '\n' ' ')
for k in $kids; do kill -STOP "$k"; for g in $(pgrep -P "$k"); do kill -STOP "$g"; done; done
echo "frozen_session_procs=$(echo $kids | wc -w)"
t0=$(date +%s)
timeout 3 /usr/bin/ssh -F "$d/ssh_config" -o BatchMode=yes -o ControlMaster=no -o ProxyCommand=false sim true >/dev/null 2>&1
echo "mux_call_during_hang_rc=$?"
gone=never
for i in $(seq 1 20); do
  if ! /usr/bin/ssh -F "$d/ssh_config" -O check sim >/dev/null 2>&1; then gone=$(( $(date +%s) - t0 )); break; fi
  sleep 1
done
echo "master_gone_after_s=$gone"
for k in $kids; do kill -CONT "$k" 2>/dev/null; kill "$k" 2>/dev/null; done
kill "$lp" 2>/dev/null
rm -rf "$d"
