---
title: Owner runbook for the titanix tool host (tools.praxia.systems)
description: Numbered owner steps to deploy the cisternal gateway and myxcel remote mode on titanix behind Cloudflare Access, with the config template and the checks that answer A15-A20 and A39-A41.
status: active
date: '261216'
task_id: 261216_remote-tool-host
---

# Owner runbook: titanix tool host

Spec: `.praxia/docs/specs/261216_remote-tool-host.md`. Order follows Task 7 step 4 and Task 8.
Do not start before the praxia ledger server's first deploy (D1).

## Rules

- **Who runs what.** Every step that runs as the `praxia-tools` account is **Owner**. That account
  holds every secret, so no agent ever runs as it. **Agent may** appears only for work in a repo
  checkout (for example running the unit tests in the cisternal worktree), never as the account.
- **How to enter the account.** Use this once, and use it for every account step after:

  ```bash
  sudo machinectl shell praxia-tools@
  ```

  Fallback, if `machinectl` is unavailable. The bus and runtime directory must be set by hand:

  ```bash
  sudo -iu praxia-tools
  export XDG_RUNTIME_DIR=/run/user/$(id -u)
  export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus
  ```

  Without them, `systemctl --user` fails.
- **Never paste into an agent session:** the Access audience tag, the Gemini client registration
  output (it contains a client secret), the tunnel token, the Engaging key, or any Duo or Cloudflare
  login material. If one is pasted, rotate it.
- **Expect lines.** Each step ends with what to expect. If the output differs, stop and fix that
  step before going on.
- **Paths.** Use `$HOME` in commands. `$XDG_STATE_HOME` is usually unset, so every command that
  needs it writes `${XDG_STATE_HOME:-$HOME/.local/state}`.

## Versions to pin

- `cloudflared` **2025.4.0 or later**. `--token-file` is for remotely-managed tunnels only, and a
  local config file has no effect on a dashboard-managed token tunnel.
- `myxcel` **0.4.0 or later**: the release with remote mode, the maintenance `start` and `timezone`
  fields (FR-11), and the cluster tools.
- `cisternal` at the release that contains `cisternal-gateway` (this spec).

---

## Step 1. Create the dedicated account and run the precondition gate (D5)

**Owner.** Run from your own terminal, with `sudo`.

```bash
# A normal account (no --system), so lingering and user units work. It is kept out of sudo and
# docker, and its password is locked, so nobody can log in with a password. Enter it with
# machinectl (see the rules), never with su.
sudo useradd --create-home --home-dir /home/praxia-tools --shell /bin/bash praxia-tools
sudo passwd -l praxia-tools
sudo loginctl enable-linger praxia-tools
sudo chmod 700 /home/praxia-tools
```

Run the precondition gate (spec Task 8 step 2). Every check must pass before any other step:

```bash
id -nG praxia-tools                                   # must not list sudo or docker
stat -c %a /home/praxia-tools                         # must print 700
sudo -u solab test -r /home/praxia-tools/.ssh/engaging_titanix && echo LEAK || echo ok
sudo -l -U solab                                      # no rule may run commands as praxia-tools
comm -12 <(id -G solab | tr ' ' '\n' | sort) <(id -G praxia-tools | tr ' ' '\n' | sort)   # prints nothing
pgrep -u praxia-tools -f jobwatch || echo none        # must print none
```

Repeat the `sudo -l -U` and `comm` checks for each CI runner user (A29). List the runner users with
`systemctl --user show -p User` on each runner unit.

**Expect:** no `sudo` or `docker` group, mode `700`, `ok`, no runas rule to `praxia-tools`, an empty
shared-group set, and `none`. This key check passes here only because the key does not exist yet.
It is repeated after step 4, when the key exists.

## Step 2. Enter the account, create the config directories, install the tools

**Owner.** Enter the account as shown in the rules.

Create the directories before anything writes into them (mode `0700`):

```bash
install -d -m 700 "$HOME/.config/cisternal-gateway" "$HOME/.config/myxcel" \
  "$HOME/.config/systemd/user" "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
```

First, install `uv` for the account. Nothing else in this step works without it. Verify the
installer's checksum, or download the pinned release by hand, as for cloudflared:

```bash
curl -LsSf https://astral.sh/uv/install.sh -o "$HOME/uv-install.sh"   # read it, check its checksum
sh "$HOME/uv-install.sh" && rm "$HOME/uv-install.sh"
export PATH="$HOME/.local/bin:$PATH"                                   # or open a new shell
uv --version                                                           # Expect: a version line
```

Install cisternal from PyPI at a pinned version. The gateway needs its extra, which pins the fastmcp
and mcp versions it was checked against (`cisternal[gateway]`):

```bash
uv tool install --python 3.13 "cisternal[gateway]==<PINNED_VERSION>"
```

myxcel is a private repository and is **not on PyPI**. Never install it by name: anyone could publish
a package called `myxcel`. Build the wheel from the release tag on your own machine, where you already
have access to the repository, so this account needs no GitHub credential:

```bash
# on your own machine
git clone --depth 1 --branch v<MYXCEL_VERSION> git@github.com:maraxen/myxcel.git myxcel-release
uv build --wheel --out-dir myxcel-wheel myxcel-release
sha256sum myxcel-wheel/*.whl                              # keep this value
scp myxcel-wheel/*.whl titanix:/tmp/
```

```bash
# on titanix, in the praxia-tools account
sha256sum /tmp/myxcel-<MYXCEL_VERSION>-py3-none-any.whl   # Expect: the same value
uv tool install --python 3.13 /tmp/myxcel-<MYXCEL_VERSION>-py3-none-any.whl
```

Check them:

```bash
myxcel --version                     # Expect: 0.4.0 or later (min_version, checked by hand)
"$HOME/.local/bin/cisternal-gateway" --help   # Expect: the serve subcommand
```

If `~/.local/bin` is not on the account's `PATH`, the commands above still work with the full path.
The gateway unit sets its own `PATH` (step 12).

## Step 3. Write the account's myxcel profile for Engaging

**Owner.** Create `$HOME/.config/myxcel/engaging.toml`. Use `umask 077` first so the file is never
readable by others, then check the mode.

```bash
umask 077
$EDITOR "$HOME/.config/myxcel/engaging.toml"
```

```toml
schema_version = 1                    # myxcel's CURRENT_SCHEMA_VERSION; a mismatch refuses to load
remote = "engaging"
host = "orcd-login.mit.edu"           # the owner confirms the host name (A18)
workspace = "/home/<ENGAGING_USER>/<WORKSPACE>"
mount_root = "/home/<ENGAGING_USER>/<MOUNT_ROOT>"
no_mount = true

[[maintenance.windows]]
name = "weekly auth renewal"          # Monday session recycle (A15, owner's notes)
schedule = "weekly:monday"
start = "<HH:MM>"                     # confirm with ORCD (A15)
timezone = "America/New_York"         # confirm with ORCD (A15)
duration_hours = <HOURS>              # without a duration the window is never active (S1)
note = "Monday session recycle"

[[maintenance.windows]]
name = "monthly outage"               # 3rd Tuesday, about 4 hours (A15)
schedule = "monthly:3rd-tuesday"
start = "<HH:MM>"                     # confirm with ORCD (A15)
timezone = "America/New_York"
duration_hours = <HOURS>              # about 4 for the monthly outage
note = "monthly full outage"
```

`start` and `timezone` are the FR-11 fields. They are valid in myxcel 0.4.0. Replace each
`<HH:MM>` and `<HOURS>` with the value ORCD confirms.

Check the mode: `stat -c '%a %n' "$HOME/.config/myxcel/engaging.toml"` must print `600`.

**Check A15 here.** The Monday window and the monthly outage come from the owner's notes
(`~/.config/myxcel/engaging.toml` in the owner's own account, lines 131-140). Confirm both against
ORCD's announcements, including the start times, then record the result in the spec's assumptions.

**Expect:** `myxcel --version` runs and the profile loads without a `ConfigError`.

## Step 4. Generate the titanix-only Engaging key and register it with ORCD (D6)

**Owner.** Credential step. Run in the account:

```bash
umask 077
ssh-keygen -t ed25519 -f "$HOME/.ssh/engaging_titanix" -C "praxia-tools titanix"
chmod 600 "$HOME/.ssh/engaging_titanix"
```

Register `$HOME/.ssh/engaging_titanix.pub` with ORCD through the owner's usual route.

**Check A17 here.** Confirm with ORCD that a long-lived ControlMaster from titanix to
`orcd-login.mit.edu` is permitted. No myxcel document states it.

**Key-readability check, repeated.** Step 1's check ran before the key existed, so it proved nothing.
Run it now, as the owner, from your own terminal:

```bash
sudo -u solab test -r /home/praxia-tools/.ssh/engaging_titanix && echo LEAK || echo ok   # ok
stat -c '%a %n' /home/praxia-tools/.ssh/engaging_titanix                                  # 600
```

**Expect:** the key exists at mode `600`, the check prints `ok`, and ORCD confirms the registration.

## Step 5. Write the account's `~/.ssh/config`

**Owner.** The config stops the account from creating a master by accident, and keeps the
keepalives that make a hung master exit (FR-16, spike S8).

```bash
umask 077
$EDITOR "$HOME/.ssh/config"
mkdir -m 700 "$HOME/.ssh/cm"
```

```text
Host engaging
    HostName orcd-login.mit.edu
    User <ENGAGING_USER>
    IdentityFile ~/.ssh/engaging_titanix
    IdentitiesOnly yes
    ControlMaster no
    ControlPath ~/.ssh/cm/%r@%h:%p
    ControlPersist 12h
    ServerAliveInterval 15
    ServerAliveCountMax 3
```

**Check A16 here.** `ControlPersist 12h` is a starting value. It must outlive idle nights, so the
owner observes one week (step 13) before settling on it.

**Expect:** `ssh -G engaging | grep -i controlmaster` prints `controlmaster no`, and `~/.ssh/config`
is mode `600`.

## Step 6. Install cloudflared in `~/.local/bin`

**Owner.** Download the binary and check its checksum by hand, then:

```bash
"$HOME/.local/bin/cloudflared" --version     # Expect: 2025.4.0 or later
```

**Check A19 here.** cloudflared runs as a systemd user service without root. Step 12 confirms it.

## Step 7. Create the dashboard-managed tunnel, its token file and its route

**Owner only.** Credential step. Use the Cloudflare Zero Trust dashboard.

1. Create a tunnel of type **Cloudflared**, dashboard-managed (remote). Copy its token.
2. Create the token file with mode `0600` before you paste into it:

   ```bash
   umask 077
   install -m 600 /dev/null "$HOME/.config/cisternal-gateway/tunnel-token"
   $EDITOR "$HOME/.config/cisternal-gateway/tunnel-token"    # paste the token here, and only here
   ```

3. Add a **public hostname** route:
   - hostname: `tools.praxia.systems`;
   - path: `/mcp`;
   - service: `unix:/run/user/<UID>/cisternal-gateway/gateway.sock`, where `<UID>` is `id -u`
     for the account.

**Token-readability check, repeated.** Run it as the owner:

```bash
stat -c '%a %n' /home/praxia-tools/.config/cisternal-gateway/tunnel-token   # 600
sudo -u solab test -r /home/praxia-tools/.config/cisternal-gateway/tunnel-token && echo LEAK || echo ok   # ok
```

**Check A40 here, partly.** The docs do not say whether a unix-socket origin works for a
remotely-managed tunnel, or whether the dashboard path is a regex or a prefix. Step 13 is the proof.
If it fails there, use the fallback: set `[server]` to `host = "127.0.0.1"` and `port = <PORT>` in
gateway.toml, and set the service to `http://127.0.0.1:<PORT>`. The gateway refuses any other address
(FR-1).

**Expect:** the token file is `600`, and the route lists `/mcp` only. The tunnel shows Healthy after
step 12.

## Step 8. Create the Access application for tools.praxia.systems (D16, A20)

**Owner only.** Credential step.

1. Create a **self-hosted** Access application on `tools.praxia.systems`, in the same Zero Trust team
   as the ledger server's application, as its own application.
2. One identity provider. One **Allow** policy with an exact-email rule for the owner's address.
3. Turn on managed OAuth with dynamic client registration (for claude.ai), with the redirect
   `https://claude.ai/api/mcp/auth_callback`.
4. Note the application's audience tag. Step 10 puts it in gateway.toml. Do not paste it anywhere else.

**Check A20 here.** The second application is in the same team, and the ledger server's application
is unchanged.

**Expect:** the Access login page appears for `tools.praxia.systems`, and a non-owner address is refused.

## Step 9. Register Gemini's fixed client (praxia S15, A24)

**Owner only.** Credential step. Follow `praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md`
line 575.

1. In Gemini, add a custom connector with the URL `https://tools.praxia.systems/mcp`. Open "Show
   more" and copy Gemini's user-bound redirect URI.
2. Add that exact URI to the Access application's allowed redirects (step 8).
3. From your own terminal, register a client at
   `https://<TEAM>.cloudflareaccess.com/cdn-cgi/access/oauth/registration` with that redirect URI and
   `token_endpoint_auth_method` set to `client_secret_post`.
4. Enter the client id and secret in Gemini's fallback fields.

**The registration output contains the client secret.** Never paste it into an agent session. Rotate
the secret if it is ever exposed.

**Expect:** the connector is saved. It cannot connect yet, because the units are not running. Gemini
shows it connected in step 13.

## Step 10. Write gateway.toml (mode 0600)

**Owner.** The `[[plugins]]` block is the myxcel profile, read from the installed wheel, so nothing is
retyped. Its top-level `remotes` line must come first in the file, so the profile block goes first and
the owner's tables follow it.

```bash
umask 077
PY="$(uv tool dir)/cisternal/bin/python"
"$PY" -c 'import importlib.resources as r; print(r.files("cisternal.gateway").joinpath("profiles", "myxcel.toml").read_text(encoding="utf-8"), end="")' \
  > "$HOME/.config/cisternal-gateway/gateway.toml"
$EDITOR "$HOME/.config/cisternal-gateway/gateway.toml"   # append the owner tables below, then save
chmod 600 "$HOME/.config/cisternal-gateway/gateway.toml"
```

Append these owner tables after the profile block, replacing every `<ANGLE_BRACKET>` placeholder:

```toml
# ----- owner values (placeholders in <ANGLE_BRACKETS>; nothing here is a real value) -----

[server]
socket_path = "/run/user/<UID>/cisternal-gateway/gateway.sock"   # 0700 directory, created at start
hostname = "tools.praxia.systems"                                 # the public hostname (D16)

[access]
team_domain = "<TEAM>.cloudflareaccess.com"                        # step 8
audience = "<AUDIENCE_TAG>"                                        # step 8, never pasted elsewhere
policy_ids = []                                                    # optional Access policy ids
allowed_emails = ["<OWNER_EMAIL>"]                                 # the one allowed person (D1, FR-2)

[secrets]
tunnel_token = "<ACCOUNT_HOME>/.config/cisternal-gateway/tunnel-token"   # step 7, mode 0600
engaging_key = "<ACCOUNT_HOME>/.ssh/engaging_titanix"                    # step 4, mode 0600

[limits]
max_in_flight = 4                 # FR-6
cluster_read_per_plugin = 1       # FR-6
```

`<ACCOUNT_HOME>` is `/home/praxia-tools`. `<UID>` is `id -u` for the account. Leave `[secrets]`
unset only on purpose: if a key is missing, the gateway logs a warning at start-up naming it.

**Check the mode and the start.** Run as the owner:

```bash
stat -c '%a %n' "$HOME/.config/cisternal-gateway/gateway.toml"   # 600
"$HOME/.local/bin/cisternal-gateway" serve --config "$HOME/.config/cisternal-gateway/gateway.toml"
```

**Expect:** the mode is `600`, and the start prints no `ConfigError`. Stop the start with Ctrl-C. A
loose file stops the start with exit code 2, and the message reads `... is readable by group or
others (mode 0644); make it owner-only with chmod 600`, naming the path and never the contents (FR-16).

**After fixing any config error, restart the unit by hand.** The unit exits 2 on a config error and
is not retried (`RestartPreventExitStatus=2`), so a restart is needed once the file is fixed:

```bash
systemctl --user reset-failed cisternal-gateway.service
systemctl --user start cisternal-gateway.service
```

## Step 11. Log in as the account and approve Duo (A16, A18)

**Owner only.** Credential step. In the account, open tmux and create the ControlMaster:

```bash
tmux new -s engaging
myxcel reconnect engaging          # approve Duo on your phone
```

**Check A18 here.** This login is the first proof that titanix reaches `orcd-login.mit.edu` on port
22. If it fails, stop: the tunnel is useless without the master.

**Expect:** `myxcel reconnect` reports the master up, and `ssh -O check engaging` exits 0.

## Step 12. Install the units from the wheel, enable them, check the token handling

**Owner.** In the account. The account has no repo checkout, so the unit files come out of the
installed wheel:

```bash
umask 077
PY="$(uv tool dir)/cisternal/bin/python"
mkdir -p "$HOME/.config/systemd/user"
for unit in cisternal-gateway.service cloudflared-tools.service; do
  "$PY" -c 'import importlib.resources as r, sys; sys.stdout.write(r.files("cisternal.gateway").joinpath("units", sys.argv[1]).read_text(encoding="utf-8"))' "$unit" \
    > "$HOME/.config/systemd/user/$unit"
done
systemctl --user daemon-reload
systemctl --user enable --now cisternal-gateway.service cloudflared-tools.service
systemctl --user status cisternal-gateway.service cloudflared-tools.service --no-pager
```

**Check A39 here.** The token must arrive by `LoadCredential=`, not in argv or the environment:

```bash
systemctl --user show -p LoadCredential cloudflared-tools.service   # tunnel-token:...
systemctl --user show -p Environment cloudflared-tools.service      # must not contain the token
```

**Fallback if LoadCredential fails** (the unit shows `failed`, or its journal says the credential
cannot be loaded). Remove the `LoadCredential=` line from the installed unit, and set `ExecStart` to
read the 0600 file directly:

```text
ExecStart=%h/.local/bin/cloudflared tunnel --no-autoupdate run --token-file %h/.config/cisternal-gateway/tunnel-token
```

Then `systemctl --user daemon-reload` and `systemctl --user restart cloudflared-tools.service`. The
token stays out of argv: the path is on the command line, not the token.

**Check A19 here.** Both units show `active (running)` under the user manager, and they survive a
logout, because lingering is on (step 1).

**Check the gateway's child.** Children start lazily, on the first call. Before any call, the health
route lists myxcel as `starting`, not `exited`:

```bash
curl -sS --unix-socket "/run/user/$(id -u)/cisternal-gateway/gateway.sock" http://localhost/health
```

**Local check of the gateway's own rule.** A request to `/health` that carries the public Host must
get a 404, while a plain local request gets the JSON. Both checks run on the socket, from the account:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' --unix-socket "/run/user/$(id -u)/cisternal-gateway/gateway.sock" \
  -H "Host: tools.praxia.systems" http://localhost/health      # Expect: 404
```

**Expect:** both units `active (running)`, the public-Host check prints `404`, and the health JSON
lists myxcel. Step 13 makes the first call and expects `running`.

**Agent may** run the unit and secret-permission tests in the cisternal checkout. That is repo work,
not work as the account:

```bash
uv run pytest tests/gateway/test_units.py tests/gateway/test_secret_perms.py -q
```

## Step 13. Client checks, the child check, the external checks, and the week

**Owner.** Work through these in order.

1. **Access intercepts, unauthenticated.** From any machine, with no login:

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' https://tools.praxia.systems/mcp
   ```

   **Expect:** a redirect or 403 from Access. This proves only that Access intercepts the request.
   It says nothing about the tunnel.

2. **/health is closed from outside (FR-7, FR-16).** Open `https://tools.praxia.systems/health` in a
   browser that is already signed in through Access. **Expect:** a 404, not the health JSON.

3. **Connect claude.ai.** Add the connector `https://tools.praxia.systems/mcp`, sign in through
   Access, and call `myxcel_cluster_status`.

   **Check A40 here.** A signed-in call that adds an audit line proves the tunnel and the
   unix-socket origin work. A 502 after sign-in means the origin was not reached: switch to the
   127.0.0.1 fallback in step 7, and repeat this step.

4. **Child check.** Re-run the health call from step 12. **Expect:** myxcel `running`.

5. **Connect Gemini.** Gemini now connects through the step 9 client. Call `myxcel_cluster_status`,
   then `myxcel_queue`, then `myxcel_job_status` for a real job id. Repeat the Gemini call after 24
   hours.

6. **Check A16.** Leave the master for one week. Record each Duo prompt. Adjust `ControlPersist` in
   step 5 if the master dies overnight.

7. **Outage drill.** Point a drill profile at a dead ControlPath and call `myxcel_job_status` 20
   times through the gateway. Then check:

   ```bash
   jq -s '[.[] | select(.tool=="myxcel_job_status")] | group_by(.outcome, .error) | map({outcome: .[0].outcome, error: .[0].error, n: length})' \
     "${XDG_STATE_HOME:-$HOME/.local/state}/cisternal-gateway/audit.jsonl"
   myxcel remote outages
   grep -vc '"passthrough": true' "${XDG_STATE_HOME:-$HOME/.local/state}/myxcel/ssh_spawn.jsonl"
   ```

   **Expect:** `tool_error` with `cluster_auth_unavailable` and one `outage_key`. `myxcel remote outages`
   lists one record. The spawn-log count of non-passthrough lines does not rise during the drill.
   One call while the cluster is `available` adds exactly one non-passthrough line.

8. **Check A41.** Run the S6 and S7 probes as the account, on loopback. The spike scripts are in
   `myxcel/.praxia/spikes/261216_remote-tool-host/`. They must match the laptop's results. Re-run S9
   for the connection count after the master is up.

9. **External-to-the-gateway audit proof.** Both clients must appear:

   ```bash
   jq -s '[.[] | select(.tool=="myxcel_job_status" and .outcome=="ok") | .client] | unique' \
     "${XDG_STATE_HOME:-$HOME/.local/state}/cisternal-gateway/audit.jsonl"    # Expect: ["claude","gemini"]
   ```

10. **Record A15 to A19 and A39 to A41** as observed, and update the spec's assumptions table.

---

## Assumption checks, by step

| Assumption | Answered at |
|---|---|
| A15 Engaging Monday recycle and monthly outage | Step 3 |
| A16 Duo about weekly, master outlives idle nights | Steps 5, 11, 13.6 |
| A17 ORCD permits a long-lived ControlMaster | Step 4 |
| A18 titanix reaches `orcd-login.mit.edu` on port 22 | Step 11 |
| A19 cloudflared runs as a user service without root | Steps 6, 12 |
| A20 second Access application in the same team | Step 8 |
| A39 tunnel token through `LoadCredential=` (fallback in step 12) | Step 12 |
| A40 unix-socket origin for a remotely-managed tunnel | Steps 7, 13.3 |
| A41 OpenSSH on titanix matches the laptop | Step 13.8 |

## Not verified by this checkout

- The dashboard route's path semantics (regex or prefix), and whether a unix-socket origin works for
  a remotely-managed tunnel (A40). Both are checked in steps 7 and 13.
- The `cloudflared` flag spelling `tunnel --no-autoupdate run --token-file`, and the systemd
  `${CREDENTIALS_DIRECTORY}` expansion in `ExecStart`. Step 12 checks the unit's behaviour, not
  `systemd-analyze verify` on this sandbox.
- The myxcel `start` and `timezone` fields. The myxcel checkout in `~/projects/myxcel` did not parse
  them when this runbook was written; they are taken from the 0.4.0 release, and step 2 must confirm
  `myxcel --version` before step 3 is trusted.
- Anything on titanix, Engaging, ORCD or Access. This checkout ran no network, ssh, systemctl or
  account creation.
