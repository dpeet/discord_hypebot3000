"""espeak fallback must treat Discord-supplied text as speech, never as command-line options."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import hypebot3000


class _FakeProc:
    returncode = 0

    def __init__(self) -> None:
        self.stdin_data: bytes | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
        self.stdin_data = input
        return b"", b""


@pytest.mark.parametrize("text", ["-f/proc/1/environ", "-w/tmp/overwrite-me", "--path=/tmp"])
def test_espeak_text_never_reaches_argv(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    calls: list[tuple[Any, ...]] = []
    proc = _FakeProc()

    async def fake_exec(*args: Any, **_kwargs: Any) -> _FakeProc:
        calls.append(args)
        return proc

    monkeypatch.setattr(hypebot3000.shutil, "which", lambda _name: "/usr/bin/espeak")
    monkeypatch.setattr(hypebot3000.asyncio, "create_subprocess_exec", fake_exec)

    path = asyncio.run(hypebot3000._generate_espeak_audio(text))
    assert path is not None
    Path(path).unlink(missing_ok=True)

    assert len(calls) == 1
    argv = calls[0]
    assert text not in argv, f"user text passed as an argument: {argv}"
    assert "--stdin" in argv
    assert proc.stdin_data == text.encode()
