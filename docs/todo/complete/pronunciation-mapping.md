# Pronunciation Mapping for Discord Names

**Status:** ✅ Implemented (2026-01-13)

Simple mapping of Discord user IDs to pronounceable text for TTS.

## Problem

Discord usernames are often unpronounceable (`zorblax`, `QWRTYxx`, `nightowlbrewing`). Kokoro TTS reads them literally, producing awkward results.

## Solution

Map user IDs to speakable text. When generating TTS greetings, substitute the display name with the pronunciation before calling Kokoro.

```
zorblax → "zorb lax"
QWRTYxx → "Quirty ex ex"
nightowlbrewing → "Night Owl Brewing"
```

## Implementation

### File: `audio/pronunciations.json`

Nested structure with displayName for maintainability:

```json
{
  "_comment": "Map Discord user IDs to pronounceable text for TTS",
  "222222222222222222": {
    "displayName": "QWRTYxx",
    "pronunciation": "Quirty ex ex"
  },
  "111111111111111111": {
    "displayName": "zorblax",
    "pronunciation": "zorb lax"
  }
}
```

### Code Changes (hypebot3000.py)

Added two functions:

**`load_pronunciations()`** (lines 136-151) - Loads JSON, filters `_` prefixed keys

**`get_spoken_name(user_id, display_name)`** (lines 154-160) - Looks up pronunciation:
```python
def get_spoken_name(user_id: int, display_name: str) -> str:
    """Get pronounceable name for TTS: check mapping, fallback to display_name."""
    pronunciations = load_pronunciations()
    entry = pronunciations.get(str(user_id))
    if entry and isinstance(entry, dict):
        return entry.get("pronunciation", display_name)
    return display_name
```

**Updated TTS call** (lines 348-349):
```python
spoken_name = get_spoken_name(member.id, member.display_name)
tts_text = get_random_greeting(spoken_name)
```

### Workflow

1. Run `--dump-members` to get all user IDs (temporary CLI flag, now removed)
2. Populate `pronunciations.json` with displayName + pronunciation for each user
3. Deploy bot - pronunciations are applied automatically on voice join

## Why Not ElevenLabs Concatenation?

We explored pre-generating phrase audio with ElevenLabs and concatenating with name audio at runtime. See `elevenlabs-greeting-concatenation.md` for details.

**Why we abandoned it:**
- Tested extensively with ffmpeg crossfade, silence removal, controlled gaps
- All approaches produced robotic results (prosody mismatches at splice points)
- The real problem was pronunciation, not voice quality
- This approach is 10x simpler and solves the actual problem
- Kokoro quality is fine; we just need readable input text

## Files

- `audio/pronunciations.json` - 31 members with displayName + pronunciation
- `hypebot3000.py` - `load_pronunciations()`, `get_spoken_name()`, updated TTS call
