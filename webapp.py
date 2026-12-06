        rows = con.execute(
            "SELECT id,name,ip,tier,status FROM servers "
            "WHERE user_id=? AND status='active' ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
    return [
        {"id": row["id"], "name": row["name"], "ip": row["ip"], "tier": row["tier"]}
        for row in rows
    ]


@app.websocket("/ws/{server_id}")
async def terminal_socket(websocket: WebSocket, server_id: int):
    user = websocket.scope.get("session", {}).get("discord_user")
    if not user:
        await websocket.close(code=4401)
        return
    if SSH_USERNAME == "root" and not ALLOW_ROOT_SSH:
        await websocket.close(code=1011, reason="Root SSH is disabled; configure a dedicated SSH user")
        return
    with get_db() as con:
        server = con.execute(
            "SELECT id,ip FROM servers WHERE id=? AND user_id=? AND status='active'",
            (server_id, user["id"]),
        ).fetchone()
    if not server:
        await websocket.close(code=4404)
        return
    if not SSH_PRIVATE_KEY or not Path(SSH_PRIVATE_KEY).is_file():
        await websocket.close(code=1011, reason="Server SSH key is not configured")
        return
    if not SSH_KNOWN_HOSTS or not Path(SSH_KNOWN_HOSTS).is_file():
        await websocket.close(code=1011, reason="SSH known-hosts file is missing")
        return

    await websocket.accept()
    try:
        async with asyncssh.connect(
            server["ip"],
            username=SSH_USERNAME,
            client_keys=[SSH_PRIVATE_KEY],
            known_hosts=SSH_KNOWN_HOSTS,
            connect_timeout=12,
            login_timeout=12,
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

            async def browser_to_ssh():
                while True:
                    message = await websocket.receive_json()
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == "input":
                        raw = message.get("data", "")
                        if not isinstance(raw, str) or len(raw) > 32768:
                            continue
                        try:
                            process.stdin.write(bytes.fromhex(raw))
                            await process.stdin.drain()
                        except ValueError:
                            continue
                    elif message.get("type") == "resize":
                        try:
                            cols = max(40, min(240, int(message.get("cols", 120))))
                            rows = max(10, min(100, int(message.get("rows", 32))))
                            process.change_terminal_size(cols, rows)
                        except (TypeError, ValueError):
                            continue

            reader = asyncio.create_task(ssh_to_browser())
            writer = asyncio.create_task(browser_to_ssh())
            tasks = {reader, writer}
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exc = task.exception()
                    if exc:
                        raise exc
            finally:
                for task in (reader, writer):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(reader, writer, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("Terminal SSH session failed for server id %s", server_id)
        try:
            await websocket.close(code=1011, reason="SSH connection failed; check SSH access and host key")
        except Exception:
            pass


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/health")
async def health():
    return {"status": "ok", "database": DB_PATH.is_file()}
