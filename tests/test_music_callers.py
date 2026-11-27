"""Characterization tests for hypebot3000 callers of the music lifecycle (Phase 2.4)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import threading
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import hypebot3000 as hb
from music import FRAME_BYTES, SAMPLE_WIDTH, SILENCE
from tests.conftest import MusicController
from tests.fakes import FakeAudioSource, make_member, wait_until


def _constant_pcm_frame(amplitude: int) -> bytes:
    """Return one 20 ms s16le stereo PCM frame with every sample set to `amplitude`."""
    return struct.pack("<h", amplitude) * (FRAME_BYTES // SAMPLE_WIDTH)


# =============================================================================
# flush_batch
# =============================================================================


def test_flush_batch_keeps_voice_while_music_is_claimed(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        # Connected and idle (not playing) so only the music claim prevents disconnect.
        vc = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        departed = make_member(101, guild, channel=None, name="Alice")
        hb.pending_batches[(guild.id, channel.id)] = [(departed, channel)]

        await asyncio.wait_for(hb.flush_batch(guild.id, channel.id), 2)

        assert vc.is_connected_calls >= 1
        assert vc.disconnect_calls == []
        assert vc.connected

    music_ctl.run(scenario())


def test_flush_batch_disconnects_when_music_is_not_claimed(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        vc = music_ctl.register_vc(guild, channel, connected=True)
        departed = make_member(101, guild, channel=None, name="Alice")
        hb.pending_batches[(guild.id, channel.id)] = [(departed, channel)]

        await asyncio.wait_for(hb.flush_batch(guild.id, channel.id), 2)

        assert vc.is_connected_calls >= 1
        assert vc.disconnect_calls == [False]
        assert not vc.connected

    music_ctl.run(scenario())


def test_flush_batch_keeps_voice_while_walkon_is_playing(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        # No music claimed; only an active walk-on prevents disconnect.
        vc = music_ctl.register_vc(guild, channel, connected=True)
        walkon = FakeAudioSource([SILENCE])
        vc.play(walkon)
        departed = make_member(101, guild, channel=None, name="Alice")
        hb.pending_batches[(guild.id, channel.id)] = [(departed, channel)]

        await asyncio.wait_for(hb.flush_batch(guild.id, channel.id), 2)

        assert vc.is_connected_calls >= 1
        assert vc.disconnect_calls == []
        assert vc.connected
        assert vc.source is walkon

    music_ctl.run(scenario())


# =============================================================================
# idle_disconnect (driven through audio_queue_consumer)
# =============================================================================


def test_idle_disconnect_keeps_voice_while_music_is_claimed(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hb, "IDLE_DISCONNECT_SECONDS", 0.02)
    play_stub = AsyncMock()
    monkeypatch.setattr(hb, "play_queued_audio", play_stub)

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        # Connected and idle (not playing) so only the music claim prevents disconnect.
        vc = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)

        queue: asyncio.Queue[object] = asyncio.Queue()
        hb.audio_queues[guild.id] = queue
        consumer = asyncio.create_task(hb.audio_queue_consumer(guild.id))
        hb.queue_consumers[guild.id] = consumer
        try:
            queue.put_nowait(([], channel, "walkon.mp3", False, None, False, None))
            await music_ctl.wait_idle_disconnect()

            play_stub.assert_awaited_once()
            assert vc.is_connected_calls >= 1
            assert vc.disconnect_calls == []
            assert vc.connected
        finally:
            consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 2)

    music_ctl.run(scenario())


def test_idle_disconnect_keeps_voice_while_walkon_is_playing(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hb, "IDLE_DISCONNECT_SECONDS", 0.02)
    play_stub = AsyncMock()
    monkeypatch.setattr(hb, "play_queued_audio", play_stub)

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        # No music claimed; only an active walk-on prevents disconnect.
        vc = music_ctl.register_vc(guild, channel, connected=True)
        walkon = FakeAudioSource([SILENCE])
        vc.play(walkon)

        queue: asyncio.Queue[object] = asyncio.Queue()
        hb.audio_queues[guild.id] = queue
        consumer = asyncio.create_task(hb.audio_queue_consumer(guild.id))
        hb.queue_consumers[guild.id] = consumer
        try:
            queue.put_nowait(([], channel, "walkon.mp3", False, None, False, None))
            await music_ctl.wait_idle_disconnect()

            play_stub.assert_awaited_once()
            assert vc.is_connected_calls >= 1
            assert vc.disconnect_calls == []
            assert vc.connected
            assert vc.source is walkon
        finally:
            consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 2)

    music_ctl.run(scenario())


def test_idle_disconnect_disconnects_when_music_is_not_claimed(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hb, "IDLE_DISCONNECT_SECONDS", 0.02)
    play_stub = AsyncMock()
    monkeypatch.setattr(hb, "play_queued_audio", play_stub)

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        vc = music_ctl.register_vc(guild, channel, connected=True)

        queue: asyncio.Queue[object] = asyncio.Queue()
        hb.audio_queues[guild.id] = queue
        consumer = asyncio.create_task(hb.audio_queue_consumer(guild.id))
        hb.queue_consumers[guild.id] = consumer
        try:
            queue.put_nowait(([], channel, "walkon.mp3", False, None, False, None))
            await music_ctl.wait_idle_disconnect()

            play_stub.assert_awaited_once()
            assert vc.disconnect_calls == [False]
            assert not vc.connected
        finally:
            consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 2)

    music_ctl.run(scenario())


# =============================================================================
# play_queued_audio
# =============================================================================


def test_play_queued_audio_skips_walkon_in_another_channel_while_music_plays(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pcm_factory = MagicMock()
    opus_factory = MagicMock()
    monkeypatch.setattr(discord, "FFmpegPCMAudio", pcm_factory)
    monkeypatch.setattr(discord, "FFmpegOpusAudio", opus_factory)
    monkeypatch.setattr(hb, "get_ffmpeg_options", MagicMock(return_value=""))

    async def scenario() -> None:
        guild = music_ctl.guild()
        music_channel = music_ctl.channel(10, guild=guild, name="music-room")
        other_channel = music_ctl.channel(20, guild=guild, name="other-room")
        vc = music_ctl.register_vc(guild, music_channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        member = make_member(101, guild, channel=other_channel, name="Alice")

        await asyncio.wait_for(hb.play_queued_audio([member], other_channel, "walkon.mp3"), 2)

        assert "Skipping walk-on in" in caplog.text
        assert vc.move_to_calls == []
        assert vc.channel == music_channel
        assert vc.play_count == 1
        assert pcm_factory.call_count == 0
        assert opus_factory.call_count == 0
        assert music_ctl.mixer.read() == SILENCE

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    overlay_frame = _constant_pcm_frame(4_000)
    overlay_source = FakeAudioSource([overlay_frame])
    pcm_factory = MagicMock(return_value=overlay_source)
    opus_factory = MagicMock()
    monkeypatch.setattr(discord, "FFmpegPCMAudio", pcm_factory)
    monkeypatch.setattr(discord, "FFmpegOpusAudio", opus_factory)
    monkeypatch.setattr(hb, "get_ffmpeg_options", MagicMock(return_value="-af test"))

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild, name="music-room")
        vc = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        member = make_member(101, guild, channel=channel, name="Alice")

        play_task = asyncio.create_task(hb.play_queued_audio([member], channel, "walkon.mp3"))
        await wait_until(lambda: pcm_factory.call_count == 1)
        await music_ctl.flush()

        assert not play_task.done()
        assert vc.play_count == 1
        assert vc.move_to_calls == []
        assert opus_factory.call_count == 0

        # Drive mixer.read() from a worker thread (as discord.py's AudioPlayer does).
        # Wait until the event loop actually enters selector.select(timeout>0.1) for
        # wait_for(play_task) before finishing the overlay, so a non-threadsafe done.set()
        # cannot accidentally ride an already-ready loop turn.
        loop = asyncio.get_running_loop()
        selector = cast("Any", loop)._selector
        orig_select = selector.select
        loop_sleeping = threading.Event()
        frames_read: list[bytes] = []
        thread_errors: list[BaseException] = []

        def _watched_select(timeout: float | None = None) -> object:
            if timeout is None or timeout > 0.1:
                loop_sleeping.set()
            return orig_select(timeout)

        def _player_thread() -> None:
            try:
                assert loop_sleeping.wait(timeout=2.0)
                frames_read.append(music_ctl.mixer.read())
                frames_read.append(music_ctl.mixer.read())
            except BaseException as exc:
                thread_errors.append(exc)

        player_thread = threading.Thread(target=_player_thread, daemon=True)
        selector.select = _watched_select
        player_thread.start()
        try:
            try:
                await asyncio.wait_for(play_task, timeout=1.0)
            except TimeoutError:
                pytest.fail(
                    "play_queued_audio did not wake after player thread finished overlay"
                )
        finally:
            selector.select = orig_select
            if not play_task.done():
                play_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await play_task
            player_thread.join(timeout=2.0)
            assert not player_thread.is_alive(), "player thread did not finish"

        if thread_errors:
            raise thread_errors[0]
        assert frames_read == [overlay_frame, SILENCE]
        assert overlay_source.cleanup_count == 1
        assert vc.play_count == 1
        assert "Playing queued audio for Alice: walkon.mp3" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_play_queued_audio_moves_and_uses_vc_play_without_music(
    music_ctl: MusicController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opus_source = FakeAudioSource()
    pcm_factory = MagicMock()
    opus_factory = MagicMock(return_value=opus_source)
    monkeypatch.setattr(discord, "FFmpegPCMAudio", pcm_factory)
    monkeypatch.setattr(discord, "FFmpegOpusAudio", opus_factory)
    monkeypatch.setattr(hb, "get_ffmpeg_options", MagicMock(return_value="-af test"))

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel_a = music_ctl.channel(10, guild=guild, name="room-a")
        channel_b = music_ctl.channel(20, guild=guild, name="room-b")
        vc = music_ctl.register_vc(guild, channel_a, connected=True)
        member = make_member(101, guild, channel=channel_b, name="Alice")

        play_task = asyncio.create_task(hb.play_queued_audio([member], channel_b, "walkon.mp3"))
        await wait_until(lambda: vc.play_count == 1)

        assert not play_task.done()
        assert vc.move_to_calls == [channel_b]
        assert vc.channel == channel_b
        assert vc.source is opus_source
        assert opus_factory.call_count == 1
        assert pcm_factory.call_count == 0

        vc.player_dies(ended=True)
        await asyncio.wait_for(play_task, timeout=2.0)

    music_ctl.run(scenario())


# =============================================================================
# mixer_for
# =============================================================================


def test_mixer_for_returns_mixer_when_connected_and_attached(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        assert music_ctl.mixer_for(guild) is music_ctl.mixer

    music_ctl.run(scenario())


def test_mixer_for_returns_none_when_voice_is_down(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        vc.connected = False

        assert music_ctl.mixer_for(guild) is None

    music_ctl.run(scenario())


def test_mixer_for_returns_none_when_mixer_not_attached(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)

        assert music_ctl.mixer_for(guild) is None

    music_ctl.run(scenario())


def test_mixer_for_returns_none_for_non_owning_guild(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild_a = music_ctl.guild(1)
        guild_b = music_ctl.guild(2)
        vc_a = music_ctl.register_vc(guild_a, connected=True)
        vc_b = music_ctl.register_vc(guild_b, connected=True)
        vc_b.play(music_ctl.mixer)
        music_ctl.claim(guild_a)
        music_ctl.play(vc_a)

        assert music_ctl.mixer_for(guild_b) is None

    music_ctl.run(scenario())


# =============================================================================
# on_guild_remove
# =============================================================================


def test_on_guild_remove_stops_music_for_owning_guild(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild(1, name="Alpha")
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        await asyncio.wait_for(hb.on_guild_remove(guild), 2)

        assert not music_ctl.music_on(guild)
        music_ctl.player_stop.assert_awaited_once()
        assert vc.disconnect_calls == [True]
        assert f"Music stopped in {guild.name}" in caplog.text
        assert f"Left guild {guild.name}" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_on_guild_remove_does_not_stop_music_for_another_guild(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild_a = music_ctl.guild(1, name="Alpha")
        guild_b = music_ctl.guild(2, name="Beta")
        vc_a = music_ctl.register_vc(guild_a, connected=True)
        music_ctl.claim(guild_a)
        music_ctl.play(vc_a)

        await asyncio.wait_for(hb.on_guild_remove(guild_b), 2)

        assert music_ctl.music_on(guild_a)
        assert music_ctl.player_stop.await_count == 0
        assert vc_a.disconnect_calls == []
        assert vc_a.is_connected()
        assert "Music stopped" not in caplog.text
        assert f"Left guild {guild_b.name}" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())
