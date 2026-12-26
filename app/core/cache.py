import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.core.config import get_settings

log = logging.getLogger("planner.cache")

# Redis отвечает за миллисекунды. Если он завис, ждать дольше незачем: сервер работает и без него.
_TIMEOUT_S = 0.5


# Счётчик и его срок ставятся одной командой: при обрыве связи между INCR и EXPIRE ключ остался бы
# без срока и отказывал бы вечно. Ключу, который уже остался без срока, срок возвращается.
_HIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return count
"""

# Замок снимает только его владелец: после истечения срока он мог достаться другому.
_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if tonumber(ARGV[2]) > 0 then return redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
return redis.call('DEL', KEYS[1])
"""


class Cache(Protocol):
    async def get_json(self, key: str) -> Any | None: ...
    async def set_json(self, key: str, value: Any, ttl_s: int) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def get_int(self, key: str) -> int: ...
    async def hit(self, key: str, window_s: int) -> int: ...
    async def acquire(self, key: str, token: str, ttl_s: float) -> bool | None: ...
    async def release(self, key: str, token: str, keep_s: float) -> None: ...
    async def ping(self) -> bool: ...
    async def close(self) -> None: ...


class RedisCache:
    """Кэш в Redis. Любая ошибка Redis трактуется как промах: кэш не должен ронять запрос."""

    def __init__(self, url: str) -> None:
        # Без повторов: каждый прибавил бы к ответу ещё один таймаут.
        self._redis = Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=_TIMEOUT_S,
            socket_connect_timeout=_TIMEOUT_S,
            retry=Retry(NoBackoff(), 0),
        )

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

    async def hit(self, key: str, window_s: int) -> int:
        """Считает обращение и возвращает, сколько их было в текущем окне.
        При сбое Redis возвращает 0: ограничение частоты не должно ронять вход."""
        try:
            return int(await self._redis.eval(_HIT_SCRIPT, 1, key, window_s))
        except RedisError as exc:
            log.warning("cache hit failed: %s", exc)
            return 0

    async def acquire(self, key: str, token: str, ttl_s: float) -> bool | None:
        """Занимает замок, общий для всех процессов. False — занят, None — Redis недоступен."""
        try:
            return bool(await self._redis.set(key, token, nx=True, px=round(ttl_s * 1000)))
        except RedisError as exc:
            log.warning("cache acquire failed: %s", exc)
            return None

    async def release(self, key: str, token: str, keep_s: float) -> None:
        """Освобождает свой замок через `keep_s` секунд."""
        try:
            await self._redis.eval(_RELEASE_SCRIPT, 1, key, token, round(keep_s * 1000))
        except RedisError as exc:
            log.warning("cache release failed: %s", exc)

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except RedisError:
            return False

    async def close(self) -> None:
        await self._redis.aclose()


class MemoryCache:
    """Внутрипроцессный кэш на случай, когда Redis не настроен (тесты, локальный запуск)."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[float, str]] = {}
        self._counters: dict[str, int] = {}
        self._windows: dict[str, tuple[float, int]] = {}
        self._locks: dict[str, tuple[float, str]] = {}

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

    async def hit(self, key: str, window_s: int) -> int:
        now = time.monotonic()
        expires_at, count = self._windows.get(key, (0.0, 0))
        if expires_at < now:
            expires_at, count = now + window_s, 0
        self._windows[key] = (expires_at, count + 1)
        return count + 1

    async def acquire(self, key: str, token: str, ttl_s: float) -> bool | None:
        now = time.monotonic()
        if key in self._locks and self._locks[key][0] > now:
            return False
        self._locks[key] = (now + ttl_s, token)
        return True

    async def release(self, key: str, token: str, keep_s: float) -> None:
        if key in self._locks and self._locks[key][1] == token:
            self._locks[key] = (time.monotonic() + keep_s, token)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._data.clear()
        self._counters.clear()
        self._windows.clear()
        self._locks.clear()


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


async def cached_catalog(suffix: str, compute: Callable[[], Awaitable[Any]]) -> Any:
    """Ответ каталога из кэша, а при промахе — вычисленный и положенный в кэш.

    `compute` возвращает значение, пригодное для JSON. Если он бросает исключение
    (например, «не найдено»), в кэш ничего не попадает.
    """
    cache = get_cache()
    key = await catalog_key(suffix)
    hit = await cache.get_json(key)
    if hit is not None:
        return hit
    value = await compute()
    await cache.set_json(key, value, get_settings().catalog_cache_ttl_s)
    return value
