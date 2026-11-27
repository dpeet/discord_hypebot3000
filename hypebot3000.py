"""Discord bot that announces voice channel joins with per-user walk-on audio."""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import random
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import cast

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks

from music import MusicMixer, SendspinMusicPlayer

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

# Qwen3-TTS with custom voice (primary TTS — sports-caster announcer)
QWEN_TTS_URL = os.getenv("QWEN_TTS_URL", "")
QWEN_TTS_VOICE = os.getenv("QWEN_TTS_VOICE", "sports-caster")
QWEN_TTS_MODEL = os.getenv("QWEN_TTS_MODEL", "qwen3-tts")

# Kokoro TTS (secondary TTS fallback)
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


# Weighted random audio type selection (must sum to ~1.0, normalized at use)
AUDIO_WEIGHT_CUSTOM = _get_float_env("AUDIO_WEIGHT_CUSTOM", 0.50)
# AUDIO_WEIGHT_NFL is the legacy name for the intro-type weight; honored as a fallback.
AUDIO_WEIGHT_INTRO = _get_float_env("AUDIO_WEIGHT_INTRO", _get_float_env("AUDIO_WEIGHT_NFL", 0.30))
AUDIO_WEIGHT_TTS = _get_float_env("AUDIO_WEIGHT_TTS", 0.20)

# Healthchecks.io dead-man's-switch for Discord gateway liveness. The bot pings this URL
# only while it is actually hearing the gateway; sustained silence (a gateway outage like
# the 503 reconnect storm on 2026-08-31) stops the pings and lets Healthchecks alert.
# Opt-in: unset URL disables the loop entirely, so absence of the var breaks nothing.
HEALTHCHECK_URL = os.getenv("HEALTHCHECK_URL", "")
# Heartbeat ACKs arrive ~every 41s; >120s of gateway silence (≈3 missed) means we're deaf.
HEALTHCHECK_STALE_SECONDS = 120.0

# Background music: the bot registers with Music Assistant's Sendspin server as a player and
# plays whatever MA sends into the voice channel (see music.py). Unset URL disables /music.
MUSIC_SENDSPIN_URL = os.getenv("MUSIC_SENDSPIN_URL", "")
MUSIC_PLAYER_NAME = os.getenv("MUSIC_PLAYER_NAME", "Discord")
# Holds the Sendspin identity + MA pairing; must persist or MA sees a new, unpaired player.
MUSIC_DATA_DIR = Path(os.getenv("MUSIC_DATA_DIR", "/data/sendspin"))
# MA's 0-100 perceived-volume scale; 30 ≈ -16 dB, background level under conversation.
MUSIC_DEFAULT_VOLUME = round(_get_float_env("MUSIC_DEFAULT_VOLUME", 30, 0, 100))
# Linear gain applied to the music while a walk-on plays over it (0.25 ≈ -12 dB).
MUSIC_DUCK_GAIN = _get_float_env("MUSIC_DUCK_GAIN", 0.25)

# Bot setup with necessary intents
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

# enable_debug_events surfaces on_socket_raw_receive — our gateway-liveness heartbeat tap.
bot = commands.Bot(command_prefix="!", intents=intents, enable_debug_events=True)

# Monotonic timestamp of the last raw gateway message (heartbeat ACK or dispatch event).
# None until the first message; the healthcheck loop treats None/stale as "not connected".
_last_gateway_recv: float | None = None

# Track who's already announced per guild to avoid spam
announced_users: dict[int, set[int]] = defaultdict(set)

# Queue infrastructure for batched announcements
# Key: guild_id -> Queue of (members, channel, path, cleanup, measurements, skip_loudnorm, trim)
audio_queues: dict[int, asyncio.Queue] = {}
queue_consumers: dict[int, asyncio.Task] = {}

# Batching state - key: (guild_id, channel_id) for multi-channel safety
PendingBatch = list[tuple[discord.Member, discord.VoiceChannel]]
pending_batches: dict[tuple[int, int], PendingBatch] = {}
batch_timers: dict[tuple[int, int], asyncio.Task] = {}

# One Sendspin player for the whole bot, so music plays in at most one guild at a time.
music_player: SendspinMusicPlayer | None = (
    SendspinMusicPlayer(
        MUSIC_SENDSPIN_URL, MUSIC_PLAYER_NAME, MUSIC_DATA_DIR,
        MUSIC_DEFAULT_VOLUME, MUSIC_DUCK_GAIN,
    )
    if MUSIC_SENDSPIN_URL
    else None
)
music_guild_id: int | None = None
# Serializes /music join, /music leave and the automatic restart/stop, which all await mid-change.
_music_lock = asyncio.Lock()
# Bumped whenever the mixer gets a new AudioPlayer or music stops. VoiceClient.stop() doesn't join
# the old player thread, which still fires its `after` later; the generation tag lets that stale
# callback be ignored instead of restarting (and so stopping) the healthy player.
_music_generation = 0
_music_restart_task: asyncio.Task | None = None
_music_restart_generation = -1  # the player generation _music_restart_task is restarting
# discord.py's AudioPlayer ends for good when voice stays down past the voice client's timeout
# or a frame send raises, while the connection itself keeps retrying. Wait this long for voice
# to come back and re-attach the mixer; past it, the bot is treated as gone and music stops.
MUSIC_RESTART_WINDOW_SECONDS = 120.0
MUSIC_RESTART_POLL_SECONDS = 2.0
# A player that dies again within MUSIC_RESTART_HEALTHY_SECONDS of a restart counts as a quick
# failure; past MUSIC_MAX_QUICK_RESTARTS of those (a source failing every frame), music stops.
MUSIC_RESTART_HEALTHY_SECONDS = 60.0
MUSIC_MAX_QUICK_RESTARTS = 3
_music_quick_restarts = 0
_music_last_restart = float("-inf")
_app_commands_synced = False

# Pre-connect tasks - key: guild_id -> Task that resolves to VoiceClient
_voice_connect_tasks: dict[int, asyncio.Task] = {}

# Two-pass loudnorm cache: audio_path -> {input_i, input_tp, input_lra, input_thresh}
_loudnorm_cache: dict[str, dict[str, str]] = {}
LOUDNORM_ANALYSIS_TIMEOUT = 0.5
_LOUDNORM_TARGET = "I=-26:TP=-1.5:LRA=11"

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


# TTS pre-generation cache: audio/cache/tts_cache/{user_id}/{index:02d}.mp3
TTS_CACHE_DIR = Path(AUDIO_MAPPING_PATH).parent / "cache" / "tts_cache"


def get_cached_tts(user_id: int) -> tuple[str, str] | None:
    """Pick a random cached TTS MP3 for a user. Returns (path, greeting_text) or None."""
    user_dir = TTS_CACHE_DIR / str(user_id)
    if not user_dir.is_dir():
        return None
    mp3s = list(user_dir.glob("*.mp3"))
    if not mp3s:
        return None
    chosen = random.choice(mp3s)
    # Reconstruct greeting text from filename index (best-effort for logging)
    try:
        idx = int(chosen.stem)
        if 0 <= idx < len(GREETING_TEMPLATES):
            pronunciations = load_pronunciations()
            entry = pronunciations.get(str(user_id))
            name = entry.get("pronunciation", "") if isinstance(entry, dict) else ""
            greeting = GREETING_TEMPLATES[idx].format(name=name) if name else f"(cached #{idx})"
        else:
            greeting = f"(cached #{chosen.stem})"
    except (ValueError, KeyError):
        greeting = f"(cached {chosen.name})"
    return str(chosen), greeting


def _compute_cache_hash() -> str:
    """SHA256 of templates + pronunciations for staleness detection."""
    h = hashlib.sha256()
    h.update(json.dumps(GREETING_TEMPLATES, sort_keys=True).encode())
    pron_path = Path(AUDIO_MAPPING_PATH).parent / "pronunciations.json"
    if pron_path.exists():
        h.update(pron_path.read_bytes())
    return h.hexdigest()[:16]


def _check_tts_cache_staleness() -> None:
    """Check if TTS cache exists and matches current templates/pronunciations."""
    meta_path = TTS_CACHE_DIR / ".cache_meta.json"
    if not TTS_CACHE_DIR.is_dir():
        logger.info("TTS cache: not found (real-time TTS will be used)")
        return
    if not meta_path.exists():
        logger.warning("TTS cache: dir exists but no .cache_meta.json (incomplete generation?)")
        return
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("TTS cache: failed to read .cache_meta.json: %s", e)
        return
    current_hash = _compute_cache_hash()
    cached_hash = meta.get("hash", "")
    clip_count = meta.get("clips", 0)
    generated = meta.get("generated", "unknown")
    if current_hash != cached_hash:
        logger.warning(
            "TTS cache is STALE (hash %s != %s). Cached audio still works but may not match "
            "current templates/pronunciations. Re-run generate_tts_cache.py to update.",
            cached_hash[:8], current_hash[:8],
        )
    else:
        logger.info("TTS cache: valid (%d clips, generated %s)", clip_count, generated)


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


def _loudnorm_filter(measurements: dict[str, str] | None = None) -> str:
    """Build loudnorm filter string — two-pass if measurements provided, single-pass otherwise."""
    if measurements and _validate_loudnorm_values(measurements):
        m = measurements
        return (
            f"loudnorm={_LOUDNORM_TARGET}"
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":linear=true"
        )
    return f"loudnorm={_LOUDNORM_TARGET}"


def get_ffmpeg_options(
    loudnorm_measurements: dict[str, str] | None = None,
    skip_loudnorm: bool = False,
    trim: list[float] | None = None,
) -> str | None:
    """Build FFmpeg options for loudness normalization and silence padding.

    If loudnorm_measurements is provided, uses two-pass (measured) loudnorm.
    Otherwise falls back to single-pass (estimated) loudnorm.
    skip_loudnorm=True skips loudnorm (for pre-mixed audio that's already normalized).
    trim=[start, end] applies atrim + fades (0.3s in, 0.5s out).
    """
    filters = []
    if trim:
        filters.append(f"atrim=start={trim[0]}:end={trim[1]}")
        filters.append("asetpts=PTS-STARTPTS")
        filters.append("afade=t=in:d=0.3")
        trim_duration = trim[1] - trim[0]
        fade_out_start = max(0, trim_duration - 0.5)
        filters.append(f"afade=t=out:st={fade_out_start}:d=0.5")
    if AUDIO_PADDING_START_MS > 0:
        filters.append(f"adelay=delays={AUDIO_PADDING_START_MS}:all=1")
    if not skip_loudnorm:
        # When trimming, cached measurements are for the full file — use single-pass
        # on the trimmed segment instead for accurate normalization
        filters.append(_loudnorm_filter(None if trim else loudnorm_measurements))
    # Hard limiter safety net for edge cases (very short clips, extreme transients)
    filters.append("alimiter=limit=0.9")
    if AUDIO_PADDING_END_MS > 0:
        filters.append(f"apad=pad_dur={AUDIO_PADDING_END_MS}ms")
    return f'-af "{",".join(filters)}"' if filters else None


async def _run_loudnorm_analysis(audio_path: str) -> dict[str, str] | None:
    """Run ffmpeg loudnorm pass 1 and cache the measurements."""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-i", audio_path,
            "-af", f"loudnorm={_LOUDNORM_TARGET}:print_format=json",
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
    finally:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
                await proc.wait()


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
    """Pre-analyze all mapped audio and intro theme files at startup (no timeout)."""
    audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
    paths: set[str] = set()

    # Walk-on files from audio_mapping.json
    mapping = load_audio_mapping()
    for audio_files in mapping.values():
        for f in audio_files:
            p = (audio_dir / f).resolve()
            if not p.is_relative_to(audio_dir):
                logger.warning("Skipping path outside audio dir in mapping: %s", f)
                continue
            if p.exists():
                paths.add(str(p))

    # Intro theme files from active seasons (themes.json)
    for theme in load_theme_pool():
        p = Path(theme["file"]).resolve()  # noqa: ASYNC240
        if p.exists():
            paths.add(str(p))

    # TTS cache files (static pre-generated MP3s)
    if TTS_CACHE_DIR.is_dir():
        for mp3 in TTS_CACHE_DIR.rglob("*.mp3"):
            paths.add(str(mp3.resolve()))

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


def load_audio_mapping() -> dict[str, list[str]]:
    """Load user->audio mapping from JSON file. Values are lists of filenames."""
    return _load_json_mapping(Path(AUDIO_MAPPING_PATH))


def load_file_metadata() -> dict[str, dict]:
    """Load file metadata (trim, etc.) from JSON. Keys are audio-dir-relative paths."""
    path = Path(AUDIO_MAPPING_PATH).parent / "file_metadata.json"
    return _load_json_mapping(path)


def get_file_trim(file_path: str) -> list[float] | None:
    """Get trim [start, end] for a file, or None. file_path is absolute."""
    audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
    try:
        rel = str(Path(file_path).resolve().relative_to(audio_dir))
    except ValueError:
        return None
    meta = load_file_metadata().get(rel)
    trim = None
    if meta:
        trim = meta.get("trim")
    if trim is None:
        # Check intro theme pool as fallback
        abs_path = str(Path(file_path).resolve())
        for theme in load_theme_pool():
            if theme.get("file") == abs_path:
                trim = theme.get("trim")
                break
    if trim is None:
        return None
    if trim is not None and (
        not isinstance(trim, list) or len(trim) != 2
        or not all(isinstance(v, int | float) for v in trim)
        or trim[0] < 0 or trim[1] <= trim[0]
    ):
        logger.warning("Invalid trim %r for %s, ignoring", trim, rel)
        return None
    return trim


def load_pronunciations() -> dict[str, dict[str, str]]:
    """Load user ID -> {displayName, pronunciation} mapping from JSON file."""
    return _load_json_mapping(Path(AUDIO_MAPPING_PATH).parent / "pronunciations.json")


def get_spoken_name(user_id: int, display_name: str) -> str:
    """Get pronounceable name for TTS: check mapping, fallback to display_name."""
    pronunciations = load_pronunciations()
    entry = pronunciations.get(str(user_id))
    if entry and isinstance(entry, dict):
        return entry.get("pronunciation", display_name)
    return display_name


def resolve_user_id_by_name(name: str) -> int | None:
    """Resolve a plain-text display name to a user ID via pronunciations.json.

    This is the repo's own name->ID map (its displayName fields), so it works for anyone
    configured even when the Discord member cache is empty (the bot runs without the
    privileged members intent). Exact displayName match wins, else a single substring hit.
    """
    target = name.strip().lower()
    if not target:
        return None
    exact: list[str] = []
    partial: list[str] = []
    for uid, entry in load_pronunciations().items():
        if not isinstance(entry, dict):
            continue  # e.g. the "_comment" string key
        display = str(entry.get("displayName", "")).lower()
        if not display:
            continue
        if target == display:
            exact.append(uid)
        elif target in display or display in target:
            partial.append(uid)
    chosen = exact[0] if len(exact) == 1 else (partial[0] if len(partial) == 1 else None)
    if chosen is None:
        return None
    try:
        return int(chosen)
    except ValueError:
        return None


def _validate_theme_entries(entries: object, audio_dir: Path) -> list[dict]:
    """Validate a season's file entries into [{file, trim}], skipping bad ones."""
    if not isinstance(entries, list):
        logger.warning("Theme files must be a list, got %r; skipping", type(entries).__name__)
        return []
    themes = []
    for entry in entries:
        if not isinstance(entry, dict):
            logger.warning("Theme entry must be an object, got %r; skipping", entry)
            continue
        filepath = entry.get("file", "")
        resolved = (audio_dir / filepath).resolve()
        if not resolved.is_relative_to(audio_dir):
            logger.warning("Theme path traversal rejected: %s", filepath)
            continue
        if not resolved.is_file():
            logger.warning("Theme file not found: %s", filepath)
            continue
        # Validate trim: must be [start, end] with end > start >= 0
        trim = entry.get("trim", [0, 10])
        if (
            not isinstance(trim, list)
            or len(trim) != 2
            or not all(isinstance(v, int | float) for v in trim)
            or trim[0] < 0
            or trim[1] <= trim[0]
        ):
            logger.warning("Theme %s: invalid trim %r, using [0, 10]", filepath, trim)
            trim = [0, 10]
        themes.append({"file": str(resolved), "trim": trim})
    return themes


def _load_active_seasons() -> tuple[list[str], list[dict]]:
    """Load the intro theme pool from themes.json (union of active seasons).

    Falls back to legacy nfl_themes.json when themes.json is absent, so an
    un-migrated deploy keeps working. Returns (active_season_names, pool).
    Any structural error degrades to an empty pool (intro type falls back to
    plain TTS) rather than raising.
    """
    audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
    path = audio_dir / "themes.json"
    legacy = audio_dir / "nfl_themes.json"

    if not path.exists():
        if not legacy.exists():
            return [], []
        try:
            with open(legacy, encoding="utf-8") as f:
                data = json.load(f)
            return ["nfl (legacy)"], _validate_theme_entries(data.get("files"), audio_dir)
        except (json.JSONDecodeError, OSError, AttributeError, TypeError) as e:
            logger.error("Failed to load legacy nfl_themes.json: %s", e)
            return [], []

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        active = data.get("active", [])
        seasons = data.get("seasons", {})
        if not isinstance(active, list) or not isinstance(seasons, dict):
            logger.error("themes.json: 'active' must be a list and 'seasons' an object")
            return [], []
        loaded_names: list[str] = []
        pool: list[dict] = []
        seen: set[str] = set()
        for name in active:
            season = seasons.get(name)
            if not isinstance(season, dict):
                logger.warning("themes.json: active season %r not defined; skipping", name)
                continue
            loaded_names.append(name)
            for theme in _validate_theme_entries(season.get("files"), audio_dir):
                if theme["file"] not in seen:  # dedupe files shared across seasons
                    seen.add(theme["file"])
                    pool.append(theme)
        return loaded_names, pool
    except (json.JSONDecodeError, OSError, AttributeError, TypeError) as e:
        logger.error("Failed to load themes.json: %s", e)
        return [], []


def load_theme_pool() -> list[dict]:
    """Return the intro background-music pool (union of active seasons)."""
    return _load_active_seasons()[1]


def get_random_theme() -> tuple[str, list[float]] | None:
    """Pick a random intro theme. Returns (path, [start, end]) or None."""
    themes = load_theme_pool()
    if not themes:
        return None
    theme = random.choice(themes)
    return theme["file"], theme["trim"]


def select_audio_type(has_custom: bool) -> str:
    """Weighted random selection of audio type: 'custom', 'intro', or 'tts'.

    For users without custom audio, redistributes custom weight proportionally.
    """
    if has_custom:
        types = ["custom", "intro", "tts"]
        weights = [AUDIO_WEIGHT_CUSTOM, AUDIO_WEIGHT_INTRO, AUDIO_WEIGHT_TTS]
    else:
        # No custom option — redistribute proportionally
        types = ["intro", "tts"]
        weights = [AUDIO_WEIGHT_INTRO, AUDIO_WEIGHT_TTS]
    if not any(weights):
        return random.choice(types)
    return random.choices(types, weights=weights, k=1)[0]


async def _probe_duration(path: str) -> float | None:
    """Get audio duration in seconds via ffprobe."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        return float(stdout.decode().strip())
    except TimeoutError:
        logger.warning("ffprobe timed out for %s", path)
        with contextlib.suppress(ProcessLookupError):
            proc.kill()  # pyright: ignore[reportPossiblyUnboundVariable]
            await proc.wait()  # pyright: ignore[reportPossiblyUnboundVariable]
        return None
    except Exception as e:
        logger.warning("Failed to probe duration for %s: %s", path, e)
        return None


async def mix_tts_with_theme(
    tts_path: str,
    bg_path: str,
    trim: list[float],
    bg_loudnorm: dict[str, str] | None = None,
    tts_loudnorm: dict[str, str] | None = None,
) -> str | None:
    """Pre-mix TTS greeting with themed background audio using FFmpeg amix.

    TTS is end-aligned with 2s padding: background plays ~6s before TTS starts,
    TTS speaks, then 2s of music-only outro before fadeout.
    Returns path to mixed temp WAV file, or None on failure.
    """
    fd, out_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)

    trim_start, trim_end = trim[0], trim[1]
    bg_duration = trim_end - trim_start
    fade_out_start = max(0, bg_duration - 0.5)

    # Calculate end-aligned TTS delay: pad TTS with 2s silence, align to end of background
    tts_dur = await _probe_duration(tts_path)
    if tts_dur:
        tts_effective = tts_dur + 2.0  # TTS + 2s outro padding
        delay_ms = int(max(0, (bg_duration - tts_effective)) * 1000)
    else:
        delay_ms = 6000  # Fallback: 6s fixed delay if probe fails

    # Build background filter chain
    bg_filters = [
        f"atrim=start={trim_start}:end={trim_end}",
        "asetpts=PTS-STARTPTS",
        "afade=t=in:d=0.3",
        f"afade=t=out:st={fade_out_start}:d=0.5",
        _loudnorm_filter(bg_loudnorm),
        "volume=1.0",
    ]

    # Build TTS filter chain (loudnorm + padding + delay)
    tts_filters = [
        _loudnorm_filter(tts_loudnorm),
        "apad=pad_dur=2",
        f"adelay={delay_ms}|{delay_ms}",
    ]

    filter_complex = (
        f"[1:a]{','.join(bg_filters)}[bg];"
        f"[0:a]{','.join(tts_filters)}[tts];"
        f"[tts][bg]amix=inputs=2:duration=longest:dropout_transition=2:normalize=0[out]"
    )

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", tts_path,
        "-i", bg_path,
        "-filter_complex", filter_complex,
        "-map", "[out]",
        "-ar", "48000", "-ac", "2",
        "-y", out_path,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            logger.error("FFmpeg mix failed: %s", stderr.decode(errors="replace"))
            Path(out_path).unlink(missing_ok=True)  # noqa: ASYNC240
            return None
        logger.info("Mixed TTS + theme audio: %s (theme: %s)", out_path, Path(bg_path).name)
        return out_path
    except TimeoutError:
        logger.error("FFmpeg mix timed out")
        with contextlib.suppress(ProcessLookupError):
            proc.kill()  # pyright: ignore[reportPossiblyUnboundVariable]
            await proc.wait()  # pyright: ignore[reportPossiblyUnboundVariable]
        Path(out_path).unlink(missing_ok=True)  # noqa: ASYNC240
        return None
    except Exception as e:
        logger.error("FFmpeg mix error: %s", e)
        Path(out_path).unlink(missing_ok=True)  # noqa: ASYNC240
        return None


def user_has_custom_audio(user_id: int) -> bool:
    """Check if a user has any valid custom audio files mapped."""
    mapping = load_audio_mapping()
    audio_files = mapping.get(str(user_id))
    if not audio_files:
        return False
    audio_dir = Path(AUDIO_MAPPING_PATH).parent
    return any((audio_dir / f).exists() for f in audio_files)


def get_user_audio(user_id: int) -> tuple[str, list[float] | None] | None:
    """Get audio file path for a user, with random selection from mapped files.

    Returns (path, trim_or_None) for a random valid audio file,
    or (default_path, None), or None if no audio is available.
    """
    mapping = load_audio_mapping()
    audio_files = mapping.get(str(user_id))

    if audio_files:
        # Filter to existing files
        audio_dir = Path(AUDIO_MAPPING_PATH).parent
        valid = [f for f in audio_files if (audio_dir / f).exists()]

        if valid:
            chosen = random.choice(valid)
            path = str(audio_dir / chosen)
            return (path, get_file_trim(path))
        else:
            logger.warning("No valid audio files found for user %s", user_id)

    # Fall back to default
    if DEFAULT_WALKON_AUDIO:
        default_path = Path(DEFAULT_WALKON_AUDIO)
        if default_path.exists():
            return (str(default_path), None)
        logger.warning("Default audio file not found: %s", DEFAULT_WALKON_AUDIO)

    return None


async def generate_tts_audio(text: str) -> str | None:
    """Generate TTS audio for real-time use. Cascade: Kokoro → espeak.

    Qwen3-TTS is too slow for real-time (~30s on CPU). Pre-generated Qwen
    clips are served from the TTS cache; this function handles cache misses.
    """
    if TTS_API_URL:
        result = await _generate_openai_tts(text, TTS_API_URL, TTS_API_MODEL, TTS_API_VOICE)
        if result:
            return result
        logger.warning("Kokoro TTS failed, falling back to espeak")

    return await _generate_espeak_audio(text)


async def _generate_openai_tts(text: str, url: str, model: str, voice: str) -> str | None:
    """Generate TTS audio using an OpenAI-compatible TTS API (non-blocking)."""
    import aiohttp

    try:
        async with aiohttp.ClientSession() as session, session.post(
            f"{url}/v1/audio/speech",
            json={
                "model": model,
                "voice": voice,
                "input": text,
                "response_format": "wav",
            },
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 200:
                fd, temp_path = tempfile.mkstemp(suffix=".wav")
                os.close(fd)
                data = await response.read()
                with open(temp_path, "wb") as f:  # noqa: ASYNC230
                    f.write(data)
                logger.info("Generated TTS audio (%s/%s): %s", model, voice, text)
                return temp_path

            logger.warning("TTS API %s returned status %s", url, response.status)
            return None

    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("TTS API %s unavailable: %s", url, e)
        return None


async def _generate_espeak_audio(text: str) -> str | None:
    """Fallback TTS using espeak."""
    if not shutil.which("espeak"):
        logger.warning("espeak not found - TTS fallback unavailable")
        return None

    fd, temp_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)

    try:
        proc = await asyncio.create_subprocess_exec(
            "espeak", "-w", temp_path, "-s", "150", text,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)

        if proc.returncode != 0:
            logger.error("espeak failed: %s", stderr.decode(errors="replace"))
            Path(temp_path).unlink(missing_ok=True)  # noqa: ASYNC240
            return None

        logger.debug("Generated espeak TTS audio: %s", temp_path)
        return temp_path

    except TimeoutError:
        logger.error("espeak timed out")
        with contextlib.suppress(ProcessLookupError):
            proc.kill()  # pyright: ignore[reportPossiblyUnboundVariable]
            await proc.wait()  # pyright: ignore[reportPossiblyUnboundVariable]
        Path(temp_path).unlink(missing_ok=True)  # noqa: ASYNC240
        return None
    except Exception as e:
        logger.exception("Failed to generate espeak TTS audio: %s", e)
        Path(temp_path).unlink(missing_ok=True)  # noqa: ASYNC240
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
    # We only ever open VoiceClient connections, so narrow from VoiceProtocol.
    return cast("discord.VoiceClient | None", discord.utils.get(bot.voice_clients, guild=guild))


def get_music_mixer(guild: discord.Guild) -> MusicMixer | None:
    """Return the mixer if music is claimed here, voice is connected and the mixer is attached.

    Restart and stop paths check `vc.source` directly, because they must also see a voice
    client that is down.
    """
    if music_player is None or music_guild_id != guild.id:
        return None
    vc = get_voice_client(guild)
    if vc is None or not vc.is_connected() or vc.source is not music_player.mixer:
        return None
    return music_player.mixer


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
        # The claim, not the attached mixer: /music join claims before it connects or moves.
        music_on = music_guild_id == guild.id
        if vc and vc.is_connected() and not vc.is_playing() and queue.empty() and not music_on:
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

            members, voice_channel, audio_path, cleanup, measurements, skip_loudnorm, trim = item

            try:
                await play_queued_audio(
                    members, voice_channel, audio_path, cleanup, measurements, skip_loudnorm,
                    trim,
                )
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
    skip_loudnorm: bool = False,
    trim: list[float] | None = None,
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
                    vc = get_voice_client(guild)
                    if vc is None or not vc.is_connected():
                        vc = await voice_channel.connect()
            else:
                vc = await voice_channel.connect()

        # Verify actually connected (discord.py can return from connect without
        # a live connection if all internal retries were exhausted)
        if not vc.is_connected():
            logger.warning("Voice connect returned but not actually connected, skipping audio")
            if cleanup:
                _cleanup_temp_audio(audio_path)
            return

        # While music plays, walk-ons are mixed over it, and the bot stays in the music's channel.
        mixer = get_music_mixer(guild)
        if mixer is not None and vc.channel != voice_channel:
            logger.info(
                "Skipping walk-on in %s: music is playing in %s", voice_channel, vc.channel,
            )
            if cleanup:
                _cleanup_temp_audio(audio_path)
            return

        # Ensure we're in the right channel (user may have switched after pre-connect)
        if vc.channel != voice_channel:
            await vc.move_to(voice_channel)

        # Play with completion event
        done = asyncio.Event()

        def after_playback(error: Exception | None) -> None:
            if error:
                logger.error("Playback error: %s", error)
            if cleanup:
                _cleanup_temp_audio(audio_path)
            bot.loop.call_soon_threadsafe(done.set)

        ffmpeg_options = get_ffmpeg_options(loudnorm_measurements, skip_loudnorm, trim)
        if mixer is not None:
            # PCM (not Opus) so the mixer can sum it with the ducked music.
            mixer.play_overlay(
                discord.FFmpegPCMAudio(
                    audio_path, options=ffmpeg_options, before_options="-loglevel error",
                ),
                on_done=lambda: after_playback(None),
            )
        else:
            audio_source = discord.FFmpegOpusAudio(
                audio_path, options=ffmpeg_options, before_options="-loglevel error",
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
    skip_loudnorm: bool = False,
    trim: list[float] | None = None,
) -> None:
    """Add audio to guild queue. Non-blocking."""
    ensure_queue_consumer(guild_id)
    audio_queues[guild_id].put_nowait(
        (members, voice_channel, audio_path, cleanup, loudnorm_measurements, skip_loudnorm, trim)
    )


async def play_walkon_for_user(
    member: discord.Member,
    voice_channel: discord.VoiceChannel,
    *,
    force_type: str = "",
    validate_presence: bool = True,
) -> str:
    """Queue single-user walk-on audio with weighted type selection.

    Audio types: custom music, themed intro (TTS + background music), or plain TTS.
    force_type: "custom", "intro", or "tts" to override weighted selection.

    Returns status: "audio", "intro", "tts", "tts_failed", or "none".
    """
    guild_id = member.guild.id
    members = [member] if validate_presence else []
    has_custom = user_has_custom_audio(member.id)

    audio_type = force_type or select_audio_type(has_custom)

    # When TTS is disabled, intro/tts types can't work — fall back to custom
    if not TTS_FALLBACK_ENABLED and audio_type in ("intro", "tts") and has_custom:
        audio_type = "custom"

    if audio_type == "custom" and has_custom:
        result = get_user_audio(member.id)
        if result:
            audio_path, trim = result
            measurements = await analyze_loudness(audio_path)
            queue_audio(
                guild_id, members, voice_channel, audio_path,
                cleanup=False, loudnorm_measurements=measurements, trim=trim,
            )
            return "audio"
        # Fall through to a themed intro if custom audio somehow failed
        audio_type = "intro"

    if audio_type == "intro":
        theme = get_random_theme()
        if theme and TTS_FALLBACK_ENABLED:
            bg_path, trim = theme
            # Try cached TTS first, fall back to real-time generation
            cached = get_cached_tts(member.id)
            if cached:
                tts_path, tts_text = cached
                cleanup_tts = False
                logger.info("Using cached TTS for intro: %s", tts_text)
            else:
                name = get_spoken_name(member.id, member.display_name)
                tts_text = get_random_greeting(name)
                tts_path = await generate_tts_audio(tts_text)
                cleanup_tts = True
            if tts_path:
                bg_measurements = await analyze_loudness(bg_path)
                tts_measurements = await analyze_loudness(tts_path)
                mixed = await mix_tts_with_theme(
                    tts_path, bg_path, trim, bg_measurements, tts_measurements,
                )
                if cleanup_tts:
                    _cleanup_temp_audio(tts_path)
                if mixed:
                    queue_audio(
                        guild_id, members, voice_channel, mixed,
                        cleanup=True,
                    )
                    return "intro"
        # Fall through to plain TTS if intro mixing failed
        audio_type = "tts"

    if audio_type == "tts" and TTS_FALLBACK_ENABLED:
        # Try cached TTS first, fall back to real-time generation
        cached = get_cached_tts(member.id)
        if cached:
            audio_path, tts_text = cached
            logger.info("Using cached TTS: %s", tts_text)
            measurements = await analyze_loudness(audio_path)
            queue_audio(
                guild_id, members, voice_channel, audio_path,
                cleanup=False, loudnorm_measurements=measurements,
            )
            return "tts"
        name = get_spoken_name(member.id, member.display_name)
        tts_text = get_random_greeting(name)
        audio_path = await generate_tts_audio(tts_text)
        if audio_path:
            queue_audio(guild_id, members, voice_channel, audio_path, cleanup=True)
            return "tts"
        return "tts_failed"

    return "none"


async def play_tts_text(voice_channel: discord.VoiceChannel, text: str) -> bool:
    """Generate and queue TTS for arbitrary text. Returns True on success."""
    audio_path = await generate_tts_audio(text)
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
        music_on = music_guild_id == voice_channel.guild.id  # claim; see idle_disconnect
        if (
            vc and vc.is_connected() and vc.channel == voice_channel
            and not vc.is_playing() and not music_on
        ):
            await vc.disconnect(force=False)
            logger.debug("Disconnected pre-connect (no valid members)")
        return

    members = [m for m, _ in valid]

    # Multiple users → batched TTS (plain or themed intro)
    if len(members) > 1:
        if TTS_FALLBACK_ENABLED:
            names = [get_spoken_name(m.id, m.display_name) for m in members]
            tts_text = get_batch_greeting(names)
            # Weighted selection for batch: intro or tts (no custom for groups)
            batch_type = select_audio_type(has_custom=False)
            audio_path = await generate_tts_audio(tts_text)
            if not audio_path:
                user_names = ", ".join(m.name for m in members)
                logger.warning("TTS generation failed for batch: %s", user_names)
                return

            mixed = None
            if batch_type == "intro":
                theme = get_random_theme()
                if theme:
                    bg_path, trim = theme
                    bg_measurements = await analyze_loudness(bg_path)
                    tts_measurements = await analyze_loudness(audio_path)
                    mixed = await mix_tts_with_theme(
                        audio_path, bg_path, trim, bg_measurements, tts_measurements,
                    )

            if mixed:
                _cleanup_temp_audio(audio_path)
                queue_audio(
                    guild_id, members, voice_channel, mixed,
                    cleanup=True,
                )
                logger.debug("Queued themed intro batch for %d users: %s", len(members), tts_text)
            else:
                queue_audio(guild_id, members, voice_channel, audio_path, cleanup=True)
                logger.debug("Queued batched TTS for %d users: %s", len(members), tts_text)
        else:
            logger.debug("Batch of %d users but TTS disabled, skipping", len(members))
        return

    # Single user → weighted selection: custom, intro, or tts
    member = members[0]
    result = await play_walkon_for_user(member, voice_channel)
    if result == "audio":
        logger.debug("Queued custom audio for %s", member.name)
    elif result == "intro":
        logger.debug("Queued themed intro for %s", member.name)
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
        intro: If "1", force themed intro type for user playback ("nfl" accepted as legacy alias)
    """
    try:
        channel_id = int(request.query.get("channel", "0"))
        user_id_str = request.query.get("user", "")
        user_id = int(user_id_str) if user_id_str else None
        text = request.query.get("text", "Test audio")
        force_intro = request.query.get("intro", "") == "1" or request.query.get("nfl", "") == "1"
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
        force_type = "intro" if force_intro else ""
        result = await play_walkon_for_user(
            member, channel, validate_presence=False, force_type=force_type,
        )
        if result in ("audio", "tts", "intro"):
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
        if not await play_tts_text(channel, text):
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
async def on_socket_raw_receive(msg: str) -> None:
    """Stamp gateway liveness on every raw message (incl. heartbeat ACKs).

    This is the healthcheck's dead-man's-switch signal: it stops firing the instant the
    gateway websocket drops, which a higher-level event like on_ready cannot detect during
    a reconnect storm (on_ready stays "ready" between failed attempts).
    """
    global _last_gateway_recv
    _last_gateway_recv = asyncio.get_running_loop().time()


@tasks.loop(seconds=60)
async def _healthcheck_ping() -> None:
    """Ping Healthchecks only while the gateway is live; silence trips the alert.

    Gated on recent gateway traffic rather than a bare timer: the asyncio loop keeps
    running during a gateway reconnect storm, so an ungated ping would keep reporting
    healthy right through an outage and mask it (exactly the 2026-08-31 failure).
    """
    import aiohttp

    if bot.is_closed():
        return
    last = _last_gateway_recv
    if last is None or (asyncio.get_running_loop().time() - last) > HEALTHCHECK_STALE_SECONDS:
        return  # gateway silent → skip the ping so the dead-man's-switch fires
    try:
        async with aiohttp.ClientSession() as session, session.get(
            HEALTHCHECK_URL, timeout=aiohttp.ClientTimeout(total=10)
        ) as response:
            if response.status >= 400:
                logger.warning("Healthcheck ping returned status %s", response.status)
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("Healthcheck ping failed: %s", e)


@bot.event
async def on_ready() -> None:
    """Called when the bot successfully connects to Discord."""
    logger.info("Bot logged in as %s", bot.user)
    logger.info("Command prefix: !")
    logger.info("Announcement channel ID: %s", ANNOUNCEMENT_CHANNEL_ID)
    logger.info("Audio mapping path: %s", AUDIO_MAPPING_PATH)
    logger.info("TTS fallback: %s", "enabled" if TTS_FALLBACK_ENABLED else "disabled")
    logger.info(
        "Audio weights: custom=%.0f%% intro=%.0f%% tts=%.0f%%",
        AUDIO_WEIGHT_CUSTOM * 100, AUDIO_WEIGHT_INTRO * 100, AUDIO_WEIGHT_TTS * 100,
    )
    # Sole observability for an empty/typo'd theme pool — read active list directly,
    # not from warmup (skips empty pools) or the pool loader (carries no season names).
    active_seasons, theme_pool = _load_active_seasons()
    logger.info(
        "Theme pool: %d tracks, active seasons: %s",
        len(theme_pool), active_seasons or "(none)",
    )
    logger.info("Batch window: %.1fs", BATCH_WINDOW_SECONDS)
    if QWEN_TTS_URL:
        logger.info(
            "TTS cache config: %s (model: %s, voice: %s)",
            QWEN_TTS_URL, QWEN_TTS_MODEL, QWEN_TTS_VOICE,
        )
    if TTS_API_URL:
        logger.info(
            "TTS runtime: %s (model: %s, voice: %s)", TTS_API_URL, TTS_API_MODEL, TTS_API_VOICE,
        )
    if not TTS_API_URL:
        logger.info("TTS API: disabled (using espeak fallback)")
    if TTS_FALLBACK_ENABLED and not TTS_API_URL and not shutil.which("espeak"):
        logger.warning("TTS enabled but no runtime TTS backends available")

    # Initialize queue consumers for all guilds
    for guild in bot.guilds:
        ensure_queue_consumer(guild.id)
    logger.info("Initialized audio queues for %d guild(s)", len(bot.guilds))

    # Pre-analyze audio files for two-pass loudnorm
    await _warmup_loudnorm_cache()

    # Check TTS pre-generation cache
    _check_tts_cache_staleness()

    # Start HTTP server for test endpoints
    await start_http_server()

    # on_ready can fire again after a reconnect; slash commands only need one sync.
    global _app_commands_synced
    if not _app_commands_synced:
        for guild in bot.guilds:
            await sync_app_commands(guild)
        _app_commands_synced = True
    logger.info(
        "Music: %s",
        f"Sendspin {MUSIC_SENDSPIN_URL} as {MUSIC_PLAYER_NAME!r}" if music_player else "disabled",
    )

    # Start the gateway-liveness healthcheck loop (opt-in via HEALTHCHECK_URL).
    # on_ready can fire more than once (post-reconnect), so guard against double-start.
    if HEALTHCHECK_URL and not _healthcheck_ping.is_running():
        _healthcheck_ping.start()
        logger.info(
            "Healthcheck ping loop started (period 60s, stale >%.0fs)", HEALTHCHECK_STALE_SECONDS
        )
    elif not HEALTHCHECK_URL:
        logger.info("Healthcheck ping disabled (HEALTHCHECK_URL unset)")


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    """Called when the bot joins a new guild."""
    ensure_queue_consumer(guild.id)
    await sync_app_commands(guild)
    logger.info("Joined guild %s, started audio queue consumer", guild.name)


@bot.event
async def on_guild_remove(guild: discord.Guild) -> None:
    """Called when the bot leaves or is removed from a guild."""
    cleanup_guild(guild.id)
    await stop_music(guild)  # no-op unless this guild owns the music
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


async def sync_app_commands(guild: discord.Guild) -> None:
    """Register slash commands per guild, because guild sync is instant and global can lag."""
    try:
        bot.tree.copy_global_to(guild=guild)
        await bot.tree.sync(guild=guild)
        logger.info("Synced slash commands to %s", guild.name)
    except discord.Forbidden:
        logger.warning(
            "Cannot register slash commands in %s: re-invite the bot with the "
            "applications.commands scope", guild.name,
        )
    except discord.HTTPException as e:
        logger.warning("Slash command sync failed for %s: %s", guild.name, e)


async def stop_music(guild: discord.Guild) -> bool:
    """Stop music if this guild owns it; the ownership check runs under the lock."""
    async with _music_lock:
        if music_guild_id != guild.id:
            return False
        await _stop_music_locked(guild)
        return True


async def _stop_music_locked(guild: discord.Guild | None, *, leave_voice: bool = True) -> None:
    """Drop the Sendspin player (MA then shows it unavailable) and, by default, leave voice."""
    global music_guild_id, _music_generation, _music_quick_restarts, _music_last_restart
    music_guild_id = None
    _music_generation += 1  # the player stop below fires an `after` that must not restart
    _music_quick_restarts, _music_last_restart = 0, float("-inf")  # the budget is per session
    task = _music_restart_task
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()
    if music_player is not None:
        await music_player.stop()
    vc = get_voice_client(guild) if guild is not None else None
    walk_on_playing = (
        vc is not None and vc.is_playing()
        and (music_player is None or vc.source is not music_player.mixer)
    )
    if vc is not None and leave_voice and not walk_on_playing:
        # force: a voice client mid-reconnect reports not connected but would finish reconnecting.
        # disconnect() stops the music's AudioPlayer first.
        await vc.disconnect(force=True)
    if music_player is not None:
        # Releases a walk-on handed to the mixer that no player will read any more.
        music_player.mixer.release_overlay()
    logger.info("Music stopped in %s", guild.name if guild is not None else "a removed guild")


def _play_music(vc: discord.VoiceClient) -> None:
    """Give the mixer a fresh AudioPlayer, tagging its `after` hook with a new generation."""
    global _music_generation
    assert music_player is not None
    _music_generation += 1
    music_player.buffer.clear()  # audio queued while nothing played is stale
    vc.play(
        music_player.mixer,
        after=functools.partial(_on_music_player_end, _music_generation),
    )


def _on_music_player_end(generation: int, error: Exception | None) -> None:
    """AudioPlayer `after` hook (player thread): restart music if this is the current player."""
    if error:
        logger.error("Music playback stopped with error: %s", error)
    bot.loop.call_soon_threadsafe(_schedule_music_restart, generation)


def _schedule_music_restart(generation: int) -> None:
    global _music_restart_task, _music_restart_generation
    if music_guild_id is None or generation != _music_generation:
        return  # music was stopped, or this is an older player's late callback
    task = _music_restart_task
    if task is not None and not task.done() and _music_restart_generation == generation:
        return  # already restarting this player; a task for an older one exits on its own
    _music_restart_generation = generation
    _music_restart_task = asyncio.create_task(_restart_music(music_guild_id, generation))


async def _restart_music(guild_id: int, generation: int) -> None:
    """Re-attach the mixer once voice is connected again; see MUSIC_RESTART_WINDOW_SECONDS."""
    global _music_quick_restarts, _music_last_restart
    loop = asyncio.get_running_loop()
    deadline = loop.time() + MUSIC_RESTART_WINDOW_SECONDS
    while True:
        await asyncio.sleep(MUSIC_RESTART_POLL_SECONDS)
        async with _music_lock:
            if music_player is None or music_guild_id != guild_id or (
                generation != _music_generation
            ):
                return  # stopped, or restarted by /music join meanwhile
            guild = bot.get_guild(guild_id)
            vc = get_voice_client(guild) if guild is not None else None
            # discord.py drops the voice client only on a real disconnect (kick, channel
            # deleted); its own reconnects keep it. A client whose source isn't the mixer was
            # made since for a walk-on, so it isn't the music's to take over.
            if vc is None or vc.source is not music_player.mixer:
                logger.warning("Bot left the music voice channel; stopping music")
                await _stop_music_locked(guild, leave_voice=False)
                return
            if not vc.is_connected():
                if loop.time() >= deadline:
                    logger.warning(
                        "Voice not back within %.0fs; stopping music",
                        MUSIC_RESTART_WINDOW_SECONDS,
                    )
                    await _stop_music_locked(guild)
                    return
                continue
            quick = loop.time() - _music_last_restart < MUSIC_RESTART_HEALTHY_SECONDS
            _music_quick_restarts = _music_quick_restarts + 1 if quick else 1
            _music_last_restart = loop.time()
            if _music_quick_restarts > MUSIC_MAX_QUICK_RESTARTS:
                logger.error("Music audio player keeps failing; stopping music")
                await _stop_music_locked(guild)
                return
            vc.stop()  # drops the dead AudioPlayer, which still reports is_playing()
            try:
                _play_music(vc)
            except discord.ClientException as e:
                logger.error("Music restart failed (%s); stopping music", e)
                await _stop_music_locked(guild)
                return
            logger.warning("Music audio player ended unexpectedly; restarted it")
            return


music_commands = app_commands.Group(
    name="music", description="Background music from Music Assistant",
)


@music_commands.command(name="join", description="Play Music Assistant music in your voice channel")
async def music_join(interaction: discord.Interaction) -> None:
    """Join the caller's voice channel and expose the MA player until /music leave."""
    global music_guild_id
    if music_player is None:
        await interaction.response.send_message(
            "Music is disabled (MUSIC_SENDSPIN_URL is not set).", ephemeral=True,
        )
        return
    guild = interaction.guild
    member = interaction.user
    voice = member.voice if isinstance(member, discord.Member) else None
    if guild is None or voice is None or not isinstance(voice.channel, discord.VoiceChannel):
        await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
        return
    channel = voice.channel
    # Connecting to voice can take a few seconds, past the 3s interaction deadline.
    await interaction.response.defer(ephemeral=True)

    async with _music_lock:
        if music_guild_id is not None and music_guild_id != guild.id:
            await interaction.followup.send("Music is already playing in another server.")
            return
        vc = get_voice_client(guild)
        if vc is not None and vc.is_playing() and vc.source is not music_player.mixer:
            await interaction.followup.send("A walk-on is playing; try again in a few seconds.")
            return
        was_on = music_guild_id == guild.id
        music_guild_id = guild.id
        try:
            # A walk-on pre-connect may be mid-handshake; connecting again would raise.
            pending = _voice_connect_tasks.pop(guild.id, None)
            if pending is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await pending
            vc = get_voice_client(guild)
            if vc is None or not vc.is_connected():
                vc = await channel.connect()
            elif vc.channel != channel:
                await vc.move_to(channel)
            # connect() can return unconnected, and a timed-out move_to() returns without raising.
            if not vc.is_connected() or vc.channel != channel:
                raise discord.ClientException(f"could not reach {channel.name}")
            if vc.source is not music_player.mixer:
                _play_music(vc)
            await music_player.start()
        except Exception as e:
            logger.warning("/music join failed in %s: %s", guild.name, e)
            if not was_on:
                await _stop_music_locked(guild)
            await interaction.followup.send(f"Couldn't start music: {e}")
            return
    await interaction.followup.send(
        f"🎵 Music on in {channel.mention}. In Music Assistant or Home Assistant, play to the "
        f"**{MUSIC_PLAYER_NAME}** player. Volume, pause and skip work from there.",
    )


@music_commands.command(name="leave", description="Stop the music and leave voice")
async def music_leave(interaction: discord.Interaction) -> None:
    """Stop background music in this guild."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Music isn't playing here.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    stopped = await stop_music(guild)  # checks ownership under the lock, after the defer await
    await interaction.followup.send("🎵 Music off." if stopped else "Music isn't playing here.")


bot.tree.add_command(music_commands)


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

        # Check which files exist
        valid = [f for f in user_audio if (audio_dir / f).exists()]
        missing = [f for f in user_audio if f not in valid]

        def _fmt_file(f: str) -> str:
            trim = get_file_trim(str(audio_dir / f))
            if trim:
                start_m, start_s = divmod(int(trim[0]), 60)
                end_m, end_s = divmod(int(trim[1]), 60)
                return f"{f} [{start_m}:{start_s:02d}-{end_m}:{end_s:02d}]"
            return f

        if valid:
            custom_pct = int(AUDIO_WEIGHT_CUSTOM * 100)
            intro_pct = int(AUDIO_WEIGHT_INTRO * 100)
            tts_pct = int(AUDIO_WEIGHT_TTS * 100)
            weight_note = (
                f"_Weights: {custom_pct}% custom, {intro_pct}% intro, {tts_pct}% TTS_"
            )

            if len(valid) == 1:
                await ctx.send(f"✓ Your walk-on audio: `{_fmt_file(valid[0])}`\n{weight_note}")
            else:
                files_list = ", ".join(f"`{_fmt_file(f)}`" for f in valid)
                await ctx.send(
                    f"✓ Your walk-on audio ({len(valid)} files): {files_list}\n"
                    f"_Random selection from list_\n{weight_note}"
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


def _match_content_audio(content_dir: Path, needle: str) -> list[Path]:
    """Find audio files under content_dir by stem — exact match wins, else substring."""
    audio_exts = (".mp3", ".wav", ".ogg", ".flac", ".m4a")
    files = [f for f in content_dir.rglob("*") if f.is_file() and f.suffix in audio_exts]
    n = needle.lower()
    return [f for f in files if f.stem.lower() == n] or [f for f in files if n in f.stem.lower()]


@bot.command(name="testaudio")
async def testaudio_command(ctx: commands.Context, *, arg: str = "") -> None:
    """Test audio playback in your current voice channel.

    Usage:
        !testaudio              - Play your walk-on audio (weighted random: music/intro/tts)
        !testaudio @user        - Play a user's walk-on audio (weighted random)
        !testaudio music [@user] - Force play the custom audio file
        !testaudio intro [@user] - Force play themed intro (random track + greeting); "nfl" alias
        !testaudio intro <song> [@user] - Play a specific track + a greeting (for tuning trims)
        !testaudio tts [@user]  - Force play TTS greeting only
        !testaudio file <name>  - Play a specific audio file (trimmed if metadata exists)
        !testaudio file <name> full - Play full file (skip trim)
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

    # Reached past the Member + voice-channel guards, so this is a guild context.
    guild = ctx.guild
    assert guild is not None

    # Parse subcommand: "music", "intro", "tts", "file", or "list" prefix ("nfl" aliases intro)
    mode: str = ""  # "", "music", "intro", "tts", "file", or "list"
    stripped = arg.strip()
    for prefix in ("music", "intro", "nfl", "tts", "file", "list"):
        if stripped.lower() == prefix or stripped.lower().startswith(prefix + " "):
            mode = "intro" if prefix == "nfl" else prefix
            arg = stripped[len(prefix):].strip()
            break

    # Resolve target user from mention or default to author
    target_user: discord.Member | None = None
    if ctx.message.mentions:
        mention = ctx.message.mentions[0]
        if isinstance(mention, discord.Member):
            target_user = mention
        # Strip mention tokens, keeping any real text (e.g. a filename/song name).
        for m in ctx.message.mentions:
            arg = arg.replace(f"<@{m.id}>", "").replace(f"<@!{m.id}>", "")
        arg = arg.strip()
    elif mode and "@" in arg:
        # Plain-text "@name" (Discord didn't resolve it to a real <@id> mention, e.g. the
        # autocomplete wasn't picked) would otherwise be swallowed into the song/file arg
        # and break the match. Split it off; best-effort resolve to a member by name, else
        # fall back to the author's greeting (fine for trim-tuning a specific track).
        song_part, _, name_part = arg.partition("@")
        arg = song_part.strip()
        name_part = name_part.strip()
        if name_part:
            # Resolve via the repo's pronunciations.json name->ID map first (authoritative
            # and cache-independent), then fetch the real Member by ID — fetch_member hits
            # the API so it works without the members intent / an empty member cache.
            uid = resolve_user_id_by_name(name_part)
            if uid is not None:
                target_user = guild.get_member(uid)
                if target_user is None:
                    with contextlib.suppress(discord.HTTPException):
                        target_user = await guild.fetch_member(uid)
            if target_user is None:
                # Not in the repo map — last resort: search whatever's in the member cache.
                name_lower = name_part.lower()
                target_user = next(
                    (m for m in guild.members
                     if name_lower in (m.display_name.lower(), m.name.lower())),
                    None,
                )
        if target_user is None:
            target_user = author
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
        # Play a specific audio file by name (append "full" to skip trim)
        if not arg:
            await ctx.send("❌ Usage: `!testaudio file <filename>` (append `full` for untrimmed)")
            return
        play_full = False
        if arg.lower().endswith(" full"):
            play_full = True
            arg = arg.rsplit(" ", 1)[0]
        audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
        content_dir = audio_dir / "content"
        matches = _match_content_audio(content_dir, arg)
        if not matches:
            await ctx.send(f"❌ File not found: `{arg}`")
            return
        if len(matches) > 1:
            options = ", ".join(sorted(f.stem for f in matches)[:10])
            await ctx.send(f"❌ `{arg}` matches multiple files: {options}")
            return
        audio_path = matches[0]
        if not audio_path.resolve().is_relative_to(audio_dir):
            await ctx.send("❌ Invalid filename")
            return
        trim = None if play_full else get_file_trim(str(audio_path))
        measurements = await analyze_loudness(str(audio_path))
        queue_audio(
            guild_id=guild.id,
            members=[],
            voice_channel=voice_channel,
            audio_path=str(audio_path),
            cleanup=False,
            loudnorm_measurements=measurements,
            trim=trim,
        )
        stem = audio_path.stem
        if play_full:
            await ctx.send(f"✓ Playing `{stem}` (full)")
        elif trim:
            start_m, start_s = divmod(int(trim[0]), 60)
            end_m, end_s = divmod(int(trim[1]), 60)
            await ctx.send(
                f"✓ Playing `{stem}` [{start_m}:{start_s:02d}-{end_m}:{end_s:02d}]"
                f' (add "full" for untrimmed)'
            )
        else:
            await ctx.send(f"✓ Playing `{stem}`")
    elif mode == "music":
        # Force play custom audio file
        assert target_user is not None
        result = get_user_audio(target_user.id)
        if result:
            audio_path, trim = result
            measurements = await analyze_loudness(audio_path)
            queue_audio(
                guild_id=guild.id,
                members=[],
                voice_channel=voice_channel,
                audio_path=audio_path,
                cleanup=False,
                loudnorm_measurements=measurements,
                trim=trim,
            )
            await ctx.send(f"✓ Playing audio file for {target_user.display_name}")
        else:
            await ctx.send(f"❌ No walk-on audio configured for {target_user.display_name}")
    elif mode == "intro" and arg:
        # Force a SPECIFIC song mixed with the greeting — for tuning a track's trim.
        # target_user is the mentioned user (real or plain-text @name) or the author.
        assert target_user is not None
        if not TTS_FALLBACK_ENABLED:
            await ctx.send("❌ Themed intro requires TTS to be enabled")
            return
        audio_dir = Path(AUDIO_MAPPING_PATH).parent.resolve()
        matches = _match_content_audio(audio_dir / "content", arg)
        if not matches:
            await ctx.send(f"❌ Song not found: `{arg}`")
            return
        if len(matches) > 1:
            options = ", ".join(sorted(f.stem for f in matches)[:10])
            await ctx.send(f"❌ `{arg}` matches multiple files: {options}")
            return
        bg_path = matches[0]
        trim = get_file_trim(str(bg_path)) or [0, 12]
        # Greeting: cached if available, else generate real-time (same as the join flow).
        cached = get_cached_tts(target_user.id)
        if cached:
            tts_path, _ = cached
            cleanup_tts = False
        else:
            name = get_spoken_name(target_user.id, target_user.display_name)
            tts_path = await generate_tts_audio(get_random_greeting(name))
            cleanup_tts = True
        if not tts_path:
            await ctx.send("❌ Failed to generate TTS audio")
            return
        bg_meas = await analyze_loudness(str(bg_path))
        tts_meas = await analyze_loudness(tts_path)
        mixed = await mix_tts_with_theme(tts_path, str(bg_path), trim, bg_meas, tts_meas)
        if cleanup_tts:
            _cleanup_temp_audio(tts_path)
        if not mixed:
            await ctx.send("❌ Intro mixing failed")
            return
        queue_audio(guild.id, [], voice_channel, mixed, cleanup=True)
        s0, s1 = int(trim[0]), int(trim[1])
        await ctx.send(
            f"✓ Playing intro for {target_user.display_name}: "
            f"`{bg_path.stem}` [{s0 // 60}:{s0 % 60:02d}-{s1 // 60}:{s1 % 60:02d}]"
        )
    elif mode == "intro":
        # Force themed intro with a random track from the active seasons.
        assert target_user is not None
        result = await play_walkon_for_user(
            target_user, voice_channel, validate_presence=False, force_type="intro",
        )
        if result == "intro":
            await ctx.send(f"✓ Playing themed intro for {target_user.display_name}")
        elif result == "tts":
            await ctx.send(f"✓ Intro mixing failed, played TTS for {target_user.display_name}")
        elif result == "tts_failed":
            await ctx.send("❌ Failed to generate TTS audio")
        else:
            await ctx.send("❌ Themed intro requires TTS to be enabled")
    elif mode == "tts":
        # Force TTS greeting, skip audio file entirely
        assert target_user is not None
        name = get_spoken_name(target_user.id, target_user.display_name)
        tts_text = get_random_greeting(name)
        audio_path = await generate_tts_audio(tts_text)
        if audio_path:
            queue_audio(
                guild_id=guild.id,
                members=[],
                voice_channel=voice_channel,
                audio_path=audio_path,
                cleanup=True,
            )
            await ctx.send(f"✓ Playing TTS for {target_user.display_name}: {tts_text}")
        else:
            await ctx.send("❌ Failed to generate TTS audio")
    elif target_user:
        # Default behavior: weighted random (custom music, themed intro, or tts)
        result = await play_walkon_for_user(target_user, voice_channel, validate_presence=False)
        if result == "audio":
            await ctx.send(f"✓ Playing walk-on audio for {target_user.display_name}")
        elif result == "intro":
            await ctx.send(f"✓ Playing themed intro for {target_user.display_name}")
        elif result == "tts":
            await ctx.send(f"✓ Playing TTS walk-on for {target_user.display_name}")
        elif result == "tts_failed":
            await ctx.send("❌ Failed to generate TTS audio")
        else:
            await ctx.send(f"❌ No walk-on audio configured for {target_user.display_name}")
    else:
        # Play TTS with custom text
        if await play_tts_text(voice_channel, arg):
            await ctx.send(f"✓ Playing TTS: {arg}")
        else:
            await ctx.send("❌ Failed to generate TTS audio")


async def _resolve_audio_users(
    guild: discord.Guild, mapping: dict[str, list[str]],
) -> list[tuple[str, list[str]]]:
    """Resolve user IDs to display names and normalize file lists."""
    results = []
    for user_id, audio_files in mapping.items():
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
