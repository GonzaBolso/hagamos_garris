"""crcon.py — Cliente HTTP para CRCON. Sin lógica de negocio."""
import asyncio
import json
import logging
import time

import aiohttp
import config

log = logging.getLogger(__name__)

# get_public_info lo piden los 3 loops (collector, live polling, detector de
# eventos) y CRCON lo resuelve con varios comandos RCON. Se comparte una
# respuesta reciente para no sumar conexiones a un server que ya las corta.
PUBLIC_INFO_TTL_SECONDS = 20

# Pausa mínima entre message_player (evita ráfagas de comandos RCON).
MESSAGE_MIN_INTERVAL_SECONDS = 0.3

_public_info_cache = {"expires": 0.0, "result": None}
_public_info_lock = asyncio.Lock()
_message_lock = asyncio.Lock()
_last_message_at = 0.0


async def _read_json(resp: aiohttp.ClientResponse, endpoint: str) -> dict:
    """Parsea la respuesta. CRCON a veces responde HTML o vacío: error descriptivo, sin traceback."""
    text = await resp.text()
    try:
        data = json.loads(text)
    except ValueError:
        snippet = " ".join(text.split())[:120] or "(vacía)"
        raise RuntimeError(f"{endpoint}: respuesta no JSON (HTTP {resp.status}): {snippet}") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"{endpoint}: respuesta inesperada (HTTP {resp.status})")
    return data


async def _get(session: aiohttp.ClientSession, endpoint: str, **params) -> dict:
    url = f"{config.CRCON_URL}/api/{endpoint}"
    async with session.get(url, params=params or None) as resp:
        data = await _read_json(resp, endpoint)
        if data.get("failed"):
            raise RuntimeError(f"{endpoint} falló: {data.get('error')}")
        return data.get("result") or {}


async def _post(session: aiohttp.ClientSession, endpoint: str, body: dict) -> dict:
    url = f"{config.CRCON_URL}/api/{endpoint}"
    async with session.post(url, json=body) as resp:
        data = await _read_json(resp, endpoint)
        if data.get("failed"):
            raise RuntimeError(f"{endpoint} falló: {data.get('error')}")
        return data.get("result") or {}


async def fetch_scoreboard_maps(session: aiohttp.ClientSession, page: int = 1) -> dict:
    return await _get(session, "get_scoreboard_maps", page=page, page_size=100)


async def fetch_map_scoreboard(session: aiohttp.ClientSession, map_id: int) -> dict:
    return await _get(session, "get_map_scoreboard", map_id=map_id)


async def fetch_public_info(session: aiohttp.ClientSession) -> dict:
    if _public_info_cache["expires"] > time.monotonic():
        return _public_info_cache["result"]
    async with _public_info_lock:
        # otro loop pudo haberlo traído mientras esperábamos el lock
        if _public_info_cache["expires"] > time.monotonic():
            return _public_info_cache["result"]
        result = await _get(session, "get_public_info")
        _public_info_cache["result"] = result
        _public_info_cache["expires"] = time.monotonic() + PUBLIC_INFO_TTL_SECONDS
        return result


async def fetch_team_view(session: aiohttp.ClientSession) -> dict:
    return await _get(session, "get_team_view")


async def fetch_live_game_stats(session: aiohttp.ClientSession) -> dict:
    return await _get(session, "get_live_game_stats")


async def fetch_recent_logs(session: aiohttp.ClientSession,
                             limit: int = 500, action: str = "") -> list:
    """
    Trae los últimos N eventos del log. No tiene from/till — el caller
    es responsable de deduplicar por clave compuesta (ver make_event_key).
    """
    body = {
        "end": limit,
        "filter_action": [action] if action else [],
        "filter_player": [],
        "exact_action": bool(action),
        "inclusive_filter": True,
    }
    result = await _post(session, "get_recent_logs", body)
    return (result or {}).get("logs") or []


async def send_webhook(session: aiohttp.ClientSession, message: str) -> None:
    """Manda un mensaje al canal de status via webhook. No falla si no está configurado."""
    if not config.STATUS_WEBHOOK_URL:
        return
    try:
        async with session.post(
            config.STATUS_WEBHOOK_URL,
            json={"content": message},
            headers={"Content-Type": "application/json"},
        ) as resp:
            if resp.status not in (200, 204):
                log.warning(f"Webhook respondió {resp.status}")
    except Exception as e:
        log.warning(f"No se pudo mandar webhook: {e}")


async def message_player(session: aiohttp.ClientSession,
                          player_id: str, player_name: str, message: str) -> bool:
    """Manda un mensaje in-game a un jugador via CRCON. Los envíos se espacian."""
    global _last_message_at
    async with _message_lock:
        wait = _last_message_at + MESSAGE_MIN_INTERVAL_SECONDS - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with session.post(
                f"{config.CRCON_URL}/api/message_player",
                json={"player_id": player_id, "player_name": player_name,
                      "message": message, "reason": ""},
                headers=config.HEADERS,
            ) as resp:
                data = await resp.json(content_type=None)
                return bool((data or {}).get("result", False))
        except Exception as e:
            log.warning(f"message_player falló: {e}")
            return False
        finally:
            _last_message_at = time.monotonic()
