import asyncio
import socket

import aiohttp.connector
import pytest
from aiohttp.abc import AbstractResolver, ResolveResult


class PortResolver(AbstractResolver):
    """Finds a simulator by its name `port-<number>`, because the library knows no port but 80."""

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        pass

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        return [
            ResolveResult(
                hostname=host,
                host="127.0.0.1",
                port=int(host.removeprefix("port-")),
                family=socket.AF_INET,
                proto=0,
                flags=socket.AI_NUMERICHOST,
            )
        ]

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def names_lead_to_simulators(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aiohttp.connector, "DefaultResolver", PortResolver)
