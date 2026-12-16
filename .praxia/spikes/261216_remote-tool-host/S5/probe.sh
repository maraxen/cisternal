#!/usr/bin/env bash
# S5 probe: does rsync, started without -e, run the first `ssh` on PATH as its remote shell?
# A fake ssh records its argv and exits 255; no network is touched.
set -u
d=$(mktemp -d)
mkdir -p "$d/bin"
cat > "$d/bin/ssh" <<SH
#!/usr/bin/env bash
echo "fake_ssh_argv: \$*" >> "$d/calls.log"
exit 255
SH
chmod +x "$d/bin/ssh"
unset RSYNC_RSH
PATH="$d/bin:$PATH" timeout 15 rsync -azP --timeout=60 "engaging:/nonexistent/log.out" "$d/out.txt" >/dev/null 2>&1
echo "rsync_rc=$?"
if [ -s "$d/calls.log" ]; then echo "fake_ssh_called=yes"; sed 's/^/  /' "$d/calls.log"; else echo "fake_ssh_called=no"; fi
rm -rf "$d"
