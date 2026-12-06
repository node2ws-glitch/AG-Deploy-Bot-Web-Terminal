
#!/usr/bin/env python3
"""AG Deploy browser SSH terminal."""

import os
import json
import hmac
import secrets
import sqlite3
import logging
import asyncio
from pathlib import Path
from urllib.parse import urlencode
from contextlib import asynccontextmanager

import asyncssh
import httpx

from dotenv import load_dotenv
from fastapi import (
    FastAPI,
    Request,
    WebSocket,
    WebSocketDisconnect,
    HTTPException,
)
from fastapi.responses import RedirectResponse, HTMLResponse
from starlette.middleware.sessions import SessionMiddleware

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env")


def setting(name, default=""):
    return os.getenv(name, default).strip()


CLIENT_ID = setting("DISCORD_CLIENT_ID")
CLIENT_SECRET = setting("DISCORD_CLIENT_SECRET")
REDIRECT_URI = setting(
    "DISCORD_REDIRECT_URI",
    "http://127.0.0.1:8000/auth/callback",
)
SESSION_SECRET = setting("WEB_SESSION_SECRET")

DATABASE_PATH = Path(
    setting("DATABASE_PATH", str(APP_DIR / "ag_deploy.sqlite3"))
)

TERMINAL_FILE = Path(
    setting("TERMINAL_FILE", str(APP_DIR / "web" / "terminal.html"))
)

HOSTING_URL = setting("HOSTING_URL", "/hosting")

SSH_USERNAME = setting("SSH_USERNAME", "agterminal")
SSH_PRIVATE_KEY = setting(
    "SSH_PRIVATE_KEY",
    str(APP_DIR / "keys/ag-deploy-terminal"),
)
SSH_KNOWN_HOSTS = setting(
    "SSH_KNOWN_HOSTS",
    str(APP_DIR / "keys/known_hosts"),
)

ALLOW_ROOT_SSH = setting(
    "ALLOW_ROOT_SSH", "false"
).lower() == "true"

COOKIE_SECURE = setting(
    "COOKIE_SECURE", "true"
).lower() == "true"

logging.basicConfig(
    level=setting("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ag-deploy-web")

if not SESSION_SECRET:
    raise RuntimeError(
        "Set WEB_SESSION_SECRET in .env before starting webapp.py"
    )

if SSH_USERNAME == "root" and not ALLOW_ROOT_SSH:
    raise RuntimeError(
        "Root SSH is blocked. Configure a dedicated unprivileged SSH user."
    )


@asynccontextmanager
async def lifespan(app):
    yield


app = FastAPI(
    title="AG Deploy Web Terminal",
    lifespan=lifespan,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    same_site="lax",
    https_only=COOKIE_SECURE,
    session_cookie="agdeploy_session",
    max_age=60 * 60 * 12,
)


def get_user(request):
    return request.session.get("user")


def database():
    con = sqlite3.connect(DATABASE_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def require_oauth():
    if not CLIENT_ID or not CLIENT_SECRET:
        raise HTTPException(
            503,
            "Discord OAuth is not configured.",
        )


def safe_next_path(value):
    """Only allow local absolute paths, never external redirects."""
    if (
        not value
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or "\r" in value
        or "\n" in value
    ):
        return "/terminal"

    return value


def login_redirect(next_path="/terminal"):
    return RedirectResponse(
        "/login?" + urlencode({"next": safe_next_path(next_path)}),
        status_code=302,
    )


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    if get_user(request):
        return RedirectResponse("/terminal", status_code=302)

    return HTMLResponse("""
    <!doctype html>
    <html>
    <head>
      <meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1">
      <title>AG Deploy</title>
      <style>
        body {
          margin:0;
          background:#090d18;
          color:#eaf0ff;
          font:16px system-ui;
          display:grid;
          place-items:center;
          min-height:100vh;
        }
        .card {
          padding:38px;
          border:1px solid #28334d;
          border-radius:20px;
          background:#111a2b;
          max-width:440px;
          text-align:center;
        }
        a {
          display:inline-block;
          background:#5865f2;
          color:white;
          padding:13px 22px;
          border-radius:10px;
          text-decoration:none;
          font-weight:700;
        }
      </style>
    </head>
    <body>
      <main class="card">
        <h1>AG Deploy</h1>
        <p>Sign in with Discord to access your VPS terminal.</p>
        <a href="/login?next=%2Fterminal">Continue with Discord</a>
      </main>
    </body>
    </html>
    """)


@app.get("/login")
async def login(request: Request, next: str = "/terminal"):
    require_oauth()

    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    request.session["login_next"] = safe_next_path(next)

    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    }

    url = (
        "https://discord.com/oauth2/authorize?"
        + urlencode(params)
    )

    return RedirectResponse(url, status_code=302)


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: str = None,
    state: str = None,
    error: str = None,
):
    require_oauth()

    expected_state = request.session.get("oauth_state")
    next_path = safe_next_path(
        request.session.get("login_next", "/terminal")
    )

    request.session.pop("oauth_state", None)
    request.session.pop("login_next", None)

    if error or not code:
        return RedirectResponse("/", status_code=302)

    if (
        not expected_state
        or not state
        or not hmac.compare_digest(expected_state, state)
    ):
        raise HTTPException(
            400,
            "Invalid OAuth state. Please sign in again.",
        )

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            token_response = await client.post(
                "https://discord.com/api/oauth2/token",
                data={
                    "client_id": CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": REDIRECT_URI,
                },
                headers={
                    "Content-Type": "application/x-www-form-urlencoded"
                },
            )

            if token_response.status_code != 200:
                log.error(
                    "Discord token exchange failed with HTTP %s",
                    token_response.status_code,
                )
                raise HTTPException(
                    502,
                    "Discord sign-in failed.",
                )

            token_data = token_response.json()
            access_token = token_data.get("access_token")

            if not access_token:
                raise HTTPException(
                    502,
                    "Discord did not return an access token.",
                )

            user_response = await client.get(
                "https://discord.com/api/users/@me",
                headers={
                    "Authorization": f"Bearer {access_token}"
                },
            )

            if user_response.status_code != 200:
                raise HTTPException(
                    502,
                    "Could not retrieve Discord account.",
                )

            user = user_response.json()

    except httpx.HTTPError:
        log.exception("Discord OAuth request failed")
        raise HTTPException(
            502,
            "Could not contact Discord. Please try again.",
        )

    if not user.get("id"):
        raise HTTPException(
            502,
            "Discord returned an invalid account response.",
        )

    request.session.clear()
    request.session["user"] = {
        "id": str(user["id"]),
        "username": (
            user.get("global_name")
            or user.get("username", "Discord user")
        ),
    }

    return RedirectResponse(next_path, status_code=302)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=302)


@app.get("/api/config")
async def api_config(request: Request):
    if not get_user(request):
        raise HTTPException(401, "Sign in required.")

    return {
        "hosting_url": HOSTING_URL,
    }


@app.get("/api/servers")
async def api_servers(request: Request):
    user = get_user(request)

    if not user:
        raise HTTPException(401, "Sign in required.")

    with database() as con:
        rows = con.execute(
            """
            SELECT id, name, tier, status, expires_at
            FROM servers
            WHERE user_id=? AND status='active'
            ORDER BY id
            """,
            (user["id"],),
        ).fetchall()

    return [
        {
            "id": row["id"],
            "name": row["name"],
            "tier": row["tier"],
            "status": row["status"],
            "expires_at": row["expires_at"],
        }
        for row in rows
    ]


@app.get("/terminal", response_class=HTMLResponse)
async def terminal_page(request: Request):
    if not get_user(request):
        return login_redirect("/terminal")

    if not TERMINAL_FILE.is_file():
        log.error("Terminal HTML file not found: %s", TERMINAL_FILE)
        raise HTTPException(
            500,
            "Terminal page file is missing. Check TERMINAL_FILE.",
        )

    return HTMLResponse(
        TERMINAL_FILE.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.websocket("/ws/{server_id}")
async def terminal_ws(
    websocket: WebSocket,
    server_id: int,
):
    await websocket.accept()

    user = websocket.session.get("user")

    if not user:
        await websocket.send_json({
            "type": "error",
            "data": "Sign in required. Reload and sign in.",
        })
        await websocket.close(code=4401)
        return

    # Every WebSocket session rechecks ownership in the database.
    with database() as con:
        row = con.execute(
            """
            SELECT host, port, name
            FROM servers
            WHERE id=? AND user_id=? AND status='active'
            """,
            (server_id, user["id"]),
        ).fetchone()

    if not row:
        await websocket.send_json({
            "type": "error",
            "data": "VPS not found or not owned by this account.",
        })
        await websocket.close(code=4403)
        return

    if not Path(SSH_PRIVATE_KEY).is_file():
        await websocket.send_json({
            "type": "error",
            "data": "SSH private key file is missing on the server.",
        })
        await websocket.close(code=1011)
        return

    if not Path(SSH_KNOWN_HOSTS).is_file():
        await websocket.send_json({
            "type": "error",
            "data": "SSH known_hosts file is missing. Host verification is required.",
        })
        await websocket.close(code=1011)
        return

    ssh = None
    process = None
    output_tasks = []
    send_lock = asyncio.Lock()

    async def send_message(message_type, data):
        async with send_lock:
            await websocket.send_json({
                "type": message_type,
                "data": data,
            })

    async def forward_stream(stream):
        while True:
            data = await stream.read(4096)
            if not data:
                break
            await send_message("output", data)

    try:
        ssh = await asyncssh.connect(
            row["host"],
            port=row["port"],
            username=SSH_USERNAME,
            client_keys=[SSH_PRIVATE_KEY],
            known_hosts=SSH_KNOWN_HOSTS,
            login_timeout=15,
        )

        process = await ssh.create_process(
            term_type="xterm-256color",
            term_size=(100, 30),
        )

        await send_message(
            "output",
            f"Connected to {row['name']} as {SSH_USERNAME}\r\n",
        )

        output_tasks = [
            asyncio.create_task(forward_stream(process.stdout)),
            asyncio.create_task(forward_stream(process.stderr)),
        ]

        while True:
            message = await websocket.receive_json()

            if not isinstance(message, dict):
                continue

            message_type = message.get("type")

            if message_type == "input":
                data = message.get("data", "")

                if not isinstance(data, str):
                    continue

                if len(data) > 8192:
                    continue

                process.stdin.write(data)
                await process.stdin.drain()

            elif message_type == "resize":
                try:
                    cols = max(20, min(300, int(message.get("cols", 100))))
                    rows = max(5, min(120, int(message.get("rows", 30))))
                    process.change_terminal_size(cols, rows)
                except (TypeError, ValueError):
                    pass

    except WebSocketDisconnect:
        pass

    except asyncssh.Error as exc:
        log.warning(
            "SSH connection error for server %s: %s",
            server_id,
            str(exc)[:250],
        )
        try:
            await send_message(
                "error",
                "SSH connection failed. Check the VPS SSH service, credentials, and host key.",
            )
            await websocket.close(code=1011)
        except Exception:
            pass

    except Exception:
        log.exception("Terminal session failed for server %s", server_id)
        try:
            await send_message(
                "error",
                "Terminal session failed. Check the web server logs.",
            )
            await websocket.close(code=1011)
        except Exception:
            pass

    finally:
        for task in output_tasks:
            task.cancel()

        if output_tasks:
            await asyncio.gather(
                *output_tasks,
                return_exceptions=True,
            )

        if process:
            process.close()

        if ssh:
            ssh.close()
            try:
                await ssh.wait_closed()
            except Exception:
                pass
