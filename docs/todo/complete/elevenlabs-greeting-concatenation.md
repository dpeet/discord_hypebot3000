# ElevenLabs Greeting Concatenation

> **DEPRECATED**: This approach was abandoned in favor of the simpler pronunciation mapping solution. See `pronunciation-mapping.md`.
>
> **Why:** Concatenation produced robotic results due to gaps between splices. The real problem was pronunciation of Discord usernames, not voice quality. A simple mapping of user ID → pronounceable text solves the actual problem with 10x less complexity.

---

Pre-generate greeting phrases with ElevenLabs, concatenate with cached name audio at runtime.

## Problem

Current TTS generates full greetings at runtime (Kokoro/espeak). We want higher-quality ElevenLabs voices without the combinatorial explosion of pre-generating every name × template combination.

## Solution

Split greetings into reusable parts:
```
[prefix phrase] + [name audio] + [suffix phrase]
```

- Pre-generate 38 phrase files with ElevenLabs (one-time, ~546 chars, FREE tier)
- Generate/cache name audio per user on first join
- Concatenate at runtime with ffmpeg

## Cost Analysis

| Item | Characters | Cost |
|------|-----------|------|
| 38 phrase files (one-time) | 546 | FREE |
| 100 user names (cached) | ~1,500 | FREE |
| **Total** | ~2,000 | **$0** |

## Template Structure

Current templates break down as:

| Type | Count | Example |
|------|-------|---------|
| Name at START | 17 | `{name} has arrived` → [NAME] + "has arrived" |
| Name at END | 5 | `Here comes {name}` → "Here comes" + [NAME] |
| Name in MIDDLE | 8 | `Oh snap, {name} is here` → "Oh snap," + [NAME] + "is here" |

## File Structure

```
audio/
  greetings/
    phrases/
      # Name-first templates (17 files)
      suffix_001_has_arrived.mp3
      suffix_002_has_entered_the_chat.mp3
      ...
      # Name-last templates (5 files)
      prefix_018_look_whos_here_its.mp3
      prefix_019_everyone_welcome.mp3
      ...
      # Name-middle templates (16 files = 8 × 2)
      middle_023_oh_snap_PREFIX.mp3
      middle_023_oh_snap_SUFFIX.mp3
      ...
    names/
      # Cached per-user (generated on first join)
      123456789012345678.mp3  # Discord user ID
      ...
    manifest.json  # Maps template index → phrase files
```

## manifest.json Schema

```json
{
  "voice_id": "JBFqnCBsd6RMkjVDRZzb",
  "model_id": "eleven_multilingual_v2",
  "templates": [
    {
      "index": 0,
      "text": "{name} has arrived",
      "type": "name_first",
      "suffix": "suffix_001_has_arrived.mp3"
    },
    {
      "index": 17,
      "text": "Look who's here, it's {name}",
      "type": "name_last",
      "prefix": "prefix_018_look_whos_here_its.mp3"
    },
    {
      "index": 22,
      "text": "Oh snap, {name} is here",
      "type": "name_middle",
      "prefix": "middle_023_oh_snap_PREFIX.mp3",
      "suffix": "middle_023_oh_snap_SUFFIX.mp3"
    }
  ]
}
```

## Implementation Plan

### Phase 1: ElevenLabs TTS Function

Add a reusable ElevenLabs backend to `hypebot3000.py`, alongside existing Kokoro/espeak.

**API Reference:**
- Endpoint: `POST https://api.elevenlabs.io/v1/text-to-speech/{voice_id}`
- Auth: `xi-api-key` header
- Docs: https://elevenlabs.io/docs/api-reference/text-to-speech/convert

**New configuration:**
```python
# ElevenLabs TTS configuration
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "JBFqnCBsd6RMkjVDRZzb")  # "George"
ELEVENLABS_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_multilingual_v2")
```

**New function:**
```python
def _generate_elevenlabs_audio(text: str, output_path: str | None = None) -> str | None:
    """Generate TTS audio using ElevenLabs API.

    Args:
        text: Text to convert to speech
        output_path: If provided, save to this path. Otherwise use temp file.

    Returns:
        Path to audio file, or None on failure.

    API: https://elevenlabs.io/docs/api-reference/text-to-speech/convert
    """
    if not ELEVENLABS_API_KEY:
        logger.warning("ElevenLabs API key not configured")
        return None

    try:
        response = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}",
            headers={
                "xi-api-key": ELEVENLABS_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "text": text,
                "model_id": ELEVENLABS_MODEL_ID,
            },
            params={
                "output_format": "mp3_44100_128",
            },
            timeout=30,
        )

        if response.status_code == 200:
            # Log character usage from headers
            char_count = response.headers.get("x-character-count", "?")
            logger.info("ElevenLabs generated %s chars: %s", char_count, text[:50])

            # Determine output path
            if output_path:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                save_path = output_path
            else:
                fd, save_path = tempfile.mkstemp(suffix=".mp3")
                os.close(fd)

            with open(save_path, "wb") as f:
                f.write(response.content)
            return save_path

        logger.warning("ElevenLabs returned status %s: %s",
                      response.status_code, response.text[:200])
        return None

    except requests.RequestException as e:
        logger.warning("ElevenLabs request failed: %s", e)
        return None
```

**Update TTS cascade:**
```python
def generate_tts_audio(text: str) -> str | None:
    """Generate TTS audio. Tries: ElevenLabs → Kokoro → espeak."""
    # Try ElevenLabs first if configured
    if ELEVENLABS_API_KEY:
        result = _generate_elevenlabs_audio(text)
        if result:
            return result
        logger.warning("ElevenLabs TTS failed, trying Kokoro")

    # Try Kokoro TTS if configured
    if KOKORO_TTS_URL:
        result = _generate_kokoro_audio(text)
        if result:
            return result
        logger.warning("Kokoro TTS failed, falling back to espeak")

    return _generate_espeak_audio(text)
```

**Testing incrementally:**
```bash
# Test single phrase generation
ELEVENLABS_API_KEY=xxx python3 -c "
from hypebot3000 import _generate_elevenlabs_audio
result = _generate_elevenlabs_audio('has arrived', 'test_phrase.mp3')
print(f'Saved to: {result}')
"
# Listen to test_phrase.mp3, verify quality
```

### Phase 2: Phrase Generation Helper

Add a function to generate all phrase files from templates. Can be called from CLI or bot command.

```python
def generate_greeting_phrases(output_dir: Path) -> dict:
    """Generate all greeting phrase audio files.

    Returns manifest dict for saving to JSON.
    """
    phrases_dir = output_dir / "phrases"
    phrases_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "voice_id": ELEVENLABS_VOICE_ID,
        "model_id": ELEVENLABS_MODEL_ID,
        "generated_at": datetime.now().isoformat(),
        "templates": [],
    }

    for idx, template in enumerate(GREETING_TEMPLATES):
        entry = {
            "index": idx,
            "text": template,
        }

        if template.startswith("{name}"):
            # Name at start: generate suffix only (no prefix)
            suffix_text = template.replace("{name} ", "").replace("{name}", "").strip()
            if suffix_text:  # Skip empty strings
                suffix_file = f"suffix_{idx:03d}.mp3"
                _generate_elevenlabs_audio(suffix_text, phrases_dir / suffix_file)
                entry["suffix"] = suffix_file
            entry["type"] = "name_first"

        elif template.endswith("{name}"):
            # Name at end: generate prefix only (no suffix)
            prefix_text = template.replace(" {name}", "").replace("{name}", "").strip()
            if prefix_text:  # Skip empty strings
                prefix_file = f"prefix_{idx:03d}.mp3"
                _generate_elevenlabs_audio(prefix_text, phrases_dir / prefix_file)
                entry["prefix"] = prefix_file
            entry["type"] = "name_last"

        else:
            # Name in middle: generate both parts (skip if empty)
            parts = template.split("{name}")
            entry["type"] = "name_middle"
            if parts[0].strip():
                prefix_file = f"middle_{idx:03d}_prefix.mp3"
                _generate_elevenlabs_audio(parts[0].strip(), phrases_dir / prefix_file)
                entry["prefix"] = prefix_file
            if parts[1].strip():
                suffix_file = f"middle_{idx:03d}_suffix.mp3"
                _generate_elevenlabs_audio(parts[1].strip(), phrases_dir / suffix_file)
                entry["suffix"] = suffix_file

        manifest["templates"].append(entry)
        logger.info("Generated phrase %d/%d: %s", idx + 1, len(GREETING_TEMPLATES), template)

    return manifest


# CLI entry point for generation
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--generate-phrases":
    output_dir = Path(AUDIO_MAPPING_PATH).parent / "greetings"
    manifest = generate_greeting_phrases(output_dir)
    manifest_path = output_dir / "manifest.json"
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"Generated {len(manifest['templates'])} phrases to {output_dir}")
    print(f"Manifest saved to {manifest_path}")
    sys.exit(0)
```

**Usage:**
```bash
# Generate all phrases
ELEVENLABS_API_KEY=xxx uv run python hypebot3000.py --generate-phrases

# Or generate one at a time for testing
ELEVENLABS_API_KEY=xxx python3 -c "
from hypebot3000 import _generate_elevenlabs_audio
_generate_elevenlabs_audio('has arrived', 'audio/greetings/phrases/test.mp3')
"
```

### Phase 3: Runtime Concatenation

**Load manifest:**
```python
def load_greeting_manifest() -> dict | None:
    """Load pre-generated greeting manifest."""
    manifest_path = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        with open(manifest_path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed to load greeting manifest: %s", e)
        return None
```

**Name audio cache:**
```python
def get_or_generate_name_audio(user_id: int, display_name: str) -> str | None:
    """Get cached name audio or generate and cache it."""
    names_dir = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "names"
    names_dir.mkdir(parents=True, exist_ok=True)

    cached_path = names_dir / f"{user_id}.mp3"
    if cached_path.exists():
        return str(cached_path)

    # Generate name audio (uses TTS cascade: ElevenLabs → Kokoro → espeak)
    temp_audio = generate_tts_audio(display_name)
    if temp_audio:
        shutil.move(temp_audio, cached_path)
        logger.info("Cached name audio for %s: %s", display_name, cached_path)
        return str(cached_path)

    return None
```

**Concatenate with ffmpeg (filter_complex for mixed formats):**
```python
def concatenate_audio_files(files: list[str]) -> str | None:
    """Concatenate audio files using ffmpeg filter_complex.

    Uses filter_complex instead of concat demuxer to handle mixed formats
    (MP3 from ElevenLabs, WAV from Kokoro, etc.) without codec mismatches.
    """
    _, output_path = tempfile.mkstemp(suffix=".mp3")

    # Build ffmpeg command with filter_complex
    cmd = ["ffmpeg", "-y"]
    filter_parts = []
    for i, f in enumerate(files):
        cmd.extend(["-i", f])
        filter_parts.append(f"[{i}:a]")

    # Concat filter: decode all inputs, concatenate, re-encode
    filter_str = f"{''.join(filter_parts)}concat=n={len(files)}:v=0:a=1[out]"
    cmd.extend([
        "-filter_complex", filter_str,
        "-map", "[out]",
        "-ar", "44100",  # Normalize sample rate
        "-ac", "2",      # Stereo output
        output_path,
    ])

    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15)
        if result.returncode == 0:
            return output_path

        logger.error("ffmpeg concat failed: %s", result.stderr.decode()[:200])
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg concat timed out")

    Path(output_path).unlink(missing_ok=True)
    return None
```

**Main greeting function:**
```python
def generate_concatenated_greeting(user_id: int, display_name: str) -> str | None:
    """Generate greeting by concatenating pre-recorded phrases with name audio."""
    manifest = load_greeting_manifest()
    if manifest is None:
        return None  # Caller should fall back to full TTS

    # Pick random template
    template = random.choice(manifest["templates"])
    phrases_dir = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "phrases"

    # Get/generate name audio
    name_audio = get_or_generate_name_audio(user_id, display_name)
    if not name_audio:
        return None

    # Build file list based on template type (handle optional prefix/suffix)
    files = []
    if template.get("prefix"):
        files.append(str(phrases_dir / template["prefix"]))

    if template["type"] == "name_first":
        files.insert(0, name_audio)
    elif template["type"] == "name_last":
        files.append(name_audio)
    else:  # name_middle
        files.append(name_audio)

    if template.get("suffix"):
        files.append(str(phrases_dir / template["suffix"]))

    return concatenate_audio_files(files)
```

**Update voice join handler:**
```python
# In handle_voice_join(), replace TTS section:
if audio_path is None and TTS_FALLBACK_ENABLED:
    # Try concatenated greeting first (pre-recorded phrases + name)
    audio_path = generate_concatenated_greeting(member.id, member.display_name)

    # Fall back to full TTS generation
    if audio_path is None:
        tts_text = get_random_greeting(member.display_name)
        audio_path = generate_tts_audio(tts_text)

    is_temp_file = True
```

### Phase 4: Name Pronunciation Control

Discord usernames are often unpronounceable (`x_Dark_Shadow_420x`, `n00bmaster69`, Unicode names). Add a pronunciation layer so TTS gets speakable text instead of the raw display name.

**Approach:** Simple pronunciation mapping + user self-service command. Fits homelab ethos (low complexity, self-maintaining).

**File:** `audio/greetings/pronunciations.json`
```json
{
  "123456789012345678": "Dark Shadow",
  "987654321098765432": "Noob Master"
}
```

**Load pronunciation mapping:**
```python
def load_pronunciation_mapping() -> dict[str, str]:
    """Load user ID → pronunciation text mapping."""
    path = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "pronunciations.json"
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed to load pronunciations: %s", e)
        return {}


def save_pronunciation_mapping(mapping: dict[str, str]) -> None:
    """Save pronunciation mapping to JSON."""
    path = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "pronunciations.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(mapping, f, indent=2)
```

**Update name audio generation:**
```python
def get_or_generate_name_audio(user_id: int, display_name: str) -> str | None:
    """Get cached name audio or generate and cache it."""
    names_dir = Path(AUDIO_MAPPING_PATH).parent / "greetings" / "names"
    names_dir.mkdir(parents=True, exist_ok=True)

    cached_path = names_dir / f"{user_id}.mp3"
    if cached_path.exists():
        return str(cached_path)

    # Check pronunciation override
    pronunciations = load_pronunciation_mapping()
    spoken_name = pronunciations.get(str(user_id), display_name)

    # Optional: preprocess if no explicit pronunciation
    if str(user_id) not in pronunciations:
        spoken_name = preprocess_name(spoken_name)

    # Generate and cache
    temp_audio = generate_tts_audio(spoken_name)
    if temp_audio:
        shutil.move(temp_audio, cached_path)
        logger.info("Cached name audio for %s → '%s': %s",
                   display_name, spoken_name, cached_path)
        return str(cached_path)

    return None
```

**Simple name preprocessing (optional layer):**
```python
def preprocess_name(name: str) -> str:
    """Clean up name for TTS: strip decorations, expand numbers."""
    import re

    # Remove leading/trailing underscores, x's (common gaming prefixes)
    cleaned = re.sub(r'^[_xX]+|[_xX]+$', '', name)

    # Replace underscores with spaces
    cleaned = cleaned.replace('_', ' ')

    # Expand common number substitutions
    substitutions = {
        '0': 'o', '1': 'i', '3': 'e', '4': 'a', '5': 's',
        '7': 't', '8': 'ate', '9': 'nine',
    }
    # Only substitute if surrounded by letters (l33t speak)
    for digit, letter in substitutions.items():
        cleaned = re.sub(rf'(?<=[a-zA-Z]){digit}(?=[a-zA-Z])', letter, cleaned)

    # Collapse multiple spaces
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    return cleaned if cleaned else name  # Fall back to original if empty
```

**Workflow: Edit JSON directly**

```bash
# Edit pronunciations.json
vim audio/greetings/pronunciations.json
```

```json
{
  "123456789012345678": "Dark Shadow",
  "987654321098765432": "Noob Master",
  "111222333444555666": "Jeff"
}
```

```bash
# Clear cached name audio to force regeneration
rm audio/greetings/names/*.mp3

# Test a specific name (generates audio, plays locally)
ELEVENLABS_API_KEY=xxx python3 -c "
from hypebot3000 import _generate_elevenlabs_audio
_generate_elevenlabs_audio('Dark Shadow', 'test_name.mp3')
"
ffplay test_name.mp3
```

**Finding Discord user IDs:**
- Enable Developer Mode in Discord settings
- Right-click user → Copy User ID

## Order of Operations

1. **Add ElevenLabs function** - `_generate_elevenlabs_audio()` with API integration
2. **Test manually** - Generate a few test phrases, verify quality
3. **Add phrase generator** - `generate_greeting_phrases()` + CLI flag
4. **Generate all phrases** - Run once with API key, creates manifest
5. **Add runtime functions** - `load_greeting_manifest()`, `get_or_generate_name_audio()`, `concatenate_audio_files()`
6. **Add pronunciation layer** - `pronunciations.json`, `preprocess_name()`
7. **Wire up** - Update `handle_voice_join()` to use concatenated greetings
8. **Populate pronunciations** - Edit JSON for users with weird names
9. **Update Docker** - Ensure `audio/greetings/` volume is persisted

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `ELEVENLABS_API_KEY` | (none) | API key for ElevenLabs |
| `ELEVENLABS_VOICE_ID` | `JBFqnCBsd6RMkjVDRZzb` | Voice ID (default: "George") |
| `ELEVENLABS_MODEL_ID` | `eleven_multilingual_v2` | Model for generation |

## File Summary

```
audio/
  greetings/
    phrases/           # Pre-generated ElevenLabs phrase audio
      suffix_001.mp3
      prefix_018.mp3
      ...
    names/             # Cached per-user name audio
      123456789.mp3
      ...
    manifest.json      # Template → phrase file mapping
    pronunciations.json # User ID → pronunciation text
```

## Fallback Behavior

```
1. User joins voice
2. Check for user-specific walkon audio → play if exists
3. Check for manifest.json → use concatenated greeting:
   a. Get pronunciation: pronunciations.json → preprocess → display_name
   b. Get/generate name audio (cached)
   c. Concatenate with phrase audio
4. Fall back to full TTS (ElevenLabs → Kokoro → espeak)
```

## Testing

```bash
# 1. Test ElevenLabs function directly
ELEVENLABS_API_KEY=xxx python3 -c "
from hypebot3000 import _generate_elevenlabs_audio
_generate_elevenlabs_audio('test phrase', 'test.mp3')
"

# 2. Generate all phrases
ELEVENLABS_API_KEY=xxx uv run python hypebot3000.py --generate-phrases

# 3. Test name preprocessing
python3 -c "
from hypebot3000 import preprocess_name
print(preprocess_name('x_Dark_Shadow_420x'))  # → 'Dark Shadow 420'
print(preprocess_name('n00bmaster'))          # → 'noobmaster'
"

# 4. Test pronunciation workflow
vim audio/greetings/pronunciations.json   # Add entries
rm audio/greetings/names/*.mp3            # Clear cache
# Join voice channel, bot regenerates on next join
```

## Review Corrections Applied

Based on external LLM review (Gemini 3 Pro):

1. **ffmpeg concat → filter_complex** - Changed from `-c copy` concat demuxer to `filter_complex` with re-encoding. Handles mixed formats (MP3/WAV) reliably.

2. **Empty string handling** - Phrase generation now skips API calls for empty prefix/suffix parts.

3. **Optional prefix/suffix** - Main greeting function uses `template.get()` to handle missing keys.

## Future Enhancements

- [ ] Multiple voices (random per greeting)
- [ ] SSML phoneme support for edge cases
- [ ] CLI script to dump all server members for pronunciation setup
- [ ] Silence trimming (`silenceremove` filter) for more natural concatenation
