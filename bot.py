import os
import re
import logging
import sqlite3
from pathlib import Path
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import commands

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ag-deploy")

TOKEN = os.getenv("DISCORD_TOKEN", "")
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "0") or 0)
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()}
DB_PATH = os.getenv("DATABASE_PATH", "data/ag-deploy.sqlite3")
FREE_LIMIT = int(os.getenv("FREE_MAX_ACTIVE", "1"))
PAID_COST = int(os.getenv("PAID_DEPLOY_COST", "100"))

if not TOKEN:
    raise SystemExit("Configure DISCORD_TOKEN in .env first.")

Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

# Fresh schema: IDs are local database IDs, not cloud-provider IDs.
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, credits INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS servers(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id INTEGER NOT NULL,
 name TEXT NOT NULL,
 tier TEXT NOT NULL,
 ip TEXT NOT NULL,
 server_type TEXT NOT NULL DEFAULT 'manually-managed',
 image TEXT NOT NULL DEFAULT 'manually-installed',
 status TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS audit(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 actor INTEGER,
 action TEXT,
 details TEXT,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
""")

# Migrate the previous Hetzner-backed table without calling or retaining provider IDs.
columns = {row[1] for row in db.execute("PRAGMA table_info(servers)").fetchall()}
if "provider_id" in columns and "id" in columns:
    db.execute("ALTER TABLE servers RENAME TO servers_legacy_provider")
    db.executescript("""
    CREATE TABLE servers(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL,
      name TEXT NOT NULL,
      tier TEXT NOT NULL,
      ip TEXT NOT NULL,
      server_type TEXT NOT NULL DEFAULT 'manually-managed',
      image TEXT NOT NULL DEFAULT 'manually-installed',
      status TEXT NOT NULL DEFAULT 'active'
    );
    """)
    db.execute("""INSERT INTO servers(user_id,name,tier,ip,server_type,image,status)
                  SELECT user_id,name,tier,COALESCE(NULLIF(ip,'pending'),''),
                         COALESCE(server_type,'manually-managed'),COALESCE(image,'manually-installed'),status
                  FROM servers_legacy_provider WHERE ip IS NOT NULL AND ip != 'pending'""")
    db.execute("DROP TABLE servers_legacy_provider")
db.commit()


def ensure_user(uid):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    db.commit()


def is_admin(uid):
    return uid in ADMIN_IDS


def clean_name(value):
    value = re.sub(r"[^a-z0-9-]", "-", value.lower())
    return re.sub(r"-+", "-", value).strip("-")[:32] or "ag-vps"


def valid_ip(value):
    import ipaddress
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def audit(actor, action, details):
    db.execute("INSERT INTO audit(actor,action,details) VALUES(?,?,?)", (actor, action, details))
    db.commit()


class Bot(commands.Bot):
    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()


bot = Bot(command_prefix="!", intents=discord.Intents.default())


@bot.event
async def on_ready():
    log.info("AG Deploy Bot online as %s", bot.user)


@bot.tree.command(name="panel", description="Show AG Deploy Bot commands")
async def panel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**AG Deploy Bot**\n`/plans` `/balance` `/myvps` `/deploy`\n"
        "Admin: `/admin_addvps` `/admin_removevps` `/admin_addcredits` `/admin_status`",
        ephemeral=True,
    )


@bot.tree.command(name="plans", description="View available VPS plans")
async def plans(interaction: discord.Interaction):
    e = discord.Embed(title="AG Deploy Bot Plans", color=0x5865F2)
    e.add_field(name="Free", value=f"Manually provisioned · Limit: {FREE_LIMIT} active VPS/user", inline=False)
    e.add_field(name="Paid", value=f"Manually provisioned · Cost: {PAID_COST} credits", inline=False)
    e.set_footer(text="VPS provisioning and billing are handled outside this bot.")
    await interaction.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="balance", description="Check your credit balance")
async def balance(interaction: discord.Interaction):
    ensure_user(interaction.user.id)
    row = db.execute("SELECT credits FROM users WHERE id=?", (interaction.user.id,)).fetchone()
    await interaction.response.send_message(f"Balance: **{row['credits']} credits**", ephemeral=True)


@bot.tree.command(name="deploy", description="Request a manually provisioned VPS")
@app_commands.describe(tier="Free or paid plan", name="Requested VPS name")
@app_commands.choices(tier=[app_commands.Choice(name="Free VPS", value="free"), app_commands.Choice(name="Paid VPS", value="paid")])
async def deploy(interaction: discord.Interaction, tier: app_commands.Choice[str], name: str):
    clean = clean_name(name)
    ensure_user(interaction.user.id)
    if tier.value == "free":
        count = db.execute("SELECT COUNT(*) n FROM servers WHERE user_id=? AND tier='free' AND status='active'", (interaction.user.id,)).fetchone()["n"]
        if count >= FREE_LIMIT:
            await interaction.response.send_message("You reached the free VPS limit.", ephemeral=True)
            return
    else:
        row = db.execute("SELECT credits FROM users WHERE id=?", (interaction.user.id,)).fetchone()
        if row["credits"] < PAID_COST:
            await interaction.response.send_message(f"Not enough credits. Required: {PAID_COST}.", ephemeral=True)
            return
        db.execute("UPDATE users SET credits=credits-? WHERE id=?", (PAID_COST, interaction.user.id))
        db.commit()
    audit(interaction.user.id, "vps_request", f"tier={tier.value} name={clean}")
    await interaction.response.send_message(
        f"Your **{tier.value} VPS request** for `{clean}` has been recorded. "
        "An administrator must provision the server manually and register its IP using `/admin_addvps`.",
        ephemeral=True,
    )


@bot.tree.command(name="myvps", description="List your registered VPS instances")
async def myvps(interaction: discord.Interaction):
    rows = db.execute("SELECT * FROM servers WHERE user_id=? AND status='active' ORDER BY id DESC", (interaction.user.id,)).fetchall()
    if not rows:
        await interaction.response.send_message("No active VPS instances found.", ephemeral=True)
        return
    e = discord.Embed(title="Your VPS instances", color=0x5865F2)
    for s in rows[:10]:
        e.add_field(name=f"{s['name']} · ID {s['id']}", value=f"IP `{s['ip']}` · `{s['tier']}`", inline=False)
    await interaction.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="admin_addvps", description="Admin: register an already-created VPS for a user")
@app_commands.describe(user="VPS owner", name="VPS name", ip="Public IPv4 or IPv6", tier="VPS plan")
@app_commands.choices(tier=[app_commands.Choice(name="Free", value="free"), app_commands.Choice(name="Paid", value="paid")])
async def admin_addvps(interaction: discord.Interaction, user: discord.User, name: str, ip: str, tier: app_commands.Choice[str]):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True)
        return
    parsed_ip = valid_ip(ip)
    if not parsed_ip:
        await interaction.response.send_message("Enter a valid public IPv4 or IPv6 address.", ephemeral=True)
        return
    ensure_user(user.id)
    clean = clean_name(name)
    cur = db.execute("INSERT INTO servers(user_id,name,tier,ip) VALUES(?,?,?,?)", (user.id, clean, tier.value, parsed_ip))
    db.commit()
    sid = cur.lastrowid
    audit(interaction.user.id, "manual_vps_register", f"local_id={sid} owner={user.id} ip={parsed_ip}")
    await interaction.response.send_message(f"Registered VPS `{clean}` (local ID `{sid}`) for {user.mention}. Terminal access is now available after SSH host-key setup.", ephemeral=True)


@bot.tree.command(name="admin_removevps", description="Admin: remove a VPS from the bot registry")
async def admin_removevps(interaction: discord.Interaction, server_id: int):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True)
        return
    cur = db.execute("UPDATE servers SET status='deleted' WHERE id=? AND status='active'", (server_id,))
    db.commit()
    if cur.rowcount:
        audit(interaction.user.id, "manual_vps_unregister", f"local_id={server_id}")
        await interaction.response.send_message(f"VPS `{server_id}` removed from the bot registry. The actual server was NOT deleted.", ephemeral=True)
    else:
        await interaction.response.send_message("Active VPS not found.", ephemeral=True)


@bot.tree.command(name="admin_addcredits", description="Admin: grant credits to a user")
async def admin_addcredits(interaction: discord.Interaction, user: discord.User, amount: app_commands.Range[int, 1, 100000]):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True)
        return
    ensure_user(user.id)
    db.execute("UPDATE users SET credits=credits+? WHERE id=?", (amount, user.id))
    db.commit()
    audit(interaction.user.id, "credit_grant", f"user={user.id} amount={amount}")
    await interaction.response.send_message(f"Granted {amount} credits to {user.mention}.", ephemeral=True)


@bot.tree.command(name="admin_status", description="Admin: inspect bot configuration")
async def admin_status(interaction: discord.Interaction):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message("Administrator only.", ephemeral=True)
        return
    count = db.execute("SELECT COUNT(*) n FROM servers WHERE status='active'").fetchone()["n"]
    await interaction.response.send_message(
        f"Automatic cloud API provisioning: `Disabled`\nRegistered active VPS: `{count}`\n"
        f"Free VPS limit: `{FREE_LIMIT}`\nPaid request cost: `{PAID_COST}` credits\n"
        "VPS power and deletion actions must be performed at the server/provider directly.",
        ephemeral=True,
    )


bot.run(TOKEN)
