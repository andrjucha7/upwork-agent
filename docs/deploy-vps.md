# Deploying to a VPS

Runbook for provisioning a fresh Ubuntu VPS to run the daily agent via cron + Docker,
plus the Telegram bot as a long-lived service. Written against Hostinger and Hetzner;
nothing below is provider-specific except the sizing note, because the whole setup is
Docker on Ubuntu.

Assumes you have an SSH key pair. Upload the public key when you create the server —
on Hostinger that's the **SSH Keys** step of the VPS setup wizard, and it saves you the
password-login round trip in §2.

## 1. Server size

This is a nightly batch job that runs for a few minutes plus a bot that idles on a long
poll, not a service under load. Do not over-spec:

| Provider | Plan | What you get |
|---|---|---|
| Hostinger | **KVM 1** | 1 vCPU, 4 GB RAM, 50 GB NVMe |
| Hetzner | **CX22** | 2 vCPU shared, 4 GB RAM, 40 GB |

Either is ample, and still comfortable with the self-hosted Supabase stack on the same
box. Only size up if you add other workloads to this host.

Pick **Ubuntu 24.04** as the OS. If the provider offers an image with Docker
preinstalled (Hostinger lists one under its application templates), take it and skip
§3 entirely.

## 2. Initial hardening

As root, on first boot:

```bash
adduser deploy
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy
```

Then as `deploy`, disable root/password SSH login:

```bash
sudo sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
sudo systemctl restart ssh
```

Firewall — SSH only, everything else stays closed. Nothing here needs an inbound port:
the agent makes outbound calls only, and the bot long-polls Telegram rather than taking
a webhook, which is exactly why it needs no domain or TLS certificate.

```bash
sudo ufw allow OpenSSH
sudo ufw enable
```

If your provider also has a firewall in its own control panel (Hostinger does), it sits
in front of `ufw`. Allow port 22 there too, or you will lock yourself out.

Unattended security patches:

```bash
sudo apt update && sudo apt install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades
```

## 3. Install Docker

Official apt repo, not the distro package:

```bash
sudo apt update && sudo apt install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
sudo usermod -aG docker deploy
```

Log out and back in for the group change to take effect.

## 4. Clone the repo and configure

Keep this repo **private**. It holds no credentials — `.env` is gitignored — but
`context/rate_card.md` documents the rate floor and the bootstrap discount, and
`context/profile.md`, `context/portfolio.md` and `prompts/` are the positioning the
proposals are built from. None of that wants to be public or indexed.

A private repo needs credentials on the server. Use a **deploy key**: read-only, scoped
to this one repo, revocable by itself. A personal access token also works but is
account-wide and ends up embedded in the remote URL.

On the VPS as `deploy`, make a key that exists only for this:

```bash
ssh-keygen -t ed25519 -C "upwork-agent deploy key" -f ~/.ssh/github_deploy -N ""
cat ~/.ssh/github_deploy.pub
```

Paste that public key into GitHub → the repo → **Settings → Deploy keys → Add deploy
key**. Leave **Allow write access unchecked** — the server only ever pulls.

Point git at that key specifically, so it isn't confused by any other key on the box:

```bash
cat >> ~/.ssh/config <<'EOF'
Host github.com
  IdentityFile ~/.ssh/github_deploy
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config
ssh -T git@github.com    # accept the host key; "successfully authenticated" is the pass
```

Then clone over SSH, not HTTPS:

```bash
sudo mkdir -p /opt/upwork-agent && sudo chown deploy:deploy /opt/upwork-agent
git clone git@github.com:<you>/upwork-agent.git /opt/upwork-agent
cd /opt/upwork-agent
```

Later updates are then just `git pull` as `deploy`, followed by
`docker compose build && docker compose up -d bot` to pick up code changes.

Create the real environment file from the example template that ships in the repo (same
directory, drop the `.example` suffix), then open it in an editor and fill in
`DATABASE_URL` and `ANTHROPIC_API_KEY` at minimum. Lock down its permissions immediately:

```bash
chmod 600 .env
```

**This file holds real secrets — it must stay mode 600 and is never committed** (it's
already `.gitignore`d; keep it that way).

If you're standing up Postgres via this repo's `docker-compose.yml`, also set
`POSTGRES_PASSWORD` in it and make sure `DATABASE_URL` uses the same password and the
`postgres` service name as host. If you're pointing at an existing self-hosted Supabase
stack instead, see the comment block at the top of `docker-compose.yml`.

## 5. One-time Upwork OAuth

`agent auth` opens a browser-based OAuth 2.1 authorization flow and listens on
`OAUTH_CALLBACK_PORT` (default 8765) for the redirect. The VPS is headless, so do this
over an SSH tunnel from your local machine instead of exposing the port publicly:

```bash
ssh -L 8765:localhost:8765 deploy@<vps-ip>
```

Then, inside that SSH session:

```bash
cd /opt/upwork-agent
docker compose run --rm -p 127.0.0.1:8765:8765 \
  -e OAUTH_CALLBACK_BIND=0.0.0.0 -e PYTHONUNBUFFERED=1 agent auth
```

Three details, each of which breaks the flow silently if dropped.

The `127.0.0.1:` prefix on `-p`. A bare `-p 8765:8765` binds every interface, and Docker
writes its own iptables rules that are traversed *before* ufw's — so a published port is
reachable from the internet even though §2 says the firewall allows SSH only. Binding to
loopback keeps the callback private, and the SSH tunnel still reaches it because `-L`
forwards to the VPS's own localhost.

`OAUTH_CALLBACK_BIND=0.0.0.0`. The listener defaults to loopback, which is right on a
workstation but wrong in a container: Docker publishes a port by DNAT to the container's
eth0 address, so a server bound to the container's *own* loopback never receives the
connection and the browser hangs on a refused callback. Binding `0.0.0.0` inside the
container is not an exposure — the host side above still publishes to 127.0.0.1 only.

`PYTHONUNBUFFERED=1`. The authorization URL is `print`ed, and Python block-buffers stdout
when it is a pipe rather than a TTY. Without this the command appears to hang with no URL
to open.

The command prints an authorization URL — open it in your **local** browser (the tunnel
forwards the callback back to the container). Approve access; the flow completes and
tokens are stored in the `mcp_tokens` table. You only need to do this once, and again if
you ever revoke access on Upwork's side.

This is the only inbound listener in the whole system, it exists for the duration of one
command, and nothing else ever needs a port opened.

## 6. Migrate and dry-run

```bash
docker compose run --rm agent migrate
docker compose run --rm agent doctor      # all five checks should read ok
docker compose run --rm agent daily --dry-run
```

Check the output and the `runs` table (see below) before letting cron drive it for real.
`agent discover` is also available if you need to inspect what the Upwork MCP tools
currently return without running a full scoring pass.

## 6b. Start the bot

The Accept / Decline / Edit buttons under each draft are Telegram callbacks. Nothing
receives them unless this is running:

```bash
docker compose up -d bot
docker compose logs -f bot     # expect: "telegram bot polling; owner chat <id>"
```

A dead bot fails silently — the digest still arrives on schedule and taps simply do
nothing — so check it after any reboot or redeploy. `restart: unless-stopped` in the
compose file covers both, but verify rather than assume.

Send `/status` in Telegram as the round-trip test.

## 6c. Turning submission on

`submission.enabled` is **false** in `config/settings.yaml`. While it is false, tapping
Accept refuses and explains, and nothing reaches Upwork. That is the intended state for
the first few days: let a real digest arrive, read the drafts and — especially — check
the bid amounts against `context/rate_card.md` before any Connects can move.

When you're ready, set it to `true` and restart the bot so it picks up the change:

```bash
docker compose restart bot
```

That works because `docker-compose.yml` bind-mounts `config/`, `prompts/` and `context/`
into both services read-only. Take those mounts away and the values are whatever they
were at `docker compose build` time, and editing the file changes nothing at all — the
run still succeeds, silently using the stale setting. If you ever run this image without
the compose file, rebuild after editing config.

Then submit exactly one proposal on a low-value job and confirm on upwork.com that it
shows as Pending. The daily caps (`max_per_day`, `max_connects_per_day`) are the only
backstop, because Accept submits in one tap with no second confirmation.

## 7. Cron

No scheduler container — cron on the host is the trigger. As `deploy`:

```bash
crontab -e
```

Add:

```
CRON_TZ=Europe/Zurich
45 6 * * * cd /opt/upwork-agent && docker compose run --rm agent daily >> /var/log/upwork-agent.log 2>&1
```

Ensure the log file is writable and rotated:

```bash
sudo touch /var/log/upwork-agent.log
sudo chown deploy:deploy /var/log/upwork-agent.log
```

(Add a logrotate stanza for it if you don't already have one for `/var/log/*.log`.)

## 8. Checking on it

- **Logs**: `/var/log/upwork-agent.log` on the host, or `docker compose logs agent` for
  the most recent container run. `docker compose logs -f bot` for the bot.
- **Is the bot alive?** `docker compose ps bot` — it should say `running`, not `exited`.
  This is the one failure mode with no visible symptom: everything looks normal until
  you tap a button and nothing happens.
- **Submitted proposals**: `upwork_proposal_id` is the honest test of what actually
  reached Upwork, more so than `status`:

  ```sql
  select id, status, bid_amount, connects_spent, submitted_at, submit_error
  from proposals
  where submitted_at is not null
  order by submitted_at desc;
  ```

  A row with `submit_error` set and `status = 'draft'` is a submission that stopped
  before spending anything — screening questions, too few Connects, or an existing
  application. The draft is still live and can be accepted again once the cause is
  fixed.
- **Failures**: every run writes a row to the `runs` table, including on failure — query
  it directly rather than relying on log-grepping:

  ```sql
  select id, started_at, status, error, jobs_found, proposals_generated
  from runs
  order by started_at desc
  limit 10;
  ```

  `status = 'error'` with a populated `error` column means the run failed partway; a
  `finished_at` that's still null after the cron window means it's stuck or crashed
  without writing a final status.
