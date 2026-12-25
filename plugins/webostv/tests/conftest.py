import socket
from asyncio.selector_events import BaseSelectorEventLoop
from typing import Any

import pytest

import simulator

NOBODY_LISTENS = 1


@pytest.fixture(autouse=True)
def the_ports_of_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library knows only the ports of a real TV, and no packet of a test may leave this computer."""
    connect, send = BaseSelectorEventLoop.sock_connect, socket.socket.sendto

    async def connected(self: BaseSelectorEventLoop, sock: socket.socket, address: tuple[Any, ...]) -> None:
        host, port, *rest = address
        await connect(self, sock, (host, simulator.PORTS.get(port, NOBODY_LISTENS), *rest))

    def sent(self: socket.socket, data: bytes, address: tuple[str, int]) -> int:
        simulator.WOKEN.append(address[0])
        return send(self, data, ("127.0.0.1", simulator.PORTS.get(address[1], NOBODY_LISTENS)))

    simulator.PORTS.clear()
    simulator.WOKEN.clear()
    monkeypatch.setattr(BaseSelectorEventLoop, "sock_connect", connected)
    monkeypatch.setattr(socket.socket, "sendto", sent)
