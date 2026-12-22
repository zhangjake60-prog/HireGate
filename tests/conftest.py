import socket
import threading
import time

import httpx
import pytest
import uvicorn

from app.main import build_api
from app.store import Store


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # The developer's .env must never turn a regression test into a paid request.
    monkeypatch.setenv("LLM_API_KEY", "")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.sqlite3", frozenset({"ou_owner"}), initial_budget=100)


@pytest.fixture
def api(store):
    """Exercise real loopback requests and SQLite file locks, with no Feishu traffic."""
    token = "local-test-token"
    config = uvicorn.Config(build_api(store, token), log_level="error", ws="none")
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False,
                              headers={"Authorization": f"Bearer {token}"}) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()
