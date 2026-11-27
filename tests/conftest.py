"""Shared pytest configuration and lifecycle fixture for music tests."""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable, Coroutine, Iterator
from typing import Any, TypeVar, cast
from unittest.mock import AsyncMock

import discord
import pytest

from music import MusicMixer, volume_to_gain
from tests.fakes import FakeVoiceClient, make_channel, make_guild

# Set unconditionally before any test or fixture imports hypebot3000.
_MUSIC_DATA_DIR = tempfile.mkdtemp(prefix="hypebot-music-test-")
os.environ["MUSIC_SENDSPIN_URL"] = "ws://127.0.0.1:9/sendspin"
os.environ["MUSIC_DATA_DIR"] = _MUSIC_DATA_DIR
atexit.register(shutil.rmtree, _MUSIC_DATA_DIR, ignore_errors=True)

_T = TypeVar("_T")

_TEST_RESTART_POLL_SECONDS = 0.01
_TEST_RESTART_WINDOW_SECONDS = 0.2


def _patch(monkeypatch: pytest.MonkeyPatch, target: object, name: str, value: object) -> None:
    """Assert `target.name` exists before patching so renames fail loudly."""
    assert hasattr(target, name), f"{target!r} has no attribute {name!r}"
    monkeypatch.setattr(target, name, value)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_music_data_dir() -> Iterator[None]:
    yield
    shutil.rmtree(_MUSIC_DATA_DIR, ignore_errors=True)


class MusicController:
    """Stable test facade over music lifecycle operations.

    Hides `hypebot3000` module globals so moving lifecycle state into `music.MusicSession`
    only updates this fixture while test bodies stay unchanged.
    """

    def __init__(
        self,
        hb: Any,
        monkeypatch: pytest.MonkeyPatch,
        player_start: AsyncMock,
        player_stop: AsyncMock,
    ) -> None:
        self._hb = hb
        self._monkeypatch = monkeypatch
        self.player_start = player_start
        self.player_stop = player_stop
        self._guilds: dict[int, discord.Guild] = {}
        self._vcs: list[FakeVoiceClient] = []

        def _get_guild(guild_id: int) -> discord.Guild | None:
            return self._guilds.get(guild_id)

        _patch(monkeypatch, hb.bot, "get_guild", _get_guild)

    @property
    def mixer(self) -> MusicMixer:
        assert self._hb.music_player is not None
        return self._hb.music_player.mixer

    def feed_pcm(self, data: bytes) -> None:
        assert self._hb.music_player is not None
        self._hb.music_player.buffer.feed(data)

    def guild(self, guild_id: int = 1, name: str | None = None) -> discord.Guild:
        """Return the canonical fake guild for `guild_id`, creating it on first request."""
        existing = self._guilds.get(guild_id)
        if existing is not None:
            return existing
        created = make_guild(guild_id, name=name)
        self._guilds[guild_id] = created
        return created

    def remove_guild(self, guild: discord.Guild) -> None:
        """Remove `guild` from `bot.get_guild` lookup (simulates bot leaving the guild)."""
        self._guilds.pop(guild.id, None)

    def channel(
        self,
        channel_id: int = 10,
        guild: discord.Guild | None = None,
        name: str | None = None,
        *,
        connect_side_effect: Callable[..., object] | None = None,
    ) -> discord.VoiceChannel:
        target_guild = guild if guild is not None else self.guild()
        ch = make_channel(channel_id, target_guild, name=name)

        async def _default_connect(*_args: object, **_kwargs: object) -> FakeVoiceClient:
            return self.register_vc(target_guild, ch, connected=True)

        cast("Any", ch).connect = AsyncMock(
            side_effect=connect_side_effect if connect_side_effect is not None else _default_connect
        )
        return ch

    def voice_client(self, guild: discord.Guild) -> FakeVoiceClient | None:
        """Return the registered `FakeVoiceClient` for `guild`, if any."""
        return cast("FakeVoiceClient | None", self._hb.get_voice_client(guild))

    def disable_music(self) -> None:
        """Simulate `MUSIC_SENDSPIN_URL` unset (background music disabled)."""
        _patch(self._monkeypatch, self._hb, "music_player", None)

    def register_vc(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel | None = None,
        *,
        connected: bool = True,
    ) -> FakeVoiceClient:
        """Create and register a `FakeVoiceClient` in discord.py's own voice registry."""
        vc = FakeVoiceClient(
            guild,
            channel if channel is not None else self.channel(guild=guild),
            connected=connected,
            remove_from_registry=self._hb.bot._connection._remove_voice_client,
        )
        self._hb.bot._connection._add_voice_client(
            guild.id,
            cast("discord.VoiceProtocol", vc),
        )
        self._vcs.append(vc)
        return vc

    def unregister_vc(self, guild: discord.Guild) -> None:
        """Remove `guild`'s voice client from discord.py's registry (simulates a kick)."""
        self._hb.bot._connection._remove_voice_client(guild.id)

    def mixer_for(self, guild: discord.Guild) -> MusicMixer | None:
        """Return the mixer if `guild` owns music, voice is connected, and the mixer is attached."""
        return cast("MusicMixer | None", self._hb.get_music_mixer(guild))

    def claim(self, guild: discord.Guild) -> bool:
        """Claim music ownership for `guild`; returns whether `guild` already owned it."""
        was_on = self._hb.music_guild_id == guild.id
        self._hb.music_guild_id = guild.id
        return was_on

    def play(self, vc: FakeVoiceClient) -> None:
        """Attach the music mixer to `vc` with a fresh generation tag."""
        self._hb._play_music(cast("discord.VoiceClient", vc))

    async def stop(self, guild: discord.Guild) -> bool:
        """Stop music if `guild` owns it."""
        return await asyncio.wait_for(self._hb.stop_music(guild), 2)

    def music_on(self, guild: discord.Guild) -> bool:
        """Return whether `guild` currently owns the music session."""
        return self._hb.music_guild_id == guild.id

    def set_timing(
        self,
        *,
        poll: float | None = None,
        window: float | None = None,
        healthy: float | None = None,
    ) -> None:
        """Override music-restart timing constants in one place."""
        if poll is not None:
            _patch(self._monkeypatch, self._hb, "MUSIC_RESTART_POLL_SECONDS", poll)
        if window is not None:
            _patch(self._monkeypatch, self._hb, "MUSIC_RESTART_WINDOW_SECONDS", window)
        if healthy is not None:
            _patch(self._monkeypatch, self._hb, "MUSIC_RESTART_HEALTHY_SECONDS", healthy)

    async def flush(self) -> None:
        """Wait for any late player-stop callbacks, then run one `call_soon` cycle."""
        for vc in list(self._vcs):
            if vc.has_pending_after():
                await vc.wait_late_after()
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        loop.call_soon(done.set)
        await asyncio.wait_for(done.wait(), 2)

    def restart_active(self) -> bool:
        """Return whether a background restart task is currently pending."""
        task = self._hb._music_restart_task
        return task is not None and not task.done()

    async def drain_restart(self) -> None:
        """Flush scheduled callbacks, then wait for any active restart task to finish."""
        await self.flush()
        task = self._hb._music_restart_task
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                async with asyncio.timeout(2.0):
                    await asyncio.shield(task)

    async def _cleanup_in_loop(self) -> None:
        await self.flush()
        task = self._hb._music_restart_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self._hb._music_restart_task = None
        for task_map in (
            self._hb.queue_consumers,
            self._hb.batch_timers,
            self._hb._voice_connect_tasks,
        ):
            for bg_task in list(task_map.values()):
                if not bg_task.done():
                    bg_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait_for(bg_task, 2)
            task_map.clear()
        self._hb.pending_batches.clear()
        self._hb.audio_queues.clear()
        self._hb.announced_users.clear()
        if self._hb.music_player is not None:
            self._hb.music_player.mixer.release_overlay()
            self._hb.music_player.buffer.clear()

    def run(self, coro: Coroutine[object, object, _T]) -> _T:
        """Run `coro` on a fresh event loop bound to `bot.loop`, cleaning up tasks before exit."""

        async def _driver() -> _T:
            loop = asyncio.get_running_loop()
            _patch(self._monkeypatch, self._hb.bot, "loop", loop)
            _patch(self._monkeypatch, self._hb, "_music_lock", asyncio.Lock())
            try:
                return await coro
            finally:
                await self._cleanup_in_loop()

        return asyncio.run(_driver())


@pytest.fixture
def music_ctl(monkeypatch: pytest.MonkeyPatch) -> Iterator[MusicController]:
    """Reset all music lifecycle state and patch player/timing seams for one test."""
    import hypebot3000 as hb

    assert hb.music_player is not None, "MUSIC_SENDSPIN_URL must enable music_player in tests"
    assert hasattr(hb, "MUSIC_RESTART_HEALTHY_SECONDS")
    assert hasattr(hb, "MUSIC_MAX_QUICK_RESTARTS")

    _patch(monkeypatch, hb, "music_guild_id", None)
    _patch(monkeypatch, hb, "_music_lock", asyncio.Lock())
    _patch(monkeypatch, hb, "_music_generation", 0)
    _patch(monkeypatch, hb, "_music_restart_task", None)
    _patch(monkeypatch, hb, "_music_restart_generation", -1)
    _patch(monkeypatch, hb, "_music_quick_restarts", 0)
    _patch(monkeypatch, hb, "_music_last_restart", float("-inf"))

    player = hb.music_player
    player_start = AsyncMock()
    player_stop = AsyncMock()
    _patch(monkeypatch, player, "start", player_start)
    _patch(monkeypatch, player, "stop", player_stop)

    hb.bot._connection._voice_clients.clear()
    hb.pending_batches.clear()
    hb.batch_timers.clear()
    hb.audio_queues.clear()
    hb.queue_consumers.clear()
    hb._voice_connect_tasks.clear()
    hb.announced_users.clear()
    player.mixer.release_overlay()
    player.buffer.clear()
    player.muted = False
    player.mixer.set_music_gain(volume_to_gain(player.volume, False))

    ctl = MusicController(hb, monkeypatch, player_start, player_stop)
    ctl.set_timing(poll=_TEST_RESTART_POLL_SECONDS, window=_TEST_RESTART_WINDOW_SECONDS)
    try:
        yield ctl
    finally:
        task = hb._music_restart_task
        if task is not None and not task.done():
            task.cancel()
        for task_map in (hb.queue_consumers, hb.batch_timers, hb._voice_connect_tasks):
            for bg_task in list(task_map.values()):
                if not bg_task.done():
                    bg_task.cancel()
            task_map.clear()
        hb.pending_batches.clear()
        hb.audio_queues.clear()
        hb.announced_users.clear()
        player.mixer.release_overlay()
        player.buffer.clear()
        hb.bot._connection._voice_clients.clear()
