
import os
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import urlencode

import asyncssh
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware

load_dotenv()

DB_PATH = os.getenv("DATABASE_PATH", "data/ag-deploy.sqlite3")
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "http://127.0.0.1:8000/auth/callback")
SESSION_SECRET = os.getenv("WEB_SESSION_SECRET", "")
SSH_PRIVATE_KEY = os.getenv("SSH_PRIVATE_KEY", "")
SSH_KNOWN_HOSTS = os.getenv("SSH_KNOWN_HOSTS", "data/known_hosts")
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"

if not SESSION_SECRET:
    raise RuntimeError("Set WEB_SESSION_SECRET in .env to a long random secret.")
if not all((DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET)):
    raise RuntimeError("Set DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET in .env.")

app = FastAPI(title="AG Deploy VPS Terminal")
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    same_site="lax",
    https_only=COOKIE_SECURE,
    max_age=60 * 60 * 8,
)

def get_db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con

def current_user(request: Request):
    return request.session.get("discord_user")

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    if not current_user(request):
        return HTMLResponse("""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AG VPS Terminal</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#090d16;color:#e8edf7;font:16px system-ui;display:grid;min-height:100vh;place-items:center}
main{max-width:560px;margin:24px;padding:36px;border:1px solid #253149;border-radius:20px;background:#101827}
h1{margin:0 0 10px;font-size:30px}p{color:#aab7cc;line-height:1.6}
a{display:inline-block;margin-top:18px;padding:12px 18px;border-radius:10px;background:#5865f2;color:white;text-decoration:none;font-weight:700}
small{display:block;margin-top:22px;color:#8392aa}
</style></head><body><main><h1>AG Deploy Terminal</h1>
<p>Secure browser terminal for VPS instances deployed through AG Deploy Bot.
Sign in with Discord to access only the VPS instances linked to your account.</p>
<a href="/login">Continue with Discord</a>
<small>This is a terminal access page, not a hosting administration dashboard.</small></main></body></html>""")
    return RedirectResponse("/terminal")

@app.get("/login")
async def login(request: Request):
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    }
    return RedirectResponse("https://discord.com/oauth2/authorize?" + urlencode(params))

@app.get("/auth/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("oauth_state", None)
    if not code or not expected or not secrets.compare_digest(state, expected):
        return HTMLResponse("Invalid login state. Please return and sign in again.", status_code=400)
    async with httpx.AsyncClient(timeout=15) as client:
        token_response = await client.post(
            "https://discord.com/api/oauth2/token",
            data={
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": DISCORD_REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_response.status_code != 200:
            return HTMLResponse("Discord authentication failed.", status_code=401)
        token = token_response.json()["access_token"]
        user_response = await client.get(
            "https://discord.com/api/users/@me",
            headers={"Authorization": f"Bearer {token}"},
        )
        if user_response.status_code != 200:
            return HTMLResponse("Could not read Discord account.", status_code=401)
        user = user_response.json()
    request.session.clear()
    request.session["discord_user"] = {
        "id": int(user["id"]),
        "username": user.get("global_name") or user.get("username", "Discord user"),
    }
    return RedirectResponse("/terminal")

@app.get("/terminal", response_class=HTMLResponse)
async def terminal_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/")
    html = (Path(__file__).parent / "web" / "terminal.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__USERNAME__", str(user["username"]).replace("<", "&lt;").replace(">", "&gt;")))

@app.get("/api/servers")
async def my_servers(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "Sign in required"}, status_code=401)
    with get_db() as con:
        rows = con.execute(
            "SELECT provider_id,name,ip,tier,status FROM servers WHERE user_id=? AND status='active' ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
    return [{"id": r["provider_id"], "name": r["name"], "ip": r["ip"], "tier": r["tier"]} for r in rows]

@app.websocket("/ws/{server_id}")
async def terminal_socket(websocket: WebSocket, server_id: int):
    user = websocket.scope.get("session", {}).get("discord_user")
    if not user:
        await websocket.close(code=4401)
        return
    with get_db() as con:
        server = con.execute(
            "SELECT provider_id,ip FROM servers WHERE provider_id=? AND user_id=? AND status='active'",
            (server_id, user["id"]),
        ).fetchone()
    if not server or not server["ip"] or server["ip"] == "pending":
        await websocket.close(code=4404)
        return
    if not SSH_PRIVATE_KEY or not Path(SSH_PRIVATE_KEY).is_file():
        await websocket.close(code=1011, reason="Server SSH key is not configured")
        return
    if not Path(SSH_KNOWN_HOSTS).is_file():
        await websocket.close(code=1011, reason="SSH host-key file is missing; see setup guide")
        return

    await websocket.accept()
    try:
        async with asyncssh.connect(
            server["ip"],
            username="root",
            client_keys=[SSH_PRIVATE_KEY],
            known_hosts=SSH_KNOWN_HOSTS,
            connect_timeout=12,
        ) as conn:
            process = await conn.create_process(
                term_type="xterm-256color",
                term_size=(120, 32),
                encoding=None,
            )
            async def ssh_to_browser():
                while True:
                    data = await process.stdout.read(4096)
                    if not data:
                        break
                    await websocket.send_bytes(data)
                err = await process.stderr.read()
                if err:
                    await websocket.send_bytes(err)

            async def browser_to_ssh():
                while True:
                    message = await websocket.receive_json()
                    if message.get("type") == "input":
                        process.stdin.write(bytes.fromhex(message.get("data", "")))
                    elif message.get("type") == "resize":
                        cols = max(40, min(240, int(message.get("cols", 120))))
                        rows = max(10, min(100, int(message.get("rows", 32))))
                        process.change_terminal_size(cols, rows)

            import asyncio
            reader = asyncio.create_task(ssh_to_browser())
            writer = asyncio.create_task(browser_to_ssh())
            done, pending = await asyncio.wait(
                {reader, writer}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.close(code=1011, reason="SSH connection failed; check server status and SSH host key")
        except Exception:
            pass

@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)
