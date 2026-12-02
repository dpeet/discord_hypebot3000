# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Discord bot that announces voice channel joins with per-user walk-on audio. Python bot (`hypebot3000.py` + `music.py` + `test_audio.py` CLI) using discord.py. Also plays background music from Music Assistant into voice via `/music join`.

## Commands

```bash
# Development
uv sync                              # Install deps
uv run python hypebot3000.py         # Run locally (needs .env sourced)

# Linting
uvx ruff check                       # Fast linting
uvx ruff check --fix                 # Auto-fix
uvx ty check                         # Type checking

# Tests (not in the Docker image)
uv run pytest                        # Music lifecycle suite, plus espeak, test HTTP server and TTS cache script tests
uv run python tests/mutate.py        # Mutation check: each lifecycle invariant must fail a test

# Docker (production)
docker compose up -d --build         # Build and start
docker compose logs -f               # View logs
docker compose down                  # Stop
```

## Architecture

Bot (`hypebot3000.py`), Music Assistant player and music lifecycle (`music.py`), CLI test tool (`test_audio.py`), and pytest suite (`tests/`). Core flows:

1. **Voice Join Detection** (`on_voice_state_update` → `handle_voice_join`): Monitors voice state changes, sends embed to announcement channel, adds member to batch
2. **Batching** (`_batch_timer` → `flush_batch`): Waits `BATCH_WINDOW_SECONDS` to collect simultaneous joins. Multiple users → batched TTS or themed intro. Single user → `play_walkon_for_user`
3. **Audio Type Selection** (`select_audio_type`): Weighted random pick between "custom", "intro", and "tts" (env: `AUDIO_WEIGHT_CUSTOM/INTRO/TTS`; legacy `AUDIO_WEIGHT_NFL` honored as a fallback for the intro weight). Users without custom audio get proportional intro/tts split
4. **Walk-on Resolution** (`play_walkon_for_user`): Shared function used by both `flush_batch` and `!testaudio`. Three-way flow: custom audio → themed intro → plain TTS
5. **Themed Intro Mixing** (`mix_tts_with_theme`): Pre-mixes TTS greeting + themed background music via FFmpeg filter_complex into a temp WAV. Both streams independently loudnorm-normalized before mixing with `amix(normalize=0)`. End-aligned: TTS padded with 2s silence, delayed so it finishes when the background clip ends. Background tracks are grouped into **seasons** in `audio/themes.json` (`active` list + `seasons` map, each with per-file trim points); the intro pool is the union of tracks across active seasons. `load_theme_pool()`/`get_random_theme()` read it (falling back to legacy `audio/nfl_themes.json` when `themes.json` is absent)
5a. **TTS Generation** (`generate_tts_audio`): live TTS for cache misses — Kokoro (OpenAI-compatible API via `_generate_openai_tts()`) → espeak. espeak gets the text on stdin, never argv, because users choose the text and a leading `-` would be parsed as an option. Qwen3-TTS (sports-caster voice) is offline-only, through `generate_tts_cache.py`
6. **Audio Resolution** (`get_user_audio`): user mapping (random selection from list) → `get_file_trim()` for trim lookup; `None` when the user has no existing mapped file (unmapped users only ever get intro/TTS, per `select_audio_type`)
7. **Audio Playback** (`queue_audio` → `audio_queue_consumer` → `play_queued_audio`): Per-guild async queue, joins voice channel, plays via FFmpeg with loudnorm + alimiter, auto-disconnects after idle unless music is claimed (`music.guild_id`); while music plays, `music.mixer_for(guild)` returns the mixer walk-ons are mixed into
7a. **Volume Normalization**: All audio normalized to `-26 LUFS` via `_loudnorm_filter()` helper (`_LOUDNORM_TARGET` constant). Two-pass (measured) for static files pre-analyzed at startup via `_warmup_loudnorm_cache()`; single-pass (estimated) for realtime-generated TTS. Themed intro mixes have both streams independently normalized before `amix(normalize=0)`, plus a final loudnorm pass at playback for consistent integrated loudness
8. **Pronunciation Mapping** (`get_spoken_name`): Maps unpronounceable Discord usernames to speakable text for TTS
9. **HTTP Test Endpoint** (`handle_test_audio` on port 8765): Localhost-only endpoint for `test_audio.py` CLI
10. **Gateway Liveness Healthcheck** (`on_socket_raw_receive` → `_healthcheck_ping`): Dead-man's-switch to `HEALTHCHECK_URL`. `enable_debug_events=True` surfaces `on_socket_raw_receive`, which stamps `_last_gateway_recv` on every raw gateway message (heartbeat ACKs included, ~every 41s). A `tasks.loop` pings only when that marker is <120s old — so a gateway outage (e.g. the 2026-08-31 503 reconnect storm that silently dropped announcements) stops the pings and lets Healthchecks alert. Ungated pinging would mask the outage because the asyncio loop keeps running through a reconnect storm
11. **Background Music** (`/music join` → `MusicSession` + `SendspinMusicPlayer` in `music.py`): The bot connects to Music Assistant's Sendspin server as a PLAYER advertising only 48 kHz stereo s16le PCM (Discord's native format), so MA resamples and the bot just re-frames MA's 25 ms chunks into 20 ms frames via `PcmBuffer`. `MusicMixer` is an endless `discord.AudioSource` (silence when MA is idle) that applies MA's volume (`(v/100)^1.5`) and mixes walk-ons over ducked music: while it is the voice client's source, `play_queued_audio` hands walk-ons to `mixer.play_overlay()` as `FFmpegPCMAudio` instead of `vc.play()`. Server timestamps are ignored (one player needs no sync); `stream/clear`/`stream/end` flush the buffer so skip is immediate. discord.py's `AudioPlayer` ends for good on a voice outage longer than the voice timeout or a send error, while `vc.source` still reports the mixer, so its `after` hook (`MusicSession._on_player_end`) re-attaches the mixer once voice is back (`_restart`, up to `RESTART_WINDOW_SECONDS`, then `stop_locked`). Music stops at the next restart poll (`RESTART_POLL_SECONDS`) if the voice client is gone (a real kick: discord.py keeps it through its own reconnects) or replaced by a walk-on connection. `MusicSession` is the one owner of the claim, lock, player generation and restart budget, so music plays in at most one guild: the generation tags each player's `after` so a stale callback can't restart a healthy player (stopping a live player fires its `after` later from the player thread), and `music.lock` serializes join, leave and restart. The `/music join`/`leave` bodies stay in `hypebot3000.py` because join must claim under the lock before awaiting the walk-on pre-connect (`_voice_connect_tasks`) the bot owns. `MusicMixer.cleanup()` is deliberately a no-op because every AudioPlayer that ever held the mixer calls it on exit; `stop_locked` ends a pending walk-on with `release_overlay()`. Do not stop music on the bot's own `voice_state_update` with `channel=None`: discord.py emits that during its own voice reconnects. Lifecycle log lines come from the `music` logger. Identity + pairing persist in `MUSIC_DATA_DIR`; first start logs a pairing token to paste in MA's player setup. Slash commands sync per guild in `on_ready` (`sync_app_commands`)

The bot runs on `Intents.default()` + `message_content` + `voice_states` — **no privileged `members` intent**, so `guild.members` / the member cache is largely empty. To resolve a user by name (e.g. a plain-text `@name` in `!testaudio`), use `resolve_user_id_by_name()` (reads `pronunciations.json` displayNames) then `guild.fetch_member(id)` (API, cache-independent) — NOT `guild.get_member_named()` / a `guild.members` scan, which silently miss uncached users. `ctx.message.mentions` still resolves real `<@id>` mentions from the message payload without the intent.

Key state: `announced_users: dict[int, set[int]]` tracks announced users per guild to prevent spam (cleared on leave).

## Configuration

All via environment variables (see `.env.example`):
- `DISCORD_TOKEN`, `ANNOUNCEMENT_CHANNEL_ID` (required)
- `AUDIO_WEIGHT_CUSTOM`, `AUDIO_WEIGHT_INTRO`, `AUDIO_WEIGHT_TTS` for weighted random audio type selection (defaults: 0.50, 0.30, 0.20); legacy `AUDIO_WEIGHT_NFL` still honored as a fallback for the intro weight
- `BATCH_WINDOW_SECONDS` (default 0.75) — how long to wait for simultaneous joins before announcing (0.1-10.0)
- `MUSIC_SENDSPIN_URL` (optional; unset disables `/music`), `MUSIC_PLAYER_NAME` (default `Discord`), `MUSIC_DATA_DIR` (default `/data/sendspin`, a persisted volume), `MUSIC_DEFAULT_VOLUME` (0-100, default 30), `MUSIC_DUCK_GAIN` (default 0.25)
- `HEALTHCHECK_URL` (optional) — Healthchecks.io ping URL for the gateway dead-man's-switch; unset disables it
- `QWEN_TTS_URL`, `QWEN_TTS_VOICE`, `QWEN_TTS_MODEL` — only logged at startup as the cache's source; `generate_tts_cache.py` takes `--url`/`--model`/`--voice`
- `TTS_API_URL`, `TTS_API_VOICE`, `TTS_API_MODEL` for live TTS (Kokoro)
- Greeting audio: cached Qwen3-TTS clip → live Kokoro → espeak

Audio files and JSON maps live in `audio/`, which is gitignored and kept in a separate private checkout; example schemas live in `examples/audio/`:
- Audio mappings in `audio/audio_mapping.json` (example: `examples/audio/audio_mapping.json`; user ID → list of filenames in `audio/content/walkon/`)
- File metadata in `audio/file_metadata.json` (example: `examples/audio/file_metadata.json`; audio-dir-relative path → `{trim}` etc.)
- Themed intro seasons in `audio/themes.json` (example: `examples/audio/themes.json`; `active` list + `seasons` map; tracks under `audio/content/<season>/` with trim points). Replaces the flat `audio/nfl_themes.json`, which is still read as a fallback if `themes.json` is absent
- Pronunciation mappings in `audio/pronunciations.json` (example: `examples/audio/pronunciations.json`; user ID → `{displayName, pronunciation}`)

## TTS Pre-Generation Cache

Qwen3-TTS (~30s/clip on CPU) is pre-generated offline. All user x template combos stored as MP3 in `audio/cache/tts_cache/{user_id}/{index:02d}.mp3`.

**Generator:** `generate_tts_cache.py` — standalone sync script, imports templates/pronunciations from `hypebot3000.py`
```bash
uv run python generate_tts_cache.py --dry-run                    # Preview what would be generated
uv run python generate_tts_cache.py                              # Generate with Qwen3-TTS (default)
uv run python generate_tts_cache.py --url http://localhost:8880 --model kokoro --voice af_bella  # Fast test with Kokoro
# A different model/voice, or changed templates/pronunciations, makes existing clips stale; the script then stops unless --regenerate, which overwrites the whole cache
```

**Bot behavior:** `get_cached_tts(user_id)` picks a random cached MP3. Used in both the themed-intro and plain TTS branches of `play_walkon_for_user()`. Cache miss (new user, no cache dir) falls through to real-time Kokoro (~0.7s). Cached files are pre-analyzed for two-pass loudnorm at startup alongside walk-on and NFL files.

**Staleness detection:** On startup, `_check_tts_cache_staleness()` compares SHA256 of `GREETING_TEMPLATES` + `pronunciations.json` against `audio/cache/tts_cache/.cache_meta.json`. Logs warning if stale, info if valid. Stale cache still works — just may not match current templates.

**Multi-user batches:** Not cached (combinatorial). Always generated real-time.

## Dependencies

- Runtime: discord.py[voice], davey (DAVE E2EE), requests (for TTS API), aiosendspin (Music Assistant player); `audioop` comes from discord.py's `audioop-lts` dependency
- aiosendspin is capped `<11` because an 11.x client is incompatible with MA 2.10.13's bundled 10.2.1 server (reason in the `pyproject.toml` comment). Unpin plan: `docs/todo/unpin-aiosendspin-11.md`
- External service: Music Assistant with the Sendspin provider enabled (port 8927), for `/music` only
- discord.py is sourced from a tarball of unmerged PR Rapptz/discord.py#10548 (`[tool.uv.sources]` in `pyproject.toml`), because released 2.7.1 plays silence with davey 0.2. Unpin plan: `docs/todo/unpin-discordpy-davey-pr.md`
- System: ffmpeg (audio playback), espeak (TTS fallback)

## Pushing

The maintainer's checkout runs a local pre-push hook that refuses a push whose history contains private strings (friends' names and Discord IDs, homelab hosts) or private paths (`audio/`, `data/`, `.env*`). If it refuses, take the string or path out and amend or rewrite the offending commit; never bypass it with `--no-verify`, because this repo is public and a pushed leak cannot be taken back.

## Docs

- `docs/complete/` — finished feature design docs
- `docs/todo/` — planned feature specs
