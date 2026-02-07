"""Discord bot that announces voice channel joins with per-user walk-on audio."""

import asyncio
import contextlib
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
from aiohttp import web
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

# TTS API configuration (OpenAI-compatible: Kokoro, Qwen3-TTS, etc.)
TTS_API_URL = os.getenv("TTS_API_URL", "")
TTS_API_VOICE = os.getenv("TTS_API_VOICE", "af_bella")
TTS_API_MODEL = os.getenv("TTS_API_MODEL", "kokoro")

# Text announcement toggle
_text_env = os.getenv("TEXT_ANNOUNCEMENTS_ENABLED", "true").lower()
TEXT_ANNOUNCEMENTS_ENABLED = _text_env in ("true", "1", "yes")

# Audio padding (silence before/after playback in milliseconds)
AUDIO_PADDING_START_MS = get_int_env("AUDIO_PADDING_START_MS") or 300
AUDIO_PADDING_END_MS = get_int_env("AUDIO_PADDING_END_MS") or 300


def _get_float_env(name: str, default: float, min_val: float = 0.0, max_val: float = 1.0) -> float:
    """Parse float env var with range validation."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        val = float(raw)
        if not min_val <= val <= max_val:
            logger.warning(
                "%s must be %s-%s, got %s, using %s",
                name, min_val, max_val, raw, default,
            )
            return default
        return val
    except ValueError:
        logger.warning("Invalid %s: %r, using %s", name, raw, default)
        return default


AUDIO_PLAY_CHANCE = _get_float_env("AUDIO_PLAY_CHANCE", 0.75)

# Bot setup with necessary intents
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Track who's already announced per guild to avoid spam
announced_users: dict[int, set[int]] = defaultdict(set)

# Queue infrastructure for batched announcements
# Key: guild_id -> Queue of (members, voice_channel, audio_path, cleanup, measurements)
audio_queues: dict[int, asyncio.Queue] = {}
queue_consumers: dict[int, asyncio.Task] = {}

# Batching state - key: (guild_id, channel_id) for multi-channel safety
PendingBatch = list[tuple[discord.Member, discord.VoiceChannel]]
pending_batches: dict[tuple[int, int], PendingBatch] = {}
batch_timers: dict[tuple[int, int], asyncio.Task] = {}

# Pre-connect tasks - key: guild_id -> Task that resolves to VoiceClient
_voice_connect_tasks: dict[int, asyncio.Task] = {}

# Two-pass loudnorm cache: audio_path -> {input_i, input_tp, input_lra, input_thresh}
_loudnorm_cache: dict[str, dict[str, str]] = {}
LOUDNORM_ANALYSIS_TIMEOUT = 0.5

# Batching configuration
BATCH_WINDOW_SECONDS = _get_float_env("BATCH_WINDOW_SECONDS", 0.75, min_val=0.1, max_val=10.0)
IDLE_DISCONNECT_SECONDS = 5.0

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


# Multi-user greeting templates for batched announcements
MULTI_GREETING_TEMPLATES = [
    "{names} have arrived",
    "{names} just showed up",
    "Welcome {names}",
    "{names} have entered the chat",
    "{names} have joined the party",
    "Everyone welcome {names}",
    "{names} are in the building",
    "Make way for {names}",
    "{names} reporting for duty",
    "{names} have logged on",
]


def get_batch_greeting(names: list[str]) -> str:
    """Get greeting for one or more users."""
    if not names:
        return ""  # Defensive: caller should check, but don't crash
    if len(names) == 1:
        return get_random_greeting(names[0])
    elif len(names) == 2:
        formatted = f"{names[0]} and {names[1]}"
    else:
        formatted = f"{', '.join(names[:-1])}, and {names[-1]}"
    template = random.choice(MULTI_GREETING_TEMPLATES)
    return template.format(names=formatted)


def _validate_loudnorm_values(measurements: dict[str, str]) -> bool:
    """Validate that all loudnorm measurement values are numeric (safe for ffmpeg filter)."""
    try:
        for v in measurements.values():
            float(v)
        return True
    except (ValueError, TypeError):
        return False


def get_ffmpeg_options(loudnorm_measurements: dict[str, str] | None = None) -> str | None:
    """Build FFmpeg options for loudness normalization and silence padding.

    If loudnorm_measurements is provided, uses two-pass (measured) loudnorm.
    Otherwise falls back to single-pass (estimated) loudnorm.
    """
    filters = []
    if AUDIO_PADDING_START_MS > 0:
        filters.append(f"adelay=delays={AUDIO_PADDING_START_MS}:all=1")
    if loudnorm_measurements and _validate_loudnorm_values(loudnorm_measurements):
        # Two-pass: apply exact correction from pass-1 measurements
        m = loudnorm_measurements
        filters.append(
            f"loudnorm=I=-30:TP=-1.5:LRA=11"
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":linear=true"
        )
    else:
        # Single-pass: estimate on-the-fly (used for TTS and cache misses)
        filters.append("loudnorm=I=-30:TP=-1.5:LRA=11")
    # Hard limiter safety net for edge cases (very short clips, extreme transients)
    filters.append("alimiter=limit=0.9")
    if AUDIO_PADDING_END_MS > 0:
        filters.append(f"apad=pad_dur={AUDIO_PADDING_END_MS}ms")
    return f'-af "{",".join(filters)}"' if filters else None


async def _run_loudnorm_analysis(audio_path: str) -> dict[str, str] | None:
    """Run ffmpeg loudnorm pass 1 and cache the measurements."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-i", audio_path,
            "-af", "loudnorm=I=-30:TP=-1.5:LRA=11:print_format=json",
            "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        output = stderr.decode(errors="replace")
        # loudnorm prints JSON block at end of stderr
        json_start = output.rfind("{")
        json_end = output.rfind("}") + 1
        if json_start == -1 or json_end <= json_start:
            logger.warning("No loudnorm JSON in ffmpeg output for %s", audio_path)
            return None
        data = json.loads(output[json_start:json_end])
        measurements = {
            "input_i": data["input_i"],
            "input_tp": data["input_tp"],
            "input_lra": data["input_lra"],
            "input_thresh": data["input_thresh"],
        }
        _loudnorm_cache[audio_path] = measurements
        return measurements
    except (json.JSONDecodeError, KeyError) as e:
        logger.warning("Failed to parse loudnorm output for %s: %s", audio_path, e)
        return None
    except Exception as e:
        logger.warning("Loudnorm analysis failed for %s: %s", audio_path, e)
        return None


async def analyze_loudness(audio_path: str) -> dict[str, str] | None:
    """Get loudnorm measurements for an audio file (cached, with timeout fallback)."""
    audio_path = str(Path(audio_path).resolve())  # noqa: ASYNC240
    cached = _loudnorm_cache.get(audio_path)
    if cached is not None:
        return cached
    try:
        return await asyncio.wait_for(
            _run_loudnorm_analysis(audio_path),
            timeout=LOUDNORM_ANALYSIS_TIMEOUT,
        )
    except TimeoutError:
        logger.warning("Loudnorm analysis timed out for %s, using single-pass", audio_path)
        return None


async def _warmup_loudnorm_cache() -> None:
    """Pre-analyze all mapped audio files at startup (no timeout)."""
    mapping = load_audio_mapping()
    audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
    paths: set[str] = set()
    for audio_files in mapping.values():
        if isinstance(audio_files, str):
            audio_files = [audio_files]
        for f in audio_files:
            p = (audio_dir / f).resolve()
            if not p.is_relative_to(audio_dir):
                logger.warning("Skipping path outside audio dir in mapping: %s", f)
                continue
            if p.exists():
                paths.add(str(p))
    if not paths:
        return
    for path in paths:
        await _run_loudnorm_analysis(path)
    logger.info("Pre-analyzed %d files for loudnorm", len(paths))


def _load_json_mapping(path: Path) -> dict:
    """Load JSON file and filter out comment keys (starting with _)."""
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            mapping = json.load(f)
            return {k: v for k, v in mapping.items() if not k.startswith("_")}
    except json.JSONDecodeError as e:
        logger.error("Invalid JSON in %s: %s", path, e)
        return {}
    except OSError as e:
        logger.error("Failed to read %s: %s", path, e)
        return {}


def load_audio_mapping() -> dict[str, str | list[str]]:
    """Load user->audio mapping from JSON file. Values can be string or list."""
    return _load_json_mapping(Path(AUDIO_MAPPING_PATH))


def load_pronunciations() -> dict[str, str]:
    """Load user ID -> pronunciation text mapping from JSON file."""
    return _load_json_mapping(Path(AUDIO_MAPPING_PATH).parent / "pronunciations.json")


def get_spoken_name(user_id: int, display_name: str) -> str:
    """Get pronounceable name for TTS: check mapping, fallback to display_name."""
    pronunciations = load_pronunciations()
    entry = pronunciations.get(str(user_id))
    if entry and isinstance(entry, dict):
        return entry.get("pronunciation", display_name)
    return display_name


def get_user_audio(user_id: int, *, skip_chance: bool = False) -> str | None:
    """Get audio file path for a user, with random selection and chance-based skip.

    If user has mapped audio files (list or single string):
    - Random selection from list of valid (existing) files
    - Chance-based skip to TTS (only if TTS fallback is enabled)
    Falls back to DEFAULT_WALKON_AUDIO if no valid custom audio.

    Args:
        skip_chance: If True, skip the random chance roll and always return audio.
    """
    mapping = load_audio_mapping()
    audio_files = mapping.get(str(user_id))

    if audio_files:
        # Normalize to list
        if isinstance(audio_files, str):
            audio_files = [audio_files]

        # Filter to existing files
        audio_dir = Path(AUDIO_MAPPING_PATH).parent
        valid_files = [f for f in audio_files if (audio_dir / f).exists()]

        if valid_files:
            # Apply chance-based skip only if TTS fallback is available
            if not skip_chance and TTS_FALLBACK_ENABLED and random.random() >= AUDIO_PLAY_CHANCE:
                logger.debug("Skipped custom audio by chance for user %s", user_id)
                return None  # Will fall through to TTS

            chosen = random.choice(valid_files)
            return str(audio_dir / chosen)
        else:
            logger.warning("No valid audio files found for user %s", user_id)

    # Fall back to default
    if DEFAULT_WALKON_AUDIO:
        default_path = Path(DEFAULT_WALKON_AUDIO)
        if default_path.exists():
            return str(default_path)
        logger.warning("Default audio file not found: %s", DEFAULT_WALKON_AUDIO)

    return None


def generate_tts_audio(text: str) -> str | None:
    """Generate TTS audio using TTS API, fallback to espeak."""
    # Try TTS API first if configured
    if TTS_API_URL:
        result = _generate_tts_api_audio(text)
        if result:
            return result
        logger.warning("TTS API failed, falling back to espeak")

    return _generate_espeak_audio(text)


def _generate_tts_api_audio(text: str) -> str | None:
    """Generate TTS audio using OpenAI-compatible TTS API."""
    import requests

    try:
        response = requests.post(
            f"{TTS_API_URL}/v1/audio/speech",
            json={
                "model": TTS_API_MODEL,
                "voice": TTS_API_VOICE,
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
            logger.info("Generated TTS API audio for: %s", text)
            return temp_path

        logger.warning("TTS API returned status %s", response.status_code)
        return None

    except requests.RequestException as e:
        logger.warning("TTS API unavailable: %s", e)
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


# =============================================================================
# Queue Infrastructure for Batched Announcements
# =============================================================================


def _cleanup_temp_audio(audio_path: str) -> None:
    """Clean up a temporary audio file."""
    try:
        Path(audio_path).unlink(missing_ok=True)
        logger.debug("Cleaned up temp audio file: %s", audio_path)
    except Exception as e:
        logger.warning("Failed to clean up temp file %s: %s", audio_path, e)


def get_voice_client(guild: discord.Guild) -> discord.VoiceClient | None:
    """Get the bot's voice client for a guild."""
    return discord.utils.get(bot.voice_clients, guild=guild)  # type: ignore[return-value]


def ensure_queue_consumer(guild_id: int) -> None:
    """Ensure a queue and consumer task exist for a guild."""
    if guild_id not in audio_queues:
        audio_queues[guild_id] = asyncio.Queue()
        task = asyncio.create_task(audio_queue_consumer(guild_id))
        queue_consumers[guild_id] = task
        logger.debug("Started audio queue consumer for guild %s", guild_id)


async def audio_queue_consumer(guild_id: int) -> None:
    """Background task that processes audio queue for a guild.

    Handles voice connection lifecycle with idle disconnect.
    """
    queue = audio_queues[guild_id]
    idle_task: asyncio.Task | None = None

    async def idle_disconnect(guild: discord.Guild) -> None:
        """Disconnect after idle timeout if queue stays empty."""
        await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
        vc = get_voice_client(guild)
        if vc and vc.is_connected() and not vc.is_playing() and queue.empty():
            await vc.disconnect(force=False)
            logger.debug("Disconnected from voice after idle timeout (guild %s)", guild_id)

    while True:
        try:
            # Wait for next item with timeout to check idle
            try:
                item = await asyncio.wait_for(queue.get(), timeout=1.0)
            except TimeoutError:
                continue

            # Cancel any pending idle disconnect
            if idle_task and not idle_task.done():
                idle_task.cancel()
                idle_task = None

            # Skip keep-alive sentinels (used to cancel idle disconnect)
            if item is None:
                queue.task_done()
                continue

            members, voice_channel, audio_path, cleanup, measurements = item

            try:
                await play_queued_audio(members, voice_channel, audio_path, cleanup, measurements)
            except Exception as e:
                logger.exception("Error playing queued audio: %s", e)
                # Clean up temp file on error
                if cleanup:
                    _cleanup_temp_audio(audio_path)
            finally:
                queue.task_done()

            # Start idle disconnect timer if queue is empty
            if queue.empty():
                idle_task = asyncio.create_task(idle_disconnect(voice_channel.guild))

        except asyncio.CancelledError:
            logger.debug("Audio queue consumer cancelled for guild %s", guild_id)
            break
        except Exception as e:
            logger.exception("Unexpected error in queue consumer (guild %s): %s", guild_id, e)
            # Continue running despite errors


async def play_queued_audio(
    members: list[discord.Member],
    voice_channel: discord.VoiceChannel,
    audio_path: str,
    cleanup: bool = False,
    loudnorm_measurements: dict[str, str] | None = None,
) -> None:
    """Play audio from queue. Serialization handled by queue consumer."""
    guild = voice_channel.guild

    # For test audio (no members), skip member validation
    if members:
        # Re-check that at least one member is still in the target channel
        valid_members = [m for m in members if m.voice and m.voice.channel == voice_channel]
        if not valid_members:
            logger.debug("Skipping audio - no members still in channel")
            if cleanup:
                _cleanup_temp_audio(audio_path)
            return

    try:
        # Get or create voice client — await pre-connect task if one is in-flight
        vc = get_voice_client(guild)
        connect_task = _voice_connect_tasks.pop(guild.id, None)

        if vc is None or not vc.is_connected():
            if connect_task:
                try:
                    vc = connect_task.result() if connect_task.done() else await connect_task
                except BaseException as e:
                    logger.debug("Pre-connect task failed, connecting directly: %s", e)
                    # Pre-connect may have succeeded despite the error (stale client)
                    vc = get_voice_client(guild)
                    if vc is None or not vc.is_connected():
                        vc = await voice_channel.connect()
            else:
                vc = await voice_channel.connect()

        # Ensure we're in the right channel (user may have switched after pre-connect)
        if vc.channel != voice_channel:
            await vc.move_to(voice_channel)

        # vc is guaranteed non-None at this point
        assert vc is not None

        # Play with completion event
        done = asyncio.Event()

        def after_playback(error: Exception | None) -> None:
            if error:
                logger.error("Playback error: %s", error)
            if cleanup:
                _cleanup_temp_audio(audio_path)
            bot.loop.call_soon_threadsafe(done.set)

        audio_source = discord.FFmpegPCMAudio(
            audio_path, options=get_ffmpeg_options(loudnorm_measurements),
            before_options="-loglevel error",
        )
        vc.play(audio_source, after=after_playback)

        if members:
            member_names = ", ".join(m.name for m in members)
            logger.info("Playing queued audio for %s: %s", member_names, audio_path)
        else:
            logger.info("Playing test audio: %s", audio_path)

        await done.wait()

    except discord.ClientException as e:
        logger.error("Discord client error playing audio: %s", e)
        if cleanup:
            _cleanup_temp_audio(audio_path)
    except Exception as e:
        logger.exception("Error in play_queued_audio: %s", e)
        if cleanup:
            _cleanup_temp_audio(audio_path)


def queue_audio(
    guild_id: int,
    members: list[discord.Member],
    voice_channel: discord.VoiceChannel,
    audio_path: str,
    cleanup: bool = False,
    loudnorm_measurements: dict[str, str] | None = None,
) -> None:
    """Add audio to guild queue. Non-blocking."""
    ensure_queue_consumer(guild_id)
    audio_queues[guild_id].put_nowait(
        (members, voice_channel, audio_path, cleanup, loudnorm_measurements)
    )


async def play_walkon_for_user(
    member: discord.Member,
    voice_channel: discord.VoiceChannel,
    *,
    skip_chance: bool = False,
    validate_presence: bool = True,
) -> str:
    """Queue single-user walk-on audio (custom file or TTS fallback).

    Returns status: "audio", "tts", "tts_failed", or "none".
    """
    guild_id = member.guild.id
    members = [member] if validate_presence else []
    audio_path = get_user_audio(member.id, skip_chance=skip_chance)
    if audio_path:
        measurements = await analyze_loudness(audio_path)
        queue_audio(
            guild_id, members, voice_channel, audio_path,
            cleanup=False, loudnorm_measurements=measurements,
        )
        return "audio"
    if TTS_FALLBACK_ENABLED:
        name = get_spoken_name(member.id, member.display_name)
        tts_text = get_random_greeting(name)
        audio_path = generate_tts_audio(tts_text)
        if audio_path:
            queue_audio(guild_id, members, voice_channel, audio_path, cleanup=True)
            return "tts"
        return "tts_failed"
    return "none"


def play_tts_text(voice_channel: discord.VoiceChannel, text: str) -> bool:
    """Generate and queue TTS for arbitrary text. Returns True on success."""
    audio_path = generate_tts_audio(text)
    if not audio_path:
        return False
    queue_audio(voice_channel.guild.id, [], voice_channel, audio_path, cleanup=True)
    return True


async def flush_batch(guild_id: int, channel_id: int) -> None:
    """Flush pending batch to queue after timer expires.

    Batching logic:
    - Multiple users arriving together → always batched TTS for everyone
    - Single user → chance-based custom audio or TTS
    """
    batch_key = (guild_id, channel_id)
    batch = pending_batches.pop(batch_key, [])
    batch_timers.pop(batch_key, None)

    if not batch:
        return

    # Get voice channel from first entry (all should be same channel)
    voice_channel = batch[0][1]

    # Filter to users still in the target voice channel
    valid = [(m, vc) for m, vc in batch if m.voice and m.voice.channel == vc]
    if not valid:
        logger.debug("Batch flush: no members still in channel")
        # Cancel pre-connect if everyone left before it completed
        connect_task = _voice_connect_tasks.pop(voice_channel.guild.id, None)
        if connect_task and not connect_task.done():
            connect_task.cancel()
        # Disconnect if we pre-connected but everyone left
        vc = get_voice_client(voice_channel.guild)
        if vc and vc.is_connected() and vc.channel == voice_channel and not vc.is_playing():
            await vc.disconnect(force=False)
            logger.debug("Disconnected pre-connect (no valid members)")
        return

    members = [m for m, _ in valid]

    # Multiple users → always batched TTS announcement
    if len(members) > 1:
        if TTS_FALLBACK_ENABLED:
            names = [get_spoken_name(m.id, m.display_name) for m in members]
            tts_text = get_batch_greeting(names)
            audio_path = generate_tts_audio(tts_text)
            if audio_path:
                queue_audio(guild_id, members, voice_channel, audio_path, cleanup=True)
                logger.debug("Queued batched TTS for %d users: %s", len(members), tts_text)
            else:
                user_names = ", ".join(m.name for m in members)
                logger.warning("TTS generation failed for batch: %s", user_names)
        else:
            logger.debug("Batch of %d users but TTS disabled, skipping", len(members))
        return

    # Single user → chance-based custom audio or TTS
    member = members[0]
    result = await play_walkon_for_user(member, voice_channel)
    if result == "audio":
        logger.debug("Queued custom audio for %s", member.name)
    elif result == "tts":
        logger.debug("Queued TTS for %s", member.name)
    elif result == "tts_failed":
        logger.warning("TTS generation failed for %s", member.name)


async def _batch_timer(guild_id: int, channel_id: int) -> None:
    """Wait then flush the batch. Fixed window - doesn't reset on new joins."""
    await asyncio.sleep(BATCH_WINDOW_SECONDS)
    await flush_batch(guild_id, channel_id)


def cancel_guild_timers(guild_id: int) -> None:
    """Cancel all batch timers for a guild."""
    keys_to_remove = [k for k in batch_timers if k[0] == guild_id]
    for key in keys_to_remove:
        timer = batch_timers.pop(key, None)
        if timer and not timer.done():
            timer.cancel()


def cleanup_guild(guild_id: int) -> None:
    """Clean up all state for a guild (on leave/remove)."""
    # Cancel pre-connect task
    connect_task = _voice_connect_tasks.pop(guild_id, None)
    if connect_task and not connect_task.done():
        connect_task.cancel()

    # Cancel timers
    cancel_guild_timers(guild_id)

    # Clear pending batches
    keys_to_remove = [k for k in pending_batches if k[0] == guild_id]
    for key in keys_to_remove:
        pending_batches.pop(key, None)

    # Stop queue consumer
    consumer = queue_consumers.pop(guild_id, None)
    if consumer and not consumer.done():
        consumer.cancel()

    # Remove queue
    audio_queues.pop(guild_id, None)

    # Clear announced users
    announced_users.pop(guild_id, None)

    logger.debug("Cleaned up state for guild %s", guild_id)


# HTTP server for test audio endpoint (localhost only)
TEST_AUDIO_PORT = 8765


async def handle_test_audio(request: web.Request) -> web.Response:
    """Handle /test-audio endpoint for CLI-triggered audio playback.

    Query params:
        channel: Voice channel ID (required)
        text: TTS text to speak (default: "Test audio")
        user: User ID to play their walk-on audio instead of TTS
    """
    try:
        channel_id = int(request.query.get("channel", "0"))
        user_id_str = request.query.get("user", "")
        user_id = int(user_id_str) if user_id_str else None
        text = request.query.get("text", "Test audio")
    except ValueError:
        return web.json_response({"error": "Invalid channel or user ID"}, status=400)

    if not channel_id:
        return web.json_response({"error": "channel parameter required"}, status=400)

    # Find the channel
    channel = bot.get_channel(channel_id)
    if channel is None:
        return web.json_response({"error": f"Channel {channel_id} not found"}, status=404)

    if not isinstance(channel, discord.VoiceChannel):
        return web.json_response({"error": "Channel is not a voice channel"}, status=400)

    # Get audio: user's walk-on (with TTS fallback) or custom TTS text
    if user_id:
        member = channel.guild.get_member(user_id)
        if member is None:
            return web.json_response(
                {"error": f"User {user_id} not found in guild"}, status=404
            )
        result = await play_walkon_for_user(member, channel, validate_presence=False)
        if result in ("audio", "tts"):
            pass  # Queued successfully
        elif result == "tts_failed":
            return web.json_response({"error": "Failed to generate TTS audio"}, status=500)
        else:
            return web.json_response(
                {"error": f"No walk-on audio configured for user {user_id}"}, status=404
            )
        logger.info("Test audio queued: channel=%s user=%s result=%s", channel_id, user_id, result)
        return web.json_response({"status": "queued", "channel": channel_id, "user": user_id})
    else:
        if not play_tts_text(channel, text):
            return web.json_response({"error": "Failed to generate TTS audio"}, status=500)
        logger.info("Test audio queued: channel=%s text=%s", channel_id, text)
        return web.json_response({"status": "queued", "channel": channel_id, "text": text})


async def start_http_server() -> None:
    """Start the internal HTTP server for test endpoints."""
    app = web.Application()
    app.router.add_get("/test-audio", handle_test_audio)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", TEST_AUDIO_PORT)
    await site.start()
    logger.info("Test HTTP server listening on http://127.0.0.1:%d", TEST_AUDIO_PORT)


@bot.event
async def on_ready() -> None:
    """Called when the bot successfully connects to Discord."""
    logger.info("Bot logged in as %s", bot.user)
    logger.info("Command prefix: !")
    logger.info("Announcement channel ID: %s", ANNOUNCEMENT_CHANNEL_ID)
    logger.info("Audio mapping path: %s", AUDIO_MAPPING_PATH)
    logger.info("TTS fallback: %s", "enabled" if TTS_FALLBACK_ENABLED else "disabled")
    logger.info("Audio play chance: %.0f%%", AUDIO_PLAY_CHANCE * 100)
    logger.info("Batch window: %.1fs", BATCH_WINDOW_SECONDS)
    if TTS_API_URL:
        logger.info("TTS API: %s (model: %s, voice: %s)", TTS_API_URL, TTS_API_MODEL, TTS_API_VOICE)
    else:
        logger.info("TTS API: disabled (using espeak fallback)")
    if TTS_FALLBACK_ENABLED and not TTS_API_URL and not shutil.which("espeak"):
        logger.warning("TTS enabled but neither TTS API nor espeak available")

    # Initialize queue consumers for all guilds
    for guild in bot.guilds:
        ensure_queue_consumer(guild.id)
    logger.info("Initialized audio queues for %d guild(s)", len(bot.guilds))

    # Pre-analyze audio files for two-pass loudnorm
    await _warmup_loudnorm_cache()

    # Start HTTP server for test endpoints
    await start_http_server()


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    """Called when the bot joins a new guild."""
    ensure_queue_consumer(guild.id)
    logger.info("Joined guild %s, started audio queue consumer", guild.name)


@bot.event
async def on_guild_remove(guild: discord.Guild) -> None:
    """Called when the bot leaves or is removed from a guild."""
    cleanup_guild(guild.id)
    logger.info("Left guild %s, cleaned up state", guild.name)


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
    """Handle a user joining a voice channel.

    Uses batching: waits BATCH_WINDOW_SECONDS to collect simultaneous joins,
    then plays combined TTS or queues custom audio.
    """
    # Skip if configuration incomplete
    if ANNOUNCEMENT_CHANNEL_ID is None:
        return

    # Skip bot joins
    if member.bot:
        return

    # We know channel is not None because this is called on join
    voice_channel = after.channel
    if voice_channel is None or not isinstance(voice_channel, discord.VoiceChannel):
        return

    # Skip if already announced in this session (per-guild)
    guild_id = member.guild.id
    guild_announced = announced_users[guild_id]
    if member.id in guild_announced:
        return

    try:
        # Send text announcement immediately (not batched)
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

        # Add to batch - decision of custom audio vs TTS happens at flush time
        # This allows group arrivals to get batched TTS together
        channel_id = voice_channel.id
        batch_key = (guild_id, channel_id)

        if batch_key not in pending_batches:
            pending_batches[batch_key] = []

        pending_batches[batch_key].append((member, voice_channel))

        # Start timer only if not already running (fixed window)
        if batch_key not in batch_timers or batch_timers[batch_key].done():
            batch_timers[batch_key] = asyncio.create_task(
                _batch_timer(guild_id, channel_id)
            )
        logger.debug("Added %s to batch for channel %s", member.name, voice_channel.name)

        # Cancel any pending idle disconnect by sending a keep-alive sentinel
        ensure_queue_consumer(guild_id)
        audio_queues[guild_id].put_nowait(None)

        # Pre-connect to voice so bot bloop merges with user bloop
        vc = get_voice_client(member.guild)
        if (vc is None or not vc.is_connected()) and (
            guild_id not in _voice_connect_tasks or _voice_connect_tasks[guild_id].done()
        ):
            task = asyncio.create_task(voice_channel.connect())
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            _voice_connect_tasks[guild_id] = task

        # Mark user as announced for this guild
        guild_announced.add(member.id)

    except discord.DiscordException as e:
        logger.exception("Discord error announcing join: %s", e)
    except Exception as e:
        logger.exception("Unexpected error announcing join: %s", e)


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
    if DEFAULT_WALKON_AUDIO and Path(DEFAULT_WALKON_AUDIO).exists():  # noqa: ASYNC240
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
        if TTS_API_URL:
            tts_status = f"✓ TTS API ({TTS_API_MODEL})\n`{TTS_API_URL}`\nVoice: `{TTS_API_VOICE}`"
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
        # Normalize to list
        audio_files = [user_audio] if isinstance(user_audio, str) else user_audio

        # Check which files exist
        valid = [f for f in audio_files if (audio_dir / f).exists()]
        missing = [f for f in audio_files if f not in valid]

        if valid:
            chance_pct = int(AUDIO_PLAY_CHANCE * 100)
            # Build fallback description based on TTS availability
            if TTS_FALLBACK_ENABLED:
                fallback_note = f"_Plays {chance_pct}% of the time (TTS fallback otherwise)_"
            else:
                fallback_note = f"_Plays {chance_pct}% of the time_"

            if len(valid) == 1:
                await ctx.send(f"✓ Your walk-on audio: `{valid[0]}`\n{fallback_note}")
            else:
                files_list = ", ".join(f"`{f}`" for f in valid)
                await ctx.send(
                    f"✓ Your walk-on audio ({len(valid)} files): {files_list}\n"
                    f"_Random selection, plays {chance_pct}% of the time_"
                )
        if missing:
            missing_list = ", ".join(f"`{f}`" for f in missing)
            await ctx.send(f"⚠️ Files not found: {missing_list}")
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


@bot.command(name="testaudio")
async def testaudio_command(ctx: commands.Context, *, arg: str = "") -> None:
    """Test audio playback in your current voice channel.

    Usage:
        !testaudio              - Play your walk-on audio (chance-based: may play music or TTS)
        !testaudio @user        - Play a user's walk-on audio (chance-based)
        !testaudio music [@user] - Always play the audio file, skip chance roll
        !testaudio tts [@user]  - Always play TTS greeting, skip chance roll
        !testaudio file <name>  - Play a specific audio file by filename
        !testaudio list         - List all audio files
        !testaudio list [@user] - List a user's configured audio files
        !testaudio Hello world  - Play TTS with custom text
    """
    # Must be in a guild with voice state
    author = ctx.author
    if not isinstance(author, discord.Member):
        await ctx.send("❌ This command only works in a server.")
        return

    if not author.voice or not author.voice.channel:
        await ctx.send("❌ You must be in a voice channel to test audio.")
        return

    voice_channel = author.voice.channel
    if not isinstance(voice_channel, discord.VoiceChannel):
        await ctx.send("❌ Must be in a regular voice channel (not a stage).")
        return

    # Parse subcommand: "music", "tts", "file", or "list" prefix
    mode: str = ""  # "", "music", "tts", "file", or "list"
    stripped = arg.strip()
    for prefix in ("music", "tts", "file", "list"):
        if stripped.lower() == prefix or stripped.lower().startswith(prefix + " "):
            mode = prefix
            arg = stripped[len(prefix):].strip()
            break

    # Resolve target user from mention or default to author
    target_user: discord.Member | None = None
    if ctx.message.mentions:
        mention = ctx.message.mentions[0]
        if isinstance(mention, discord.Member):
            target_user = mention
        arg = ""  # Clear arg if it was a mention
    elif not arg or mode:
        # No text arg (or only had mode prefix) → target is author
        target_user = author

    if mode == "list":
        # List audio files — all or for a specific user
        mapping = load_audio_mapping()
        if not mapping or not ctx.guild:
            await ctx.send("❌ No audio mappings configured")
            return
        if arg and not ctx.message.mentions:
            await ctx.send("❌ Use a mention to filter by user: `!testaudio list @user`")
            return
        if ctx.message.mentions:
            # Single user: filter mapping to just that user
            user = ctx.message.mentions[0]
            user_audio = mapping.get(str(user.id))
            if not user_audio:
                await ctx.send(f"❌ No audio configured for {user.display_name}")
                return
            mapping = {str(user.id): user_audio}
        users = await _resolve_audio_users(ctx.guild, mapping)
        total_tracks = sum(len(tracks) for _, tracks in users)
        embed = discord.Embed(
            title="Audio Library",
            color=discord.Color.purple(),
        )
        for name, tracks in users:
            embed.add_field(name=name, value="\n".join(tracks), inline=False)
        embed.set_footer(text=f"{len(users)} users \u00b7 {total_tracks} tracks")
        await ctx.send(embed=embed)
        return

    if mode == "file":
        # Play a specific audio file by name
        if not arg:
            await ctx.send("❌ Usage: `!testaudio file <filename>`")
            return
        audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
        audio_exts = (".mp3", ".wav", ".ogg", ".flac")
        # Try exact match first, then fuzzy match without extension
        audio_path = (audio_dir / arg).resolve()
        if not audio_path.is_relative_to(audio_dir):
            await ctx.send("❌ Invalid filename")
            return
        if not audio_path.is_file():
            matches = [
                f for f in audio_dir.iterdir()
                if f.is_file() and f.suffix in audio_exts and f.stem.lower() == arg.lower()
            ]
            if matches:
                audio_path = matches[0]
        if not audio_path.is_file():
            await ctx.send(f"❌ File not found: `{arg}`")
            return
        measurements = await analyze_loudness(str(audio_path))
        queue_audio(
            guild_id=ctx.guild.id,  # type: ignore[union-attr]
            members=[],
            voice_channel=voice_channel,
            audio_path=str(audio_path),
            cleanup=False,
            loudnorm_measurements=measurements,
        )
        await ctx.send(f"✓ Playing `{arg}`")
    elif mode == "music":
        # Force play audio file, skip chance roll
        assert target_user is not None
        audio_path = get_user_audio(target_user.id, skip_chance=True)
        if audio_path:
            measurements = await analyze_loudness(audio_path)
            queue_audio(
                guild_id=ctx.guild.id,  # type: ignore[union-attr]
                members=[],
                voice_channel=voice_channel,
                audio_path=audio_path,
                cleanup=False,
                loudnorm_measurements=measurements,
            )
            await ctx.send(f"✓ Playing audio file for {target_user.display_name}")
        else:
            await ctx.send(f"❌ No walk-on audio configured for {target_user.display_name}")
    elif mode == "tts":
        # Force TTS greeting, skip audio file entirely
        assert target_user is not None
        name = get_spoken_name(target_user.id, target_user.display_name)
        tts_text = get_random_greeting(name)
        audio_path = generate_tts_audio(tts_text)
        if audio_path:
            queue_audio(
                guild_id=ctx.guild.id,  # type: ignore[union-attr]
                members=[],
                voice_channel=voice_channel,
                audio_path=audio_path,
                cleanup=True,
            )
            await ctx.send(f"✓ Playing TTS for {target_user.display_name}: {tts_text}")
        else:
            await ctx.send("❌ Failed to generate TTS audio")
    elif target_user:
        # Default behavior: chance-based (may play music or fall through to TTS)
        result = await play_walkon_for_user(target_user, voice_channel, validate_presence=False)
        if result == "audio":
            await ctx.send(f"✓ Playing walk-on audio for {target_user.display_name}")
        elif result == "tts":
            await ctx.send(f"✓ Playing TTS walk-on for {target_user.display_name}")
        elif result == "tts_failed":
            await ctx.send("❌ Failed to generate TTS audio")
        else:
            await ctx.send(f"❌ No walk-on audio configured for {target_user.display_name}")
    else:
        # Play TTS with custom text
        if play_tts_text(voice_channel, arg):
            await ctx.send(f"✓ Playing TTS: {arg}")
        else:
            await ctx.send("❌ Failed to generate TTS audio")


async def _resolve_audio_users(
    guild: discord.Guild, mapping: dict[str, str | list[str]],
) -> list[tuple[str, list[str]]]:
    """Resolve user IDs to display names and normalize file lists."""
    results = []
    for user_id, audio_files in mapping.items():
        if isinstance(audio_files, str):
            audio_files = [audio_files]
        member = guild.get_member(int(user_id))
        if not member:
            with contextlib.suppress(discord.NotFound):
                member = await guild.fetch_member(int(user_id))
        name = member.display_name if member else f"Unknown ({user_id})"
        stems = [Path(f).stem for f in audio_files]
        results.append((name, stems))
    return results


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
