"""Discord bot that announces voice channel joins with per-user walk-on audio."""

import asyncio
import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import discord
from discord.ext import commands

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def get_int_env(name: str) -> int | None:
    """Parse integer environment variable, return None if unset or invalid."""
    value = os.getenv(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        logger.warning("%s must be a valid integer, got: %r", name, value)
        return None


# Configuration from environment
ANNOUNCEMENT_CHANNEL_ID = get_int_env("ANNOUNCEMENT_CHANNEL_ID")
AUDIO_MAPPING_PATH = os.getenv("AUDIO_MAPPING_PATH", "/audio/audio_mapping.json")
DEFAULT_WALKON_AUDIO = os.getenv("DEFAULT_WALKON_AUDIO")
TTS_FALLBACK_ENABLED = os.getenv("TTS_FALLBACK_ENABLED", "true").lower() in ("true", "1", "yes")

# Kokoro TTS configuration
KOKORO_TTS_URL = os.getenv("KOKORO_TTS_URL", "")
KOKORO_TTS_VOICE = os.getenv("KOKORO_TTS_VOICE", "af_bella")

# Text announcement toggle
_text_env = os.getenv("TEXT_ANNOUNCEMENTS_ENABLED", "true").lower()
TEXT_ANNOUNCEMENTS_ENABLED = _text_env in ("true", "1", "yes")

# Audio padding (silence before/after playback in milliseconds)
AUDIO_PADDING_START_MS = get_int_env("AUDIO_PADDING_START_MS") or 300
AUDIO_PADDING_END_MS = get_int_env("AUDIO_PADDING_END_MS") or 300

# Bot setup with necessary intents
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Track who's already announced per guild to avoid spam
announced_users: dict[int, set[int]] = defaultdict(set)

# Greeting templates for TTS fallback - randomly selected
GREETING_TEMPLATES = [
    "{name} has arrived",
    "{name} has entered the chat",
    "{name} just dropped in",
    "Look who's here, it's {name}",
    "{name} has joined the party",
    "Everyone welcome {name}",
    "{name} is in the building",
    "Make way for {name}",
    "{name} reporting for duty",
    "{name} has logged on",
    "{name} just showed up",
    "Oh snap, {name} is here",
    "{name} has graced us with their presence",
    "Behold, {name} approaches",
    "{name} has materialized",
    "The legend {name} has arrived",
    "{name} just walked in",
    "Attention everyone, {name} is here",
    "{name} has joined the server",
    "Here comes {name}",
    "{name} has entered the arena",
    "It's {name}, what's good",
    "{name} swoops in",
    "Yo, {name} just got here",
    "{name} has appeared",
    "All rise for {name}",
    "{name} slides into voice",
    "Breaking news, {name} is here",
    "{name} reporting in",
    "What's up, {name} just joined",
]


def get_random_greeting(name: str) -> str:
    """Get a random greeting template filled with the user's name."""
    template = random.choice(GREETING_TEMPLATES)
    return template.format(name=name)


def get_ffmpeg_options() -> str | None:
    """Build FFmpeg options for silence padding before/after audio."""
    filters = []
    if AUDIO_PADDING_START_MS > 0:
        filters.append(f"adelay=delays={AUDIO_PADDING_START_MS}:all=1")
    if AUDIO_PADDING_END_MS > 0:
        filters.append(f"apad=pad_dur={AUDIO_PADDING_END_MS}ms")
    return f'-af "{",".join(filters)}"' if filters else None


def load_audio_mapping() -> dict[str, str]:
    """Load user->audio mapping from JSON file."""
    mapping_path = Path(AUDIO_MAPPING_PATH)
    if not mapping_path.exists():
        logger.debug("Audio mapping file not found: %s", AUDIO_MAPPING_PATH)
        return {}
    try:
        with open(mapping_path, encoding="utf-8") as f:
            mapping = json.load(f)
            # Filter out comment keys (starting with _)
            return {k: v for k, v in mapping.items() if not k.startswith("_")}
    except json.JSONDecodeError as e:
        logger.error("Invalid JSON in audio mapping file: %s", e)
        return {}
    except OSError as e:
        logger.error("Failed to read audio mapping file: %s", e)
        return {}


def load_pronunciations() -> dict[str, str]:
    """Load user ID -> pronunciation text mapping from JSON file."""
    pronunciations_path = Path(AUDIO_MAPPING_PATH).parent / "pronunciations.json"
    if not pronunciations_path.exists():
        return {}
    try:
        with open(pronunciations_path, encoding="utf-8") as f:
            mapping = json.load(f)
            # Filter out comment keys (starting with _)
            return {k: v for k, v in mapping.items() if not k.startswith("_")}
    except json.JSONDecodeError as e:
        logger.error("Invalid JSON in pronunciations file: %s", e)
        return {}
    except OSError as e:
        logger.error("Failed to read pronunciations file: %s", e)
        return {}


def get_spoken_name(user_id: int, display_name: str) -> str:
    """Get pronounceable name for TTS: check mapping, fallback to display_name."""
    pronunciations = load_pronunciations()
    entry = pronunciations.get(str(user_id))
    if entry and isinstance(entry, dict):
        return entry.get("pronunciation", display_name)
    return display_name


def get_user_audio(user_id: int) -> str | None:
    """Get audio file path for a user, or default if not mapped."""
    mapping = load_audio_mapping()
    audio_file = mapping.get(str(user_id))

    if audio_file:
        # Audio files are relative to /audio directory
        audio_dir = Path(AUDIO_MAPPING_PATH).parent
        audio_path = audio_dir / audio_file
        if audio_path.exists():
            return str(audio_path)
        logger.warning("Audio file not found for user %s: %s", user_id, audio_path)

    # Fall back to default
    if DEFAULT_WALKON_AUDIO:
        default_path = Path(DEFAULT_WALKON_AUDIO)
        if default_path.exists():
            return str(default_path)
        logger.warning("Default audio file not found: %s", DEFAULT_WALKON_AUDIO)

    return None


def generate_tts_audio(text: str) -> str | None:
    """Generate TTS audio using Kokoro TTS API, fallback to espeak."""
    # Try Kokoro TTS first if configured
    if KOKORO_TTS_URL:
        result = _generate_kokoro_audio(text)
        if result:
            return result
        logger.warning("Kokoro TTS failed, falling back to espeak")

    return _generate_espeak_audio(text)


def _generate_kokoro_audio(text: str) -> str | None:
    """Generate TTS audio using Kokoro TTS API."""
    import requests

    try:
        response = requests.post(
            f"{KOKORO_TTS_URL}/v1/audio/speech",
            json={
                "model": "kokoro",
                "voice": KOKORO_TTS_VOICE,
                "input": text,
                "response_format": "wav",
            },
            timeout=30,
        )

        if response.status_code == 200:
            fd, temp_path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            with open(temp_path, "wb") as f:
                f.write(response.content)
            logger.info("Generated Kokoro TTS audio for: %s", text)
            return temp_path

        logger.warning("Kokoro TTS returned status %s", response.status_code)
        return None

    except requests.RequestException as e:
        logger.warning("Kokoro TTS unavailable: %s", e)
        return None


def _generate_espeak_audio(text: str) -> str | None:
    """Fallback TTS using espeak."""
    if not shutil.which("espeak"):
        logger.warning("espeak not found - TTS fallback unavailable")
        return None

    try:
        fd, temp_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)

        result = subprocess.run(
            ["espeak", "-w", temp_path, "-s", "150", text],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode != 0:
            logger.error("espeak failed: %s", result.stderr)
            Path(temp_path).unlink(missing_ok=True)
            return None

        logger.debug("Generated espeak TTS audio: %s", temp_path)
        return temp_path

    except subprocess.TimeoutExpired:
        logger.error("espeak timed out")
        return None
    except Exception as e:
        logger.exception("Failed to generate espeak TTS audio: %s", e)
        return None


@bot.event
async def on_ready() -> None:
    """Called when the bot successfully connects to Discord."""
    logger.info("Bot logged in as %s", bot.user)
    logger.info("Command prefix: !")
    logger.info("Announcement channel ID: %s", ANNOUNCEMENT_CHANNEL_ID)
    logger.info("Audio mapping path: %s", AUDIO_MAPPING_PATH)
    logger.info("TTS fallback: %s", "enabled" if TTS_FALLBACK_ENABLED else "disabled")
    if KOKORO_TTS_URL:
        logger.info("Kokoro TTS: %s (voice: %s)", KOKORO_TTS_URL, KOKORO_TTS_VOICE)
    else:
        logger.info("Kokoro TTS: disabled (using espeak fallback)")
    if TTS_FALLBACK_ENABLED and not KOKORO_TTS_URL and not shutil.which("espeak"):
        logger.warning("TTS enabled but neither Kokoro nor espeak available")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    """Handle voice state changes - announce when users join voice channels."""
    # Check if member actually joined a channel (not just muted/deafened)
    if before.channel is None and after.channel is not None:
        await handle_voice_join(member, after)

    # Clear announcement flag when user leaves
    elif before.channel is not None and after.channel is None:
        guild_announced = announced_users[member.guild.id]
        guild_announced.discard(member.id)


async def handle_voice_join(
    member: discord.Member,
    after: discord.VoiceState,
) -> None:
    """Handle a user joining a voice channel."""
    # Skip if configuration incomplete
    if ANNOUNCEMENT_CHANNEL_ID is None:
        return

    # Skip bot joins
    if member.bot:
        return

    # We know channel is not None because this is called on join
    voice_channel = after.channel
    if voice_channel is None:
        return

    # Skip if already announced in this session (per-guild)
    guild_announced = announced_users[member.guild.id]
    if member.id in guild_announced:
        return

    try:
        # Send text announcement if enabled
        if TEXT_ANNOUNCEMENTS_ENABLED:
            channel = bot.get_channel(ANNOUNCEMENT_CHANNEL_ID)
            if channel is not None and isinstance(channel, discord.TextChannel):
                embed = discord.Embed(
                    title="🎙️ Voice Channel Join",
                    description=f"{member.mention} joined {voice_channel.mention}",
                    color=discord.Color.green(),
                )
                if member.avatar:
                    embed.set_thumbnail(url=member.avatar.url)
                embed.add_field(
                    name="Member",
                    value=member.display_name,
                    inline=True,
                )
                embed.add_field(
                    name="Channel",
                    value=voice_channel.name,
                    inline=True,
                )
                await channel.send(embed=embed)
            else:
                logger.warning("Announcement channel %s not found", ANNOUNCEMENT_CHANNEL_ID)

        # Play walk-on audio if configured for this user
        audio_path = get_user_audio(member.id)
        is_temp_file = False

        # TTS fallback if no audio configured
        if audio_path is None and TTS_FALLBACK_ENABLED:
            spoken_name = get_spoken_name(member.id, member.display_name)
            tts_text = get_random_greeting(spoken_name)
            audio_path = generate_tts_audio(tts_text)
            is_temp_file = True

        if audio_path:
            await play_walkon_audio(member, voice_channel, audio_path, cleanup=is_temp_file)

        # Mark user as announced for this guild
        guild_announced.add(member.id)
        logger.info("Announced %s joining %s", member.name, voice_channel.name)

    except discord.DiscordException as e:
        logger.exception("Discord error announcing join: %s", e)
    except Exception as e:
        logger.exception("Unexpected error announcing join: %s", e)


async def play_walkon_audio(
    member: discord.Member,
    voice_channel: discord.abc.Connectable,
    audio_path: str,
    cleanup: bool = False,
) -> None:
    """Join voice channel, play audio, then disconnect.

    Args:
        member: The Discord member who joined
        voice_channel: The voice channel to join
        audio_path: Path to the audio file to play
        cleanup: If True, delete the audio file after playback (for temp TTS files)
    """
    try:
        # Check if bot is already in a voice channel in this guild
        existing_vc = discord.utils.get(bot.voice_clients, guild=member.guild)

        vc: discord.VoiceClient
        if existing_vc is not None and isinstance(existing_vc, discord.VoiceClient):
            if existing_vc.is_connected():
                # Move to the new channel if different
                if existing_vc.channel != voice_channel:
                    await existing_vc.move_to(voice_channel)  # type: ignore[arg-type]
                vc = existing_vc
            else:
                vc = await voice_channel.connect()  # type: ignore[assignment]
        else:
            vc = await voice_channel.connect()  # type: ignore[assignment]

        # Create audio source with optional silence padding
        audio_source = discord.FFmpegPCMAudio(audio_path, options=get_ffmpeg_options())

        # Define callback for after playback
        def after_playback(error: Exception | None) -> None:
            if error:
                logger.error("Playback error: %s", error)
            # Clean up temp file if requested
            if cleanup:
                try:
                    Path(audio_path).unlink(missing_ok=True)
                    logger.debug("Cleaned up temp audio file: %s", audio_path)
                except Exception as e:
                    logger.warning("Failed to clean up temp file %s: %s", audio_path, e)
            # Schedule disconnect in the event loop
            asyncio.run_coroutine_threadsafe(vc.disconnect(force=False), bot.loop)

        # Play audio if not already playing
        if not vc.is_playing():
            vc.play(audio_source, after=after_playback)
            logger.info("Playing walk-on audio for %s: %s", member.name, audio_path)

    except discord.ClientException as e:
        logger.error("Discord client error playing audio: %s", e)
        if cleanup:
            Path(audio_path).unlink(missing_ok=True)
    except Exception as e:
        logger.exception("Error playing walk-on audio: %s", e)
        if cleanup:
            Path(audio_path).unlink(missing_ok=True)


@bot.command(name="config")
async def config_command(ctx: commands.Context) -> None:
    """Display current configuration."""
    embed = discord.Embed(
        title="Bot Configuration",
        color=discord.Color.blue(),
    )
    embed.add_field(
        name="Announcement Channel ID",
        value=f"`{ANNOUNCEMENT_CHANNEL_ID}`" if ANNOUNCEMENT_CHANNEL_ID else "❌ Not configured",
        inline=False,
    )

    # Check audio mapping
    mapping = load_audio_mapping()
    mapping_status = f"✓ {len(mapping)} user(s) configured" if mapping else "❌ No mappings"
    embed.add_field(
        name="Audio Mapping",
        value=f"`{AUDIO_MAPPING_PATH}`\n{mapping_status}",
        inline=False,
    )

    # Check default audio
    if DEFAULT_WALKON_AUDIO and Path(DEFAULT_WALKON_AUDIO).exists():
        default_status = f"✓ `{DEFAULT_WALKON_AUDIO}`"
    else:
        default_status = "❌ Not configured"
    embed.add_field(
        name="Default Walk-on Audio",
        value=default_status,
        inline=False,
    )

    # Check TTS configuration
    if TTS_FALLBACK_ENABLED:
        if KOKORO_TTS_URL:
            tts_status = f"✓ Kokoro TTS\n`{KOKORO_TTS_URL}`\nVoice: `{KOKORO_TTS_VOICE}`"
        elif shutil.which("espeak"):
            tts_status = "✓ espeak (fallback)"
        else:
            tts_status = "⚠️ Enabled but no TTS available"
    else:
        tts_status = "❌ Disabled"
    embed.add_field(
        name="TTS",
        value=f"{tts_status}\n_Random greeting for unmapped users_",
        inline=False,
    )

    embed.set_footer(text="Configure via .env file or environment variables")
    await ctx.send(embed=embed)


@bot.command(name="status")
async def status_command(ctx: commands.Context) -> None:
    """Check bot status."""
    embed = discord.Embed(
        title="Bot Status",
        color=discord.Color.green(),
    )
    embed.add_field(
        name="Status",
        value="🟢 Online",
        inline=False,
    )
    embed.add_field(
        name="Latency",
        value=f"{bot.latency * 1000:.2f}ms",
        inline=False,
    )
    embed.add_field(
        name="Servers",
        value=str(len(bot.guilds)),
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command(name="test")
async def test_command(ctx: commands.Context) -> None:
    """Test announcement (requires configuration)."""
    if ANNOUNCEMENT_CHANNEL_ID is None:
        await ctx.send(
            "❌ Announcement channel not configured. "
            "Set ANNOUNCEMENT_CHANNEL_ID environment variable."
        )
        return

    channel = bot.get_channel(ANNOUNCEMENT_CHANNEL_ID)
    if channel is None or not isinstance(channel, discord.TextChannel):
        await ctx.send(
            f"❌ Announcement channel {ANNOUNCEMENT_CHANNEL_ID} not found or not a text channel."
        )
        return
    announcement_channel = channel

    try:
        embed = discord.Embed(
            title="🎙️ Test Announcement",
            description=f"This is a test announcement for {ctx.author.mention}",
            color=discord.Color.gold(),
        )
        if ctx.author.avatar:
            embed.set_thumbnail(url=ctx.author.avatar.url)

        await announcement_channel.send(embed=embed)
        await ctx.send("✓ Test announcement sent!")

    except discord.DiscordException as e:
        await ctx.send(f"❌ Discord error: {e}")


@bot.command(name="myaudio")
async def myaudio_command(ctx: commands.Context) -> None:
    """Check if you have a walk-on audio configured."""
    mapping = load_audio_mapping()
    user_audio = mapping.get(str(ctx.author.id))

    if user_audio:
        audio_dir = Path(AUDIO_MAPPING_PATH).parent
        audio_path = audio_dir / user_audio
        if audio_path.exists():
            await ctx.send(f"✓ Your walk-on audio: `{user_audio}`")
        else:
            await ctx.send(f"⚠️ Audio configured but file not found: `{user_audio}`")
    else:
        if TTS_FALLBACK_ENABLED:
            await ctx.send(
                f"ℹ️ No custom walk-on audio configured.\n"
                f"TTS fallback will announce you with a random greeting.\n"
                f"Your user ID: `{ctx.author.id}` (for custom audio setup)"
            )
        else:
            await ctx.send(
                f"❌ No walk-on audio configured for you.\n"
                f"Your user ID: `{ctx.author.id}`\n"
                f"Ask an admin to add you to `audio_mapping.json`"
            )


# Main execution
if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_TOKEN")

    if TOKEN is None:
        logger.error("DISCORD_TOKEN environment variable is required")
        print("\nCreate a .env file with:")
        print("  DISCORD_TOKEN=your_bot_token_here")
        print("  ANNOUNCEMENT_CHANNEL_ID=your_channel_id")
        sys.exit(1)

    assert TOKEN is not None  # mypy/ty: narrowed by sys.exit above
    try:
        bot.run(TOKEN)
    except discord.LoginFailure:
        logger.error("Invalid Discord token")
        sys.exit(1)
    except Exception as e:
        logger.exception("Failed to start bot: %s", e)
        print("\nMake sure you have:")
        print("1. A valid Discord bot token in DISCORD_TOKEN env var")
        print("2. discord.py installed: uv sync")
        print("3. FFmpeg installed on your system")
        sys.exit(1)
