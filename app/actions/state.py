"""cmore's state manager: the template's IntegrationStateManager plus an
optional expiry on set_state and owned leases. Kept here so
app/services/state.py stays identical to upstream (upstreaming the expiry
parameter is a recorded follow-up)."""

import json
from typing import Optional

import stamina

from app.services.retry_policies import REDIS_RETRY
from app.services.state import IntegrationStateManager, _skip_on_ephemeral_run


class CmoreStateManager(IntegrationStateManager):

    async def set_state(
        self, integration_id: str, action_id: str, state: dict, source_id: str = "no-source",
        ttl_seconds: Optional[int] = None,
    ):
        """Persist state. Pass ``ttl_seconds`` to give the key a Redis expiry:
        deliver uses it for the per-event CMORE message-id mappings, which
        would otherwise grow the keyspace indefinitely."""
        if ttl_seconds is None:
            return await super().set_state(integration_id, action_id, state, source_id)
        if _skip_on_ephemeral_run("set_state", integration_id, action_id):
            return
        key = f"integration_state.{integration_id}.{action_id}.{source_id}"
        value = json.dumps(state, default=str)
        async for attempt in stamina.retry_context(**REDIS_RETRY):
            with attempt:
                await self.db_client.set(key, value, ex=ttl_seconds)

    async def acquire_lease(
        self, integration_id: str, action_id: str, *, source_id: str, owner: str, ttl_seconds: int
    ) -> bool:
        """Take a lease in ``owner``'s name if nobody holds it. True if this
        call took it. The expiry frees a lease whose holder died; give it
        longer than the work can last. Unlike set_if_absent the key records
        who holds it, so release_lease can refuse anyone else."""
        if _skip_on_ephemeral_run("acquire_lease", integration_id, action_id):
            return False
        key = f"integration_state.{integration_id}.{action_id}.{source_id}"
        async for attempt in stamina.retry_context(**REDIS_RETRY):
            with attempt:
                was_set = await self.db_client.set(key, owner, ex=ttl_seconds, nx=True)
        return bool(was_set)

    async def release_lease(self, integration_id: str, action_id: str, *, source_id: str, owner: str) -> bool:
        """Give a lease up, only if ``owner`` still holds it: one that
        expired and went to someone else is theirs now. Compared and deleted
        in one step on the server, so the two cannot interleave."""
        if _skip_on_ephemeral_run("release_lease", integration_id, action_id):
            return False
        key = f"integration_state.{integration_id}.{action_id}.{source_id}"
        async for attempt in stamina.retry_context(**REDIS_RETRY):
            with attempt:
                released = await self.db_client.eval(_RELEASE_IF_OWNER, 1, key, owner)
        return bool(released)


_RELEASE_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
