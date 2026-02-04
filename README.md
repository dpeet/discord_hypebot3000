# Hypebot3000

![Hypebot3000](Hypebot3000.jpg)

A Discord bot that announces when users join voice channels with customizable walk-on audio.

## Features

- Announces voice channel joins with embedded messages
- Per-user custom walk-on audio via JSON mapping
- TTS fallback with random greetings (Kokoro API → espeak)
- Pronunciation mapping for unpronounceable usernames
- Auto-disconnect after audio playback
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
mkdir -p audio
cp audio_mapping.json.example audio/audio_mapping.json
```

Edit `audio/audio_mapping.json`:
```json
{
  "123456789012345678": ["entrance1.mp3", "entrance2.mp3", "entrance3.mp3"],
  "987654321098765432": ["dramatic.mp3"]
}
```

- Values can be a single filename or list for random selection
- Audio plays with `AUDIO_PLAY_CHANCE` probability (default 33%)
- When skipped, TTS fallback is used instead for variety

Get user IDs: Right-click user in Discord → **Copy User ID**

Place audio files in the `audio/` directory.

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
```

## Commands

| Command | Description |
|---------|-------------|
| `!status` | Bot status and latency |
| `!config` | Current configuration |
| `!myaudio` | Check your walk-on audio |
| `!testaudio` | Play your walk-on audio (chance-based: may play music or TTS) |
| `!testaudio @user` | Play a user's walk-on audio (chance-based) |
| `!testaudio music [@user]` | Always play the audio file, skip chance roll |
| `!testaudio tts [@user]` | Always play TTS greeting, skip audio file |
| `!testaudio Hello world` | Play TTS with custom text |
| `!test` | Send a test announcement |
| `!help` | List all commands |

## Audio Priority

1. User's mapped audio from `audio_mapping.json`
2. `DEFAULT_WALKON_AUDIO` (if set in .env)
3. TTS with random greeting (if enabled):
   - Uses pronunciation from `pronunciations.json` if available
   - Falls back to display name
4. Silent (no audio)

## Configuration Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DISCORD_TOKEN` | Yes | - | Bot token from Discord Developer Portal |
| `ANNOUNCEMENT_CHANNEL_ID` | Yes | - | Text channel ID for announcements |
| `AUDIO_MAPPING_PATH` | No | `/audio/audio_mapping.json` | Path to user→audio mapping |
| `DEFAULT_WALKON_AUDIO` | No | - | Default audio for unmapped users |
| `TTS_FALLBACK_ENABLED` | No | `true` | Enable TTS fallback |
| `TEXT_ANNOUNCEMENTS_ENABLED` | No | `true` | Enable text embed announcements |
| `AUDIO_PLAY_CHANCE` | No | `0.33` | Chance custom audio plays (0.0-1.0) |
| `BATCH_WINDOW_SECONDS` | No | `0.75` | Wait for simultaneous joins before announcing (0.1-10.0) |
| `TTS_API_URL` | No | - | OpenAI-compatible TTS API URL (falls back to espeak) |
| `TTS_API_MODEL` | No | `kokoro` | TTS API model name |
| `TTS_API_VOICE` | No | `af_bella` | TTS API voice to use |
| `AUDIO_PADDING_START_MS` | No | `300` | Silence before audio playback (ms) |
| `AUDIO_PADDING_END_MS` | No | `300` | Silence after audio playback (ms) |

## License

MIT
