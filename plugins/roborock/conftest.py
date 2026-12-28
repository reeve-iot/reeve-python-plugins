import maps  # noqa: F401  # pyright: ignore[reportUnusedImport]  # isort: skip

import ipaddress
import socket
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def no_way_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever breaks, a test asks no server of Roborock, nor for its address."""
    connect, resolve = socket.socket.connect, socket.getaddrinfo

    def check(host: Any) -> None:
        try:
            is_here = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_here = False
        if not is_here:
            raise OSError(f"A test reaches only this computer and not {host}")

    def connected(self: socket.socket, address: Any) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            check(address[0])
        connect(self, address)

    def resolved(host: Any, *args: Any, **kwargs: Any) -> Any:
        check(host)
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connected)
    monkeypatch.setattr(socket, "getaddrinfo", resolved)
