# Loudnorm Consistency Audit

**Status:** Complete (target tuned to -26 LUFS in production; doc was written targeting -30)

---

## Problem Statement

Full audit of every audio playback path revealed three volume consistency bugs. The NFL mixed path plays noticeably quieter than custom audio or plain TTS.

## Issues

### 1. NFL mixed output is ~6dB quieter than everything else

**Root cause:** FFmpeg `amix` divides each input's amplitude by the number of inputs by default. With 2 inputs (TTS + NFL), both get halved (~-6dB). The mixed output is then played with `skip_loudnorm=True`, so nothing corrects it back up.

**Where:** `mix_tts_with_nfl()` L558:
```
amix=inputs=2:duration=longest:dropout_transition=2
```

**Fix:** Add `normalize=0` to disable amix's automatic volume division:
```
amix=inputs=2:duration=longest:dropout_transition=2:normalize=0
```

### 2. TTS streams (cached and realtime) only get single-pass loudnorm

**Root cause:** Custom audio files get two-pass loudnorm (pre-analyzed at startup via `_warmup_loudnorm_cache()`), but TTS files — including the static pre-generated cache in `audio/cache/tts_cache/` — never get `analyze_loudness()` called. They fall through to single-pass estimation at playback.

Single-pass is decent but less accurate, especially for short clips. The cached TTS files are static on disk and could easily be pre-analyzed alongside walk-on and NFL files at startup.

**Affected paths:**
- Plain TTS cached (single user) — `play_walkon_for_user` L983
- Plain TTS realtime (single user) — `play_walkon_for_user` L989
- Batch plain TTS (multi-user) — `flush_batch` L1068
- `play_tts_text` (arbitrary) — L1001
- `!testaudio tts` — L1680

**Fix:** Add `audio/cache/tts_cache/` to `_warmup_loudnorm_cache()` and call `analyze_loudness()` before queuing cached TTS.

### 3. TTS stream inside NFL mix has no loudnorm at all

**Root cause:** In `mix_tts_with_nfl()`, the NFL background gets a full loudnorm filter chain, but the TTS input (`[0:a]`) only gets `apad` + `adelay` — zero normalization. TTS volume in the mix depends entirely on whatever the TTS engine happened to output.

**Where:** `mix_tts_with_nfl()` L554-558:
```
[1:a]{nfl_filters}[bg];
[0:a]apad=pad_dur=2[tts_pad];          # <-- no loudnorm on TTS
[tts_pad]adelay=...[tts];
[tts][bg]amix=...
```

**Fix:** Add loudnorm to the TTS stream in the filter_complex, using cached measurements when available.

---

## Audit: All Audio Playback Paths

| # | Path | Source line | loudnorm | two-pass? | skip_loudnorm | Effective level |
|---|------|-----------|----------|-----------|---------------|----------------|
| 1 | Custom audio (single) | L940 | yes | yes (cached) | no | -26 LUFS |
| 2 | NFL mixed (single) | L969 | NFL only | yes (NFL cached) | **yes** | **~-36 LUFS** |
| 3 | Plain TTS cached (single) | L983 | yes | **no** | no | ~-26 LUFS |
| 4 | Plain TTS realtime (single) | L989 | yes | **no** | no | ~-26 LUFS |
| 5 | Batch NFL mixed | L1062 | NFL only | yes (NFL cached) | **yes** | **~-36 LUFS** |
| 6 | Batch plain TTS | L1068 | yes | **no** | no | ~-26 LUFS |
| 7 | `play_tts_text` | L1001 | yes | **no** | no | ~-26 LUFS |
| 8 | `!testaudio file` | L1633 | yes | yes (cached) | no | -26 LUFS |
| 9 | `!testaudio music` | L1648 | yes | yes (cached) | no | -26 LUFS |
| 10 | `!testaudio nfl` | via L969 | NFL only | yes (NFL cached) | **yes** | **~-36 LUFS** |
| 11 | `!testaudio tts` | L1680 | yes | **no** | no | ~-26 LUFS |

---

## Plan

### Step 1: Fix amix normalization in `mix_tts_with_nfl()`

Add `normalize=0` to the amix filter. This is the biggest bang — immediately brings NFL mixes up ~6dB to match everything else.

```python
# L558 — add normalize=0
f"[tts][bg]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[out]"
```

### Step 2: Add loudnorm to TTS stream inside NFL mix

Add loudnorm filter to the TTS input in `mix_tts_with_nfl()`. Accept optional `tts_loudnorm` measurements parameter. Use two-pass when available, single-pass fallback.

DRY approach: extract a helper that builds the loudnorm filter string from measurements (used by `get_ffmpeg_options()`, `mix_tts_with_nfl()` NFL chain, and the new TTS chain).

```python
def _loudnorm_filter(measurements: dict[str, str] | None = None) -> str:
    """Build loudnorm filter string — two-pass if measurements provided, single-pass otherwise."""
    if measurements and _validate_loudnorm_values(measurements):
        m = measurements
        return (
            f"loudnorm=I=-26:TP=-1.5:LRA=11"
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":linear=true"
        )
    return "loudnorm=I=-26:TP=-1.5:LRA=11"
```

Then replace the three copies of the loudnorm string construction (in `get_ffmpeg_options`, `mix_tts_with_nfl` NFL chain, and the new TTS chain) with calls to `_loudnorm_filter()`.

### Step 3: Pre-analyze TTS cache at startup

Add `audio/cache/tts_cache/**/*.mp3` to `_warmup_loudnorm_cache()`. These are static files, same as walk-on audio — no reason not to pre-analyze them.

### Step 4: Pass TTS loudnorm measurements through existing paths

For cached TTS playback (paths #3, #6): call `analyze_loudness()` before `queue_audio()` and pass the measurements. Realtime TTS (#4, #7, #11) stays single-pass since the file didn't exist at startup.

For NFL mix (paths #2, #5): call `analyze_loudness()` on the TTS path (cached hits will have measurements) and pass as `tts_loudnorm` to `mix_tts_with_nfl()`.

### Step 5: Update `_run_loudnorm_analysis` target constant

All three loudnorm sites currently hardcode `I=-26:TP=-1.5:LRA=11`. The new `_loudnorm_filter()` helper centralizes this, but the pass-1 analysis in `_run_loudnorm_analysis()` also hardcodes it. Extract the target as a module-level constant so all four usages share one source of truth.

```python
_LOUDNORM_TARGET = "I=-26:TP=-1.5:LRA=11"
```

---

## After

| # | Path | Effective level |
|---|------|----------------|
| 1 | Custom audio (single) | -26 LUFS (two-pass) — unchanged |
| 2 | NFL mixed (single) | **-26 LUFS** (both streams normalized, no amix penalty) |
| 3 | Plain TTS cached (single) | -26 LUFS (**two-pass** now) |
| 4 | Plain TTS realtime (single) | ~-26 LUFS (single-pass — acceptable) |
| 5 | Batch NFL mixed | **-26 LUFS** (both streams normalized, no amix penalty) |
| 6 | Batch plain TTS | ~-26 LUFS (single-pass — realtime generated) |
| 7 | `play_tts_text` | ~-26 LUFS (single-pass — realtime generated) |
| 8-11 | `!testaudio` variants | match their respective paths above |
