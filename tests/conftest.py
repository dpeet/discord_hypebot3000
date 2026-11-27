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

from music import MusicMixer, MusicSession, SendspinMusicPlayer
from tests.fakes import FakeVoiceClient, LateAfterMode, make_channel, make_guild, wait_until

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

    Hides `hb.music` (the `MusicSession`) and the bot's registries behind one API, so a change
    to how the lifecycle is wired updates this fixture while test bodies stay unchanged.
    """

    def __init__(
        self,
        hb: Any,
        monkeypatch: pytest.MonkeyPatch,
        session: MusicSession,
        player_start: AsyncMock,
        player_stop: AsyncMock,
    ) -> None:
        self._hb = hb
        self._monkeypatch = monkeypatch
        self._sessions: list[MusicSession] = [session]
        self.player_start = player_start
        self.player_stop = player_stop
        self._guilds: dict[int, discord.Guild] = {}
        self._vcs: list[FakeVoiceClient] = []
        self._idle_tasks: list[asyncio.Task[Any]] = []

        def _get_guild(guild_id: int) -> discord.Guild | None:
            return self._guilds.get(guild_id)

        _patch(monkeypatch, hb.bot, "get_guild", _get_guild)

    @property
    def _session(self) -> MusicSession:
        return cast("MusicSession", self._hb.music)

    @property
    def mixer(self) -> MusicMixer:
        assert self._session.player is not None
        return self._session.player.mixer

    def feed_pcm(self, data: bytes) -> None:
        assert self._session.player is not None
        self._session.player.buffer.feed(data)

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
            if self.voice_client(target_guild) is not None:
                raise discord.ClientException("Already connected to a voice channel.")
            return self.register_vc(target_guild, ch, connected=True)

        cast("Any", ch).connect = AsyncMock(
            side_effect=connect_side_effect if connect_side_effect is not None else _default_connect
        )
        return ch

    def voice_client(self, guild: discord.Guild) -> FakeVoiceClient | None:
        """Return the registered `FakeVoiceClient` for `guild`, if any."""
        return cast("FakeVoiceClient | None", self._session.voice_client(guild))

    def disable_music(self) -> None:
        """Simulate `MUSIC_SENDSPIN_URL` unset (background music disabled)."""
        disabled = MusicSession(self._hb.bot, None)
        self._sessions.append(disabled)
        _patch(self._monkeypatch, self._hb, "music", disabled)

    def register_vc(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel | None = None,
        *,
        connected: bool = True,
        late_after_mode: LateAfterMode = "deferred",
    ) -> FakeVoiceClient:
        """Create and register a `FakeVoiceClient` in discord.py's own voice registry."""
        vc = FakeVoiceClient(
            guild,
            channel if channel is not None else self.channel(guild=guild),
            connected=connected,
            remove_from_registry=self._hb.bot._connection._remove_voice_client,
            late_after_mode=late_after_mode,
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
        return self._session.mixer_for(guild)

    def claim(self, guild: discord.Guild) -> bool:
        """Claim music ownership for `guild`; returns whether `guild` already owned it."""
        return self._session.claim(guild)

    def play(self, vc: FakeVoiceClient) -> None:
        """Attach the music mixer to `vc` with a fresh generation tag."""
        self._session.play(cast("discord.VoiceClient", vc))

    async def stop(self, guild: discord.Guild) -> bool:
        """Stop music if `guild` owns it."""
        return await asyncio.wait_for(self._session.stop(guild), 2)

    def music_on(self, guild: discord.Guild) -> bool:
        """Return whether `guild` currently owns the music session."""
        return self._session.guild_id == guild.id

    def set_timing(
        self,
        *,
        poll: float | None = None,
        window: float | None = None,
        healthy: float | None = None,
    ) -> None:
        """Override music-restart timing constants in one place."""
        if poll is not None:
            _patch(self._monkeypatch, self._session, "RESTART_POLL_SECONDS", poll)
        if window is not None:
            _patch(self._monkeypatch, self._session, "RESTART_WINDOW_SECONDS", window)
        if healthy is not None:
            _patch(self._monkeypatch, self._session, "RESTART_HEALTHY_SECONDS", healthy)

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
        task = self._session._restart_task
        return task is not None and not task.done()

    async def drain_restart(self) -> None:
        """Flush scheduled callbacks, then wait for any active restart task to finish."""
        await self.flush()
        task = self._session._restart_task
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                async with asyncio.timeout(2.0):
                    await asyncio.shield(task)
            await self.flush()

    async def wait_idle_disconnect(
        self,
        *,
        count: int = 1,
        timeout: float = 2.0,  # noqa: ASYNC109
    ) -> None:
        """Wait until the `count`-th `idle_disconnect` task spawned on this loop completes."""
        await wait_until(lambda: len(self._idle_tasks) >= count, timeout=timeout)
        task = self._idle_tasks[count - 1]
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        await self.flush()

    async def _cleanup_in_loop(self) -> None:
        await self.flush()
        sessions = list(self._sessions)
        if self._session not in sessions:
            sessions.append(self._session)
        for sess in sessions:
            task = sess._restart_task
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
            sess._restart_task = None
        for idle_task in list(self._idle_tasks):
            if not idle_task.done():
                idle_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(idle_task, 2)
        self._idle_tasks.clear()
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
        for sess in sessions:
            if sess.player is not None:
                sess.player.mixer.release_overlay()
                sess.player.buffer.clear()

    def run(self, coro: Coroutine[object, object, _T]) -> _T:
        """Run `coro` on a fresh event loop bound to `bot.loop`, cleaning up tasks before exit."""

        async def _driver() -> _T:
            loop = asyncio.get_running_loop()
            self._idle_tasks.clear()

            def _task_factory(
                target_loop: asyncio.AbstractEventLoop,
                task_coro: Any,
                **kwargs: Any,
            ) -> asyncio.Task[Any]:
                task: asyncio.Task[Any] = asyncio.Task(task_coro, loop=target_loop, **kwargs)
                code = getattr(task_coro, "cr_code", None)
                if code is not None and code.co_name == "idle_disconnect":
                    self._idle_tasks.append(task)
                return task

            loop.set_task_factory(_task_factory)
            _patch(self._monkeypatch, self._hb.bot, "loop", loop)
            _patch(self._monkeypatch, self._session, "lock", asyncio.Lock())
            try:
                return await coro
            finally:
                await self._cleanup_in_loop()

        return asyncio.run(_driver())


@pytest.fixture
def music_ctl(monkeypatch: pytest.MonkeyPatch) -> Iterator[MusicController]:
    """Reset all music lifecycle state and patch player/timing seams for one test."""
    import hypebot3000 as hb

    player = SendspinMusicPlayer(
        hb.MUSIC_SENDSPIN_URL,
        hb.MUSIC_PLAYER_NAME,
        hb.MUSIC_DATA_DIR,
        hb.MUSIC_DEFAULT_VOLUME,
        hb.MUSIC_DUCK_GAIN,
    )

    async def _yield() -> None:
        await asyncio.sleep(0)

    player_start = AsyncMock(side_effect=_yield)
    player_stop = AsyncMock(side_effect=_yield)
    _patch(monkeypatch, player, "start", player_start)
    _patch(monkeypatch, player, "stop", player_stop)

    session = MusicSession(hb.bot, player)
    assert hasattr(session, "RESTART_HEALTHY_SECONDS")
    assert hasattr(session, "MAX_QUICK_RESTARTS")
    _patch(monkeypatch, hb, "music", session)

    hb.bot._connection._voice_clients.clear()
    hb.pending_batches.clear()
    hb.batch_timers.clear()
    hb.audio_queues.clear()
    hb.queue_consumers.clear()
    hb._voice_connect_tasks.clear()
    hb.announced_users.clear()

    ctl = MusicController(hb, monkeypatch, session, player_start, player_stop)
    ctl.set_timing(poll=_TEST_RESTART_POLL_SECONDS, window=_TEST_RESTART_WINDOW_SECONDS)
    try:
        yield ctl
    finally:
        sessions_to_clean = list(ctl._sessions)
        if hb.music not in sessions_to_clean:
            sessions_to_clean.append(hb.music)
        for sess in sessions_to_clean:
            task = sess._restart_task
            if task is not None and not task.done():
                task.cancel()
            sess._restart_task = None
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
