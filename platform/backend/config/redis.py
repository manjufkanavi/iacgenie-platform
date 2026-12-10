# SPDX-License-Identifier: MPL-2.0
"""Redis connection management for pipeline task queue and pub/sub.

TENANT SCOPING (F8.2)
---------------------
Pub/sub channels are keys like any other: broadcasting on a channel that omits
the organisation delivers another tenant's pipeline events to a subscriber that
never asked for them. Every TENANT-scoped channel is therefore built by
:func:`pipeline_channel`, which delegates to :func:`utils.cache_keys.cache_key`
so the scheme (``org:<id>:<namespace>:<part>``) is spelled in exactly one place.

Channels with no org segment are reserved for genuinely installation-wide streams
(the ``workflow:global`` bus, health announcements). Publishing tenant data on
those is a leak, which is why :func:`pipeline_channel` REFUSES an empty org
instead of quietly falling back to a shared channel.
"""

import os

from typing import Optional

import redis.asyncio as _redis_async_mod

from typing import Any

from utils.cache_keys import cache_key, org_cache_prefix

redis: Any
redis = _redis_async_mod

from pydantic_settings import BaseSettings, SettingsConfigDict


class RedisConfig(BaseSettings):
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = 50
    pipeline_channel_prefix: str = "pipeline:"
    heartbeat_interval: int = 15
    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def channel_prefix(self) -> str:
        return self.pipeline_channel_prefix


_redis_client: Optional[redis.Redis] = None


async def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        cfg = RedisConfig()
        _redis_client = redis.from_url(
            cfg.redis_url,
            max_connections=cfg.redis_max_connections,
            decode_responses=False,
        )
    return _redis_client


async def close_redis():
    global _redis_client
    if _redis_client:
        await _redis_client.close()
        _redis_client = None


def get_redis_url() -> str:
    return os.getenv("REDIS_URL", "redis://localhost:6379/0")


#: Namespace segment for pipeline pub/sub channels (see :func:`pipeline_channel`).
PIPELINE_CHANNEL_NAMESPACE = "pipeline"


def pipeline_channel(org_id: Optional[str], channel: str) -> str:
    """Org-scoped channel name for one pipeline stream.

    Raises on a missing org: a caller that cannot name its tenant must not fall
    back to a channel other tenants are listening on.
    """
    if not org_id:
        raise ValueError("pipeline_channel requires an org_id - unscoped broadcasts leak")
    return cache_key(org_id, PIPELINE_CHANNEL_NAMESPACE, channel)


def pipeline_channel_prefix(org_id: Optional[str]) -> str:
    """Subscription pattern covering every pipeline stream of one org."""
    if not org_id:
        raise ValueError("pipeline_channel_prefix requires an org_id")
    return f"{org_cache_prefix(org_id)}{PIPELINE_CHANNEL_NAMESPACE}:*"


def legacy_pipeline_channel(channel: str) -> str:
    """Installation-wide channel (no org segment) - global streams ONLY."""
    return f"{RedisConfig().pipeline_channel_prefix}{channel}"
