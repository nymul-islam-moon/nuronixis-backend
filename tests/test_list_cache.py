"""The list cache: first page of a default view only, versioned invalidation, never fails a request."""
import time

import pytest

from app.core import list_cache
from app.core.list_query import ListParams


class FakeRedis:
    def __init__(self):
        self.data, self.hashes = {}, {}

    def get(self, k): return self.data.get(k)
    def set(self, k, v, ex=None): self.data[k] = v
    def incr(self, k): self.data[k] = str(int(self.data.get(k, 0)) + 1)

    def hincrby(self, h, f, n):
        self.hashes.setdefault(h, {})
        self.hashes[h][f] = str(int(self.hashes[h].get(f, 0)) + n)

    def hgetall(self, h): return dict(self.hashes.get(h, {}))


class DeadRedis:
    def get(self, *a, **k): raise ConnectionError("down")
    set = incr = hincrby = hgetall = get


@pytest.fixture()
def fake(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(list_cache, "_client", r)
    monkeypatch.setattr(list_cache, "_down_until", 0.0)
    monkeypatch.setattr(list_cache.settings, "LIST_CACHE_ENABLED", True)
    return r


def P(**kw):
    return ListParams(**{"offset": 0, "limit": 20, "q": "", "sort": None, "order": "desc", **kw})


def counted():
    calls = []
    def build():
        calls.append(1)
        return {"items": [len(calls)]}
    return calls, build


def test_second_call_is_served_from_the_cache(fake):
    calls, build = counted()
    first = list_cache.get_or_build("e", "page", "s1", P(), build)
    second = list_cache.get_or_build("e", "page", "s1", P(), build)
    assert first == second == {"items": [1]} and len(calls) == 1


def test_searches_and_later_pages_are_never_cached(fake):
    calls, build = counted()
    for params in (P(q="shirt"), P(offset=20), P(q="shirt"), P(offset=20)):
        list_cache.get_or_build("e", "page", "s1", params, build)
    assert len(calls) == 4 and not fake.data


def test_each_shop_role_and_filter_has_its_own_entry(fake):
    calls, build = counted()
    list_cache.get_or_build("e", "page", "shop-a", P(), build, filters={"selling": "all"})
    list_cache.get_or_build("e", "page", "shop-b", P(), build, filters={"selling": "all"})
    list_cache.get_or_build("e", "admin", "shop-a", P(), build, filters={"selling": "all"})
    list_cache.get_or_build("e", "page", "shop-a", P(), build, filters={"selling": "hold"})
    list_cache.get_or_build("e", "page", "shop-a", P(limit=50), build, filters={"selling": "all"})
    assert len(calls) == 5


def test_bump_makes_old_entries_unreachable_for_that_shop_only(fake):
    calls, build = counted()
    list_cache.get_or_build("e", "page", "a", P(), build)
    list_cache.get_or_build("e", "page", "b", P(), build)
    list_cache.bump("a")
    list_cache.get_or_build("e", "page", "a", P(), build)      # rebuilt
    list_cache.get_or_build("e", "page", "b", P(), build)      # still cached
    assert len(calls) == 3


def test_a_dead_redis_answers_from_the_database_and_backs_off(monkeypatch):
    monkeypatch.setattr(list_cache, "_client", DeadRedis())
    monkeypatch.setattr(list_cache, "_down_until", 0.0)
    monkeypatch.setattr(list_cache.settings, "LIST_CACHE_ENABLED", True)
    calls, build = counted()
    assert list_cache.get_or_build("e", "page", "s", P(), build) == {"items": [1]}
    assert list_cache._down_until > time.monotonic()            # skipped for a few seconds
    list_cache.get_or_build("e", "page", "s", P(), build)
    assert len(calls) == 2
    list_cache.bump("s")                                         # must not raise either
    assert list_cache.stats() == {}


def test_switched_off_cache_is_skipped(fake, monkeypatch):
    monkeypatch.setattr(list_cache.settings, "LIST_CACHE_ENABLED", False)
    calls, build = counted()
    list_cache.get_or_build("e", "page", "s", P(), build)
    list_cache.get_or_build("e", "page", "s", P(), build)
    assert len(calls) == 2 and not fake.data


def test_hit_rate_is_counted_per_endpoint(fake):
    _, build = counted()
    for _ in range(4):
        list_cache.get_or_build("products", "page", "s", P(), build)
    assert list_cache.stats() == {"products": {"hit": 3, "miss": 1, "rate": 75}}


def test_non_json_values_are_encoded(fake):
    import uuid, datetime
    uid, when = uuid.uuid4(), datetime.datetime(2026, 1, 2, 3, 4)
    value = list_cache.get_or_build("e", "page", "s", P(), lambda: {"id": uid, "at": when})
    assert value == {"id": str(uid), "at": "2026-01-02T03:04:00"}
