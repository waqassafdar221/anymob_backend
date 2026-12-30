import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "test-only-secret-key-at-least-32-characters")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user@127.0.0.1:55432/anymob_test")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:56379/15")
os.environ.setdefault("ENVIRONMENT", "test")

from anymob.security import throttle


class _FakeRedis:
    def __init__(self, result):
        self.result = result
        self.eval = AsyncMock(return_value=result)
        self.aclose = AsyncMock()


@pytest.mark.asyncio
async def test_throttle_allows_under_limit():
    fake = _FakeRedis([2, 3540])
    with patch("anymob.security.Redis.from_url", return_value=fake):
        await throttle("ad-create:user-1", 20, 3600)
    fake.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_throttle_sets_retry_after_and_ratelimit_headers():
    fake = _FakeRedis([21, 185])
    with patch("anymob.security.Redis.from_url", return_value=fake):
        with pytest.raises(HTTPException) as exc:
            await throttle("ad-create:user-1", 20, 3600)
    err = exc.value
    assert err.status_code == 429
    assert "4 minutes" in err.detail
    assert err.headers is not None
    assert err.headers["Retry-After"] == "185"
    assert err.headers["X-RateLimit-Limit"] == "20"
    assert err.headers["X-RateLimit-Remaining"] == "0"
    assert int(err.headers["X-RateLimit-Reset"]) > 0
    fake.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_throttle_formats_seconds_under_one_minute():
    fake = _FakeRedis([6, 12])
    with patch("anymob.security.Redis.from_url", return_value=fake):
        with pytest.raises(HTTPException) as exc:
            await throttle("login:ip", 5, 60)
    assert exc.value.status_code == 429
    assert "12 seconds" in exc.value.detail
    assert exc.value.headers["Retry-After"] == "12"
