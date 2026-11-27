"""Characterization tests for /music join and /music leave commands (Phase 2.5)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import pytest

import hypebot3000 as hb
from music import SILENCE
from tests.conftest import MusicController
from tests.fakes import FakeAudioSource, FakeInteraction, FakeVoiceClient, make_member, wait_until

_CommandCallback = Callable[[discord.Interaction], Awaitable[None]]


async def _call_music_join(interaction: FakeInteraction) -> None:
    callback = cast("_CommandCallback", hb.music_join.callback)
    await asyncio.wait_for(callback(interaction.as_discord()), 2)


async def _call_music_leave(interaction: FakeInteraction) -> None:
    callback = cast("_CommandCallback", hb.music_leave.callback)
    await asyncio.wait_for(callback(interaction.as_discord()), 2)


# =============================================================================
# /music join
# =============================================================================


def test_join_connects_attaches_mixer_starts_player_and_replies(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        vc = music_ctl.voice_client(guild)
        assert vc is not None
        assert vc.channel == channel
        assert vc.source is music_ctl.mixer
        assert vc.play_count == 1
        assert music_ctl.music_on(guild)
        music_ctl.player_start.assert_awaited_once()
        assert music_ctl.player_stop.await_count == 0
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        assert "Music on" in interaction.followup_text
        assert channel.mention in interaction.followup_text

    music_ctl.run(scenario())


def test_rejoin_same_channel_keeps_existing_mixer_attached(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        vc = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        assert vc.play_count == 1
        assert vc.move_to_calls == []
        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        music_ctl.player_start.assert_awaited_once()
        assert "Music on" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_in_different_channel_moves_without_reattaching_mixer(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        ch1 = music_ctl.channel(10, guild=guild, name="room-1")
        ch2 = music_ctl.channel(20, guild=guild, name="room-2")
        vc = music_ctl.register_vc(guild, ch1, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=ch2))

        await _call_music_join(interaction)

        assert vc.move_to_calls == [ch2]
        assert vc.channel == ch2
        assert vc.play_count == 1
        assert vc.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        music_ctl.player_start.assert_awaited_once()
        assert "Music on" in interaction.followup_text
        assert ch2.mention in interaction.followup_text

    music_ctl.run(scenario())


def test_join_when_music_disabled_replies_ephemerally(
    music_ctl: MusicController,
) -> None:
    music_ctl.disable_music()

    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert interaction.response.send_message.await_args.kwargs.get("ephemeral") is True
        assert "Music is disabled" in interaction.response_text
        assert interaction.response.defer.await_count == 0
        assert interaction.followup.send.await_count == 0
        assert music_ctl.voice_client(guild) is None
        assert cast("AsyncMock", channel.connect).await_count == 0

    music_ctl.run(scenario())


def test_join_when_caller_not_in_voice_replies_ephemerally(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        interaction = FakeInteraction(guild, make_member(1, guild, channel=None))

        await _call_music_join(interaction)

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.await_args is not None
        assert interaction.response.send_message.await_args.kwargs.get("ephemeral") is True
        assert "Join a voice channel first." in interaction.response_text
        assert interaction.response.defer.await_count == 0
        assert interaction.followup.send.await_count == 0
        assert not music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is None
        assert music_ctl.player_start.await_count == 0

    music_ctl.run(scenario())


def test_join_refused_when_another_guild_owns_music(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild_a = music_ctl.guild(1, name="Alpha")
        guild_b = music_ctl.guild(2, name="Beta")
        vc_a = music_ctl.register_vc(guild_a, connected=True)
        music_ctl.claim(guild_a)
        music_ctl.play(vc_a)

        ch_b = music_ctl.channel(20, guild=guild_b)
        interaction = FakeInteraction(guild_b, make_member(2, guild_b, channel=ch_b))

        await _call_music_join(interaction)

        interaction.followup.send.assert_awaited_once()
        assert "another server" in interaction.followup_text
        assert music_ctl.music_on(guild_a)
        assert not music_ctl.music_on(guild_b)
        assert music_ctl.voice_client(guild_b) is None
        assert music_ctl.player_start.await_count == 0

    music_ctl.run(scenario())


def test_join_refused_while_walkon_is_playing(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        vc = music_ctl.register_vc(guild, channel, connected=True)
        walkon = FakeAudioSource([SILENCE])
        vc.play(walkon)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        interaction.followup.send.assert_awaited_once()
        assert "walk-on is playing" in interaction.followup_text
        assert not music_ctl.music_on(guild)
        assert vc.source is walkon
        assert vc.disconnect_calls == []
        assert music_ctl.player_start.await_count == 0

    music_ctl.run(scenario())


def test_join_timed_out_move_rolls_back_and_does_not_start_player(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        ch1 = music_ctl.channel(10, guild=guild, name="idle-room")
        ch2 = music_ctl.channel(20, guild=guild, name="target-room")
        # Bot is already connected in ch1 (idle, no music session yet), and move_to times out.
        vc = music_ctl.register_vc(guild, ch1, connected=True)
        vc.move_to_timeout = True
        interaction = FakeInteraction(guild, make_member(1, guild, channel=ch2))

        await _call_music_join(interaction)

        assert vc.move_to_calls == [ch2]
        assert not music_ctl.music_on(guild)
        assert vc.play_count == 0
        assert vc.disconnect_calls == [True]
        assert music_ctl.player_start.await_count == 0
        music_ctl.player_stop.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music" in interaction.followup_text
        assert ch2.name in interaction.followup_text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_join_unconnected_vc_rolls_back_and_does_not_start_player(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()

        async def _connect_unconnected(*_args: object, **_kwargs: object) -> FakeVoiceClient:
            return music_ctl.register_vc(guild, channel, connected=False)

        channel = music_ctl.channel(
            10, guild=guild, name="target-room", connect_side_effect=_connect_unconnected
        )
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        assert not music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is None
        assert music_ctl.player_start.await_count == 0
        music_ctl.player_stop.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music" in interaction.followup_text

    music_ctl.run(scenario())


def test_failed_join_keeps_existing_music_session(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        ch1 = music_ctl.channel(10, guild=guild, name="music-room")
        ch2 = music_ctl.channel(20, guild=guild, name="unreachable-room")
        vc = music_ctl.register_vc(guild, ch1, connected=True)
        vc.move_to_timeout = True
        music_ctl.claim(guild)
        music_ctl.play(vc)
        interaction = FakeInteraction(guild, make_member(1, guild, channel=ch2))

        await _call_music_join(interaction)

        assert vc.move_to_calls == [ch2]
        assert music_ctl.music_on(guild)
        assert vc.disconnect_calls == []
        assert vc.is_connected()
        assert vc.channel == ch1
        assert vc.source is music_ctl.mixer
        assert music_ctl.player_stop.await_count == 0
        assert music_ctl.player_start.await_count == 0
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_connect_timeout_rolls_back_new_claim(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()

        async def _timeout_connect(*_args: object, **_kwargs: object) -> FakeVoiceClient:
            raise TimeoutError("voice handshake timed out")

        channel = music_ctl.channel(
            10, guild=guild, name="target-room", connect_side_effect=_timeout_connect
        )
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        assert not music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is None
        assert music_ctl.player_start.await_count == 0
        music_ctl.player_stop.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music:" in interaction.followup_text
        assert "voice handshake timed out" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_player_start_error_rolls_back_new_claim(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        created_vcs: list[FakeVoiceClient] = []
        channel = music_ctl.channel(10, guild=guild, name="target-room")
        default_connect = cast("AsyncMock", channel.connect)

        async def _tracking_connect(*args: object, **kwargs: object) -> FakeVoiceClient:
            vc = cast("FakeVoiceClient", await default_connect(*args, **kwargs))
            created_vcs.append(vc)
            return vc

        cast("Any", channel).connect = AsyncMock(side_effect=_tracking_connect)
        music_ctl.player_start.side_effect = OSError("data dir not writable")
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        assert len(created_vcs) == 1
        vc = created_vcs[0]
        assert vc.play_count == 1
        assert vc.disconnect_calls == [True]
        assert not vc.connected
        assert not music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is None
        music_ctl.player_start.assert_awaited_once()
        music_ctl.player_stop.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music:" in interaction.followup_text
        assert "data dir not writable" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_player_start_error_keeps_existing_session(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild, name="music-room")
        vc = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        music_ctl.player_start.side_effect = OSError("data dir unavailable")
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        assert music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is vc
        assert vc.disconnect_calls == []
        assert vc.is_connected()
        assert vc.source is music_ctl.mixer
        music_ctl.player_start.assert_awaited_once()
        assert music_ctl.player_stop.await_count == 0
        interaction.followup.send.assert_awaited_once()
        assert "Couldn't start music:" in interaction.followup_text
        assert "data dir unavailable" in interaction.followup_text

    music_ctl.run(scenario())


@pytest.mark.parametrize("outcome", ["raises", "cancelled"])
def test_join_succeeds_when_pending_preconnect_fails_or_is_cancelled(
    music_ctl: MusicController,
    outcome: str,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        if outcome == "raises":

            async def _failing_preconnect() -> FakeVoiceClient:
                await asyncio.sleep(0)
                raise RuntimeError("preconnect handshake failed")

            task = asyncio.create_task(_failing_preconnect())
        else:

            async def _hanging_preconnect() -> FakeVoiceClient:
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            task = asyncio.create_task(_hanging_preconnect())
            task.cancel()

        hb._voice_connect_tasks[guild.id] = task
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        await _call_music_join(interaction)

        vc = music_ctl.voice_client(guild)
        assert vc is not None
        assert vc.channel == channel
        assert vc.source is music_ctl.mixer
        assert vc.play_count == 1
        assert music_ctl.music_on(guild)
        music_ctl.player_start.assert_awaited_once()
        assert music_ctl.player_stop.await_count == 0
        assert "Music on" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_sets_claim_before_awaiting_pending_preconnect(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        release_preconnect = asyncio.Event()
        claimed_during_preconnect: list[bool] = []

        async def _pending_preconnect() -> FakeVoiceClient:
            await asyncio.wait_for(release_preconnect.wait(), 2)
            claimed_during_preconnect.append(music_ctl.music_on(guild))
            return music_ctl.register_vc(guild, channel, connected=True)

        hb._voice_connect_tasks[guild.id] = asyncio.create_task(_pending_preconnect())
        interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))

        join_task = asyncio.create_task(_call_music_join(interaction))
        # Once music_join pops the pending task, it is awaiting it; claim must already be set.
        await wait_until(lambda: guild.id not in hb._voice_connect_tasks)
        assert music_ctl.music_on(guild)

        release_preconnect.set()
        await asyncio.wait_for(join_task, timeout=2.0)

        vc = music_ctl.voice_client(guild)
        assert claimed_during_preconnect == [True]
        assert vc is not None
        assert vc.source is music_ctl.mixer
        assert cast("AsyncMock", channel.connect).await_count == 0
        music_ctl.player_start.assert_awaited_once()
        assert "Music on" in interaction.followup_text

    music_ctl.run(scenario())


def test_join_and_leave_racing_serialize_to_music_off(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        connect_entered = asyncio.Event()
        release_connect = asyncio.Event()
        created_vcs: list[FakeVoiceClient] = []

        async def _gated_connect(*_args: object, **_kwargs: object) -> FakeVoiceClient:
            connect_entered.set()
            await asyncio.wait_for(release_connect.wait(), 2)
            vc = music_ctl.register_vc(guild, channel, connected=True)
            created_vcs.append(vc)
            return vc

        channel = music_ctl.channel(10, guild=guild, connect_side_effect=_gated_connect)
        member = make_member(1, guild, channel=channel)
        join_interaction = FakeInteraction(guild, member)
        leave_interaction = FakeInteraction(guild, member)

        join_task = asyncio.create_task(_call_music_join(join_interaction))
        await asyncio.wait_for(connect_entered.wait(), 2)

        # Start /music leave while /music join holds the lock mid-connect.
        leave_task = asyncio.create_task(_call_music_leave(leave_interaction))
        await wait_until(lambda: leave_interaction.response.defer.await_count == 1)
        await music_ctl.flush()
        assert not leave_task.done()

        release_connect.set()
        await asyncio.wait_for(asyncio.gather(join_task, leave_task), timeout=2.0)

        assert len(created_vcs) == 1
        vc = created_vcs[0]
        assert not music_ctl.music_on(guild)
        assert music_ctl.voice_client(guild) is None
        assert vc.disconnect_calls == [True]
        assert not vc.connected
        music_ctl.player_start.assert_awaited_once()
        music_ctl.player_stop.assert_awaited_once()
        assert "Music on" in join_interaction.followup_text
        assert "Music off" in leave_interaction.followup_text

    music_ctl.run(scenario())


def test_leave_and_join_racing_serialize_to_music_on(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        channel = music_ctl.channel(10, guild=guild)
        vc1 = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc1)

        stop_entered = asyncio.Event()
        release_stop = asyncio.Event()

        async def _gated_stop() -> None:
            stop_entered.set()
            await asyncio.wait_for(release_stop.wait(), 2)

        music_ctl.player_stop.side_effect = _gated_stop
        member = make_member(1, guild, channel=channel)
        leave_interaction = FakeInteraction(guild, member)
        join_interaction = FakeInteraction(guild, member)

        leave_task = asyncio.create_task(_call_music_leave(leave_interaction))
        await asyncio.wait_for(stop_entered.wait(), 2)

        # Start /music join while /music leave holds the lock mid-stop.
        join_task = asyncio.create_task(_call_music_join(join_interaction))
        await wait_until(lambda: join_interaction.response.defer.await_count == 1)
        await music_ctl.flush()
        assert not join_task.done()

        release_stop.set()
        await asyncio.wait_for(asyncio.gather(leave_task, join_task), timeout=2.0)

        vc2 = music_ctl.voice_client(guild)
        assert vc1.disconnect_calls == [True]
        assert vc2 is not None
        assert vc2 is not vc1
        assert vc2.connected
        assert vc2.source is music_ctl.mixer
        assert music_ctl.music_on(guild)
        music_ctl.player_stop.assert_awaited_once()
        music_ctl.player_start.assert_awaited_once()
        assert "Music off" in leave_interaction.followup_text
        assert "Music on" in join_interaction.followup_text

    music_ctl.run(scenario())


def test_restart_and_join_racing_serialize_to_single_mixer_attach(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    music_ctl.set_timing(poll=0.0, window=2.0)

    async def scenario() -> None:
        guild = music_ctl.guild()
        connect_entered = asyncio.Event()
        release_connect = asyncio.Event()
        channel = music_ctl.channel(10, guild=guild)
        default_connect = cast("AsyncMock", channel.connect)

        async def _gated_connect(*args: object, **kwargs: object) -> FakeVoiceClient:
            connect_entered.set()
            await asyncio.wait_for(release_connect.wait(), 2)
            return cast("FakeVoiceClient", await default_connect(*args, **kwargs))

        cast("Any", channel).connect = AsyncMock(side_effect=_gated_connect)
        vc1 = music_ctl.register_vc(guild, channel, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc1)

        # Voice drops and the player dies; restart begins polling.
        vc1.connected = False
        vc1.player_dies(ended=False)
        await wait_until(lambda: vc1.is_connected_calls >= 2)

        # /music join acquires music.lock and pauses mid-connect.
        join_interaction = FakeInteraction(guild, make_member(1, guild, channel=channel))
        join_task = asyncio.create_task(_call_music_join(join_interaction))
        await asyncio.wait_for(connect_entered.wait(), 2)

        # Voice recovers on vc1 while join holds music.lock; restart must stay blocked.
        vc1.connected = True
        await music_ctl.flush()
        await music_ctl.flush()
        assert vc1.play_count == 1
        assert vc1.stop_count == 0
        assert music_ctl.restart_active()

        # Release join: because vc1 is still registered, channel.connect() raises
        # ClientException("Already connected to a voice channel."). Since music was already
        # claimed (was_on), join keeps the session and replies with the error; once join
        # releases music.lock, the pending restart attaches the mixer once on vc1.
        release_connect.set()
        await asyncio.wait_for(join_task, timeout=2.0)
        await music_ctl.drain_restart()

        assert vc1.play_count == 2
        assert vc1.stop_count == 1
        assert vc1.source is music_ctl.mixer
        assert music_ctl.voice_client(guild) is vc1
        assert music_ctl.music_on(guild)
        assert not music_ctl.restart_active()
        assert music_ctl.player_stop.await_count == 0
        assert music_ctl.player_start.await_count == 0
        assert "Couldn't start music:" in join_interaction.followup_text
        assert "Already connected to a voice channel." in join_interaction.followup_text
        assert caplog.text.count("restarted it") == 1

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


# =============================================================================
# /music leave
# =============================================================================


def test_leave_stops_music_leaves_voice_and_replies_music_off(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild(1, name="Alpha")
        vc = music_ctl.register_vc(guild, connected=True)
        music_ctl.claim(guild)
        music_ctl.play(vc)
        interaction = FakeInteraction(guild, make_member(1, guild))

        await _call_music_leave(interaction)
        await music_ctl.drain_restart()

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        assert "Music off" in interaction.followup_text
        assert f"Music stopped in {guild.name}" in caplog.text
        assert "restarted it" not in caplog.text
        assert not music_ctl.music_on(guild)
        assert not music_ctl.restart_active()
        assert vc.play_count == 1
        assert vc.source is None
        assert vc.disconnect_calls == [True]
        music_ctl.player_stop.assert_awaited_once()

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_leave_when_not_playing_replies_not_playing(
    music_ctl: MusicController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        guild = music_ctl.guild()
        interaction = FakeInteraction(guild, make_member(1, guild))

        await _call_music_leave(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        assert "Music isn't playing here." in interaction.followup_text
        assert music_ctl.player_stop.await_count == 0
        assert "Music stopped" not in caplog.text

    with caplog.at_level(logging.INFO):
        music_ctl.run(scenario())


def test_delayed_leave_does_not_stop_another_guilds_music(
    music_ctl: MusicController,
) -> None:
    async def scenario() -> None:
        guild_a = music_ctl.guild(1, name="Alpha")
        guild_b = music_ctl.guild(2, name="Beta")
        vc_a = music_ctl.register_vc(guild_a, connected=True)
        music_ctl.claim(guild_a)
        music_ctl.play(vc_a)

        defer_entered = asyncio.Event()
        release_defer = asyncio.Event()

        async def _slow_defer(*_args: object, **_kwargs: object) -> None:
            defer_entered.set()
            await asyncio.wait_for(release_defer.wait(), 2)

        leave_a = FakeInteraction(guild_a, make_member(1, guild_a))
        leave_a.response.defer = AsyncMock(side_effect=_slow_defer)

        # Guild A invokes /music leave while owning music, then stalls in defer().
        leave_task = asyncio.create_task(_call_music_leave(leave_a))
        await asyncio.wait_for(defer_entered.wait(), 2)

        # Meanwhile Guild A stops and Guild B takes over music.
        assert await music_ctl.stop(guild_a) is True
        vc_b = music_ctl.register_vc(guild_b, connected=True)
        music_ctl.claim(guild_b)
        music_ctl.play(vc_b)
        music_ctl.player_stop.reset_mock()

        # Guild A's delayed leave resumes and must not touch Guild B's session.
        release_defer.set()
        await asyncio.wait_for(leave_task, timeout=2.0)

        assert music_ctl.music_on(guild_b)
        assert vc_b.disconnect_calls == []
        assert vc_b.is_connected()
        assert vc_b.source is music_ctl.mixer
        assert music_ctl.player_stop.await_count == 0
        assert "Music isn't playing here." in leave_a.followup_text

    music_ctl.run(scenario())
