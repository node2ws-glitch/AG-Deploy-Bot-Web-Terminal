
#!/usr/bin/env python3
"""AG Deploy browser SSH terminal."""

import os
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
        <a href="/login">Continue with Discord</a>
      </main>
    </body>
    </html>
    """)


@app.get("/login")
async def login():
    require_oauth()

    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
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
    error: str = None,
):
    require_oauth()

    if error or not code:
        return RedirectResponse("/", status_code=302)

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
                "Discord token exchange failed: %s",
                token_response.text[:300],
            )
            raise HTTPException(
                502,
                "Discord sign-in failed.",
            )

        token = token_response.json()["access_token"]

        user_response = await client.get(
            "https://discord.com/api/users/@me",
            headers={
                "Authorization": f"Bearer {token}"
            },
        )

        if user_response.status_code != 200:
            raise HTTPException(
                502,
                "Could not retrieve Discord account.",
            )

        user = user_response.json()

    request.session.clear()

    request.session["user"] = {
        "id": str(user["id"]),
        "username": (
            user.get("global_name")
            or user.get("username", "Discord user")
        ),
    }

    return RedirectResponse("/terminal", status_code=302)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=302)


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


TERMINAL_HTML = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AG Deploy Terminal</title>
<link rel="stylesheet"
 href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css">
<style>
* { box-sizing:border-box }
body {
  margin:0;
  background:#080d17;
  color:#e9efff;
  font:14px system-ui;
}
.wrap {
  max-width:1200px;
  margin:30px auto;
  padding:0 18px;
}
.top {
  display:flex;
  justify-content:space-between;
  align-items:center;
  gap:12px;
}
.panel {
  margin-top:20px;
  background:#101a2b;
  border:1px solid #26344e;
  border-radius:16px;
  padding:16px;
}
.controls {
  display:flex;
  gap:10px;
  flex-wrap:wrap;
  align-items:center;
}
select,button {
  background:#17243a;
  color:#eef;
  border:1px solid #344968;
  padding:10px 13px;
  border-radius:9px;
}
button { cursor:pointer }
button.primary {
  background:#5865f2;
  border:0;
}
#terminal {
  height:65vh;
  min-height:360px;
  background:#05080e;
  padding:10px;
  border-radius:10px;
  margin-top:14px;
}
.muted { color:#9aabc8 }
#status {
  margin-left:auto;
  color:#82e6b0;
}
a { color:#aab8ff }
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div>
      <h1>AG Deploy Terminal</h1>
      <div class="muted">Your registered VPS sessions</div>
    </div>
    <a href="/logout">Sign out</a>
  </div>

  <div class="panel">
    <div class="controls">
      <label for="servers">VPS</label>
      <select id="servers"></select>
      <button id="connect" class="primary">Connect</button>
      <button id="disconnect">Disconnect</button>
      <span id="status">Loading</span>
    </div>
    <div id="terminal"></div>
  </div>
</div>

<script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
<script>
const term = new Terminal({
  cursorBlink: true,
  fontSize: 14,
  theme: {
    background: "#05080e",
    foreground: "#e9efff"
  }
});

term.open(document.getElementById("terminal"));

const select = document.getElementById("servers");
const status = document.getElementById("status");

let socket = null;
let items = [];

function setStatus(value) {
  status.textContent = value;
}

function disconnect() {
  if (socket) {
    socket.close();
    socket = null;
  }
  setStatus("Disconnected");
}

function connect() {
  const id = select.value;

  if (!id) {
    setStatus("Select a VPS");
    return;
  }

  disconnect();

  const scheme =
    location.protocol === "https:" ? "wss" : "ws";

  socket = new WebSocket(
    `${scheme}://${location.host}/ws/${id}`
  );

  socket.onopen = () => setStatus("Connected");

  socket.onmessage = event => {
    try {
      const message = JSON.parse(event.data);

      if (message.type === "output") {
        term.write(message.data);
      }

      if (message.type === "error") {
        term.write(
          "\r\n\x1b[31m" +
          message.data +
          "\x1b[0m\r\n"
        );
        setStatus("Error");
      }
    } catch {
      term.write(event.data);
    }
  };

  socket.onclose = () => setStatus("Disconnected");
  socket.onerror = () => setStatus("Connection error");
}

async function loadServers() {
  const response = await fetch("/api/servers");

  if (response.status === 401) {
    location.href = "/login";
    return;
  }

  if (!response.ok) {
    setStatus("Could not load VPS list");
    return;
  }

  items = await response.json();
  select.innerHTML = "";

  if (!items.length) {
    select.add(new Option("No active VPS", ""));
    setStatus("No VPS registered");
    return;
  }

  items.forEach(server => {
    select.add(
      new Option(
        `${server.name} · ${server.tier}`,
        server.id
      )
    );
  });

  setStatus("Ready");

  // Automatically connect to the first active VPS.
  if (!new URLSearchParams(location.search).has("manual")) {
    select.value = String(items[0].id);
    setTimeout(connect, 350);
  }
}

document.getElementById("connect").onclick = connect;
document.getElementById("disconnect").onclick = disconnect;

term.onData(data => {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({
      type: "input",
      data: data
    }));
  }
});

loadServers().catch(() => setStatus("Load failed"));
</script>
</body>
</html>
"""


@app.get("/terminal", response_class=HTMLResponse)
async def terminal_page(request: Request):
    if not get_user(request):
        return RedirectResponse("/login", status_code=302)

    return HTMLResponse(TERMINAL_HTML)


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
            "data": "SSH private key file is missing.",
        })
        await websocket.close(code=1011)
        return

    ssh = None
    process = None
    output_task = None

    try:
        known_hosts = (
            SSH_KNOWN_HOSTS
            if Path(SSH_KNOWN_HOSTS).is_file()
            else None
        )

        ssh = await asyncssh.connect(
            row["host"],
            port=row["port"],
            username=SSH_USERNAME,
            client_keys=[SSH_PRIVATE_KEY],
            known_hosts=known_hosts,
            login_timeout=15,
        )

        process = await ssh.create_process(
            term_type="xterm-256color"
        )

        await websocket.send_json({
            "type": "output",
            "data": f"Connected to {row['name']} as {SSH_USERNAME}\r\n",
        })

        async def send_output():
            while True:
                data = await process.stdout.read(4096)

                if not data:
                    break

                await websocket.send_json({
                    "type": "output",
                    "data": data,
                })

        output_task = asyncio.create_task(send_output())

        while True:
            message = await websocket.receive_json()

            if message.get("type") == "input":
                process.stdin.write(
                    str(message.get("data", ""))
                )
                await process.stdin.drain()

    except WebSocketDisconnect:
        pass

    except Exception as exc:
        log.exception("Terminal session failed")

        try:
            await websocket.send_json({
                "type": "error",
                "data": f"SSH connection failed: {str(exc)[:250]}",
            })
        except Exception:
            pass

    finally:
        if output_task:
            output_task.cancel()

        if process:
            process.close()

        if ssh:
            ssh.close()
            try:
                await ssh.wait_closed()
            except Exception:
                pass
