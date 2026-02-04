# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Discord bot that announces voice channel joins with per-user walk-on audio. Python bot (`hypebot3000.py` + `test_audio.py` CLI) using discord.py.

## Commands

```bash
# Development
uv sync                              # Install deps
uv run python hypebot3000.py         # Run locally (needs .env sourced)

# Linting
uvx ruff check                       # Fast linting
uvx ruff check --fix                 # Auto-fix
uvx ty check                         # Type checking
uvx sloppylint --ignore '.venv/**'   # AI slop detector (skip venv)

# Docker (production)
docker compose up -d --build         # Build and start
docker compose logs -f               # View logs
docker compose down                  # Stop
```

## Architecture

Single-file bot (`hypebot3000.py`) + CLI test tool (`test_audio.py`). Core flows:

1. **Voice Join Detection** (`on_voice_state_update` → `handle_voice_join`): Monitors voice state changes, sends embed to announcement channel, adds member to batch
2. **Batching** (`_batch_timer` → `flush_batch`): Waits `BATCH_WINDOW_SECONDS` to collect simultaneous joins. Multiple users → batched TTS. Single user → `play_walkon_for_user`
3. **Walk-on Resolution** (`play_walkon_for_user`): Shared function used by both `flush_batch` and `!testaudio`. Calls `get_user_audio` (chance-based custom audio) → TTS fallback (`generate_tts_audio`) → queues result
4. **Audio Resolution** (`get_user_audio`): user mapping (random selection from list, chance-based skip) → default audio
5. **Audio Playback** (`queue_audio` → `audio_queue_consumer` → `play_queued_audio`): Per-guild async queue, joins voice channel, plays via FFmpeg, auto-disconnects after idle
6. **Pronunciation Mapping** (`get_spoken_name`): Maps unpronounceable Discord usernames to speakable text for TTS
7. **HTTP Test Endpoint** (`handle_test_audio` on port 8765): Localhost-only endpoint for `test_audio.py` CLI

Key state: `announced_users: dict[int, set[int]]` tracks announced users per guild to prevent spam (cleared on leave).

## Configuration

All via environment variables (see `.env.example`):
- `DISCORD_TOKEN`, `ANNOUNCEMENT_CHANNEL_ID` (required)
- `AUDIO_PLAY_CHANCE` for chance-based skip to TTS (default 0.33 = 33%)
- `BATCH_WINDOW_SECONDS` (default 0.75) — how long to wait for simultaneous joins before announcing (0.1-10.0)
- `TTS_API_URL`, `TTS_API_VOICE`, `TTS_API_MODEL` for OpenAI-compatible TTS (Kokoro, Qwen3-TTS, etc.; falls back to espeak)
- Audio mappings in `audio/audio_mapping.json` (user ID → filename or list of filenames)
- Pronunciation mappings in `audio/pronunciations.json` (user ID → `{displayName, pronunciation}`)

## Dependencies

- Runtime: discord.py[voice], requests (for TTS API)
- System: ffmpeg (audio playback), espeak (TTS fallback)
