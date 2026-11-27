"""
server_status_task.py — Actualiza el panel de estado del servidor cada 60s.
Edita un mensaje fijo en el canal configurado con /hlladmin setchannel canal_status.

get_team_view es pesado para RCON: con el server lleno se pide cada
TEAM_VIEW_EVERY_N_UPDATES actualizaciones (reusando la última en el medio)
y con el server vacío no se pide.
"""
import logging

import discord
from discord.ext import tasks

from api import crcon, CRCONError
from db import guild as db_guild
from services.server import build_server_status_embed, build_team_view_embeds

log = logging.getLogger(__name__)

UPDATE_INTERVAL_SECONDS = 60
TEAM_VIEW_EVERY_N_UPDATES = 2  # get_team_view cada 2 min


def setup_server_status_task(bot, pool):
    team_view_state = {"data": None, "updates_since": TEAM_VIEW_EVERY_N_UPDATES}

    @tasks.loop(seconds=UPDATE_INTERVAL_SECONDS)
    async def server_status_loop():
        try:
            async with pool.acquire() as conn:
                configs = await db_guild.get_all_server_status_configs(conn)

            if not configs:
                return

            try:
                info = await crcon.get_public_info()
            except CRCONError as e:
                log.warning(f"[server_status] CRCON error: {e}")
                return

            if not (info or {}).get("player_count"):
                # Server vacío: no hay equipos que mostrar
                team_view_state["data"] = {}
                team_view_state["updates_since"] = TEAM_VIEW_EVERY_N_UPDATES
            elif team_view_state["updates_since"] >= TEAM_VIEW_EVERY_N_UPDATES:
                try:
                    team_view_state["data"] = await crcon.get_team_view()
                    team_view_state["updates_since"] = 1
                except CRCONError as e:
                    # Se sigue mostrando la última vista de equipos conocida
                    log.warning(f"[server_status] get_team_view falló: {e}")
            else:
                team_view_state["updates_since"] += 1
            team_view = team_view_state["data"]

            from config import CRCON_URL
            embed = build_server_status_embed(info, {}, [], crcon_url=CRCON_URL)

            for row in configs:
                guild_id    = row["guild_id"]
                channel_id  = row["server_status_channel_id"]
                message_id  = row["server_status_message_id"]

                channel = bot.get_channel(channel_id)
                if channel is None:
                    try:
                        channel = await bot.fetch_channel(channel_id)
                    except discord.HTTPException:
                        continue

                by_team   = (info or {}).get("player_count_by_team") or {}
                team_embeds = build_team_view_embeds(
                    team_view or {},
                    allied=by_team.get("allied", 0),
                    axis=by_team.get("axis", 0),
                )
                embeds = [embed] + team_embeds

                # Mensaje principal (embeds) — siempre se edita
                if message_id:
                    try:
                        msg = await channel.fetch_message(message_id)
                        await msg.edit(embeds=embeds)
                    except discord.NotFound:
                        message_id = None
                    except discord.HTTPException as e:
                        log.warning(f"[server_status] Error editando mensaje: {e}")

                if not message_id:
                    try:
                        new_msg = await channel.send(embeds=embeds)
                        async with pool.acquire() as conn:
                            await db_guild.set_server_status_message_id(conn, guild_id, new_msg.id)
                    except discord.HTTPException as e:
                        log.warning(f"[server_status] Error enviando mensaje: {e}")



        except Exception as e:
            log.error(f"[server_status] Error en loop: {e}", exc_info=True)

    @server_status_loop.before_loop
    async def before():
        await bot.wait_until_ready()

    server_status_loop.start()
    return server_status_loop