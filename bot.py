import os
import re
import ipaddress
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ag-deploy")

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "0") or 0)
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_USER_IDS", "").split(",")
    if value.strip().isdigit()
}
DB_PATH = os.getenv("DATABASE_PATH", "data/ag-deploy.sqlite3")
FREE_LIMIT = max(0, int(os.getenv("FREE_MAX_ACTIVE", "1")))
PAID_COST = max(0, int(os.getenv("PAID_DEPLOY_COST", "100")))
WEB_BASE_URL = os.getenv("WEB_BASE_URL", "").strip().rstrip("/")

if not TOKEN:
    raise SystemExit("Configure DISCORD_TOKEN in .env first.")

if not WEB_BASE_URL:
    raise SystemExit("Configure WEB_BASE_URL in .env, e.g. https://terminal.example.com")

parsed_web_url = urlparse(WEB_BASE_URL)
if parsed_web_url.scheme not in ("https", "http") or not parsed_web_url.netloc:
    raise SystemExit("WEB_BASE_URL must be a full http(s) URL.")

Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with get_db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY,
            credits INTEGER NOT NULL DEFAULT 0
        );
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
        columns = {row["name"] for row in con.execute("PRAGMA table_info(servers)")}
        # Migrate the previous provider-ID schema to local integer IDs.
        if "provider_id" in columns:
            con.execute("ALTER TABLE servers RENAME TO servers_legacy_provider")
            con.executescript("""
            CREATE TABLE servers(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                tier TEXT NOT NULL,
