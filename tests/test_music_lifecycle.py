"""Characterization tests for background music restart and stop lifecycle."""

from __future__ import annotations

import asyncio
import logging
import struct
from unittest.mock import MagicMock

import discord
import pytest

from music import FRAME_BYTES, PREBUFFER_BYTES, SAMPLE_WIDTH, SILENCE
from tests.conftest import MusicController
from tests.fakes import FakeAudioSource, LateAfterMode, wait_until

# =============================================================================
# Phase 2.1: Restart lifecycle
# =============================================================================


def test_player_death_restarts_once_voice_is_connected(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        assert vc.play_count == 1

        vc.connected = False
        vc.player_dies(ended=False)
        await wait_until(lambda: vc.is_connected_calls >= 2)
        assert vc.play_count == 1

        vc.connected = True
        await wait_until(lambda: vc.play_count == 2)

        assert vc.stop_count == 1
        assert vc.source is music_ctl.mixer
        assert vc.disconnect_calls == []
        assert music_ctl.music_on(guild)
        assert music_ctl.player_stop.await_count == 0
        assert "Music audio player ended unexpectedly; restarted it" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


@pytest.mark.parametrize("late_after_mode", ["deferred", "immediate"])
def test_stale_after_callback_does_not_restart_current_player(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
    late_after_mode: LateAfterMode,
) -> None:
    music_ctl.set_timing(poll=0.05, window=0.5)

    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True, late_after_mode=late_after_mode)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        # Stopping the live player fires its after(None) from a worker thread (either
        # immediately before stop() returns or deferred onto the next loop turn);
        # attaching a new player bumps the generation so the stale callback is ignored.
        vc.stop()
        music_ctl.play(vc)
        assert vc.play_count == 2
        assert vc.stop_count == 1

        await music_ctl.flush()
        assert not music_ctl.restart_active()

        await music_ctl.drain_restart()
        assert vc.play_count == 2
        assert vc.stop_count == 1
        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert music_ctl.player_stop.await_count == 0
        assert "restarted it" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_generation_change_while_polling_aborts_stale_restart(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc1 = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc1)

        # Player aborts during a voice outage and the restart loop starts polling.
        vc1.connected = False
        vc1.player_dies(ended=False)
        await wait_until(lambda: vc1.is_connected_calls >= 2)

        # Meanwhile, a new connected voice client attaches the mixer (e.g. via /music join).
        vc2 = music_ctl.register_vc(guild, connected=True)
        music_ctl.play(vc2)
        assert vc2.play_count == 1

        # The older restart task must exit on its next poll without disturbing vc2.
        await music_ctl.drain_restart()

        assert vc2.play_count == 1
        assert vc2.stop_count == 0
        assert vc2.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert "restarted it" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_same_generation_reported_twice_restarts_once(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    music_ctl.set_timing(poll=0.01, window=1.0)

    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.connected = False
        vc.player_dies(ended=False)
        await wait_until(lambda: vc.is_connected_calls >= 2)
        tasks_after_first = set(asyncio.all_tasks())

        # Second report for the exact same player generation while restart is polling
        # must deduplicate instead of spawning a second restart task.
        vc.player_dies(ended=False)
        await music_ctl.flush()
        assert set(asyncio.all_tasks()) == tasks_after_first

        vc.connected = True
        await wait_until(lambda: vc.play_count == 2)
        await music_ctl.drain_restart()

        assert vc.play_count == 2
        assert vc.stop_count == 1
        assert music_ctl.music_on(guild)
        assert caplog.text.count("restarted it") == 1

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_new_generation_death_restarts_while_old_generation_restart_is_polling(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    music_ctl.set_timing(poll=0.05, window=2.0)

    async def scenario() -> None:
        guild = music_ctl.guild()
        vc1 = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc1)

        # Generation-N restart task starts polling while voice is down.
        vc1.connected = False
        vc1.player_dies(ended=False)
        await wait_until(lambda: vc1.is_connected_calls >= 1)

        # Before the old task wakes and exits, a new player (N+1) attaches and dies.
        # Dedup must check generation so the N+1 death is still restarted.
        vc2 = music_ctl.register_vc(guild, connected=True)
        music_ctl.play(vc2)
        assert music_ctl.restart_active()
        vc2.player_dies(ended=True)

        await music_ctl.drain_restart()

        assert vc2.play_count == 2
        assert vc2.stop_count == 1
        assert vc2.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert music_ctl.player_stop.await_count == 0
        assert "restarted it" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_restart_poll_interval_bounds_is_connected_checks(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    poll = 0.025
    window = 0.15
    music_ctl.set_timing(poll=poll, window=window)

    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.connected = False
        loop = asyncio.get_running_loop()
        started = loop.time()
        vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()
        elapsed = loop.time() - started

        elapsed_polls = max(1, int(elapsed / poll))
        assert vc.is_connected_calls >= 2
        assert vc.is_connected_calls <= 2 * elapsed_polls + 2
        assert vc.disconnect_calls == [True]

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_player_death_with_error_logs_error_and_restarts(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.player_dies(RuntimeError("opus encoder failed"), ended=True)
        await wait_until(lambda: vc.play_count == 2)

        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert "Music playback stopped with error: opus encoder failed" in caplog.text
        assert any(
            rec.levelno == logging.ERROR and "Music playback stopped with error" in rec.message
            for rec in caplog.records
        )

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_after_callback_from_worker_thread_restarts_player(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.player_dies_from_thread(ended=True)
        await wait_until(lambda: vc.play_count == 2)

        assert vc.stop_count == 1
        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert "restarted it" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_voice_down_past_restart_window_stops_and_force_disconnects(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.connected = False
        vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert vc.is_connected_calls >= 2
        assert vc.play_count == 1
        assert vc.disconnect_calls == [True]
        assert music_ctl.player_stop.await_count == 1
        assert "Voice not back within" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_kick_stops_music_without_disconnecting(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        music_ctl.unregister_vc(guild)
        vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert vc.play_count == 1
        assert vc.disconnect_calls == []
        assert music_ctl.player_stop.await_count == 1
        assert "Bot left the music voice channel" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_restart_does_not_hijack_walkon_voice_client(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        music_vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(music_vc)

        # A new voice client takes the guild's registry slot playing a walk-on.
        walkon_vc = music_ctl.register_vc(guild, connected=True)
        walkon_source = FakeAudioSource()
        walkon_vc.play(walkon_source)

        music_vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert walkon_vc.play_count == 1
        assert walkon_vc.stop_count == 0
        assert walkon_vc.disconnect_calls == []
        assert walkon_vc.source is walkon_source
        assert walkon_vc.is_connected()
        assert music_ctl.player_stop.await_count == 1
        assert "Bot left the music voice channel" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_restart_does_not_disconnect_idle_replacement_voice_client(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        music_vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(music_vc)

        # A new idle voice client (not playing, source is not the mixer) replaced music_vc.
        replacement_vc = music_ctl.register_vc(guild, connected=True)

        music_vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert replacement_vc.play_count == 0
        assert replacement_vc.disconnect_calls == []
        assert replacement_vc.is_connected()
        assert music_ctl.voice_client(guild) is replacement_vc
        assert music_ctl.player_stop.await_count == 1
        assert "Bot left the music voice channel" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_quick_failure_cap_stops_music(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        # Three quick restarts are allowed; the fourth hits the cap and stops music.
        for expected_plays in (2, 3, 4):
            vc.player_dies(ended=True)
            await wait_until(lambda n=expected_plays: vc.play_count == n)
        assert music_ctl.music_on(guild)

        vc.player_dies(ended=True)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert vc.play_count == 4
        assert vc.disconnect_calls == [True]
        assert music_ctl.player_stop.await_count == 1
        assert "keeps failing" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_quick_restart_counter_resets_after_healthy_period(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    healthy_seconds = 0.08
    music_ctl.set_timing(healthy=healthy_seconds)

    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        for expected_plays in (2, 3, 4):
            vc.player_dies(ended=True)
            await wait_until(lambda n=expected_plays: vc.play_count == n)

        # Wait until the healthy period has elapsed past the third restart.
        loop = asyncio.get_running_loop()
        healthy_deadline = loop.time() + healthy_seconds + 0.02
        await wait_until(lambda: loop.time() >= healthy_deadline)

        # A death after the healthy period resets the counter instead of stopping.
        vc.player_dies(ended=True)
        await wait_until(lambda: vc.play_count == 5)

        assert music_ctl.music_on(guild)
        assert vc.disconnect_calls == []
        assert music_ctl.player_stop.await_count == 0
        assert "keeps failing" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_replay_client_exception_stops_music(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.fail_next_play = discord.ClientException("Not connected to voice.")
        vc.player_dies(ended=True)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert vc.play_count == 1
        assert vc.disconnect_calls == [True]
        assert music_ctl.player_stop.await_count == 1
        assert "Music restart failed" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_removed_guild_stops_music(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        music_ctl.remove_guild(guild)
        vc.player_dies(ended=False)
        await wait_until(lambda: not music_ctl.music_on(guild))
        await music_ctl.drain_restart()

        assert vc.play_count == 1
        assert vc.disconnect_calls == []
        assert music_ctl.player_stop.await_count == 1
        assert "a removed guild" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_restart_while_overlay_plays_keeps_overlay_alive(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        overlay_frame = struct.pack("<h", 4_000) * (FRAME_BYTES // SAMPLE_WIDTH)
        overlay = FakeAudioSource([overlay_frame])
        on_done = MagicMock()
        music_ctl.mixer.play_overlay(overlay, on_done)

        # Old player dies on its thread and runs source.cleanup(); restart re-attaches the mixer.
        vc.player_dies_from_thread(ended=False)
        await wait_until(lambda: vc.play_count == 2)
        await music_ctl.drain_restart()

        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        assert on_done.call_count == 0
        assert overlay.cleanup_count == 0
        assert music_ctl.mixer.read() == overlay_frame
        assert on_done.call_count == 0
        assert music_ctl.mixer.read() == SILENCE
        on_done.assert_called_once()
        assert overlay.cleanup_count == 1

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_restart_clears_stale_pcm_buffer(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        # Feed more than PREBUFFER_BYTES of non-silent audio while the player is about to die.
        loud_frame = struct.pack("<h", 10_000) * (FRAME_BYTES // SAMPLE_WIDTH)
        frames_needed = (PREBUFFER_BYTES // FRAME_BYTES) + 2
        music_ctl.feed_pcm(loud_frame * frames_needed)

        vc.player_dies(ended=False)
        await wait_until(lambda: vc.play_count == 2)

        assert vc.source is music_ctl.mixer
        assert vc.source.read() == SILENCE

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


# =============================================================================
# Phase 2.2: Stop lifecycle
# =============================================================================


def test_stop_cancels_pending_restart(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        vc.connected = False
        vc.player_dies(ended=False)
        await wait_until(lambda: vc.is_connected_calls >= 2)

        stopped = await music_ctl.stop(guild)
        await music_ctl.flush()

        assert stopped is True
        assert not music_ctl.music_on(guild)
        assert not music_ctl.restart_active()
        assert vc.play_count == 1
        assert vc.disconnect_calls == [True]

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


@pytest.mark.parametrize("late_after_mode", ["deferred", "immediate"])
def test_stop_late_after_does_not_restart_or_interfere_with_new_claim(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
    late_after_mode: LateAfterMode,
) -> None:
    async def scenario() -> None:
        guild_a = music_ctl.guild(1, name="Alpha")
        guild_b = music_ctl.guild(2, name="Beta")
        vc_a = music_ctl.register_vc(guild_a, connected=True, late_after_mode=late_after_mode)
        music_ctl.claim(guild_a)
        music_ctl.play(vc_a)

        # Stopping disconnects vc_a, whose live player fires after(None) from its thread
        # (either immediately before stop() returns or deferred onto the next loop turn).
        stopped = await music_ctl.stop(guild_a)
        # Another guild claims music before attaching its mixer; vc_a's after must not
        # schedule a restart or tear down guild B's claim.
        music_ctl.claim(guild_b)
        await music_ctl.drain_restart()

        assert stopped is True
        assert vc_a.play_count == 1
        assert vc_a.source is None
        assert not music_ctl.music_on(guild_a)
        assert music_ctl.music_on(guild_b)
        assert not music_ctl.restart_active()
        assert music_ctl.player_stop.await_count == 1
        assert "Bot left the music voice channel" not in caplog.text
        assert "restarted it" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_quick_restart_budget_resets_per_session(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc1 = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc1)

        for expected_plays in (2, 3, 4):
            vc1.player_dies(ended=True)
            await wait_until(lambda n=expected_plays: vc1.play_count == n)

        assert await music_ctl.stop(guild) is True

        # Start a new session in the same test; the quick-restart budget must be fresh.
        vc2 = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc2)

        for expected_plays in (2, 3, 4):
            vc2.player_dies(ended=True)
            await wait_until(lambda n=expected_plays: vc2.play_count == n)

        assert music_ctl.music_on(guild)
        assert vc2.disconnect_calls == []
        assert "keeps failing" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_stop_force_disconnects_voice_client(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        # Even when mid-reconnect (not connected), stop must force-disconnect.
        vc.connected = False

        stopped = await music_ctl.stop(guild)

        assert stopped is True
        assert not music_ctl.music_on(guild)
        assert vc.disconnect_calls == [True]

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_stop_releases_pending_overlay(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        overlay = FakeAudioSource([SILENCE, SILENCE])
        on_done = MagicMock()
        music_ctl.mixer.play_overlay(overlay, on_done)

        stopped = await music_ctl.stop(guild)

        assert stopped is True
        on_done.assert_called_once()
        assert overlay.cleanup_count == 1

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_stop_does_not_disconnect_playing_walkon(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        walkon = FakeAudioSource([SILENCE])
        vc.play(walkon)
        music_ctl.claim(guild)

        stopped = await music_ctl.stop(guild)

        assert stopped is True
        assert not music_ctl.music_on(guild)
        assert vc.disconnect_calls == []
        assert vc.is_connected()
        assert vc.source is walkon
        assert music_ctl.player_stop.await_count == 1

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_stop_stops_music_player(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)

        stopped = await music_ctl.stop(guild)

        assert stopped is True
        assert not music_ctl.music_on(guild)
        music_ctl.player_stop.assert_awaited_once()
        assert f"Music stopped in {guild.name}" in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())
