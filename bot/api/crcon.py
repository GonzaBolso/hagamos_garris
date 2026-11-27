"""api/crcon.py — Cliente HTTP para CRCON."""
import asyncio
import json
import logging
import time
import aiohttp
import config

log = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_DELAY = 1.0  # segundos, se duplica en cada intento

# Endpoints que CRCON resuelve con varios comandos RCON contra el server de HLL.
# Varias tasks los piden por separado; se comparte una respuesta reciente para
# no sumar conexiones a un server que ya las corta (ver info_local/investigacion_stats.md).
CACHE_TTL_SECONDS = {
    "get_public_info":     30,
    "get_historical_logs": 20,
}

# Pausa mínima entre message_player: evita ráfagas de ~100 comandos RCON seguidos.
MESSAGE_MIN_INTERVAL_SECONDS = 0.3


class CRCONError(Exception):
    pass


class CRCONClient:
    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._cache: dict = {}  # clave -> (expira_monotonic, resultado)
        self._cache_locks: dict = {}
        self._message_lock = asyncio.Lock()
        self._last_message_at = 0.0

    async def start(self):
        log.info(f"CRCON URL: {config.CRCON_URL}")
        log.info(f"API KEY (primeros 8 chars): {config.CRCON_API_KEY[:8]}...")
        timeout = aiohttp.ClientTimeout(total=15)
        self._session = aiohttp.ClientSession(
            headers={
                "Authorization": f"bearer {config.CRCON_API_KEY}",
                "Content-Type": "application/json",
                "Connection": "keep-alive",
            },
            timeout=timeout,
        )

    async def close(self):
        if self._session:
            await self._session.close()

    async def _request(self, method: str, endpoint: str, retries: int = MAX_RETRIES, **kwargs):
        url = f"{config.CRCON_URL}/api/{endpoint}"
        last_error = None

        for attempt in range(1, retries + 1):
            try:
                async with self._session.request(method, url, **kwargs) as resp:
                    text = await resp.text()
                    try:
                        data = json.loads(text)
                    except ValueError:
                        # CRCON a veces responde HTML (página de error) o vacío
                        snippet = " ".join(text.split())[:120] or "(vacía)"
                        raise CRCONError(
                            f"{endpoint}: respuesta no JSON (HTTP {resp.status}): {snippet}"
                        ) from None
                    if not isinstance(data, dict):
                        raise CRCONError(f"{endpoint}: respuesta inesperada (HTTP {resp.status})")
                    log.debug(f"{method} {url} -> failed={data.get('failed')} error={data.get('error')}")
                    if data.get("failed"):
                        raise CRCONError(data.get("error") or endpoint)
                    return data.get("result")
            except (aiohttp.ClientConnectionError, aiohttp.ServerDisconnectedError,
                    ConnectionResetError, asyncio.TimeoutError) as e:
                last_error = e
                log.warning(f"Intento {attempt}/{retries} falló para {endpoint}: {e}")
                if attempt < retries:
                    await asyncio.sleep(RETRY_DELAY * attempt)
                continue

        raise CRCONError(f"No se pudo conectar a CRCON tras {retries} intento(s) ({endpoint}): {last_error}")

    async def _get(self, endpoint: str, **params):
        ttl = CACHE_TTL_SECONDS.get(endpoint)
        if not ttl:
            return await self._request("GET", endpoint, params=params or None)
        return await self._cached(endpoint, params, ttl,
                                  lambda: self._request("GET", endpoint, params=params or None))

    async def _post(self, endpoint: str, **body):
        ttl = CACHE_TTL_SECONDS.get(endpoint)
        if ttl:
            # POST de solo lectura (ej. get_historical_logs): cacheable y reintentable
            return await self._cached(endpoint, body, ttl,
                                      lambda: self._request("POST", endpoint, json=body or {}))
        # POST con efectos (message_player, add_vip): sin reintentos para no duplicar
        return await self._request("POST", endpoint, retries=1, json=body or {})

    async def _cached(self, endpoint: str, args: dict, ttl: float, fetch):
        key = endpoint + json.dumps(args or {}, sort_keys=True, default=str)
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        lock = self._cache_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # otra task pudo haberlo traído mientras esperábamos el lock
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
            result = await fetch()
            self._cache[key] = (time.monotonic() + ttl, result)
            return result

    # ── Servidor ──────────────────────────────────────────────
    async def get_gamestate(self):
        return await self._get("get_gamestate")

    async def get_slots(self):
        return await self._get("get_slots")

    async def get_map(self):
        return await self._get("get_map")

    async def get_next_map(self):
        return await self._get("get_next_map")

    # ── Jugadores ─────────────────────────────────────────────
    async def get_players(self):
        return await self._get("get_players")

    async def get_detailed_players(self):
        return await self._get("get_detailed_players")

    async def get_player_profile(self, steam_id: str, num_sessions: int = 1):
        return await self._get("get_player_profile", player_id=steam_id, num_sessions=num_sessions)

    async def get_players_history(self, player_id: str = None, player_name: str = None,
                                   page: int = 1, page_size: int = 10):
        params = {"page": page, "page_size": page_size}
        if player_id:
            params["player_id"] = player_id
        if player_name:
            params["player_name"] = player_name
        return await self._get("get_players_history", **params)

    # ── Stats ─────────────────────────────────────────────────
    async def get_live_game_stats(self):
        return await self._get("get_live_game_stats")

    async def get_live_scoreboard(self):
        return await self._get("get_live_scoreboard")

    async def get_scoreboard_maps(self, page: int = 1, page_size: int = 100):
        return await self._get("get_scoreboard_maps", page=page, page_size=page_size)

    async def get_map_scoreboard(self, map_id: int):
        return await self._get("get_map_scoreboard", map_id=map_id)

    async def get_public_info(self):
        return await self._get("get_public_info")

    async def get_team_view(self):
        return await self._get("get_team_view")

    async def get_historical_logs(self, action: str = "", limit: int = 10, time_sort: str = "desc"):
        """Log histórico persistido en CRCON, filtrado en el server (no escanea líneas crudas)."""
        result = await self._post(
            "get_historical_logs",
            player_name="",
            action=action,
            player_id="",
            **{"from": None, "till": None},
            limit=limit,
            time_sort=time_sort,
            exact_player=False,
            exact_action=bool(action),
        )
        return result or []

    # ── Mensajes y acciones ───────────────────────────────────
    async def message_player(self, player_id: str, player_name: str, message: str) -> bool:
        # Serializa y espacia todos los envíos del bot (mensajes automáticos,
        # desafíos, cierres) para no mandar ráfagas de comandos RCON.
        async with self._message_lock:
            wait = self._last_message_at + MESSAGE_MIN_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                result = await self._post(
                    "message_player",
                    player_id=player_id,
                    player_name=player_name,
                    message=message,
                    reason="",
                )
            finally:
                self._last_message_at = time.monotonic()
        return bool(result)

    # ── VIP ───────────────────────────────────────────────────
    async def get_vip_ids(self):
        return await self._get("get_vip_ids")

    async def add_vip(self, player_id: str, player_name: str,
                      expiration: str, description: str = "") -> bool:
        result = await self._post(
            "add_vip",
            player_id=player_id,
            description=description,
            expiration=expiration,
            forward=False,
        )
        return bool(result)


crcon = CRCONClient()