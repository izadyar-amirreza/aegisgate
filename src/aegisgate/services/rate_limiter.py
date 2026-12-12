import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local current = redis.call('ZCARD', key)

if current >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_ms = window
    if #oldest >= 2 then
        retry_ms = math.max(1, window - (now - tonumber(oldest[2])))
    end
    return {0, 0, retry_ms}
end

redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window)
return {1, limit - current - 1, 0}
"""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class RateLimiter(Protocol):
    async def check_limit(self, tenant_id: str) -> RateLimitDecision: ...


class AsyncRedisEvalClient(Protocol):
    def eval(self, script: str, numkeys: int, *keys_and_args: str | int) -> Any: ...


class InMemoryRateLimiter:
    def __init__(self, limit: int = 60, window_seconds: int = 60) -> None:
        if limit <= 0 or window_seconds <= 0:
            raise ValueError("limit and window_seconds must be positive")
        self._limit = limit
        self._window_ms = window_seconds * 1000
        self._requests: dict[str, deque[int]] = {}

    async def check_limit(self, tenant_id: str) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        cutoff = now_ms - self._window_ms
        bucket = self._requests.setdefault(tenant_id, deque())

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self._limit:
            retry_ms = max(1, self._window_ms - (now_ms - bucket[0]))
            return RateLimitDecision(
                allowed=False,
                limit=self._limit,
                remaining=0,
                retry_after_seconds=math.ceil(retry_ms / 1000),
            )

        bucket.append(now_ms)
        return RateLimitDecision(
            allowed=True,
            limit=self._limit,
            remaining=self._limit - len(bucket),
            retry_after_seconds=0,
        )


class RedisLuaRateLimiter:
    def __init__(
        self,
        redis_client: AsyncRedisEvalClient,
        limit: int = 60,
        window_seconds: int = 60,
    ) -> None:
        if limit <= 0 or window_seconds <= 0:
            raise ValueError("limit and window_seconds must be positive")
        self._redis = redis_client
        self._limit = limit
        self._window_ms = window_seconds * 1000

    def _key(self, tenant_id: str) -> str:
        return f"aegisgate:rl:{tenant_id}"

    async def check_limit(self, tenant_id: str) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}:{uuid4().hex}"
        raw_result = await self._redis.eval(
            _SLIDING_WINDOW_LUA,
            1,
            self._key(tenant_id),
            now_ms,
            self._window_ms,
            self._limit,
            member,
        )
        if not isinstance(raw_result, list) or len(raw_result) != 3:
            raise ValueError("Unexpected response from Redis rate-limit Lua script")

        allowed = int(raw_result[0]) == 1
        remaining = int(raw_result[1])
        retry_ms = int(raw_result[2])
        return RateLimitDecision(
            allowed=allowed,
            limit=self._limit,
            remaining=remaining,
            retry_after_seconds=math.ceil(retry_ms / 1000) if not allowed else 0,
        )