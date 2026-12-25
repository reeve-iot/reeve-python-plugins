from asyncio.selector_events import BaseSelectorEventLoop
from typing import Any

import pytest

import simulator

NOBODY_LISTENS = 1


@pytest.fixture(autouse=True)
def the_ports_of_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plugin knows only the ports of a real TV, and no test may listen at them or leave this computer."""
    connect = BaseSelectorEventLoop.sock_connect

    async def connected(self: BaseSelectorEventLoop, sock: Any, address: tuple[Any, ...]) -> None:
        _, port, *rest = address
        await connect(self, sock, ("127.0.0.1", simulator.PORTS.get(port, NOBODY_LISTENS), *rest))

    simulator.PORTS.clear()
    monkeypatch.setattr(BaseSelectorEventLoop, "sock_connect", connected)
