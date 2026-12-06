            value=f"Plan: **{row['tier']}** · Status: **{row['status']}**\nHost: `{row['ip']}`",
            inline=False,
        )
    await interaction.response.send_message(embed=embed, ephemeral=True, view=terminal_view())


@bot.tree.command(name="terminal", description="Get your browser terminal link")
async def terminal(interaction: discord.Interaction):
    with get_db() as con:
        count = con.execute(
            "SELECT COUNT(*) AS n FROM servers WHERE user_id=? AND status='active'",
            (interaction.user.id,),
        ).fetchone()["n"]
    if not count:
        await interaction.response.send_message("You have no active registered VPS.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Your browser terminal is ready. Sign in with the Discord account that owns the VPS.",
        ephemeral=True, view=terminal_view(),
    )


@bot.tree.command(name="admin_addvps", description="Register a provisioned VPS to a Discord user")
@admin_only()
@app_commands.describe(user="VPS owner", name="VPS display name", ip="VPS IP address", tier="Plan name")
async def admin_addvps(
    interaction: discord.Interaction, user: discord.User, name: str, ip: str, tier: str = "Free"
):
    await interaction.response.defer(ephemeral=True)
    try:
        host = valid_host(ip)
        if len(name.strip()) not in range(1, 49) or len(tier.strip()) not in range(1, 33):
            raise ValueError("Name must be 1–48 characters and tier 1–32 characters.")
        with get_db() as con:
            con.execute("INSERT OR IGNORE INTO users(id,credits) VALUES(?,0)", (user.id,))
            cur = con.execute(
                "INSERT INTO servers(user_id,name,tier,ip) VALUES(?,?,?,?)",
                (user.id, name.strip(), tier.strip(), host),
            )
            server_id = cur.lastrowid
            # Mark the oldest pending request fulfilled, if one exists.
            req = con.execute(
                "SELECT id FROM deployment_requests WHERE user_id=? AND status='pending' ORDER BY id LIMIT 1",
                (user.id,),
            ).fetchone()
            if req:
                con.execute("UPDATE deployment_requests SET status='fulfilled' WHERE id=?", (req["id"],))
            con.execute("INSERT INTO audit(actor,action,details) VALUES(?,?,?)",
                        (interaction.user.id, "add_vps", f"server={server_id}; owner={user.id}; host={host}"))
        await interaction.followup.send(f"Registered VPS **#{server_id}** for {user.mention}.", ephemeral=True)
        try:
            await user.send(
                f"Your VPS **{name}** has been registered. Open your browser terminal here:",
                view=terminal_view(),
            )
        except discord.Forbidden:
            pass
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
    except Exception:
        log.exception("admin_addvps failed")
        await interaction.followup.send("Could not register the VPS. Check bot logs.", ephemeral=True)


@bot.tree.command(name="admin_removevps", description="Deactivate a registered VPS")
@admin_only()
@app_commands.describe(server_id="Local VPS ID", reason="Optional reason")
async def admin_removevps(interaction: discord.Interaction, server_id: int, reason: str = "Admin action"):
    with get_db() as con:
        row = con.execute("SELECT id,user_id,name FROM servers WHERE id=?", (server_id,)).fetchone()
        if row:
            con.execute("UPDATE servers SET status='inactive' WHERE id=?", (server_id,))
            con.execute("INSERT INTO audit(actor,action,details) VALUES(?,?,?)",
                        (interaction.user.id, "remove_vps", f"server={server_id}; reason={reason[:300]}"))
    if not row:
        await interaction.response.send_message("VPS ID not found.", ephemeral=True)
    else:
        await interaction.response.send_message(
            f"Deactivated VPS **#{server_id} — {row['name']}**.", ephemeral=True
        )


@bot.tree.command(name="admin_addcredits", description="Add credits to a user's account")
@admin_only()
@app_commands.describe(user="Account owner", amount="Positive number of credits")
async def admin_addcredits(interaction: discord.Interaction, user: discord.User, amount: app_commands.Range[int, 1, 1000000]):
    with get_db() as con:
        con.execute("INSERT OR IGNORE INTO users(id,credits) VALUES(?,0)", (user.id,))
        con.execute("UPDATE users SET credits=credits+? WHERE id=?", (amount, user.id))
        balance_now = con.execute("SELECT credits FROM users WHERE id=?", (user.id,)).fetchone()["credits"]
        con.execute("INSERT INTO audit(actor,action,details) VALUES(?,?,?)",
                    (interaction.user.id, "add_credits", f"user={user.id}; amount={amount}"))
    await interaction.response.send_message(
        f"Added **{amount} credits** to {user.mention}. New balance: **{balance_now}**.",
        ephemeral=True,
    )


@bot.tree.command(name="admin_status", description="Show AG Deploy service and inventory status")
@admin_only()
async def admin_status(interaction: discord.Interaction):
    with get_db() as con:
        users = con.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        active = con.execute("SELECT COUNT(*) AS n FROM servers WHERE status='active'").fetchone()["n"]
        pending = con.execute("SELECT COUNT(*) AS n FROM deployment_requests WHERE status='pending'").fetchone()["n"]
    embed = discord.Embed(title="AG Deploy Status", color=discord.Color.blurple())
    embed.add_field(name="Users", value=str(users), inline=True)
    embed.add_field(name="Active VPS", value=str(active), inline=True)
    embed.add_field(name="Pending requests", value=str(pending), inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        message = str(error) or "You are not authorized to use this command."
    else:
        log.exception("Application command failed", exc_info=error)
        message = "The command failed. Please check the bot logs."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.warning("Could not send application command error response")

