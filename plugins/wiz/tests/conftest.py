import socket

import pytest
import pywizlight.discovery
import pywizlight.push_manager
from pywizlight.push_manager import PushManager

import devices
import main
import simulator


def loopback_socket(port: int = 0) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.setblocking(False)
    return listener


@pytest.fixture(autouse=True)
def stay_on_this_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library listens on every address and at fixed ports, and a scan is a broadcast into the home network."""

    def push_socket(port: int) -> socket.socket:
        listener = loopback_socket()
        monkeypatch.setattr(simulator, "PUSH_PORT", listener.getsockname()[1])
        return listener

    monkeypatch.setattr(PushManager, "_manager", None)
    monkeypatch.setattr(pywizlight.push_manager, "create_udp_socket", push_socket)
    monkeypatch.setattr(pywizlight.discovery, "create_udp_broadcast_socket", loopback_socket)
    monkeypatch.setattr(main, "BROADCAST", "127.0.0.1")
    monkeypatch.setattr(main, "SCAN_SECONDS", 0.2)
    monkeypatch.setattr(devices, "SETTLE_SECONDS", 0)
