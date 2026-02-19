# NFL Intro Walk-On Audio + Qwen TTS + Voice Cloning

**Status:** Phase 1+2+3 implemented, verification pending

---

## Problem Statement

The bot has two audio outcomes when a user joins voice: (1) custom pre-generated music (for 5 users) or (2) plain TTS greeting. We want a third category — **NFL intro** — where a TTS greeting plays *on top of* NFL production background music, mixed via FFmpeg. This gives unmapped users a more epic entrance and adds variety for mapped users.

**Key constraint:** discord.py's `VoiceClient.play()` only accepts a single audio source. Multiple simultaneous streams are impossible. Solution: **pre-mix TTS + NFL audio with FFmpeg** into a single temp file before playing.

---

## Phase 1: NFL Intro Feature (Kokoro TTS)

### 1.1 File Organization

- [x] Create `audio/content/walkon/` directory, move 15 user walk-on files
- [x] Create `audio/content/nfl/` directory, move 4 NFL theme files
- [x] Update `audio/audio_mapping.json` with `content/walkon/` prefix paths

```
audio/
  content/walkon/  # User-specific walk-on music
  content/nfl/     # NFL production themes
  cache/           # Machine output (TTS cache, previews)
  audio_mapping.json
  nfl_themes.json
  pronunciations.json
```

### 1.2 NFL Themes Config

- [x] Create `audio/nfl_themes.json` with per-file trim points

```json
{
  "files": [
    {"file": "content/nfl/ESPN Monday Night Football.mp3", "trim": [0, 12]},
    {"file": "content/nfl/NBC Sunday Night Football Theme.mp3", "trim": [0, 12]},
    {"file": "content/nfl/NFL on FOX - Version 2.mp3", "trim": [0, 12]},
    {"file": "content/nfl/NFL on CBS - 2010.mp3", "trim": [0, 12]}
  ]
}
```

Trim values are initial values (12s) — adjust per-file after listening.

### 1.3 Weighted Random Audio Type Selection

- [x] Replace `AUDIO_PLAY_CHANCE` with three-way weighted selection
- [x] Add `AUDIO_WEIGHT_CUSTOM` (0.50), `AUDIO_WEIGHT_NFL` (0.30), `AUDIO_WEIGHT_TTS` (0.20) env vars
- [x] Add `select_audio_type(has_custom)` — weighted `random.choices()`
- [x] Users WITHOUT custom audio: redistributes custom weight proportionally to nfl and tts

### 1.4 NFL Loudnorm Warmup

- [x] Add NFL audio files to `_warmup_loudnorm_cache()` at startup
- [x] Scans both walk-on files (from audio_mapping.json) AND NFL files (from nfl_themes.json)

### 1.5 FFmpeg Mix Function

- [x] Add `mix_tts_with_nfl()` async function

FFmpeg filter chain:
- **NFL**: trimmed to configured range, faded in/out, loudnorm-normalized (two-pass with cached measurements), full volume (1.0)
- **TTS**: padded with 2s silence at end, end-aligned to NFL clip via calculated adelay
- **End-alignment**: `delay_ms = max(0, (nfl_duration - tts_duration - 2s_pad) * 1000)` — TTS finishes speaking ~2s before NFL clip ends
- **amix**: mixes both, output duration = longest stream
- **Duration probing**: `_probe_duration()` async helper gets TTS length via ffprobe; falls back to 6s fixed delay if probe fails
- Output: temp WAV at 48kHz stereo (discord standard), cleaned up after playback

### 1.6 NFL Theme Loader

- [x] Add `load_nfl_themes()` — loads from nfl_themes.json, filters to existing files
- [x] Add `get_random_nfl_theme()` — picks random theme, returns (path, trim)

### 1.7 Walk-On Resolution

- [x] Rewrite `play_walkon_for_user()` with three-way flow (custom → nfl → tts)
- [x] Add `force_type` param to override weighted selection (for testing)
- [x] Add `user_has_custom_audio()` helper
- [x] Simplify `get_user_audio()` — remove `skip_chance` param (selection logic moved to `select_audio_type`)

### 1.8 Batch Support

- [x] Update `flush_batch()` — groups get NFL intro too via weighted selection (nfl or tts, no custom for groups)

### 1.9 Test/Debug Support

- [x] Add `nfl=1` query param to `handle_test_audio()` HTTP endpoint
- [x] Add `nfl` subcommand to `!testaudio` command
- [x] Add `--nfl` flag to `test_audio.py` CLI
- [x] Update `!myaudio` to show weighted percentages

### 1.10 Config/Docs

- [x] Update `.env.example` — replace `AUDIO_PLAY_CHANCE` with `AUDIO_WEIGHT_*` vars
- [x] Update `AGENTS.MD` — architecture docs
- [x] Update `on_ready` logging for new weight info

### 1.11 Verification

- [x] Listen to each NFL theme and adjust trim points in `nfl_themes.json` (previews generated with am_adam voice, trims at [0, 12] — fine-tune later if needed)
- [ ] Test via CLI: `python test_audio.py CHANNEL_ID --user USER_ID --nfl`
- [ ] Test default weighted selection: join voice and observe variety
- [ ] Test batch: multiple users join simultaneously, verify NFL batch works
- [ ] Test no-custom users: verify NFL/TTS weighted split
- [ ] Test fallback: stop TTS server, verify espeak still works for NFL mixing
- [ ] Tune weights (`AUDIO_WEIGHT_*`) based on actual usage feel

---

## Phase 2+3: Qwen TTS with Custom Voice (Merged)

Phases 2 and 3 were merged — Qwen3-TTS deployed with a custom `sports-caster` voice clone, so no separate voice cloning step needed.

### 2.1 Deploy Qwen3-TTS

- [x] Deploy as OpenAI-compatible TTS service at `http://localhost:8882`
- [x] Custom `sports-caster` voice configured via `custom_voices/` directory

### 2.2 TTS Cascade

- [x] Unified `_generate_openai_tts(text, url, model, voice)` — shared by both Qwen and Kokoro
- [x] Updated `generate_tts_audio()` cascade: Qwen3-TTS (sports-caster) → Kokoro → espeak
- [x] Added `QWEN_TTS_URL`, `QWEN_TTS_VOICE`, `QWEN_TTS_MODEL` env vars
- [x] Updated `.env.example` with cascade config
- [x] Updated `on_ready` logging for both TTS backends

### 2.3 Verification

- [ ] Test Qwen TTS: `!testaudio tts` — verify sports-caster voice is used
- [ ] Test failover: stop Qwen, verify Kokoro takes over seamlessly
- [ ] Test full failover: stop both Qwen and Kokoro, verify espeak still works
- [ ] Test NFL intro with Qwen voice: `!testaudio nfl` — verify mix sounds good with sports-caster

---

## Open Questions

- [ ] **NFL trim tuning**: Current trims are `[0, 12]` for all themes. Need to listen to each file and find the best intro segment — some may need different start offsets or lengths.
- [x] **~~TTS delay tuning~~**: Replaced fixed delay with end-aligned calculation. TTS automatically starts so it finishes ~2s before NFL clip ends.
- [x] **~~NFL volume level~~**: Set to full volume (1.0) after loudnorm normalization. NFL is prominent, not background.
- [ ] **Walkon-audio-chance.md**: The stateful chance system described there was superseded by the simpler weighted random approach. Should that doc be archived/updated?
- [ ] **Phase 2 deployment**: Which Qwen3-TTS wrapper to use? (openedai-speech, Qwen3-TTS-Openai-Fastapi, etc.)
- [ ] **Phase 3 voice sample**: Which announcer voice to clone? Need a clean 10-15s reference sample.
