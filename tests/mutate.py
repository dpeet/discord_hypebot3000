"""Mutation harness verifying tests/ defends each listed music-lifecycle invariant.

A passing run proves only that the specific invariants encoded in `MUTATIONS` are caught by
test assertions, not that every behavior or code path is covered.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOT_IGNORE_NAMES = frozenset(
    {
        ".venv",
        ".git",
        ".env",
        ".claude",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "data",
        "audio",
    }
)
PER_RUN_TIMEOUT_SECONDS = 60.0


def _ignore_repo_root_entries(directory: str, names: list[str]) -> set[str]:
    """Ignore repo-root non-code/secret entries without dropping nested dirs like tests/data/."""
    if Path(directory).resolve() == REPO_ROOT:
        return {name for name in names if name in ROOT_IGNORE_NAMES}
    return set()


class Mutation(NamedTuple):
    name: str
    why: str
    file: str
    exact_substring: str
    replacement: str
    expect: tuple[str, ...]


MUTATIONS: list[Mutation] = [
    Mutation(
        "stop_gen_bump_removed",
        "stop_locked bumps _generation so a late after callback cannot restart; "
        "test_stop_late_after_does_not_restart_or_interfere_with_new_claim",
        "music.py",
        "self._generation += 1  # the player stop below fires an `after` that must not restart",
        "pass",
        ("test_stop_late_after_does_not_restart_or_interfere_with_new_claim",),
    ),
    Mutation(
        "play_gen_bump_removed",
        "play bumps _generation so stale after callbacks are ignored; "
        "test_stale_after_callback_does_not_restart_current_player",
        "music.py",
        "        self._generation += 1\n        self.player.buffer.clear()",
        "        self.player.buffer.clear()",
        ("test_stale_after_callback_does_not_restart_current_player",),
    ),
    Mutation(
        "schedule_stale_gen_check_dropped",
        "_schedule_restart drops stale-generation callbacks before spawning a task; "
        "test_stale_after_callback_does_not_restart_current_player",
        "music.py",
        "if self._guild_id is None or generation != self._generation:",
        "if self._guild_id is None:",
        ("test_stale_after_callback_does_not_restart_current_player",),
    ),
    Mutation(
        "restart_stale_gen_check_dropped",
        "_restart aborts if generation changed while polling; "
        "test_generation_change_while_polling_aborts_stale_restart",
        "music.py",
        "if (\n"
        "                    self.player is None\n"
        "                    or self._guild_id != guild_id\n"
        "                    or generation != self._generation\n"
        "                ):",
        "if self.player is None or self._guild_id != guild_id:",
        ("test_generation_change_while_polling_aborts_stale_restart",),
    ),
    Mutation(
        "same_gen_dedup_dropped",
        "same generation reported twice restarts only once; "
        "test_same_generation_reported_twice_restarts_once",
        "music.py",
        "if task is not None and not task.done() and self._restart_generation == generation:",
        "if False:",
        ("test_same_generation_reported_twice_restarts_once",),
    ),
    Mutation(
        "restart_gen_in_dedup_dropped",
        "_schedule_restart dedup checks generation so a newer player's death is still restarted "
        "while an older generation's restart task is polling; "
        "test_new_generation_death_restarts_while_old_generation_restart_is_polling",
        "music.py",
        "if task is not None and not task.done() and self._restart_generation == generation:",
        "if task is not None and not task.done():",
        ("test_new_generation_death_restarts_while_old_generation_restart_is_polling",),
    ),
    Mutation(
        "call_soon_threadsafe_direct",
        "_on_player_end marshals from worker thread to the captured event loop; "
        "test_after_callback_from_worker_thread_restarts_player",
        "music.py",
        "loop.call_soon_threadsafe(self._schedule_restart, generation)",
        "self._schedule_restart(generation)",
        ("test_after_callback_from_worker_thread_restarts_player",),
    ),
    Mutation(
        "player_end_error_log_removed",
        "_on_player_end logs non-None AudioPlayer errors; "
        "test_player_death_with_error_logs_error_and_restarts",
        "music.py",
        'logger.error("Music playback stopped with error: %s", error)',
        "pass",
        ("test_player_death_with_error_logs_error_and_restarts",),
    ),
    Mutation(
        "restart_task_cancel_removed",
        "stop_locked cancels a pending restart task; test_stop_cancels_pending_restart",
        "music.py",
        "        if task is not None and not task.done() and task is not asyncio.current_task():\n"
        "            task.cancel()",
        "        if task is not None and not task.done() and task is not asyncio.current_task():\n"
        "            pass",
        ("test_stop_cancels_pending_restart",),
    ),
    Mutation(
        "restart_self_cancel_guard_removed",
        "stop_locked does not cancel itself when called from _restart; "
        "test_voice_down_past_restart_window_stops_and_force_disconnects",
        "music.py",
        "if task is not None and not task.done() and task is not asyncio.current_task():",
        "if task is not None and not task.done():",
        ("test_voice_down_past_restart_window_stops_and_force_disconnects",),
    ),
    Mutation(
        "restart_poll_busy_spin",
        "_restart sleeps for RESTART_POLL_SECONDS between polls instead of busy-spinning; "
        "test_restart_poll_interval_bounds_is_connected_checks",
        "music.py",
        "await asyncio.sleep(self.RESTART_POLL_SECONDS)",
        "await asyncio.sleep(0)",
        ("test_restart_poll_interval_bounds_is_connected_checks",),
    ),
    Mutation(
        "restart_lock_removed",
        "_restart holds self.lock to serialize with /music join and leave; "
        "test_restart_and_join_racing_serialize_to_single_mixer_attach",
        "music.py",
        "            await asyncio.sleep(self.RESTART_POLL_SECONDS)\n"
        "            async with self.lock:",
        "            await asyncio.sleep(self.RESTART_POLL_SECONDS)\n"
        "            async with asyncio.Lock():",
        ("test_restart_and_join_racing_serialize_to_single_mixer_attach",),
    ),
    Mutation(
        "restart_leave_voice_false_dropped",
        "_restart passes leave_voice=False so a replaced idle voice client is not disconnected; "
        "test_restart_does_not_disconnect_idle_replacement_voice_client",
        "music.py",
        "await self.stop_locked(guild, leave_voice=False)",
        "await self.stop_locked(guild)",
        ("test_restart_does_not_disconnect_idle_replacement_voice_client",),
    ),
    Mutation(
        "restart_hijack_check_weakened",
        "_restart refuses to hijack a voice client whose source is not the mixer; "
        "test_restart_does_not_hijack_walkon_voice_client",
        "music.py",
        "if vc is None or vc.source is not self.player.mixer:",
        "if vc is None:",
        ("test_restart_does_not_hijack_walkon_voice_client",),
    ),
    Mutation(
        "restart_window_deadline_removed",
        "voice down past RESTART_WINDOW_SECONDS stops music; "
        "test_voice_down_past_restart_window_stops_and_force_disconnects",
        "music.py",
        "deadline = loop.time() + self.RESTART_WINDOW_SECONDS",
        "deadline = float('inf')",
        ("test_voice_down_past_restart_window_stops_and_force_disconnects",),
    ),
    Mutation(
        "quick_restart_cap_off_by_one",
        "three quick restarts succeed and the fourth stops music (> not >=); "
        "test_quick_failure_cap_stops_music",
        "music.py",
        "if self._quick_restarts > self.MAX_QUICK_RESTARTS:",
        "if self._quick_restarts >= self.MAX_QUICK_RESTARTS:",
        ("test_quick_failure_cap_stops_music",),
    ),
    Mutation(
        "quick_restart_cap_removed",
        "exceeding MAX_QUICK_RESTARTS stops music; test_quick_failure_cap_stops_music",
        "music.py",
        "if self._quick_restarts > self.MAX_QUICK_RESTARTS:",
        "if False:",
        ("test_quick_failure_cap_stops_music",),
    ),
    Mutation(
        "healthy_period_reset_broken",
        "quick-restart counter resets after RESTART_HEALTHY_SECONDS; "
        "test_quick_restart_counter_resets_after_healthy_period",
        "music.py",
        "quick = loop.time() - self._last_restart < self.RESTART_HEALTHY_SECONDS",
        "quick = True",
        ("test_quick_restart_counter_resets_after_healthy_period",),
    ),
    Mutation(
        "replay_client_exception_unhandled",
        "ClientException during replay stops music cleanly; "
        "test_replay_client_exception_stops_music",
        "music.py",
        'except discord.ClientException as e:\n'
        '                    logger.error("Music restart failed (%s); stopping music", e)',
        'except LookupError as e:\n'
        '                    logger.error("Music restart failed (%s); stopping music", e)',
        ("test_replay_client_exception_stops_music",),
    ),
    Mutation(
        "play_buffer_clear_removed",
        "play clears stale PCM before starting AudioPlayer; "
        "test_restart_clears_stale_pcm_buffer",
        "music.py",
        "self.player.buffer.clear()  # audio queued while nothing played is stale",
        "pass",
        ("test_restart_clears_stale_pcm_buffer",),
    ),
    Mutation(
        "stop_budget_reset_removed",
        "stop_locked resets quick-restart budget per session; "
        "test_quick_restart_budget_resets_per_session",
        "music.py",
        'self._quick_restarts, self._last_restart = 0, float("-inf")'
        "  # the budget is per session",
        "pass",
        ("test_quick_restart_budget_resets_per_session",),
    ),
    Mutation(
        "stop_disconnect_force_false",
        "stop_locked disconnects with force=True; "
        "test_stop_force_disconnects_voice_client",
        "music.py",
        "await vc.disconnect(force=True)",
        "await vc.disconnect(force=False)",
        ("test_stop_force_disconnects_voice_client",),
    ),
    Mutation(
        "stop_release_overlay_removed",
        "stop_locked releases any pending mixer overlay; test_stop_releases_pending_overlay",
        "music.py",
        "self.player.mixer.release_overlay()",
        "pass",
        ("test_stop_releases_pending_overlay",),
    ),
    Mutation(
        "stop_walkon_guard_removed",
        "stop_locked does not disconnect a playing walk-on; "
        "test_stop_does_not_disconnect_playing_walkon",
        "music.py",
        "if vc is not None and leave_voice and not walk_on_playing:",
        "if vc is not None and leave_voice:",
        ("test_stop_does_not_disconnect_playing_walkon",),
    ),
    Mutation(
        "stop_player_stop_removed",
        "stop_locked stops the MA Sendspin player; test_stop_stops_music_player",
        "music.py",
        "await self.player.stop()",
        "pass",
        ("test_stop_stops_music_player",),
    ),
    Mutation(
        "idle_disconnect_claim_check_removed",
        "idle_disconnect keeps voice while music is claimed; "
        "test_idle_disconnect_keeps_voice_while_music_is_claimed",
        "hypebot3000.py",
        "if vc and vc.is_connected() and not vc.is_playing() and queue.empty() and not music_on:",
        "if vc and vc.is_connected() and not vc.is_playing() and queue.empty():",
        ("test_idle_disconnect_keeps_voice_while_music_is_claimed",),
    ),
    Mutation(
        "idle_not_playing_dropped",
        "idle_disconnect keeps voice while a walk-on is playing; "
        "test_idle_disconnect_keeps_voice_while_walkon_is_playing",
        "hypebot3000.py",
        "if vc and vc.is_connected() and not vc.is_playing() and queue.empty() and not music_on:",
        "if vc and vc.is_connected() and queue.empty() and not music_on:",
        ("test_idle_disconnect_keeps_voice_while_walkon_is_playing",),
    ),
    Mutation(
        "flush_batch_claim_check_removed",
        "flush_batch keeps voice while music is claimed; "
        "test_flush_batch_keeps_voice_while_music_is_claimed",
        "hypebot3000.py",
        "and not vc.is_playing() and not music_on",
        "and not vc.is_playing()",
        ("test_flush_batch_keeps_voice_while_music_is_claimed",),
    ),
    Mutation(
        "flush_not_playing_dropped",
        "flush_batch keeps voice while a walk-on is playing; "
        "test_flush_batch_keeps_voice_while_walkon_is_playing",
        "hypebot3000.py",
        "and not vc.is_playing() and not music_on",
        "and not music_on",
        ("test_flush_batch_keeps_voice_while_walkon_is_playing",),
    ),
    Mutation(
        "mixer_for_connected_check_removed",
        "mixer_for returns None when voice is disconnected; "
        "test_mixer_for_returns_none_when_voice_is_down",
        "music.py",
        "if vc is None or not vc.is_connected() or vc.source is not self.player.mixer:",
        "if vc is None or vc.source is not self.player.mixer:",
        ("test_mixer_for_returns_none_when_voice_is_down",),
    ),
    Mutation(
        "play_queued_audio_skip_channel_removed",
        "play_queued_audio skips walk-ons in another channel while music plays; "
        "test_play_queued_audio_skips_walkon_in_another_channel_while_music_plays",
        "hypebot3000.py",
        "if mixer is not None and vc.channel != voice_channel:",
        "if False:",
        ("test_play_queued_audio_skips_walkon_in_another_channel_while_music_plays",),
    ),
    Mutation(
        "play_queued_audio_overlay_bypassed",
        "play_queued_audio mixes same-channel walk-ons via mixer.play_overlay; "
        "test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay",
        "hypebot3000.py",
        "        if mixer is not None:\n"
        "            # PCM (not Opus) so the mixer can sum it with the ducked music.",
        "        if False:\n"
        "            # PCM (not Opus) so the mixer can sum it with the ducked music.",
        ("test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay",),
    ),
    Mutation(
        "walkon_done_set_not_threadsafe",
        "after_playback wakes the event loop threadsafely from the player thread; "
        "test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay",
        "hypebot3000.py",
        "bot.loop.call_soon_threadsafe(done.set)",
        "done.set()",
        ("test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay",),
    ),
    Mutation(
        "on_guild_remove_stop_music_removed",
        "on_guild_remove stops music for the owning guild; "
        "test_on_guild_remove_stops_music_for_owning_guild",
        "hypebot3000.py",
        "await music.stop(guild)  # no-op unless this guild owns the music",
        "pass",
        ("test_on_guild_remove_stops_music_for_owning_guild",),
    ),
    Mutation(
        "join_other_guild_refusal_removed",
        "/music join refuses when another guild owns music; "
        "test_join_refused_when_another_guild_owns_music",
        "hypebot3000.py",
        "if music.guild_id is not None and music.guild_id != guild.id:",
        "if False:",
        ("test_join_refused_when_another_guild_owns_music",),
    ),
    Mutation(
        "join_walkon_refusal_removed",
        "/music join refuses while a walk-on is playing; "
        "test_join_refused_while_walkon_is_playing",
        "hypebot3000.py",
        "if vc is not None and vc.is_playing() and vc.source is not player.mixer:",
        "if False:",
        ("test_join_refused_while_walkon_is_playing",),
    ),
    Mutation(
        "join_channel_verify_removed",
        "/music join verifies connected and channel after connect/move; "
        "test_join_timed_out_move_rolls_back_and_does_not_start_player, "
        "test_failed_join_keeps_existing_music_session",
        "hypebot3000.py",
        "if not vc.is_connected() or vc.channel != channel:",
        "if False:",
        (
            "test_join_timed_out_move_rolls_back_and_does_not_start_player",
            "test_join_unconnected_vc_rolls_back_and_does_not_start_player",
            "test_failed_join_keeps_existing_music_session",
        ),
    ),
    Mutation(
        "join_claim_after_preconnect",
        "/music join claims guild before awaiting pending pre-connect; "
        "test_join_sets_claim_before_awaiting_pending_preconnect",
        "hypebot3000.py",
        "        was_on = music.claim(guild)\n"
        "        try:\n"
        "            # A walk-on pre-connect may be mid-handshake; connecting again would raise.\n"
        "            pending = _voice_connect_tasks.pop(guild.id, None)\n"
        "            if pending is not None:\n"
        "                with contextlib.suppress(Exception, asyncio.CancelledError):\n"
        "                    await pending",
        "        was_on = music.guild_id == guild.id\n"
        "        try:\n"
        "            # A walk-on pre-connect may be mid-handshake; connecting again would raise.\n"
        "            pending = _voice_connect_tasks.pop(guild.id, None)\n"
        "            if pending is not None:\n"
        "                with contextlib.suppress(Exception, asyncio.CancelledError):\n"
        "                    await pending\n"
        "            music.claim(guild)",
        ("test_join_sets_claim_before_awaiting_pending_preconnect",),
    ),
    Mutation(
        "join_preconnect_suppress_narrowed",
        "/music join suppresses pre-connect failures and cancellations; "
        "test_join_succeeds_when_pending_preconnect_fails_or_is_cancelled",
        "hypebot3000.py",
        "with contextlib.suppress(Exception, asyncio.CancelledError):",
        "with contextlib.suppress(LookupError):",
        ("test_join_succeeds_when_pending_preconnect_fails_or_is_cancelled",),
    ),
    Mutation(
        "join_except_narrowed",
        "/music join rolls back and replies on non-ClientException errors; "
        "test_join_connect_timeout_rolls_back_new_claim, "
        "test_join_player_start_error_rolls_back_new_claim, "
        "test_join_player_start_error_keeps_existing_session",
        "hypebot3000.py",
        '        except Exception as e:\n'
        '            logger.warning("/music join failed in %s: %s", guild.name, e)',
        '        except discord.ClientException as e:\n'
        '            logger.warning("/music join failed in %s: %s", guild.name, e)',
        (
            "test_join_connect_timeout_rolls_back_new_claim",
            "test_join_player_start_error_rolls_back_new_claim",
            "test_join_player_start_error_keeps_existing_session",
        ),
    ),
    Mutation(
        "join_start_error_suppressed",
        "/music join propagates player.start() failures to rollback/error reply; "
        "test_join_player_start_error_rolls_back_new_claim, "
        "test_join_player_start_error_keeps_existing_session",
        "hypebot3000.py",
        "            await player.start()",
        "            with contextlib.suppress(Exception):\n                await player.start()",
        (
            "test_join_player_start_error_rolls_back_new_claim",
            "test_join_player_start_error_keeps_existing_session",
        ),
    ),
    Mutation(
        "join_rollback_always",
        "failed /music join preserves an existing music session; "
        "test_failed_join_keeps_existing_music_session, "
        "test_join_player_start_error_keeps_existing_session",
        "hypebot3000.py",
        "            if not was_on:\n                await music.stop_locked(guild)",
        "            if True:\n                await music.stop_locked(guild)",
        (
            "test_failed_join_keeps_existing_music_session",
            "test_join_player_start_error_keeps_existing_session",
        ),
    ),
    Mutation(
        "join_reattach_guard_removed",
        "/music join does not re-attach mixer when already attached; "
        "test_rejoin_same_channel_keeps_existing_mixer_attached, "
        "test_join_in_different_channel_moves_without_reattaching_mixer",
        "hypebot3000.py",
        "            if vc.source is not player.mixer:\n                music.play(vc)",
        "            if True:\n                music.play(vc)",
        (
            "test_rejoin_same_channel_keeps_existing_mixer_attached",
            "test_join_in_different_channel_moves_without_reattaching_mixer",
        ),
    ),
    Mutation(
        "join_player_start_removed",
        "/music join awaits player.start(); "
        "test_join_connects_attaches_mixer_starts_player_and_replies",
        "hypebot3000.py",
        "await player.start()",
        "pass",
        ("test_join_connects_attaches_mixer_starts_player_and_replies",),
    ),
    Mutation(
        "leave_ownership_check_removed",
        "stop checks guild ownership under self.lock; "
        "test_leave_when_not_playing_replies_not_playing, "
        "test_delayed_leave_does_not_stop_another_guilds_music",
        "music.py",
        "            if self._guild_id != guild.id:\n                return False",
        "            if False:\n                return False",
        (
            "test_leave_when_not_playing_replies_not_playing",
            "test_delayed_leave_does_not_stop_another_guilds_music",
        ),
    ),
    Mutation(
        "stop_music_lock_bypassed",
        "stop serializes with /music join via self.lock; "
        "test_join_and_leave_racing_serialize_to_music_off, "
        "test_leave_and_join_racing_serialize_to_music_on",
        "music.py",
        "        async with self.lock:\n"
        "            if self._guild_id != guild.id:\n"
        "                return False\n"
        "            await self.stop_locked(guild)\n"
        "            return True",
        "        if self._guild_id != guild.id:\n"
        "            return False\n"
        "        await self.stop_locked(guild)\n"
        "        return True",
        (
            "test_join_and_leave_racing_serialize_to_music_off",
            "test_leave_and_join_racing_serialize_to_music_on",
        ),
    ),
    Mutation(
        "mixer_cleanup_releases_overlay",
        "MusicMixer.cleanup is a no-op so old players do not end active overlays; "
        "test_cleanup_leaves_playing_overlay_alone, "
        "test_restart_while_overlay_plays_keeps_overlay_alive",
        "music.py",
        "        # one exiting after a newer player took over, "
        "so it must not end the current walk-on.\n"
        "        pass",
        "        # one exiting after a newer player took over, "
        "so it must not end the current walk-on.\n"
        "        self.release_overlay()",
        (
            "test_cleanup_leaves_playing_overlay_alone",
            "test_restart_while_overlay_plays_keeps_overlay_alive",
        ),
    ),
    Mutation(
        "mixer_double_overlay_guard_removed",
        "play_overlay rejects a second concurrent overlay with RuntimeError; "
        "test_play_overlay_raises_while_another_overlay_is_playing",
        "music.py",
        '            if self._overlay is not None:\n'
        '                raise RuntimeError("a walk-on overlay is already playing")',
        '            if False:\n'
        '                raise RuntimeError("a walk-on overlay is already playing")',
        ("test_play_overlay_raises_while_another_overlay_is_playing",),
    ),
    Mutation(
        "mixer_overlay_read_exception_unhandled",
        "MusicMixer.read catches overlay read errors, finishes the overlay, and keeps playing; "
        "test_overlay_read_exception_ends_overlay_and_keeps_music_playing",
        "music.py",
        '            try:\n'
        '                over = overlay.read()\n'
        '            except Exception:\n'
        '                logger.exception("Walk-on overlay read failed")\n'
        '                over = b""',
        "            over = overlay.read()",
        ("test_overlay_read_exception_ends_overlay_and_keeps_music_playing",),
    ),
    Mutation(
        "mixer_finish_overlay_identity_removed",
        "_finish_overlay(expected) ignores stale overlays; "
        "test_stale_overlay_eof_does_not_end_newer_overlay",
        "music.py",
        "if expected is not None and self._overlay is not expected:",
        "if False:",
        ("test_stale_overlay_eof_does_not_end_newer_overlay",),
    ),
    Mutation(
        "mixer_duck_gain_not_applied",
        "MusicMixer.read ducks music by _duck_gain during overlays; "
        "test_music_ducks_while_overlay_plays",
        "music.py",
        "target = self._music_gain * (self._duck_gain if overlay is not None else 1.0)",
        "target = self._music_gain",
        ("test_music_ducks_while_overlay_plays",),
    ),
    Mutation(
        "mixer_gain_ramp_clamp_removed",
        "MusicMixer.read clamps per-frame gain changes to GAIN_STEP_PER_FRAME; "
        "test_music_gain_ramps_gradually_by_gain_step_per_frame",
        "music.py",
        "delta = max(-GAIN_STEP_PER_FRAME, min(GAIN_STEP_PER_FRAME, target - self._current_gain))",
        "delta = target - self._current_gain",
        ("test_music_gain_ramps_gradually_by_gain_step_per_frame",),
    ),
    Mutation(
        "restart_vc_stop_removed",
        "_restart calls vc.stop() to drop an aborted AudioPlayer that still reports "
        "is_playing(); test_player_death_restarts_once_voice_is_connected",
        "music.py",
        "vc.stop()  # drops the dead AudioPlayer, which still reports is_playing()",
        "pass",
        ("test_player_death_restarts_once_voice_is_connected",),
    ),
    Mutation(
        "mixer_for_ownership_check_removed",
        "mixer_for requires guild ownership even if another guild's vc plays the mixer; "
        "test_mixer_for_returns_none_for_non_owning_guild",
        "music.py",
        "if self.player is None or self._guild_id != guild.id:",
        "if self.player is None:",
        ("test_mixer_for_returns_none_for_non_owning_guild",),
    ),
    Mutation(
        "join_disabled_check_removed",
        "/music join refuses without connecting when music.enabled is False; "
        "test_join_when_music_disabled_replies_ephemerally",
        "hypebot3000.py",
        '    if not music.enabled:\n'
        '        await interaction.response.send_message(\n'
        '            "Music is disabled (MUSIC_SENDSPIN_URL is not set).", ephemeral=True,\n'
        '        )\n'
        '        return',
        '    if False:\n'
        '        await interaction.response.send_message(\n'
        '            "Music is disabled (MUSIC_SENDSPIN_URL is not set).", ephemeral=True,\n'
        '        )\n'
        '        return',
        ("test_join_when_music_disabled_replies_ephemerally",),
    ),
]


def _parse_failed_tests(output: str) -> set[str]:
    """Extract failed test names (both full and unparametrized) from pytest `-rf` output."""
    marker = "short test summary info"
    summary = output.split(marker, 1)[1] if marker in output else output
    failed: set[str] = set()
    for line in summary.splitlines():
        if not line.startswith("FAILED "):
            continue
        node_id = line[len("FAILED ") :].split(" - ", 1)[0].strip()
        if not node_id:
            continue
        test_name = node_id.rsplit("::", 1)[-1]
        failed.add(test_name)
        failed.add(test_name.split("[", 1)[0])
    return failed


def _run_pytest(copy_root: Path) -> tuple[int | None, float, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    cmd = [sys.executable, "-m", "pytest", "-q", "-rf", "--tb=no", "-p", "no:cacheprovider"]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=copy_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=PER_RUN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None, time.monotonic() - started, ""
    return proc.returncode, time.monotonic() - started, proc.stdout + proc.stderr


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run music-lifecycle mutation tests.")
    parser.add_argument("--only", metavar="NAME", help="Run only the named mutation.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.only is not None:
        selected = [m for m in MUTATIONS if m.name == args.only]
        if not selected:
            print(f"unknown mutation: {args.only}", file=sys.stderr)
            return 2
    else:
        selected = list(MUTATIONS)

    total_start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="hypebot-mutate-") as tmpdir:
        copy_root = Path(tmpdir) / "repo"
        shutil.copytree(
            REPO_ROOT,
            copy_root,
            ignore=_ignore_repo_root_entries,
        )

        base_rc, base_sec, base_out = _run_pytest(copy_root)
        if base_rc != 0:
            print(f"baseline failed (exit {base_rc}, {base_sec:.2f}s):", file=sys.stderr)
            print(base_out, file=sys.stderr)
            return 1
        print(f"Baseline passed in {base_sec:.2f}s ({len(selected)} mutations to run)\n")

        rows: list[tuple[str, str, float]] = []
        for mutation in selected:
            target = copy_root / mutation.file
            original = target.read_text(encoding="utf-8")
            count = original.count(mutation.exact_substring)
            if count != 1:
                print(
                    f"stale pattern: {mutation.name} (matched {count}x in {mutation.file})",
                    file=sys.stderr,
                )
                rows.append((mutation.name, "STALE", 0.0))
                continue

            mutated = original.replace(mutation.exact_substring, mutation.replacement, 1)
            target.write_text(mutated, encoding="utf-8")
            try:
                rc, elapsed, out = _run_pytest(copy_root)
            finally:
                target.write_text(original, encoding="utf-8")

            if rc is None:
                result = "timeout"
            elif rc == 0:
                result = "SURVIVED"
            elif rc == 1:
                failed = _parse_failed_tests(out)
                if failed & set(mutation.expect):
                    result = "killed"
                else:
                    result = "wrong-kill"
                    print(
                        f"wrong-kill on {mutation.name}: expected any of {mutation.expect}, "
                        f"got {sorted(failed)}",
                        file=sys.stderr,
                    )
            else:
                result = "error"
                print(
                    f"pytest error on {mutation.name} (exit {rc}):\n{out}",
                    file=sys.stderr,
                )
            rows.append((mutation.name, result, elapsed))

    name_width = max(len("mutation"), *(len(name) for name, _, _ in rows))
    print(f"{'mutation':<{name_width}}  {'result':<10}  seconds")
    print(f"{'-' * name_width}  {'-' * 10}  -------")
    for name, result, elapsed in rows:
        print(f"{name:<{name_width}}  {result:<10}  {elapsed:6.2f}s")

    killed = sum(1 for _, r, _ in rows if r == "killed")
    survived = sum(1 for _, r, _ in rows if r == "SURVIVED")
    wrong_kill = sum(1 for _, r, _ in rows if r == "wrong-kill")
    errors = sum(1 for _, r, _ in rows if r == "error")
    timeouts = sum(1 for _, r, _ in rows if r == "timeout")
    stale = sum(1 for _, r, _ in rows if r == "STALE")
    total_sec = time.monotonic() - total_start
    print(
        f"\nSummary: {len(rows)} total, {killed} killed, {survived} survived, "
        f"{wrong_kill} wrong-kill, {errors} error, {timeouts} timeout, {stale} stale "
        f"in {total_sec:.2f}s"
    )
    return (
        0
        if survived == 0 and wrong_kill == 0 and errors == 0 and timeouts == 0 and stale == 0
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
