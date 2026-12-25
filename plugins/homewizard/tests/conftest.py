from asyncio.selector_events import BaseSelectorEventLoop
from socket import socket
from typing import Any

import homewizard_energy.v2
import pytest

import simulator

NOBODY_LISTENS = 1


@pytest.fixture(autouse=True)
def the_ports_of_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library knows only the ports 80 and 443, which a test cannot listen at."""
    connect = BaseSelectorEventLoop.sock_connect

    async def redirected(self: BaseSelectorEventLoop, sock: socket, address: tuple[Any, ...]) -> None:
        host, port, *rest = address
        await connect(self, sock, (host, simulator.PORTS.get(port, NOBODY_LISTENS), *rest))

    monkeypatch.setattr(BaseSelectorEventLoop, "sock_connect", redirected)


@pytest.fixture(autouse=True)
def the_authority_of_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the certificate of the authority is another one. How the library checks with it stays as it is."""
    monkeypatch.setattr(homewizard_energy.v2, "CACERT", simulator.MAKER.pem)
