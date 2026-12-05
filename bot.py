
import os, re, logging, sqlite3
from pathlib import Path
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import commands
import httpx

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ag-deploy")

TOKEN = os.getenv("DISCORD_TOKEN", "")
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "0") or 0)
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()}
HCLOUD_TOKEN = os.getenv("HCLOUD_TOKEN", "")
SSH_KEY_ID = int(os.getenv("HCLOUD_SSH_KEY_ID", "0") or 0)
DB_PATH = os.getenv("DATABASE_PATH", "data/ag-deploy.sqlite3")
ENABLED = os.getenv("ENABLE_DEPLOYMENTS", "false").lower() == "true"
FREE_TYPE = os.getenv("FREE_SERVER_TYPE", "cpx11")
FREE_IMAGE = os.getenv("FREE_IMAGE", "ubuntu-24.04")
FREE_LOCATION = os.getenv("FREE_LOCATION", "fsn1")
FREE_LIMIT = int(os.getenv("FREE_MAX_ACTIVE", "1"))
PAID_TYPE = os.getenv("PAID_SERVER_TYPE", "cpx21")
PAID_IMAGE = os.getenv("PAID_IMAGE", "ubuntu-24.04")
PAID_LOCATION = os.getenv("PAID_LOCATION", "fsn1")
PAID_COST = int(os.getenv("PAID_DEPLOY_COST", "100"))

if not TOKEN or not HCLOUD_TOKEN:
    raise SystemExit("Configure DISCORD_TOKEN and HCLOUD_TOKEN in .env first.")

Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, credits INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS servers(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
 provider_id INTEGER UNIQUE NOT NULL, name TEXT NOT NULL, tier TEXT NOT NULL, ip TEXT,
 server_type TEXT NOT NULL, image TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active');
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER, action TEXT, details TEXT,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP);
""")
db.commit()

def ensure_user(uid):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    db.commit()

def admin(uid):
    return uid in ADMIN_IDS

def clean_name(value):
    value = re.sub(r"[^a-z0-9-]", "-", value.lower())
    return re.sub(r"-+", "-", value).strip("-")[:32] or "ag-vps"

def audit(actor, action, details):
    db.execute("INSERT INTO audit(actor,action,details) VALUES(?,?,?)", (actor, action, details))
    db.commit()

class Cloud:
    def __init__(self):
        self.http = httpx.AsyncClient(base_url="https://api.hetzner.cloud/v1",
            headers={"Authorization": f"Bearer {HCLOUD_TOKEN}"}, timeout=25)

    async def request(self, method, path, **kwargs):
        try:
            r = await self.http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise RuntimeError("Provider API connection failed.") from e
        if r.status_code >= 400:
            try: message = r.json().get("error", {}).get("message", "Provider API error")
            except Exception: message = "Provider API error"
            raise RuntimeError(f"{message} (HTTP {r.status_code})")
        return r.json() if r.content else {}

    async def create(self, name, server_type, image, location):
        data = {"name": name, "server_type": server_type, "image": image,
                "location": location, "ssh_keys": [SSH_KEY_ID],
                "start_after_create": True, "labels": {"managed_by": "ag-deploy-bot"}}
        return (await self.request("POST", "/servers", json=data))["server"]

    async def action(self, sid, action):
        if action not in ("poweron", "poweroff", "reboot"):
            raise RuntimeError("Invalid action.")
        return await self.request("POST", f"/servers/{sid}/actions/{action}")

    async def delete(self, sid):
        await self.request("DELETE", f"/servers/{sid}")

cloud = Cloud()

class Bot(commands.Bot):
    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
    async def close(self):
        await cloud.http.aclose()
        await super().close()

bot = Bot(command_prefix="!", intents=discord.Intents.default())

@bot.event
async def on_ready():
    log.info("AG Deploy Bot online as %s", bot.user)

@bot.tree.command(name="panel", description="Show AG Deploy Bot commands")
async def panel(interaction):
    await interaction.response.send_message(
        "**AG Deploy Bot**\\n`/plans` `/deploy` `/myvps` `/balance`\\n"
        "`/vps_action` `/delete_vps`\\nAdmin: `/admin_addcredits` `/admin_status`",
        ephemeral=True)

@bot.tree.command(name="plans", description="View available VPS plans")
async def plans(interaction):
    e = discord.Embed(title="AG Deploy Bot Plans", color=0x5865F2)
    e.add_field(name="Free", value=f"`{FREE_TYPE}` · `{FREE_IMAGE}` · `{FREE_LOCATION}`\\nLimit: {FREE_LIMIT} active/user", inline=False)
    e.add_field(name="Paid", value=f"`{PAID_TYPE}` · `{PAID_IMAGE}` · `{PAID_LOCATION}`\\nCost: {PAID_COST} credits/deploy", inline=False)
    e.set_footer(text="Free VPS costs are paid by the bot operator to the cloud provider.")
    await interaction.response.send_message(embed=e, ephemeral=True)

@bot.tree.command(name="balance", description="Check your credit balance")
async def balance(interaction):
    ensure_user(interaction.user.id)
    row = db.execute("SELECT credits FROM users WHERE id=?", (interaction.user.id,)).fetchone()
    await interaction.response.send_message(f"Balance: **{row['credits']} credits**", ephemeral=True)

@bot.tree.command(name="deploy", description="Deploy a VPS")
@app_commands.describe(tier="Free or paid plan", name="VPS name")
@app_commands.choices(tier=[app_commands.Choice(name="Free VPS", value="free"),
                            app_commands.Choice(name="Paid VPS", value="paid")])
async def deploy(interaction, tier: app_commands.Choice[str], name: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if not ENABLED:
        await interaction.followup.send("Deployments are disabled. Admin must check provider pricing and set ENABLE_DEPLOYMENTS=true.", ephemeral=True)
        return
    if not SSH_KEY_ID:
        await interaction.followup.send("Admin has not configured the provider SSH key.", ephemeral=True)
        return
    uid = interaction.user.id
    clean = clean_name(name)
    ensure_user(uid)
    if tier.value == "free":
        count = db.execute("SELECT COUNT(*) n FROM servers WHERE user_id=? AND tier='free' AND status='active'", (uid,)).fetchone()["n"]
        if count >= FREE_LIMIT:
            await interaction.followup.send("You reached the free VPS limit.", ephemeral=True)
            return
        stype, image, location, cost = FREE_TYPE, FREE_IMAGE, FREE_LOCATION, 0
    else:
        stype, image, location, cost = PAID_TYPE, PAID_IMAGE, PAID_LOCATION, PAID_COST
        cur = db.execute("UPDATE users SET credits=credits-? WHERE id=? AND credits>=?", (cost, uid, cost))
        db.commit()
        if cur.rowcount != 1:
            await interaction.followup.send(f"Not enough credits. Required: {cost}.", ephemeral=True)
            return
    try:
        s = await cloud.create(clean, stype, image, location)
        ip = (s.get("public_net", {}).get("ipv4") or {}).get("ip", "pending")
        db.execute("INSERT INTO servers(user_id,provider_id,name,tier,ip,server_type,image) VALUES(?,?,?,?,?,?,?)",
                   (uid, s["id"], s["name"], tier.value, ip, stype, image))
        db.commit()
        audit(uid, "deploy", f"provider_server={s['id']} tier={tier.value}")
        await interaction.followup.send(
            f"**VPS deployment started!**\\nID: `{s['id']}`\\nIPv4: `{ip}`\\n"
            f"Plan: `{tier.value}` · `{stype}` · `{image}`\\n"
            f"SSH: `ssh root@{ip}` (use the private key matching your registered public key).",
            ephemeral=True)
    except Exception as e:
        if cost:
            db.execute("UPDATE users SET credits=credits+? WHERE id=?", (cost, uid)); db.commit()
        log.exception("Deploy failed")
        await interaction.followup.send(f"Deployment failed: {e}", ephemeral=True)

@bot.tree.command(name="myvps", description="List your VPS instances")
async def myvps(interaction):
    rows = db.execute("SELECT * FROM servers WHERE user_id=? AND status='active' ORDER BY id DESC",
                      (interaction.user.id,)).fetchall()
    if not rows:
        await interaction.response.send_message("No active VPS instances found.", ephemeral=True); return
    e = discord.Embed(title="Your VPS instances", color=0x5865F2)
    for s in rows[:10]:
        e.add_field(name=f"{s['name']} · ID {s['provider_id']}",
                    value=f"IP `{s['ip'] or 'pending'}` · `{s['tier']}` · `{s['server_type']}`", inline=False)
    await interaction.response.send_message(embed=e, ephemeral=True)

def owned_or_admin(sid, uid):
    row = db.execute("SELECT * FROM servers WHERE provider_id=? AND status='active'", (sid,)).fetchone()
    return row if row and (row["user_id"] == uid or admin(uid)) else None

@bot.tree.command(name="vps_action", description="Start, stop or reboot your VPS")
@app_commands.describe(server_id="VPS ID", action="Action")
@app_commands.choices(action=[app_commands.Choice(name="Start", value="poweron"),
 app_commands.Choice(name="Stop", value="poweroff"), app_commands.Choice(name="Reboot", value="reboot")])
async def vps_action(interaction, server_id: int, action: app_commands.Choice[str]):
    if not owned_or_admin(server_id, interaction.user.id):
        await interaction.response.send_message("VPS not found or not yours.", ephemeral=True); return
    await interaction.response.defer(ephemeral=True)
    try:
        await cloud.action(server_id, action.value); audit(interaction.user.id, action.value, str(server_id))
        await interaction.followup.send(f"Requested {action.name} for VPS `{server_id}`.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Action failed: {e}", ephemeral=True)

class DeleteView(discord.ui.View):
    def __init__(self, sid, owner):
        super().__init__(timeout=45); self.sid, self.owner = sid, owner
    @discord.ui.button(label="Confirm permanent deletion", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id != self.owner and not admin(interaction.user.id):
            await interaction.response.send_message("Not authorized.", ephemeral=True); return
        await interaction.response.defer(ephemeral=True)
        try:
            await cloud.delete(self.sid)
            db.execute("UPDATE servers SET status='deleted' WHERE provider_id=?", (self.sid,)); db.commit()
            audit(interaction.user.id, "delete", str(self.sid))
            await interaction.followup.send("VPS deleted. Its disk data is permanently lost.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"Delete failed: {e}", ephemeral=True)
        self.stop()
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Deletion cancelled.", view=None); self.stop()

@bot.tree.command(name="delete_vps", description="Permanently delete your VPS")
async def delete_vps(interaction, server_id: int):
    if not owned_or_admin(server_id, interaction.user.id):
        await interaction.response.send_message("VPS not found or not yours.", ephemeral=True); return
    await interaction.response.send_message(
        f"Delete VPS `{server_id}` permanently? All data on it will be lost.",
        view=DeleteView(server_id, interaction.user.id), ephemeral=True)

@bot.tree.command(name="admin_addcredits", description="Admin: grant credits to a user")
async def admin_addcredits(interaction, user: discord.User, amount: app_commands.Range[int, 1, 100000]):
    if not admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True); return
    ensure_user(user.id)
    db.execute("UPDATE users SET credits=credits+? WHERE id=?", (amount, user.id)); db.commit()
    audit(interaction.user.id, "credit_grant", f"user={user.id} amount={amount}")
    await interaction.response.send_message(f"Granted {amount} credits to {user.mention}.", ephemeral=True)

@bot.tree.command(name="admin_status", description="Admin: inspect deployment configuration")
async def admin_status(interaction):
    if not admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True); return
    await interaction.response.send_message(
        f"Deployments enabled: `{ENABLED}`\\nSSH key configured: `{bool(SSH_KEY_ID)}`\\n"
        f"Free type: `{FREE_TYPE}`\\nPaid type: `{PAID_TYPE}`", ephemeral=True)

bot.run(TOKEN)
