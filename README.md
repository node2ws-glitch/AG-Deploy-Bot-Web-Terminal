# AG Deploy Bot

Python Discord bot for provisioning Hetzner Cloud VPS instances with free and credit-based plans.

## Important
The bot's free plan is free to the Discord user, **not free to you**: the cloud provider bills the project owner for each running server. Paid-plan credits are internal credits manually granted by admins. This starter does not process payments.

## Requirements
- Python 3.10+
- Discord application/bot
- Hetzner Cloud project/API token
- SSH key pair; upload only the public key to Hetzner
- Always-on Linux VPS or computer

## Discord setup
1. Create an application at https://discord.com/developers/applications.
2. Create its Bot user and copy the token.
3. Keep privileged intents disabled.
4. OAuth2 URL Generator: scopes `bot` and `applications.commands`; grant only basic view/send/embed permissions.
5. Enable Developer Mode in Discord and copy your test server ID and your own user ID.

## Hetzner setup
1. Create a Cloud project and API token in Security > API Tokens.
2. Generate an SSH key: `ssh-keygen -t ed25519 -C ag-deploy-bot`.
3. Upload the `.pub` public key to the Hetzner project. Keep the private key private.
4. Set the numeric SSH key ID in `.env`.
5. Verify server types, images and locations in https://docs.hetzner.cloud/reference/cloud.

## Install — Windows PowerShell
```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
python bot.py
```

## Install — Ubuntu/Debian
```bash
sudo apt update && sudo apt install -y python3 python3-venv
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
nano .env
python bot.py
```

Fill in all token/ID values. Start with `ENABLE_DEPLOYMENTS=false`. Test `/panel`, `/plans`, `/balance` and `/admin_status`. Check current provider prices and valid resources, then set `ENABLE_DEPLOYMENTS=true` and restart.

## Commands
- `/panel`, `/plans`, `/balance`
- `/deploy tier name`
- `/myvps`
- `/vps_action server_id action`
- `/delete_vps server_id` (confirmation required)
- `/admin_addcredits user amount`
- `/admin_status`

## Keep online
Use a dedicated Linux VPS, not a VPS that the bot can delete. For production, run under a dedicated unprivileged Linux user with systemd or another process supervisor. Back up `data/ag-deploy.sqlite3`.

## Security
- Never share or commit `.env`; rotate tokens immediately if exposed.
- Use a dedicated provider project and API token.
- SSH private keys must never be sent to Discord.
- Never add arbitrary shell execution to the bot.
- The bot checks database ownership before power and delete operations.
- Set spending alerts and monitor provider invoices.
- Manually verify payments before granting credits.
- Add signed payment webhooks, rate limits, expiry/reconciliation, backups and abuse controls before public launch.

## Current scope
Hetzner Cloud only. One configured size/OS/location per tier. No payment gateway, auto-expiry, snapshots, backup scheduling, reinstall, console, multi-provider support, or automatic reconciliation yet. The sample server type/location values are examples and must be checked in your provider project.


## Browser VPS terminal (no dashboard)

The project also includes a small terminal website at `webapp.py`. It is intentionally **not an admin dashboard**: users sign in with Discord, select one of their own active VPS instances, and get an xterm.js browser terminal.

### Important SSH-key design

The initial bot deploys all VPS instances using the SSH public key configured in Hetzner. The website's `SSH_PRIVATE_KEY` must be the matching private key. This means the web service holds a key capable of logging into every VPS created with that public key. Protect this key like a production root credential, use a dedicated Hetzner project, restrict host access, and do not share it. A stronger later upgrade is generating a unique SSH key per VPS and encrypting each private key separately.

### Discord OAuth2 setup for the website

1. In the same Discord Developer Portal application, open OAuth2.
2. Add an exact redirect URL such as `https://terminal.example.com/auth/callback`.
3. Copy the Client ID and Client Secret into `.env`.
4. Set `DISCORD_REDIRECT_URI` to exactly the same URL.
5. Generate a long random `WEB_SESSION_SECRET`.
6. Set `COOKIE_SECURE=true` when using HTTPS.

### SSH host-key verification

The terminal verifies SSH host keys using the file configured by `SSH_KNOWN_HOSTS`. Do not disable host-key verification. Before a VPS can be accessed, add its verified host key to that file using a trusted out-of-band process. For example, after independently verifying the server fingerprint in the provider console:

```bash
ssh-keyscan -H VPS_PUBLIC_IP >> /opt/ag-deploy-bot/data/known_hosts
```

`ssh-keyscan` by itself does not authenticate a host; compare the fingerprint against a trusted source before accepting it.

### Run the terminal website

Install the updated requirements, then start the bot in one terminal:

```bash
python bot.py
```

Start the website in another terminal:

```bash
uvicorn webapp:app --host 127.0.0.1 --port 8000
```

Put it behind an HTTPS reverse proxy (for example, Nginx or Caddy). Do not expose Uvicorn directly to the public internet. Configure the proxy to support WebSocket upgrades. Use a real domain and TLS certificate, then set the Discord OAuth redirect URL to the HTTPS domain.

### Terminal security

- The site checks Discord identity and the VPS owner ID stored by the bot before opening SSH.
- The SSH destination comes only from the database record; the browser cannot supply an arbitrary host.
- The terminal currently logs in as `root`; commands have root-level control of that VPS.
- The site does not offer an arbitrary SSH host, provider API endpoint, or shell on the bot host.
- Keep the website and bot updated; use firewall rules, HTTPS, strong session secrets, OS-level service isolation and backups.
- Do not run the bot/web terminal on a VPS that users can delete through the bot.
