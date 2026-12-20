"""A shared one-second token bucket. Redis expires idle leases automatically."""

import time
from uuid import UUID

from redis.exceptions import WatchError

from core.redis_helper import redis_helper


class RateLimiter:
    async def check_rate_limit(
        self, lease_id: UUID, cmd_type: str, rate_per_sec: float
    ) -> bool:
        if rate_per_sec < 1:
            return False
        key = f"l4d:rate:{lease_id}:{cmd_type}"
        # All workers use the same host monotonic clock. The stored time is
        # when the bucket will be full again. Denials do not extend its TTL.
        for _ in range(4):
            async with redis_helper.get_client().pipeline() as pipe:
                try:
                    await pipe.watch(key)
                    previous = await pipe.get(key)
                    now = time.monotonic()
                    deadline = max(float(previous or 0), now) + 1 / rate_per_sec
                    if deadline > now + 1:
                        return False
                    pipe.multi()
                    pipe.set(key, str(deadline), ex=1)
                    await pipe.execute()
                    return True
                except WatchError:
                    continue
        return False


rate_limiter = RateLimiter()
