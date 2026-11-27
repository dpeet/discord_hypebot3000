"""Fakes and async synchronization helpers for music lifecycle tests."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Iterable
from typing import Literal, cast
from unittest.mock import AsyncMock, MagicMock

import discord

LateAfterMode = Literal["deferred", "immediate"]

logger = logging.getLogger(__name__)


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:  # noqa: ASYNC109
    """Poll `predicate` until true, or fail after `timeout` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        await asyncio.sleep(0.002)


def make_guild(guild_id: int, name: str | None = None) -> discord.Guild:
    """Build a spec'd fake discord.Guild."""
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = name or f"Guild-{guild_id}"
    return cast("discord.Guild", guild)


def make_channel(
    channel_id: int,
    guild: discord.Guild,
    name: str | None = None,
) -> discord.VoiceChannel:
    """Build a spec'd fake discord.VoiceChannel."""
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = channel_id
    channel.guild = guild
    channel.name = name or f"voice-{channel_id}"
    channel.mention = f"<#{channel_id}>"
    return cast("discord.VoiceChannel", channel)


def make_member(
    user_id: int,
    guild: discord.Guild,
    *,
    channel: discord.VoiceChannel | None = None,
    name: str | None = None,
) -> discord.Member:
    """Build a spec'd fake discord.Member, optionally sitting in `channel`."""
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild = guild
    member.name = name or f"user-{user_id}"
    member.display_name = member.name
    member.bot = False
    if channel is not None:
        voice = MagicMock(spec=discord.VoiceState)
        voice.channel = channel
        member.voice = voice
    else:
        member.voice = None
    return cast("discord.Member", member)


class _FakeInteractionResponse:
    def __init__(self) -> None:
        self.send_message = AsyncMock()
        self.defer = AsyncMock()


class _FakeInteractionFollowup:
    def __init__(self) -> None:
        self.send = AsyncMock()


class FakeInteraction:
    """In-memory stand-in for `discord.Interaction` recording replies and defers."""

    def __init__(
        self,
        guild: discord.Guild | None,
        user: discord.Member | discord.User,
    ) -> None:
        self.guild = guild
        self.user = user
        self.response = _FakeInteractionResponse()
        self.followup = _FakeInteractionFollowup()

    def as_discord(self) -> discord.Interaction:
        return cast("discord.Interaction", self)

    @property
    def response_text(self) -> str:
        assert self.response.send_message.await_args is not None
        return str(self.response.send_message.await_args.args[0])

    @property
    def followup_text(self) -> str:
        assert self.followup.send.await_args is not None
        return str(self.followup.send.await_args.args[0])


class FakeAudioSource(discord.AudioSource):
    """Minimal PCM AudioSource yielding fixed frames then EOF (`b""`)."""

    def __init__(
        self,
        frames: Iterable[bytes] = (),
        *,
        on_read: Callable[[], None] | None = None,
    ) -> None:
        self._frames = iter(frames)
        self._on_read = on_read
        self.cleanup_count = 0

    def read(self) -> bytes:
        if self._on_read is not None:
            self._on_read()
        return next(self._frames, b"")

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.cleanup_count += 1


class FakeVoiceClient:
    """In-memory stand-in for `discord.VoiceClient` matching its playback/disconnect contract."""

    def __init__(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        *,
        connected: bool = True,
        remove_from_registry: Callable[[int], None] | None = None,
        late_after_mode: LateAfterMode = "deferred",
    ) -> None:
        if late_after_mode not in ("deferred", "immediate"):
            raise ValueError(f"unsupported late_after_mode: {late_after_mode!r}")
        self.guild = guild
        self.channel = channel
        self.connected = connected
        self._remove_from_registry = remove_from_registry
        self.late_after_mode = late_after_mode
        self.source: discord.AudioSource | None = None
        self.after: Callable[[Exception | None], object] | None = None
        self._player_alive = False
        self._player_ended = False
        self._pending_after_events: list[threading.Event] = []
        self.play_count = 0
        self.stop_count = 0
        self.is_connected_calls = 0
        self.disconnect_calls: list[bool] = []
        self.move_to_calls: list[discord.VoiceChannel] = []
        self.move_to_timeout = False
        self.fail_next_play: Exception | None = None

    def is_connected(self) -> bool:
        self.is_connected_calls += 1
        return self.connected

    def is_playing(self) -> bool:
        return self.source is not None and not self._player_ended

    def play(
        self,
        source: discord.AudioSource,
        *,
        after: Callable[[Exception | None], object] | None = None,
    ) -> None:
        if not self.connected:
            raise discord.ClientException("Not connected to voice.")
        if self.is_playing():
            raise discord.ClientException("Already playing audio.")
        if self.fail_next_play is not None:
            err = self.fail_next_play
            self.fail_next_play = None
            raise err
        self.source = source
        self.after = after
        self._player_alive = True
        self._player_ended = False
        self.play_count += 1

    def _schedule_late_after(
        self,
        callback: Callable[[Exception | None], object] | None,
        source: discord.AudioSource | None,
    ) -> None:
        """Fire a stopped live player's `after(None)` and `source.cleanup()` from a thread."""
        done = threading.Event()
        self._pending_after_events.append(done)

        def _worker() -> None:
            try:
                if callback is not None:
                    try:
                        callback(None)
                    except Exception:
                        logger.exception("FakeVoiceClient late after callback failed")
                if source is not None:
                    source.cleanup()
            except Exception:
                logger.exception("FakeVoiceClient late source cleanup failed")
            finally:
                done.set()

        thread = threading.Thread(target=_worker, daemon=True)
        if self.late_after_mode == "immediate":
            thread.start()
            assert done.wait(timeout=2.0), "immediate late-after worker thread did not finish"
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            thread.start()
        else:
            loop.call_soon(thread.start)

    def has_pending_after(self) -> bool:
        """Return whether any late `after` worker thread from `stop()` is still pending."""
        return any(not event.is_set() for event in self._pending_after_events)

    async def wait_late_after(self, timeout: float = 2.0) -> None:  # noqa: ASYNC109
        """Wait for all late `after` worker threads started by `stop()` to complete."""
        await wait_until(lambda: not self.has_pending_after(), timeout=timeout)

    def stop(self) -> None:
        self.stop_count += 1
        late_after = self.after if self._player_alive else None
        late_source = self.source if self._player_alive else None
        self.source = None
        self.after = None
        self._player_alive = False
        self._player_ended = False
        if late_after is not None or late_source is not None:
            self._schedule_late_after(late_after, late_source)

    async def move_to(self, channel: discord.VoiceChannel) -> None:
        self.move_to_calls.append(channel)
        if not self.move_to_timeout:
            self.channel = channel

    async def disconnect(self, *, force: bool = False) -> None:
        await asyncio.sleep(0)
        self.disconnect_calls.append(force)
        self.stop()
        self.connected = False
        if self._remove_from_registry is not None:
            self._remove_from_registry(self.guild.id)

    def player_dies(
        self,
        error: Exception | None = None,
        *,
        ended: bool = True,
    ) -> None:
        """Invoke the saved `after` callback and `source.cleanup()`, like AudioPlayer exit.

        `ended=True` models EOF or exception (AudioPlayer calls its own `stop()`, so
        `is_playing()` becomes False while `source` remains set). `ended=False` models a
        voice-down abort (`_do_run()` returns without `stop()`, so `is_playing()` stays True).
        """
        if self.after is None:
            raise AssertionError("player_dies called with no active after callback")
        source = self.source
        self._player_alive = False
        self._player_ended = ended
        try:
            self.after(error)
        finally:
            if source is not None:
                source.cleanup()

    def player_dies_from_thread(
        self,
        error: Exception | None = None,
        *,
        ended: bool = True,
    ) -> None:
        """Invoke the saved `after` callback and `source.cleanup()` from a worker thread."""
        if self.after is None:
            raise AssertionError("player_dies_from_thread called with no active after callback")
        callback = self.after
        source = self.source
        self._player_alive = False
        self._player_ended = ended
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                callback(error)
            except BaseException as exc:
                errors.append(exc)
            finally:
                if source is not None:
                    try:
                        source.cleanup()
                    except BaseException as exc:
                        errors.append(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "player_dies worker thread did not finish"
        if errors:
            raise errors[0]
