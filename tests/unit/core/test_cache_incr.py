"""CacheManager.incr counts atomically in a fixed window."""

import asyncio
import os
from fnmatch import fnmatch
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.cache.backends.disk import DiskCacheBackend
from app.core.cache.backends.memory import InMemoryCacheBackend
from app.core.cache.backends.redis import RedisCacheBackend
from app.core.cache.manager import CacheManager


@pytest.mark.asyncio
async def test_memory_incr_is_atomic_under_concurrency():
    cache = CacheManager(backend=InMemoryCacheBackend(max_size=10, default_ttl=60))
    await cache.connect()
    counts = await asyncio.gather(*(cache.incr("k", ttl=60) for _ in range(50)))
    assert sorted(counts) == list(range(1, 51))


@pytest.mark.asyncio
async def test_memory_incr_window_expires_and_is_not_extended():
    backend = InMemoryCacheBackend(max_size=10, default_ttl=60)
    cache = CacheManager(backend=backend)
    await cache.connect()
    assert await cache.incr("k", ttl=1) == 1
    assert await cache.incr("k", ttl=1) == 2
    await asyncio.sleep(1.1)
    assert await cache.incr("k", ttl=1) == 1


class _GetSetOnly:
    """A backend with no incr, to reach the manager's get-then-set fallback."""

    def __init__(self):
        self.store: dict = {}

    async def connect(self):
        return None

    def is_available(self):
        return True

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ttl=None):
        self.store[key] = value
        return True


@pytest.mark.asyncio
async def test_backend_without_incr_falls_back_to_get_set():
    cache = CacheManager(backend=_GetSetOnly())
    counts = await asyncio.gather(*(cache.incr("k", ttl=60) for _ in range(10)))
    assert sorted(counts) == list(range(1, 11))


@pytest.mark.asyncio
async def test_disk_incr_keeps_a_fixed_window(tmp_path):
    cache = CacheManager(backend=DiskCacheBackend(directory=str(tmp_path)))
    await cache.connect()
    assert await cache.incr("k", ttl=1) == 1
    await asyncio.sleep(0.6)
    assert await cache.incr("k", ttl=1) == 2
    await asyncio.sleep(0.6)  # 1.2 s after the first hit: the window has ended
    assert await cache.incr("k", ttl=1) == 1
    await cache.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["memory", "disk", "redis"])
async def test_a_value_taken_by_many_at_once_goes_to_one_caller(name, tmp_path):
    """An OAuth code is read with get_and_delete, so two requests must never both get it."""
    backends = {
        "memory": lambda: InMemoryCacheBackend(max_size=10, default_ttl=60),
        "disk": lambda: DiskCacheBackend(directory=str(tmp_path)),
        "redis": lambda: RedisCacheBackend(
            os.environ.get("REDIS_URL", "redis://localhost:6379/0"), key_prefix=f"{tmp_path}:"
        ),
    }
    cache = CacheManager(backend=backends[name]())
    await cache.connect()
    if not cache.is_available():
        pytest.skip("no Redis here")
    for turn in range(20):
        await cache.set("code", {"turn": turn}, ttl=60)
        taken = await asyncio.gather(*(cache.get_and_delete("code") for _ in range(8)))
        assert [value for value in taken if value is not None] == [{"turn": turn}]
    await cache.disconnect()


@pytest.mark.asyncio
async def test_memory_counter_survives_lru_eviction():
    cache = CacheManager(backend=InMemoryCacheBackend(max_size=2, default_ttl=60))
    await cache.connect()
    assert await cache.incr("limit", ttl=60) == 1
    for i in range(10):
        await cache.set(f"other{i}", i)
    assert await cache.incr("limit", ttl=60) == 2


KEYS = ["rl:a", "rl:b", "page:a", "page:b"]
STEPS = st.lists(
    st.tuples(
        st.sampled_from(["set", "delete", "incr", "decr", "delete_pattern"]),
        st.sampled_from(KEYS),
        st.sampled_from(["rl:*", "page:*", "*:a", "*", "none:*"]),
    ),
    max_size=30,
)


async def _run(backend, steps) -> list:
    """Counters and entries use different names, as in the app. Returns every answer."""
    cache = CacheManager(backend=backend)
    await cache.connect()
    answers = []
    for step, key, pattern in steps:
        if step == "delete_pattern":
            answers.append(await cache.delete_pattern(pattern))
        elif step in ("incr", "decr"):
            answers.append(await getattr(backend, step)(f"n:{key}"))
        elif step == "set":
            await cache.set(key, key)
        else:
            await cache.delete(key)
        answers.append([await cache.get(name) for name in KEYS])
        answers.append([await backend.get_counter(f"n:{name}") for name in KEYS])
    await cache.disconnect()
    return answers


def _expected(steps) -> list:
    entries: dict[str, str] = {}
    counters: dict[str, int] = {}
    answers = []
    for step, key, pattern in steps:
        if step == "delete_pattern":
            gone = 0
            for store in (entries, counters):
                for name in [name for name in store if fnmatch(name, pattern)]:
                    del store[name]
                    gone += 1
            answers.append(gone)
        elif step == "incr":
            counters[f"n:{key}"] = counters.get(f"n:{key}", 0) + 1
            answers.append(counters[f"n:{key}"])
        elif step == "decr":
            if f"n:{key}" in counters:
                counters[f"n:{key}"] = max(0, counters[f"n:{key}"] - 1)
            answers.append(counters.get(f"n:{key}", 0))
        elif step == "set":
            entries[key] = key
        else:
            entries.pop(key, None)
        answers.append([entries.get(name) for name in KEYS])
        answers.append([counters.get(f"n:{name}", 0) for name in KEYS])
    return answers


@settings(max_examples=40)
@given(steps=STEPS)
def test_memory_and_disk_answer_like_a_plain_dictionary(steps) -> None:
    """The number delete_pattern returns counts entries and counters on both."""
    expected = _expected(steps)
    assert asyncio.run(_run(InMemoryCacheBackend(max_size=99, default_ttl=60), steps)) == expected
    with TemporaryDirectory() as directory:
        assert asyncio.run(_run(DiskCacheBackend(directory=directory), steps)) == expected
