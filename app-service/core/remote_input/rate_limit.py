"""Shared token buckets. One Redis turn, including the live WS pointer check."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from core.redis_helper import redis_helper

# All workers use the same host monotonic clock. When a socket supplies the
# expected binding, verify it in the same operation as charging the bucket.
_BUCKET = """
local expiry = ''
if #KEYS == 3 then
    if redis.call('GET', KEYS[3]) ~= ARGV[3] then return {-1, ''} end
    local fields = {'expires_at'}
    for i = 4, #ARGV, 2 do fields[#fields+1] = ARGV[i] end
    local current = redis.call('HMGET', KEYS[2], unpack(fields))
    for i = 2, #current do
        if current[i] ~= ARGV[2*i+1] then return {-1, ''} end
    end
    expiry = current[1]
    if not expiry then return {-1, ''} end
end
local now = tonumber(ARGV[1])
local deadline = math.max(tonumber(redis.call('GET', KEYS[1]) or '0'), now) + tonumber(ARGV[2])
if deadline > now + 1 then return {0, expiry} end
redis.call('SET', KEYS[1], string.format('%.17g',deadline), 'EX', 1)
return {1,expiry}
"""


class RateLimiter:
    _client: object | None = None
    _script: Any

    async def check_rate_limit(
        self,
        lease_id: UUID,
        cmd_type: str,
        rate_per_sec: float,
    ) -> bool:
        return (await self.consume(lease_id, cmd_type, rate_per_sec))[0]

    async def consume(
        self,
        lease_id: UUID,
        cmd_type: str,
        rate_per_sec: float,
        *,
        slot: str | None = None,
        binding: dict[str, str] | None = None,
    ) -> tuple[bool, datetime | None]:
        if rate_per_sec < 1:
            return False, None
        keys = [f"l4d:rate:{lease_id}:{cmd_type}"]
        args = [str(time.monotonic()), str(1 / rate_per_sec)]
        if slot is not None:
            if not binding:
                raise ValueError("missing input binding")
            keys.extend((f"l4d:lease:{lease_id}", f"l4d:lease:active:{slot}"))
            args.append(str(lease_id))
            args.extend(v for item in binding.items() for v in item)
        client = redis_helper.get_client()
        if self._client is not client:
            self._script = client.register_script(_BUCKET)
            self._client = client
        allowed, raw = await self._script(keys=keys, args=args)
        expiry = datetime.fromisoformat(raw) if raw else None
        if slot is not None and (
            allowed < 0 or not expiry or expiry <= datetime.now(UTC)
        ):
            raise InactiveBinding
        return bool(allowed), expiry


class InactiveBinding(Exception):
    """The socket no longer owns this live desktop."""


rate_limiter = RateLimiter()
