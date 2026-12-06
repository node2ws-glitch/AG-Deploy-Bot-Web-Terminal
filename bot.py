
#!/usr/bin/env python3
"""AG Deploy Bot — Discord VPS registry."""

import os
import sqlite3
import logging
from pathlib import Path
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env")


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
BOT_NAME = os.getenv("BOT_NAME", "AG Deploy Bot")
PREFIX = os.getenv("PREFIX", "!")
WEB_BASE_URL = os.getenv(
    "WEB_BASE_URL", "http://127.0.0.1:8000"
).rstrip("/")
DATABASE_PATH = Path(os.getenv(
    "DATABASE_PATH", str(APP_DIR / "ag_deploy.sqlite3")
))

ADMIN_IDS = {
    x.strip()
    for x in os.getenv("ADMIN_USER_IDS", "").split(",")
    if x.strip()
}
MAIN_ADMIN_ID = os.getenv("MAIN_ADMIN_ID", "").strip()

if MAIN_ADMIN_ID:
    ADMIN_IDS.add(MAIN_ADMIN_ID)

GUILD_ID = env_int("DISCORD_GUILD_ID", 0)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ag-deploy")


def now():
    return datetime.now(timezone.utc).isoformat()


def database():
    con = sqlite3.connect(DATABASE_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_database():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

    with database() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            discord_id TEXT PRIMARY KEY,
            credits INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER NOT NULL DEFAULT 22,
            tier TEXT NOT NULL DEFAULT 'Custom',
            status TEXT NOT NULL DEFAULT 'active',
            expires_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(discord_id)
        );

        CREATE INDEX IF NOT EXISTS idx_servers_user
        ON servers(user_id);

        CREATE TABLE IF NOT EXISTS deployment_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            plan TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id TEXT NOT NULL,
            action TEXT NOT NULL,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)


def ensure_user(con, user_id):
    con.execute(
        """
        INSERT OR IGNORE INTO users(discord_id, created_at)
        VALUES (?, ?)
        """,
        (str(user_id), now()),
    )


def is_admin(user_id):
    return str(user_id) in ADMIN_IDS


def audit(con, actor, action, detail):
    con.execute(
        """
        INSERT INTO audit_log(actor_id, action, detail, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (str(actor), action, detail[:1000], now()),
    )


intents = discord.Intents.default()
bot = commands.Bot(command_prefix=PREFIX, intents=intents)


@bot.event
async def on_ready():
    log.info("%s online as %s", BOT_NAME, bot.user)

    try:
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
        else:
            synced = await bot.tree.sync()

        log.info("Synced %s commands", len(synced))

    except Exception:
        log.exception("Command sync failed")


@bot.tree.command(
    name="panel",
    description="Show the AG Deploy control panel",
)
async def panel(interaction: discord.Interaction):
    embed = discord.Embed(
        title=BOT_NAME,
        description="Manage your registered VPS instances.",
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="Commands",
        value=(
            "`/myvps` — List your VPS instances\n"
            "`/terminal` — Open browser terminal\n"
            "`/deploy` — Submit a deployment request"
        ),
        inline=False,
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True,
    )


@bot.tree.command(
    name="myvps",
    description="List your registered VPS instances",
)
async def myvps(interaction: discord.Interaction):
    with database() as con:
        rows = con.execute(
            """
            SELECT id, name, tier, status, expires_at
            FROM servers
            WHERE user_id=?
            ORDER BY id DESC
            """,
            (str(interaction.user.id),),
        ).fetchall()

    if not rows:
        await interaction.response.send_message(
            "You don't have any registered VPS instances.",
            ephemeral=True,
        )
        return

    lines = []

    for row in rows:
        expiry = (
            f" · expires {row['expires_at']}"
            if row["expires_at"]
            else ""
        )

        lines.append(
            f"**#{row['id']} {discord.utils.escape_markdown(row['name'])}**"
            f" — {row['tier']} · {row['status']}{expiry}"
        )

    await interaction.response.send_message(
        "\n".join(lines),
        ephemeral=True,
    )


@bot.tree.command(
    name="terminal",
    description="Open your browser VPS terminal",
)
async def terminal(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"Open your terminal: {WEB_BASE_URL}/terminal",
        ephemeral=True,
    )


@bot.tree.command(
    name="deploy",
    description="Submit a deployment request",
)
@app_commands.describe(plan="Describe the VPS plan you want")
async def deploy(interaction: discord.Interaction, plan: str):
    plan = plan.strip()

    if not plan or len(plan) > 300:
        await interaction.response.send_message(
            "Plan must be between 1 and 300 characters.",
            ephemeral=True,
        )
        return

    with database() as con:
        ensure_user(con, interaction.user.id)

        cur = con.execute(
            """
            INSERT INTO deployment_requests(user_id, plan, created_at)
            VALUES (?, ?, ?)
            """,
            (str(interaction.user.id), plan, now()),
        )

        request_id = cur.lastrowid

        audit(
            con,
            interaction.user.id,
            "deployment_request",
            f"request={request_id}; plan={plan}",
        )

    await interaction.response.send_message(
        f"Deployment request **#{request_id}** submitted for review.",
        ephemeral=True,
    )


@bot.tree.command(
    name="admin_addvps",
    description="Register an existing VPS to a Discord user",
)
@app_commands.describe(
    user="Discord user who owns the VPS",
    name="VPS display name",
    host="SSH hostname or IP",
    port="SSH port",
    tier="VPS plan name",
)
async def admin_addvps(
    interaction: discord.Interaction,
    user: discord.User,
    name: str,
    host: str,
    port: app_commands.Range[int, 1, 65535] = 22,
    tier: str = "Custom",
):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(
            "Administrator only.",
            ephemeral=True,
        )
        return

    name = name.strip()
    host = host.strip()
    tier = tier.strip()

    if not name or not host:
        await interaction.response.send_message(
            "Name and host are required.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)

    with database() as con:
        ensure_user(con, user.id)

        cur = con.execute(
            """
            INSERT INTO servers(
                user_id, name, host, port, tier, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                str(user.id),
                name[:80],
                host[:255],
                port,
                tier[:50],
                now(),
            ),
        )

        server_id = cur.lastrowid

        audit(
            con,
            interaction.user.id,
            "add_vps",
            f"server={server_id}; owner={user.id}; host={host}",
        )

    terminal_url = f"{WEB_BASE_URL}/terminal"

    try:
        await user.send(
            f"Your VPS **{name}** has been registered.\n"
            f"Open your browser terminal: {terminal_url}"
        )
        note = "User notified by DM."

    except discord.Forbidden:
        note = "Could not DM the user."

    await interaction.followup.send(
        f"Registered VPS **#{server_id} {name}** "
        f"for {user.mention}. {note}",
        ephemeral=True,
    )


@bot.tree.command(
    name="admin_removevps",
    description="Remove a registered VPS",
)
async def admin_removevps(
    interaction: discord.Interaction,
    server_id: int,
):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(
            "Administrator only.",
            ephemeral=True,
        )
        return

    with database() as con:
        cur = con.execute(
            "DELETE FROM servers WHERE id=?",
            (server_id,),
        )

        audit(
            con,
            interaction.user.id,
            "remove_vps",
            f"server={server_id}; deleted={cur.rowcount}",
        )

    message = (
        "VPS removed."
        if cur.rowcount
        else "VPS ID not found."
    )

    await interaction.response.send_message(
        message,
        ephemeral=True,
    )


@bot.tree.command(
    name="admin_addcredits",
    description="Add credits to a user's account",
)
async def admin_addcredits(
    interaction: discord.Interaction,
    user: discord.User,
    amount: app_commands.Range[int, 1, 1000000],
):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(
            "Administrator only.",
            ephemeral=True,
        )
        return

    with database() as con:
        ensure_user(con, user.id)

        con.execute(
            """
            UPDATE users
            SET credits=credits+?
            WHERE discord_id=?
            """,
            (amount, str(user.id)),
        )

        audit(
            con,
            interaction.user.id,
            "add_credits",
            f"user={user.id}; amount={amount}",
        )

        balance = con.execute(
            "SELECT credits FROM users WHERE discord_id=?",
            (str(user.id),),
        ).fetchone()["credits"]

    await interaction.response.send_message(
        f"Added {amount} credits. New balance: {balance}.",
        ephemeral=True,
    )


@bot.tree.command(
    name="admin_status",
    description="Show bot database counts",
)
async def admin_status(interaction: discord.Interaction):
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(
            "Administrator only.",
            ephemeral=True,
        )
        return

    with database() as con:
        users = con.execute(
            "SELECT COUNT(*) AS n FROM users"
        ).fetchone()["n"]

        servers = con.execute(
            "SELECT COUNT(*) AS n FROM servers"
        ).fetchone()["n"]

        pending = con.execute(
            """
            SELECT COUNT(*) AS n
            FROM deployment_requests
            WHERE status='pending'
            """
        ).fetchone()["n"]

    await interaction.response.send_message(
        f"Users: {users} · VPS: {servers} · Pending: {pending}",
        ephemeral=True,
    )


def main():
    if not TOKEN:
        raise SystemExit(
            "DISCORD_BOT_TOKEN is missing from .env"
        )

    init_database()
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
