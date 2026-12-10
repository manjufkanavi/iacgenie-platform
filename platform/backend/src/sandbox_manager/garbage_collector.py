# SPDX-License-Identifier: MPL-2.0
"""Stub garbage collector."""
import asyncio


class GarbageCollector:
    def __init__(self, *args, **kwargs):
        pass

    async def collect_garbage(self):
        pass

    def start(self):
        pass

    def cleanup(self):
        pass
