# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Discord bot that announces voice channel joins with per-user walk-on audio. Single-file Python bot (`hypebot3000.py`) using discord.py.

## Commands

```bash
# Development
uv sync                              # Install deps
uv run python hypebot3000.py         # Run locally (needs .env sourced)

# Linting
uvx ruff check                       # Fast linting
uvx ruff check --fix                 # Auto-fix
uv run mypy hypebot3000.py           # Type checking

# Docker (production)
docker compose up -d --build         # Build and start
docker compose logs -f               # View logs
docker compose down                  # Stop
```

## Architecture

Single-file bot with three core flows:

1. **Voice Join Detection** (`on_voice_state_update` → `handle_voice_join`): Monitors voice state changes, sends embed to announcement channel, plays walk-on audio
2. **Audio Resolution** (`get_user_audio`): user mapping (random selection from list, chance-based skip) → default audio → TTS fallback (TTS API → espeak)
3. **Audio Playback** (`play_walkon_audio`): Joins voice channel, plays via FFmpeg, auto-disconnects
4. **Pronunciation Mapping** (`get_spoken_name`): Maps unpronounceable Discord usernames to speakable text for TTS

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
