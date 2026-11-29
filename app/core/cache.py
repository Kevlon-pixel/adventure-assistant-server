import json
import logging
import time
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings

log = logging.getLogger("planner.cache")


class Cache(Protocol):
    async def get_json(self, key: str) -> Any | None: ...
    async def set_json(self, key: str, value: Any, ttl_s: int) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def get_int(self, key: str) -> int: ...
    async def close(self) -> None: ...


class RedisCache:
    """Кэш в Redis. Любая ошибка Redis трактуется как промах: кэш не должен ронять запрос."""

    def __init__(self, url: str) -> None:
        self._redis = Redis.from_url(url, decode_responses=True)

    async def get_json(self, key: str) -> Any | None:
        try:
            raw = await self._redis.get(key)
        except RedisError as exc:
            log.warning("cache get failed: %s", exc)
            return None
        return json.loads(raw) if raw is not None else None

    async def set_json(self, key: str, value: Any, ttl_s: int) -> None:
        try:
            await self._redis.set(key, json.dumps(value, ensure_ascii=False), ex=ttl_s)
        except RedisError as exc:
            log.warning("cache set failed: %s", exc)

    async def incr(self, key: str) -> int:
        try:
            return int(await self._redis.incr(key))
        except RedisError as exc:
            log.warning("cache incr failed: %s", exc)
            return 0

    async def get_int(self, key: str) -> int:
        try:
            raw = await self._redis.get(key)
        except RedisError as exc:
            log.warning("cache get failed: %s", exc)
            return 0
        return int(raw) if raw is not None else 0

    async def close(self) -> None:
        await self._redis.aclose()


class MemoryCache:
    """Внутрипроцессный кэш на случай, когда Redis не настроен (тесты, локальный запуск)."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[float, str]] = {}
        self._counters: dict[str, int] = {}

    async def get_json(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None:
            return None
        expires_at, raw = item
        if expires_at < time.monotonic():
            del self._data[key]
            return None
        return json.loads(raw)

    async def set_json(self, key: str, value: Any, ttl_s: int) -> None:
        self._data[key] = (time.monotonic() + ttl_s, json.dumps(value, ensure_ascii=False))

    async def incr(self, key: str) -> int:
        self._counters[key] = self._counters.get(key, 0) + 1
        return self._counters[key]

    async def get_int(self, key: str) -> int:
        return self._counters.get(key, 0)

    async def close(self) -> None:
        self._data.clear()
        self._counters.clear()


_cache: Cache | None = None


def get_cache() -> Cache:
    global _cache
    if _cache is None:
        url = get_settings().redis_url
        _cache = RedisCache(url) if url else MemoryCache()
    return _cache


async def close_cache() -> None:
    global _cache
    if _cache is not None:
        await _cache.close()
    _cache = None


# Каталог кэшируется целыми ответами. Вместо точечного удаления ключей при правке
# каталога увеличивается номер версии, который входит в каждый ключ: старые записи
# перестают находиться и сами истекают по TTL.
CATALOG_VERSION_KEY = "catalog:version"


async def catalog_key(suffix: str) -> str:
    version = await get_cache().get_int(CATALOG_VERSION_KEY)
    return f"catalog:v{version}:{suffix}"


async def invalidate_catalog() -> None:
    await get_cache().incr(CATALOG_VERSION_KEY)
