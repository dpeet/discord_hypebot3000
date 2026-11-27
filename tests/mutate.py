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


MUTATIONS: list[Mutation] = [
    Mutation(
        "stop_gen_bump_removed",
        "stop_locked bumps _generation so a late after callback cannot restart; "
        "test_stop_late_after_does_not_restart_or_interfere_with_new_claim",
        "music.py",
        "self._generation += 1  # the player stop below fires an `after` that must not restart",
        "pass",
    ),
    Mutation(
        "play_gen_bump_removed",
        "play bumps _generation so stale after callbacks are ignored; "
        "test_stale_after_callback_does_not_restart_current_player",
        "music.py",
        "        self._generation += 1\n        self.player.buffer.clear()",
        "        self.player.buffer.clear()",
    ),
    Mutation(
        "schedule_stale_gen_check_dropped",
        "_schedule_restart drops stale-generation callbacks before spawning a task; "
        "test_stale_after_callback_does_not_restart_current_player",
        "music.py",
        "if self._guild_id is None or generation != self._generation:",
        "if self._guild_id is None:",
    ),
    Mutation(
        "restart_stale_gen_check_dropped",
        "_restart aborts if generation changed while polling; "
        "test_generation_change_while_polling_aborts_stale_restart, "
        "test_restart_and_join_racing_serialize_to_single_mixer_attach",
        "music.py",
        "if (\n"
        "                    self.player is None\n"
        "                    or self._guild_id != guild_id\n"
        "                    or generation != self._generation\n"
        "                ):",
        "if self.player is None or self._guild_id != guild_id:",
    ),
    Mutation(
        "same_gen_dedup_dropped",
        "same generation reported twice restarts only once; "
        "test_same_generation_reported_twice_restarts_once",
        "music.py",
        "if task is not None and not task.done() and self._restart_generation == generation:",
        "if False:",
    ),
    Mutation(
        "call_soon_threadsafe_direct",
        "_on_player_end marshals from worker thread to the captured event loop; "
        "test_after_callback_from_worker_thread_restarts_player",
        "music.py",
        "loop.call_soon_threadsafe(self._schedule_restart, generation)",
        "self._schedule_restart(generation)",
    ),
    Mutation(
        "restart_task_cancel_removed",
        "stop_locked cancels a pending restart task; test_stop_cancels_pending_restart",
        "music.py",
        "        if task is not None and not task.done() and task is not asyncio.current_task():\n"
        "            task.cancel()",
        "        if task is not None and not task.done() and task is not asyncio.current_task():\n"
        "            pass",
    ),
    Mutation(
        "restart_self_cancel_guard_removed",
        "stop_locked does not cancel itself when called from _restart; "
        "test_voice_down_past_restart_window_stops_and_force_disconnects",
        "music.py",
        "if task is not None and not task.done() and task is not asyncio.current_task():",
        "if task is not None and not task.done():",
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
    ),
    Mutation(
        "restart_leave_voice_false_dropped",
        "_restart passes leave_voice=False so a replaced idle voice client is not disconnected; "
        "test_restart_does_not_disconnect_idle_replacement_voice_client",
        "music.py",
        "await self.stop_locked(guild, leave_voice=False)",
        "await self.stop_locked(guild)",
    ),
    Mutation(
        "restart_hijack_check_weakened",
        "_restart refuses to hijack a voice client whose source is not the mixer; "
        "test_restart_does_not_hijack_walkon_voice_client",
        "music.py",
        "if vc is None or vc.source is not self.player.mixer:",
        "if vc is None:",
    ),
    Mutation(
        "restart_window_deadline_removed",
        "voice down past RESTART_WINDOW_SECONDS stops music; "
        "test_voice_down_past_restart_window_stops_and_force_disconnects",
        "music.py",
        "deadline = loop.time() + self.RESTART_WINDOW_SECONDS",
        "deadline = float('inf')",
    ),
    Mutation(
        "quick_restart_cap_off_by_one",
        "three quick restarts succeed and the fourth stops music (> not >=); "
        "test_quick_failure_cap_stops_music",
        "music.py",
        "if self._quick_restarts > self.MAX_QUICK_RESTARTS:",
        "if self._quick_restarts >= self.MAX_QUICK_RESTARTS:",
    ),
    Mutation(
        "quick_restart_cap_removed",
        "exceeding MAX_QUICK_RESTARTS stops music; test_quick_failure_cap_stops_music",
        "music.py",
        "if self._quick_restarts > self.MAX_QUICK_RESTARTS:",
        "if False:",
    ),
    Mutation(
        "healthy_period_reset_broken",
        "quick-restart counter resets after RESTART_HEALTHY_SECONDS; "
        "test_quick_restart_counter_resets_after_healthy_period",
        "music.py",
        "quick = loop.time() - self._last_restart < self.RESTART_HEALTHY_SECONDS",
        "quick = True",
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
    ),
    Mutation(
        "play_buffer_clear_removed",
        "play clears stale PCM before starting AudioPlayer; "
        "test_restart_clears_stale_pcm_buffer",
        "music.py",
        "self.player.buffer.clear()  # audio queued while nothing played is stale",
        "pass",
    ),
    Mutation(
        "stop_budget_reset_removed",
        "stop_locked resets quick-restart budget per session; "
        "test_quick_restart_budget_resets_per_session",
        "music.py",
        'self._quick_restarts, self._last_restart = 0, float("-inf")'
        "  # the budget is per session",
        "pass",
    ),
    Mutation(
        "stop_disconnect_force_false",
        "stop_locked disconnects with force=True; "
        "test_stop_force_disconnects_voice_client",
        "music.py",
        "await vc.disconnect(force=True)",
        "await vc.disconnect(force=False)",
    ),
    Mutation(
        "stop_release_overlay_removed",
        "stop_locked releases any pending mixer overlay; test_stop_releases_pending_overlay",
        "music.py",
        "self.player.mixer.release_overlay()",
        "pass",
    ),
    Mutation(
        "stop_walkon_guard_removed",
        "stop_locked does not disconnect a playing walk-on; "
        "test_stop_does_not_disconnect_playing_walkon",
        "music.py",
        "if vc is not None and leave_voice and not walk_on_playing:",
        "if vc is not None and leave_voice:",
    ),
    Mutation(
        "stop_player_stop_removed",
        "stop_locked stops the MA Sendspin player; test_stop_stops_music_player",
        "music.py",
        "await self.player.stop()",
        "pass",
    ),
    Mutation(
        "idle_disconnect_claim_check_removed",
        "idle_disconnect keeps voice while music is claimed; "
        "test_idle_disconnect_keeps_voice_while_music_is_claimed",
        "hypebot3000.py",
        "if vc and vc.is_connected() and not vc.is_playing() and queue.empty() and not music_on:",
        "if vc and vc.is_connected() and not vc.is_playing() and queue.empty():",
    ),
    Mutation(
        "flush_batch_claim_check_removed",
        "flush_batch keeps voice while music is claimed; "
        "test_flush_batch_keeps_voice_while_music_is_claimed",
        "hypebot3000.py",
        "and not vc.is_playing() and not music_on",
        "and not vc.is_playing()",
    ),
    Mutation(
        "mixer_for_connected_check_removed",
        "mixer_for returns None when voice is disconnected; "
        "test_mixer_for_returns_none_when_voice_is_down",
        "music.py",
        "if vc is None or not vc.is_connected() or vc.source is not self.player.mixer:",
        "if vc is None or vc.source is not self.player.mixer:",
    ),
    Mutation(
        "play_queued_audio_skip_channel_removed",
        "play_queued_audio skips walk-ons in another channel while music plays; "
        "test_play_queued_audio_skips_walkon_in_another_channel_while_music_plays",
        "hypebot3000.py",
        "if mixer is not None and vc.channel != voice_channel:",
        "if False:",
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
    ),
    Mutation(
        "walkon_done_set_not_threadsafe",
        "after_playback wakes the event loop threadsafely from the player thread; "
        "test_play_queued_audio_hands_same_channel_walkon_to_mixer_overlay",
        "hypebot3000.py",
        "bot.loop.call_soon_threadsafe(done.set)",
        "done.set()",
    ),
    Mutation(
        "on_guild_remove_stop_music_removed",
        "on_guild_remove stops music for the owning guild; "
        "test_on_guild_remove_stops_music_for_owning_guild",
        "hypebot3000.py",
        "await music.stop(guild)  # no-op unless this guild owns the music",
        "pass",
    ),
    Mutation(
        "join_other_guild_refusal_removed",
        "/music join refuses when another guild owns music; "
        "test_join_refused_when_another_guild_owns_music",
        "hypebot3000.py",
        "if music.guild_id is not None and music.guild_id != guild.id:",
        "if False:",
    ),
    Mutation(
        "join_walkon_refusal_removed",
        "/music join refuses while a walk-on is playing; "
        "test_join_refused_while_walkon_is_playing",
        "hypebot3000.py",
        "if vc is not None and vc.is_playing() and vc.source is not player.mixer:",
        "if False:",
    ),
    Mutation(
        "join_channel_verify_removed",
        "/music join verifies connected and channel after connect/move; "
        "test_join_timed_out_move_rolls_back_and_does_not_start_player, "
        "test_failed_join_keeps_existing_music_session",
        "hypebot3000.py",
        "if not vc.is_connected() or vc.channel != channel:",
        "if False:",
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
    ),
    Mutation(
        "join_rollback_always",
        "failed /music join preserves an existing music session; "
        "test_failed_join_keeps_existing_music_session",
        "hypebot3000.py",
        "            if not was_on:\n                await music.stop_locked(guild)",
        "            if True:\n                await music.stop_locked(guild)",
    ),
    Mutation(
        "join_reattach_guard_removed",
        "/music join does not re-attach mixer when already attached; "
        "test_rejoin_same_channel_keeps_existing_mixer_attached, "
        "test_join_in_different_channel_moves_without_reattaching_mixer",
        "hypebot3000.py",
        "            if vc.source is not player.mixer:\n                music.play(vc)",
        "            if True:\n                music.play(vc)",
    ),
    Mutation(
        "join_player_start_removed",
        "/music join awaits player.start(); "
        "test_join_connects_attaches_mixer_starts_player_and_replies",
        "hypebot3000.py",
        "await player.start()",
        "pass",
    ),
    Mutation(
        "leave_ownership_check_removed",
        "stop checks guild ownership under self.lock; "
        "test_leave_when_not_playing_replies_not_playing, "
        "test_delayed_leave_does_not_stop_another_guilds_music",
        "music.py",
        "            if self._guild_id != guild.id:\n                return False",
        "            if False:\n                return False",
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
    ),
    Mutation(
        "mixer_finish_overlay_identity_removed",
        "_finish_overlay(expected) ignores stale overlays; "
        "test_stale_overlay_eof_does_not_end_newer_overlay",
        "music.py",
        "if expected is not None and self._overlay is not expected:",
        "if False:",
    ),
    Mutation(
        "mixer_duck_gain_not_applied",
        "MusicMixer.read ducks music by _duck_gain during overlays; "
        "test_music_ducks_while_overlay_plays",
        "music.py",
        "target = self._music_gain * (self._duck_gain if overlay is not None else 1.0)",
        "target = self._music_gain",
    ),
    Mutation(
        "restart_vc_stop_removed",
        "_restart calls vc.stop() to drop an aborted AudioPlayer that still reports "
        "is_playing(); test_player_death_restarts_once_voice_is_connected",
        "music.py",
        "vc.stop()  # drops the dead AudioPlayer, which still reports is_playing()",
        "pass",
    ),
    Mutation(
        "mixer_for_ownership_check_removed",
        "mixer_for requires guild ownership even if another guild's vc plays the mixer; "
        "test_mixer_for_returns_none_for_non_owning_guild",
        "music.py",
        "if self.player is None or self._guild_id != guild.id:",
        "if self.player is None:",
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
    ),
]


def _run_pytest(copy_root: Path) -> tuple[int | None, float, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"]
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
                result = "killed"
            else:
                result = "error"
                print(
                    f"pytest error on {mutation.name} (exit {rc}):\n{out}",
                    file=sys.stderr,
                )
            rows.append((mutation.name, result, elapsed))

    name_width = max(len("mutation"), *(len(name) for name, _, _ in rows))
    print(f"{'mutation':<{name_width}}  {'result':<8}  seconds")
    print(f"{'-' * name_width}  {'-' * 8}  -------")
    for name, result, elapsed in rows:
        print(f"{name:<{name_width}}  {result:<8}  {elapsed:6.2f}s")

    killed = sum(1 for _, r, _ in rows if r == "killed")
    survived = sum(1 for _, r, _ in rows if r == "SURVIVED")
    errors = sum(1 for _, r, _ in rows if r == "error")
    timeouts = sum(1 for _, r, _ in rows if r == "timeout")
    stale = sum(1 for _, r, _ in rows if r == "STALE")
    total_sec = time.monotonic() - total_start
    print(
        f"\nSummary: {len(rows)} total, {killed} killed, {survived} survived, "
        f"{errors} error, {timeouts} timeout, {stale} stale in {total_sec:.2f}s"
    )
    return 0 if survived == 0 and errors == 0 and timeouts == 0 and stale == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
