# Hypebot3000

![Hypebot3000](Hypebot3000.jpg)

A Discord bot that announces when users join voice channels with customizable walk-on audio.

## Features

- Announces voice channel joins with embedded messages
- Per-user custom walk-on audio via JSON mapping
- Themed intro mixing: TTS greeting over background music via FFmpeg, organized into swappable seasons (NFL, Top Gun, …)
- TTS cascade: Qwen3-TTS (sports-caster voice) → Kokoro → espeak
- Pre-generated TTS cache for instant playback (Qwen3-TTS is slow on CPU)
- Weighted random audio type selection (custom/intro/TTS)
- Pronunciation mapping for unpronounceable usernames
- Two-pass loudnorm volume normalization across all audio paths
- Batching: simultaneous joins get a combined announcement
- Background music from Music Assistant via `/music join`, with walk-ons mixed over ducked music
- Auto-disconnect after audio playback (not while music is on)
- Docker support with Watchtower protection

## How It Works

Discord bots use **outbound WebSocket connections** - no inbound ports, public IP, or port forwarding needed:

```
┌─────────────────┐         ┌─────────────────────┐
│  Bot (Docker)   │ ──────► │  Discord Gateway    │
│                 │ WebSocket│  wss://gateway...   │
│  No open ports  │ ◄────── │                     │
│  needed!        │  Events │  Pushes voice joins │
└─────────────────┘         └─────────────────────┘
```

## Setup

### 1. Create a Discord Bot

1. Go to [Discord Developer Portal](https://discord.com/developers/applications)
2. Click **New Application** → Name it → Create
3. Go to **Bot** → Click **Reset Token** → Copy the token
4. Enable these **Privileged Gateway Intents**:
   - Message Content Intent
   - Server Members Intent (optional, for member count)
5. Go to **OAuth2** → **URL Generator**:
   - Scopes: `bot`
   - Permissions: `Send Messages`, `Embed Links`, `Connect`, `Speak`
6. Copy the generated URL and invite the bot to your server

### 2. Get Channel ID

1. In Discord: **User Settings** → **Advanced** → Enable **Developer Mode**
2. Right-click your announcement text channel → **Copy Channel ID**

### 3. Configure

```bash
cp .env.example .env
```

Edit `.env`:
```bash
DISCORD_TOKEN=your_bot_token_here
ANNOUNCEMENT_CHANNEL_ID=your_text_channel_id
AUDIO_MAPPING_PATH=/audio/audio_mapping.json
TTS_FALLBACK_ENABLED=true
```

### 4. Set Up Audio (Optional)

```bash
mkdir -p audio/content/walkon audio/content/nfl audio/content/top_gun
cp audio_mapping.json.example audio/audio_mapping.json
```

Edit `audio/audio_mapping.json`:
```json
{
  "123456789012345678": ["content/walkon/entrance1.mp3", "content/walkon/entrance2.mp3"],
  "987654321098765432": ["content/walkon/dramatic.mp3"]
}
```

- Values are lists of filenames (relative to `audio/` dir) for random selection
- Audio type is chosen by weighted random: custom (50%), themed intro (30%), plain TTS (20%)
- Users without custom audio get proportional intro/TTS split
- File trim points (optional) are in `audio/file_metadata.json`

Get user IDs: Right-click user in Discord → **Copy User ID**

Place walk-on audio files in `audio/content/walkon/` and intro background tracks under `audio/content/<season>/` (e.g. `content/nfl/`, `content/top_gun/`).

Intro background music is organized into **seasons** in `audio/themes.json`. `active` lists which seasons load (their tracks are pooled); each season's `files` are its tracks. Trim is `[start_sec, end_sec]` for the ~12s bed mixed under the greeting.
```json
{
  "active": ["nfl", "top_gun"],
  "seasons": {
    "nfl":     {"files": [{"file": "content/nfl/ESPN Monday Night Football.mp3", "trim": [0, 12]}]},
    "top_gun": {"files": [{"file": "content/top_gun/Danger Zone.m4a", "trim": [0, 12]}]}
  }
}
```
Turn a season off by removing it from `active` (its files stay on disk). If `themes.json` is absent, the bot falls back to the legacy flat `audio/nfl_themes.json`.

### 5. Set Up Pronunciations (Optional)

For usernames that TTS can't pronounce well (e.g., `zorblax`, `QWRTYxx`), create a pronunciation mapping:

```bash
# Create pronunciations.json in audio directory
```

Edit `audio/pronunciations.json`:
```json
{
  "_comment": "Map Discord user IDs to pronounceable text for TTS",
  "111111111111111111": {
    "displayName": "zorblax",
    "pronunciation": "zorb lax"
  },
  "222222222222222222": {
    "displayName": "QWRTYxx",
    "pronunciation": "Quirty ex ex"
  }
}
```

The bot will use the `pronunciation` value instead of the display name when generating TTS greetings.

## Running

### Docker (Recommended)

```bash
docker compose up -d --build    # Start
docker compose logs -f          # View logs
docker compose down             # Stop
```

### Local Development

```bash
# Install uv if needed
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install dependencies
uv sync

# Install espeak for TTS (Linux)
sudo apt install espeak

# Run
source .env && export DISCORD_TOKEN ANNOUNCEMENT_CHANNEL_ID AUDIO_MAPPING_PATH TTS_FALLBACK_ENABLED
uv run python hypebot3000.py

# Tests (music lifecycle; not in the Docker image)
uv run pytest
uv run python tests/mutate.py   # breaks each lifecycle invariant on purpose; each must fail a named test
```

## Commands

| Command | Description |
|---------|-------------|
| `!status` | Bot status and latency |
| `!config` | Current configuration |
| `!myaudio` | Check your walk-on audio and weighted percentages |
| `!testaudio [@user]` | Play walk-on audio (weighted random: custom/intro/TTS) |
| `!testaudio music [@user]` | Force play custom audio file |
| `!testaudio intro [@user]` | Force play themed intro (TTS + background music); `nfl` accepted as alias |
| `!testaudio tts [@user]` | Force play plain TTS greeting |
| `!testaudio file <name>` | Play a specific audio file (trimmed if metadata exists) |
| `!testaudio file <name> full` | Play full file (skip trim) |
| `!testaudio list` | List all users and their audio files |
| `!testaudio Hello world` | Play TTS with custom text |
| `!test` | Send a test announcement |
| `!help` | List all commands |
| `/music join` | Join your voice channel and play the Music Assistant player (see [Background Music](#background-music)) |
| `/music leave` | Stop the music and leave voice |

## Background Music

The bot registers with [Music Assistant](https://www.music-assistant.io/) (MA) as a Sendspin player, so anything MA can play (controlled from MA or Home Assistant) plays into a Discord voice channel. MA does the decoding: the bot only receives plain PCM.

**Setup**

1. Enable MA's Sendspin provider (it listens on port 8927).
2. Set `MUSIC_SENDSPIN_URL=ws://<ma-host>:8927/sendspin` in `.env`. Keep the `./data:/data` volume from `docker-compose.yml`, because it holds the bot's Sendspin identity and MA pairing; losing it makes MA see a new, unpaired player.
3. Start the bot and run `/music join` once. The log prints a pairing token (`Music Assistant has not paired …`). In MA, open Settings → Players → **Discord** → Start setup and paste it. This is one-time.

**Use**

1. In a voice channel, run `/music join`. The **Discord** player appears in MA and in Home Assistant's media browser.
2. Start any playlist on that player. Pause, skip and volume in MA or HA apply in Discord.
3. Walk-ons still play: the music ducks under them and comes back afterwards. Walk-ons for other voice channels in the same server are skipped while music plays, so the bot doesn't drag the music away.
4. `/music leave` stops it. While music is on, the bot stays in voice; the player is unavailable in MA otherwise.

Music plays in one server at a time.

## Audio Selection

Audio type is chosen by weighted random (`AUDIO_WEIGHT_*` env vars):

1. **Custom** (50%): User's mapped audio from `audio/content/walkon/`
2. **Intro** (30%): TTS greeting mixed over themed background music (seasons in `audio/themes.json`)
3. **TTS** (20%): Plain TTS greeting

Fallback chain within each type: custom audio → themed intro → plain TTS → silent.

TTS cascade: Qwen3-TTS (sports-caster voice) → Kokoro → espeak.

Pre-generated TTS cache (`audio/cache/tts_cache/`) provides instant playback for known users. Cache misses fall through to real-time Kokoro (~0.7s).

## Configuration Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DISCORD_TOKEN` | Yes | - | Bot token from Discord Developer Portal |
| `ANNOUNCEMENT_CHANNEL_ID` | Yes | - | Text channel ID for announcements |
| `AUDIO_MAPPING_PATH` | No | `/audio/audio_mapping.json` | Path to user→audio mapping |
| `DEFAULT_WALKON_AUDIO` | No | - | Default audio for unmapped users |
| `TTS_FALLBACK_ENABLED` | No | `true` | Enable TTS fallback |
| `TEXT_ANNOUNCEMENTS_ENABLED` | No | `true` | Enable text embed announcements |
| `AUDIO_WEIGHT_CUSTOM` | No | `0.50` | Weight for custom walk-on music |
| `AUDIO_WEIGHT_INTRO` | No | `0.30` | Weight for themed intro (TTS + background); legacy `AUDIO_WEIGHT_NFL` honored as fallback |
| `AUDIO_WEIGHT_TTS` | No | `0.20` | Weight for plain TTS greeting |
| `BATCH_WINDOW_SECONDS` | No | `0.75` | Wait for simultaneous joins (0.1-10.0s) |
| `QWEN_TTS_URL` | No | - | Qwen3-TTS API URL (primary TTS) |
| `QWEN_TTS_MODEL` | No | `qwen3-tts` | Qwen3-TTS model name |
| `QWEN_TTS_VOICE` | No | `sports-caster` | Qwen3-TTS voice |
| `TTS_API_URL` | No | - | Kokoro TTS API URL (fallback TTS) |
| `TTS_API_MODEL` | No | `kokoro` | Kokoro model name |
| `TTS_API_VOICE` | No | `af_bella` | Kokoro voice |
| `AUDIO_PADDING_START_MS` | No | `300` | Silence before audio playback (ms) |
| `AUDIO_PADDING_END_MS` | No | `300` | Silence after audio playback (ms) |
| `MUSIC_SENDSPIN_URL` | No | - | MA Sendspin server, e.g. `ws://music-assistant.local:8927/sendspin`; unset disables `/music` |
| `MUSIC_PLAYER_NAME` | No | `Discord` | Player name shown in MA / HA |
| `MUSIC_DATA_DIR` | No | `/data/sendspin` | Sendspin identity + pairing (must persist) |
| `MUSIC_DEFAULT_VOLUME` | No | `30` | Starting volume on MA's 0-100 scale |
| `MUSIC_DUCK_GAIN` | No | `0.25` | Music gain while a walk-on plays |

## License

MIT
