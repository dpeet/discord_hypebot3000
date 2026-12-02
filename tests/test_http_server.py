"""on_ready fires again after a gateway reconnect; the test HTTP server must start only once."""

from __future__ import annotations

import asyncio
import socket

import pytest

import hypebot3000


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_start_http_server_twice_does_not_rebind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hypebot3000, "TEST_AUDIO_PORT", _free_port())
    monkeypatch.setattr(hypebot3000, "_http_runner", None, raising=False)

    async def run() -> None:
        await hypebot3000.start_http_server()
        try:
            await hypebot3000.start_http_server()  # a reconnect's on_ready
        finally:
            runner = getattr(hypebot3000, "_http_runner", None)
            if runner is not None:
                await runner.cleanup()

    asyncio.run(run())
