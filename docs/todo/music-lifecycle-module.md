---
status: complete
created: 2026-11-26
updated: 2026-11-27
impact: med
effort: med
risk: med
depends_on: []
related:
  - docs/music-acceptance.md
  - docs/todo/unpin-aiosendspin-11.md
---

# Music Lifecycle Module

Move the background-music lifecycle (claim, lock, generation, restart, stop) out of `hypebot3000.py` into a `MusicSession` class in `music.py`, behind a characterization test suite written first against today's code.

## Why

- **Why it matters**: about 200 lines of music lifecycle sit in a 2381-line bot file as module globals, and the repo has no test suite. The lifecycle had nine High bugs found in review (all fixed); without tests, the next change to it is unguarded.
- **Why now**: the fixes (`e232577`..`babed20`) are fresh and not yet deployed, so the behavior to preserve is fully known and documented in AGENTS.MD flow 11.

## Key decisions

- Tests first, against `babed20`, committed alone before the move, because a suite written after the move can only pin whatever the move produced.
- Every lifecycle invariant has a mutation in `tests/mutate.py` that must turn the suite red, because a green suite alone may be pinning nothing; the harness fails on a stale pattern so it can't silently pass.
- Tests register fake voice clients in discord.py's own registry (`bot._connection._add_voice_client`), because then the bot's `get_voice_client` and the session's lookup read the same list with nothing patched.
- `/music join` and `/music leave` bodies and `_voice_connect_tasks` stay in `hypebot3000.py`; the session owns lock, claim, generation, restart task and budget, because join must claim under the lock before awaiting the walk-on pre-connect the bot owns.
- Assertions use observables only (fake voice client calls, `followup.send` text, `start`/`stop` awaits, runbook log lines via `caplog`), because tests on internals would follow the code through the move and prove nothing.

## Context

Scope: the music state globals in `hypebot3000.py` and the functions `get_music_mixer`, `stop_music`, `_stop_music_locked`, `_play_music`, `_on_music_player_end`, `_schedule_music_restart`, `_restart_music` (now `MusicSession.mixer_for`, `stop`, `stop_locked`, `play`, `_on_player_end`, `_schedule_restart`, `_restart`); callers `idle_disconnect`, `flush_batch`, `play_queued_audio`, `on_guild_remove`, `on_ready`, `music_join`, `music_leave`. `_app_commands_synced` stays in the bot. Done means `uvx ruff check`, `uvx ty check`, `uv run pytest`, every mutation killed, and `docker compose build` all pass. Commit to `main` with conventional commits; no push. Deploy and docs/music-acceptance.md stay with the user.

| Phase | Scope | Status |
|-------|-------|--------|
| 1 | Test scaffolding | Done |
| 2 | Characterization tests on babed20 | Done |
| 3 | Mutation harness, commit tests | Done |
| 4 | Move into MusicSession | Done |
| 5 | Verify, docs, commit | Done |

## Plan

### Phase 1: Test scaffolding

- [x] 1.1 Add `pytest` to the dev group with `uv add --dev pytest`, so `uv.lock` updates (the Docker build runs `uv sync --frozen`)
- [x] 1.2 `[tool.pytest.ini_options] testpaths = ["tests"]`, `pythonpath = ["."]` (keeps the root CLI `test_audio.py` out of collection)
- [x] 1.3 `tests/conftest.py`: set `os.environ["MUSIC_SENDSPIN_URL"]` and `MUSIC_DATA_DIR` (a temp dir removed at session end) unconditionally, without importing `hypebot3000` at module top
- [x] 1.4 `FakeVoiceClient`: `guild`, `channel`, `source`, `is_connected()`, `is_playing()`; `play()` raises `discord.ClientException` when not connected or already playing (as `VoiceClient.play` does); `stop()` on a live player fires the saved `after(None)` late from another thread, as discord.py's player thread does on exit; `disconnect(force=)` records `force`, stops, and removes itself from the registry; `player_dies(ended=True)` (EOF or exception: `is_playing()` False, source kept) and `player_dies(ended=False)` (voice-down abort: still "playing") fire `after(None)`, optionally from a worker thread
- [x] 1.5 Per-test fixture: fresh event loop via `asyncio.run`, `bot.loop` set to it, `bot.get_guild` backed by one canonical fake guild per id, fakes registered with `bot._connection._add_voice_client`, the player's `start`/`stop` as `AsyncMock`, short restart window/poll (window ≥ 10× poll), all music state reset including a fresh lock; teardown cancels and awaits every task it owns and releases any overlay. The fixture asserts each attribute it patches exists on the object it patches
- [x] 1.6 Wait helper: poll a condition until true or 2 s; a negative assertion first waits on an explicit signal (fake `is_connected()` call count) that the restart loop polled at least twice
- [x] 1.7 Fakes are `MagicMock(spec=discord.X)`/`AsyncMock` or small classes behind `cast`; `music_join.callback` called through a `cast`, because ty rejects the union-typed callback

### Phase 2: Characterization tests on babed20

- [x] 2.1 Restart (tests/test_music_lifecycle.py): restart after death; stale callback ignored; same generation reported twice restarts once; callback from a worker thread restarts; voice down past the window stops and force-disconnects ("Voice not back within"); kick stops without disconnect ("Bot left the music voice channel"); a walk-on's new voice client isn't hijacked; quick-failure cap stops ("keeps failing"); counter resets after the healthy period; replay raising `ClientException` stops; guild gone stops ("a removed guild"); restart clears the stale PCM buffer
- [x] 2.2 Stop: leave cancels a pending restart; budget resets per session (stop then rejoin in one test); `force=True` disconnect; pending overlay released; a walk-on playing isn't disconnected; MA player stopped
- [x] 2.3 Mixer (tests/test_music.py): `cleanup()` leaves a playing overlay alone; `release_overlay()` ends it and runs `on_done`; a stale overlay EOF doesn't end a newer overlay; music ducks while an overlay plays
- [x] 2.4 Callers through `hypebot3000`: `idle_disconnect` and `flush_batch` (a batch whose members all left) keep voice while music is claimed and disconnect when not; `play_queued_audio` skips a walk-on in another channel ("Skipping walk-on in") and hands a same-channel walk-on to the mixer; `mixer_for` is None when voice is down; `on_guild_remove` stops only the owning guild's music
- [x] 2.5 Commands: join success (replies "Music on", mixer attached, `start` awaited); rejoin same channel and move to another channel without re-attaching; disabled music; caller not in voice; another guild owns music; walk-on playing refused; timed-out move → error, rollback, `start` not awaited; failed join keeps an existing session; claim set before a pending pre-connect is awaited; join and leave racing; leave success ("Music off", "Music stopped in"); leave when not playing; a delayed leave doesn't stop another guild's music
- [x] 2.6 `uv run pytest`, `uvx ruff check`, `uvx ty check` all green on babed20

### Phase 3: Mutation harness, commit tests

- [x] 3.1 `tests/mutate.py`: a list of `Mutation(name, why, file, exact_substring, replacement, expect)` applied one at a time to a temp copy of the tree (`.env` excluded); a mutation is killed only when pytest exits 1 and a test named in `expect` failed; exits non-zero on any survived, wrong-kill, error, timeout, or absent/ambiguous pattern
- [x] 3.2 One mutation per invariant in 2.1-2.5 (drop the generation bump, drop the restart-task cancel, drop `force=True`, drop `release_overlay`, drop `buffer.clear`, drop the claim checks in `idle_disconnect`/`flush_batch`, drop the channel check in join, invert the stale-generation check, ...); a survivor gets a test or is recorded as accepted in the Decision log
- [x] 3.3 Commit `test(music): characterize lifecycle before moving it` (tests, harness, pyproject, uv.lock)

### Phase 4: Move into MusicSession

- [x] 4.1 `MusicSession(client, player)` in `music.py`, always constructed (`player=None` means disabled): `enabled`, `guild_id`, `lock`, `mixer_for(guild)`, `claim(guild) -> was_on`, `play(vc)`, `stop(guild)` (takes the lock), `stop_locked(guild, leave_voice=)` (caller holds it); restart logic and constants move with it (now `MusicSession.RESTART_WINDOW_SECONDS`, `RESTART_POLL_SECONDS`, `RESTART_HEALTHY_SECONDS`, `MAX_QUICK_RESTARTS`); loop captured with `asyncio.get_running_loop()` in `play()`
- [x] 4.2 Rewire `hypebot3000.py` callers to the session; join keeps its order (lock → refuse → claim → await pre-connect → connect/move → verify → play → start → rollback on any exception)
- [x] 4.3 Change only the fixture; test bodies stay byte-identical

### Phase 5: Verify, docs, commit

- [x] 5.1 `git diff` of test bodies empty; review the fixture diff and every moved line
- [x] 5.2 Retarget the mutation patterns to the moved code; every mutation killed
- [x] 5.3 `grep` confirms `hypebot3000.py` no longer defines `music_guild_id`, `_music_lock`, `_music_generation`
- [x] 5.4 ruff, ty, pytest, `docker compose build`
- [x] 5.5 Sync docs: AGENTS.MD flows 7 and 11 symbol names, `uv run pytest` and `uv run python tests/mutate.py` in Commands, tests not in the image
- [x] 5.6 Commit `refactor(music): move lifecycle into MusicSession`; note moved log lines now log as `music`

## Decision log

| Decision | Because | See |
|---|---|---|
| The fake's `stop()` fires a live player's `after` late, from another thread | `AudioPlayer.run()` calls `_call_after()` in `finally` when its thread exits (discord/player.py); a fake that never fired it left the generation checks unguarded (4 of 37 mutations survived) | 1.4 |
| Fake `stop()`/`disconnect()` and the player mocks yield to the loop, and the fakes call `source.cleanup()` after `after` | A mock that never suspends let `stop_locked` finish in one step, so deleting the restart task's self-cancel guard left every test green; real `AudioPlayer.run` cleans up the source after `after` | 1.4 |
| The fake `channel.connect()` raises "Already connected" while the guild has a registered voice client | `abc.Connectable.connect` does; the overwrite let a race test pin a join outcome production can't produce | 1.4 |
| A mutation counts as killed only when a test it names fails | A kill by an unrelated failure proves nothing about the invariant | 3.1 |
| Each test gets a fresh `SendspinMusicPlayer` and mixer | Reusing the module player leaked ramp gain and volume between tests | 1.5 |
| Mixer unit tests build `MusicMixer` directly; the fixture-only rule covers lifecycle tests | The mixer has no lifecycle to hide, and it didn't move | 2.3 |
| `play()` captures the running loop instead of reading `bot.loop` later | Equivalent while the bot runs; only differs after `bot.close()`, which the container never calls | 4.1 |
| Plain `asyncio.run` per test, no pytest-asyncio | One less dependency; each test owns its loop | 1.5 |
| Fresh lock and state per test | A module-level `asyncio.Lock` contended in one loop raises "bound to a different event loop" in the next (Python 3.14, checked 2026-11-26) | 1.5 |
| Waits end on a condition or signal, never a fixed sleep | Fixed sleeps race on a loaded box and can't prove a negative | 1.6 |
| Session takes the client and looks up voice clients itself | Injected lookup callables risk patches that silently stop applying | 4.1 |
| `stop()` takes the lock; `stop_locked()` requires it held | The lock isn't reentrant; join and restart already hold it | 4.1 |
| `PcmBuffer`, volume-command and `SendspinMusicPlayer` unit tests left out | The move doesn't touch that code; the player is mocked at its start/stop boundary | 2.3 |

## Rejected ideas

| Idea | Why rejected |
|---|---|
| Move carefully without tests | The lifecycle races were only just fixed and aren't deployed; nothing would catch a regression |
| Move state as module globals in `music.py` | Same reset-between-tests burden as today, in a different file |
| Test bodies call internals (`_music_generation`, restart task) | Those follow the code through the move, so an unchanged test would prove nothing |
| A permanent test that the old globals are gone | A one-off grep at review gives the same signal |
