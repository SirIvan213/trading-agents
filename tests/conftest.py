"""Global test guards: no test may reach the network, or read this machine's local config
(tests/config_guard.py, #288).

Every layer a real request could go through is patched to raise, so that code
which builds its own opener (http.get_json) or opens sockets directly is caught
too, not just code that calls urllib.request.urlopen.
"""
import socket
import urllib.request

import pytest

from tests.config_guard import _example_configs_only  # noqa: F401 - autouse (#288)


def _blocked(*args, **kwargs):
    raise RuntimeError("network access in tests")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _blocked)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    # #207: a topic exported in the shell must never give a test a real ntfy notifier
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
