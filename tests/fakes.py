"""Small shared fakes for cog tests."""
from unittest.mock import MagicMock, patch

import discord

import config

_real_get = config.get


def override_config(values: dict):
    """Patch ``config.get`` so the dotted keys in *values* win over config.yaml."""
    def get(key, default=None):
        return values[key] if key in values else _real_get(key, default)
    return patch("config.get", side_effect=get)


def http_error(cls=discord.HTTPException, status=500):
    return cls(MagicMock(status=status, reason="x"), "err")


def aiter(items):
    """An async iterator over *items* (for channel.history() and friends)."""
    async def gen():
        for item in items:
            yield item
    return gen()
