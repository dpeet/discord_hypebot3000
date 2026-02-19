# Audio Volume Normalization

**Status:** Implemented

---

## Problem Statement

Walk-on audio comes from three sources with wildly different volume levels:

1. **User-submitted MP3s** — all over the place (phone recordings, professional tracks, and everything in between)
2. **TTS WAVs** (Kokoro/espeak) — internally consistent per engine, but different level from MP3s
3. **Default walk-on audio** (if configured) — another unknown level

Two problems:

- **Volume variance across clips**: The custom MP3s aren't normalized — one user's clip can be way louder than another's
- **Cross-source consistency**: MP3s vs TTS vs default audio all sit at different levels

The bot needs to play everything at roughly the same perceived loudness without modifying source files.

## Chosen Direction

**FFmpeg `loudnorm` single-pass**, with an optional **hard limiter** as a safety net.

### Why This

- We already have an FFmpeg `-af` filter chain (`adelay`/`apad` for padding) — adding `loudnorm` is a few lines
- Single-pass `loudnorm` does real-time EBU R128 loudness analysis and normalization — no pre-processing step
- It normalizes *perceived loudness* (LUFS), not just peak amplitude — a quiet-but-dense track and a loud-but-sparse track come out sounding similar
- The hard limiter (`alimiter`) is cheap insurance against clipping if something extreme gets through

### What It Looks Like

Add `loudnorm` (and optionally `alimiter`) to the filter chain in `get_ffmpeg_options()`:

```
loudnorm=I=-26:TP=-1.5:LRA=11,alimiter=limit=0.9
```

Parameters:
- `I=-26` — target integrated loudness in LUFS (see open questions below)
- `TP=-1.5` — true peak limit in dBTP (prevents digital clipping)
- `LRA=11` — loudness range target (how much dynamic range to allow)
- `alimiter=limit=0.9` — hard limiter safety net (caps output at 90% to prevent any clipping)

The limiter is belt-and-suspenders — `loudnorm` already handles true peak limiting, but `alimiter` catches edge cases (very short clips where `loudnorm` has less data to work with).

## Options Considered

| Approach | Simplicity | Quality | Why not |
|---|---|---|---|
| **`loudnorm` single-pass** | High | High | **Chosen** |
| `volume=X` flat multiplier | Very high | Low | Doesn't account for perceived loudness — a -20dB track and a -6dB track both get the same multiplier |
| `PCMVolumeTransformer` | High | Low | Same problem as flat multiplier, just applied in Python instead of FFmpeg |
| Per-category env var volumes | Medium | Decent | Manual tuning per category; doesn't help with variance *within* custom audio |
| Pre-analyze LUFS at startup | Medium | Highest | Adds a subsystem (scan, cache, invalidation) for ~15 files — overkill |
| Compressor + limiter only | Medium | OK | Tames peaks but doesn't bring quiet clips up to match — solves half the problem |

## Open Questions

- [x] **Target LUFS**: Tested -16, -20, -23, settled on **-26** — sits well below speaking volume in Discord voice
- [ ] **Same target for TTS and custom audio?** TTS is speech; walk-ons are hype music. Should TTS sit slightly quieter so it doesn't feel as "loud" as the music? Or just normalize everything the same and let the content speak for itself?
- [ ] **Per-user volume override?** Some users may *want* their clip to be distinctively loud. Could add an optional `"volume": 1.2` field in `audio_mapping.json` as a post-normalization multiplier. Only add this if someone actually asks for it.
- [ ] **Short clip edge cases**: `loudnorm` single-pass needs a few hundred milliseconds of audio to measure loudness accurately. Very short clips (< 0.5s) might not normalize well. Are any of our walk-on clips that short? Probably not — but worth checking.

## Implementation Notes

The change is small — just extend `get_ffmpeg_options()` to include the normalization filters in the chain:

```python
# Current chain: adelay, apad
# New chain: adelay, loudnorm, alimiter, apad
```

Order matters: normalize *after* the start delay (so silence doesn't skew measurement) but *before* the end padding.

No new env vars needed for v1. If tuning is needed later, expose `AUDIO_TARGET_LUFS` with a sensible default.
