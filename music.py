"""Background music: register with Music Assistant as a Sendspin player and play into Discord.

Music Assistant (MA) decodes its music sources and streams plain PCM to Sendspin
players, so the bot only ever handles plain PCM. `SendspinMusicPlayer` holds the Sendspin
connection; `MusicMixer` is the `discord.AudioSource` that plays the buffered PCM and mixes
walk-on clips over a ducked copy of the music, so a walk-on never stops the music stream;
`MusicSession` coordinates guild ownership, serialization, and automatic player restarts.
"""

import asyncio
import functools
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import audioop
import discord
from aiohttp import ClientSession
from aiosendspin.client import SendspinClient
from aiosendspin.models.core import ServerCommandPayload, StreamStartMessage
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, PlayerCommand, Roles
from aiosendspin.noise.keys import Identity, b64url_decode, generate_psk, psk_id_for
from aiosendspin.noise.pairing_token import PSKPairingToken, encode_psk_token
from aiosendspin.noise.trust_store import FileClientPairingStore, PairingPsk
from aiosendspin.util import create_task

logger = logging.getLogger(__name__)

# Discord's native format: 48 kHz stereo s16le in 20 ms frames. Advertised to MA as the only
# accepted format, so MA resamples once on its side and the bot only re-frames bytes.
SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
FRAME_BYTES = discord.opus.Encoder.FRAME_SIZE  # 3840 = 20 ms
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH
SILENCE = bytes(FRAME_BYTES)

# MA sends ~250 ms ahead of play time in 25 ms chunks (measured 2026-11-26). Advertising 1 s of
# buffer keeps skip/pause latency low; the local cap drops the oldest audio if MA ever bursts.
BUFFER_CAPACITY_BYTES = BYTES_PER_SECOND
MAX_LOCAL_BUFFER_BYTES = BYTES_PER_SECOND * 3 // 2
# After an underrun, wait for 100 ms of audio before resuming so jitter doesn't stutter.
PREBUFFER_BYTES = BYTES_PER_SECOND // 10
# Gain moves this much per 20 ms frame, so a full duck/unduck takes ~200 ms instead of a click.
GAIN_STEP_PER_FRAME = 0.1
RECONNECT_DELAY_SECONDS = 5.0


def volume_to_gain(volume: int, muted: bool) -> float:
    """Map Sendspin's 0-100 perceived volume to linear gain, per the spec's (v/100)^1.5 curve."""
    return 0.0 if muted else (max(0, min(volume, 100)) / 100) ** 1.5


class PcmBuffer:
    """Thread-safe PCM FIFO: fed from the event loop, drained by discord's player thread."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._lock = threading.Lock()
        self._priming = True

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            self._data.extend(chunk)
            overflow = len(self._data) - MAX_LOCAL_BUFFER_BYTES
            if overflow > 0:
                # Drop whole sample frames so channels stay aligned.
                overflow += -overflow % (CHANNELS * SAMPLE_WIDTH)
                del self._data[:overflow]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._priming = True

    def read_frame(self) -> bytes | None:
        """Return one 20 ms frame, or None while empty or re-priming after an underrun."""
        with self._lock:
            if self._priming and len(self._data) < PREBUFFER_BYTES:
                return None
            self._priming = False
            if len(self._data) < FRAME_BYTES:
                self._priming = True
                return None
            frame = bytes(self._data[:FRAME_BYTES])
            del self._data[:FRAME_BYTES]
            return frame


class MusicMixer(discord.AudioSource):
    """Endless PCM source: music at the MA-set volume, plus an optional walk-on overlay.

    Emits silence when MA isn't streaming, so the voice connection stays alive and the bot's
    idle checks see it as playing. `read()` runs on discord.py's player thread.
    """

    def __init__(self, buffer: PcmBuffer, duck_gain: float) -> None:
        self._buffer = buffer
        self._duck_gain = duck_gain
        self._music_gain = 0.0
        self._current_gain = 0.0
        self._lock = threading.Lock()
        self._overlay: discord.AudioSource | None = None
        self._overlay_done: Callable[[], None] | None = None

    def set_music_gain(self, gain: float) -> None:
        self._music_gain = gain

    def play_overlay(self, source: discord.AudioSource, on_done: Callable[[], None]) -> None:
        """Mix `source` (s16le PCM) over ducked music; `on_done` runs on the player thread."""
        with self._lock:
            if self._overlay is not None:
                raise RuntimeError("a walk-on overlay is already playing")
            self._overlay = source
            self._overlay_done = on_done

    def _finish_overlay(self, expected: discord.AudioSource | None = None) -> None:
        """End the current overlay; with `expected`, only if that overlay is still current."""
        with self._lock:
            if expected is not None and self._overlay is not expected:
                return  # a cleanup already ended it and a newer walk-on took the slot
            source, on_done = self._overlay, self._overlay_done
            self._overlay = self._overlay_done = None
        if source is not None:
            source.cleanup()
        if on_done is not None:
            on_done()

    def read(self) -> bytes:
        overlay = self._overlay
        target = self._music_gain * (self._duck_gain if overlay is not None else 1.0)
        delta = max(-GAIN_STEP_PER_FRAME, min(GAIN_STEP_PER_FRAME, target - self._current_gain))
        self._current_gain += delta

        music = self._buffer.read_frame()
        frame = SILENCE if music is None else audioop.mul(music, SAMPLE_WIDTH, self._current_gain)

        if overlay is not None:
            try:
                over = overlay.read()
            except Exception:
                logger.exception("Walk-on overlay read failed")
                over = b""
            if len(over) == FRAME_BYTES:
                # audioop.add saturates on overflow instead of wrapping.
                frame = audioop.add(frame, over, SAMPLE_WIDTH)
            else:
                self._finish_overlay(overlay)
        return frame

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        # discord.py calls this from every AudioPlayer that ever held the mixer, including an old
        # one exiting after a newer player took over, so it must not end the current walk-on.
        pass

    def release_overlay(self) -> None:
        """End any pending walk-on now; used when music stops and nothing will read the mixer."""
        self._finish_overlay()


class SendspinMusicPlayer:
    """One Sendspin PLAYER connection to MA, alive between `start()` and `stop()`.

    Identity and pairing live in `data_dir` so MA keeps recognising the same "Discord" player
    (and its one-time pairing) across restarts.
    """

    def __init__(
        self, url: str, name: str, data_dir: Path, initial_volume: int, duck_gain: float
    ) -> None:
        self.url = url
        self.name = name
        self.data_dir = data_dir
        self.volume = initial_volume
        self.muted = False
        self.buffer = PcmBuffer()
        self.mixer = MusicMixer(self.buffer, duck_gain)
        self.mixer.set_music_gain(volume_to_gain(self.volume, self.muted))
        self._format_ok = False
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Load credentials (raising on a broken data dir), then connect in the background."""
        if not self.running:
            identity, store = await self._load_credentials()
            self._task = asyncio.create_task(self._run(identity, store))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            # gather(return_exceptions) absorbs the CancelledError of the task we just cancelled.
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.buffer.clear()

    async def _load_credentials(self) -> tuple[Identity, FileClientPairingStore]:
        """Load (or create) the persistent identity, and log a pairing token if MA hasn't paired."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key_path = self.data_dir / "identity.key"
        if key_path.exists():
            identity = Identity.from_private_bytes(b64url_decode(key_path.read_text().strip()))
        else:
            identity = Identity.generate()
            key_path.write_text(identity.private_b64u)
            key_path.chmod(0o600)
        store = await FileClientPairingStore.open(self.data_dir / "pairing.json")
        if not await store.list_records():
            pairing = await store.pairing_psk()
            if pairing is None:
                psk = generate_psk()
                pairing = PairingPsk(psk_id=psk_id_for(psk), psk=psk)
                await store.set_pairing_psk(pairing)
            token = encode_psk_token(PSKPairingToken(identity.peer_id, pairing.psk))
            logger.warning(
                "Music Assistant has not paired the %r player yet. In MA: Settings > Players > "
                "%s > Start setup, and paste this pairing token: %s",
                self.name, self.name, token,
            )
        return identity, store

    async def _run(self, identity: Identity, store: FileClientPairingStore) -> None:
        try:
            await self._run_connection_loop(identity, store)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Otherwise the task dies silently and MA never sees the player.
            logger.exception("Sendspin player %r stopped; run /music join to retry", self.name)

    async def _run_connection_loop(
        self, identity: Identity, store: FileClientPairingStore
    ) -> None:
        async with ClientSession() as session:
            while True:
                client = SendspinClient(
                    identity,
                    self.name,
                    [Roles.PLAYER],
                    pairing_store=store,
                    session=session,
                    player_support=ClientHelloPlayerSupport(
                        supported_formats=[
                            SupportedAudioFormat(
                                codec=AudioCodec.PCM,
                                channels=CHANNELS,
                                sample_rate=SAMPLE_RATE,
                                bit_depth=SAMPLE_WIDTH * 8,
                            )
                        ],
                        buffer_capacity=BUFFER_CAPACITY_BYTES,
                    ),
                    initial_volume=self.volume,
                    initial_muted=self.muted,
                    state_supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
                )
                disconnected = asyncio.Event()
                client.add_disconnect_listener(disconnected.set)
                client.add_stream_start_listener(self._on_stream_start)
                client.add_stream_end_listener(lambda _roles: self.buffer.clear())
                client.add_stream_clear_listener(lambda _roles: self.buffer.clear())
                client.add_audio_chunk_listener(self._on_chunk)
                client.add_server_command_listener(functools.partial(self._on_command, client))
                try:
                    await client.connect(self.url)
                    logger.info("Sendspin player %r connected to %s", self.name, self.url)
                    await disconnected.wait()
                    logger.warning("Sendspin connection to %s lost; reconnecting", self.url)
                except asyncio.CancelledError:
                    await client.disconnect()
                    raise
                except Exception as e:
                    logger.warning("Sendspin connect to %s failed: %s", self.url, e)
                await client.disconnect()
                self.buffer.clear()
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)

    def _on_stream_start(self, message: StreamStartMessage) -> None:
        self.buffer.clear()
        player = message.payload.player
        self._format_ok = (
            player is not None
            and player.codec is AudioCodec.PCM
            and player.sample_rate == SAMPLE_RATE
            and player.channels == CHANNELS
            and player.bit_depth == SAMPLE_WIDTH * 8
        )
        if not self._format_ok:
            logger.error("Unsupported Sendspin stream format %s; ignoring audio", player)

    def _on_chunk(self, _server_ts_us: int, data: bytes, _fmt: object, _ahead_us: int) -> None:
        # Play in arrival order: a lone player needs no cross-device sync, and MA already paces
        # chunks at real time, so server timestamps are ignored.
        if self._format_ok:
            self.buffer.feed(data)

    def _on_command(self, client: SendspinClient, payload: ServerCommandPayload) -> None:
        command = payload.player
        if command is None:
            return
        if command.command is PlayerCommand.VOLUME and command.volume is not None:
            self.volume = command.volume
        elif command.command is PlayerCommand.MUTE and command.mute is not None:
            self.muted = command.mute
        else:
            return
        self.mixer.set_music_gain(volume_to_gain(self.volume, self.muted))
        logger.info("Music volume %d%s", self.volume, " (muted)" if self.muted else "")
        # aiosendspin's helper keeps a reference until done and logs a failure (e.g. the
        # connection closed before this acknowledgement went out).
        create_task(
            client.send_player_state(available=True, volume=self.volume, muted=self.muted),
            eager_start=False,
        )


class MusicSession:
    """Lifecycle controller for the bot's single background-music session.

    There is one Sendspin player for the whole bot, so music plays in at most one guild at a
    time. Owns guild claim, serialization lock, AudioPlayer generation tracking, and automatic
    restart/stop recovery. A `player` of `None` means background music is disabled.
    """

    # discord.py's AudioPlayer ends for good when voice stays down past the voice client's timeout
    # or a frame send raises, while the connection itself keeps retrying. Wait this long for voice
    # to come back and re-attach the mixer; past it, the bot is treated as gone and music stops.
    RESTART_WINDOW_SECONDS = 120.0
    RESTART_POLL_SECONDS = 2.0
    # A player that dies again within RESTART_HEALTHY_SECONDS of a restart counts as a quick
    # failure; past MAX_QUICK_RESTARTS of those (a source failing every frame), music stops.
    RESTART_HEALTHY_SECONDS = 60.0
    MAX_QUICK_RESTARTS = 3

    def __init__(self, client: discord.Client, player: SendspinMusicPlayer | None) -> None:
        self._client = client
        self.player = player
        self._guild_id: int | None = None
        # Serializes /music join, /music leave and the automatic restart/stop, which all await
        # mid-change.
        self.lock = asyncio.Lock()
        # Bumped whenever the mixer gets a new AudioPlayer or music stops. VoiceClient.stop()
        # doesn't join the old player thread, which still fires its `after` later; the generation
        # tag lets that stale callback be ignored instead of restarting (and so stopping) the
        # healthy player.
        self._generation = 0
        self._restart_task: asyncio.Task | None = None
        self._restart_generation = -1  # the player generation _restart_task is restarting
        self._quick_restarts = 0
        self._last_restart = float("-inf")

    @property
    def enabled(self) -> bool:
        return self.player is not None

    @property
    def guild_id(self) -> int | None:
        return self._guild_id

    def voice_client(self, guild: discord.Guild) -> discord.VoiceClient | None:
        """Get the bot's voice client for a guild."""
        # We only ever open VoiceClient connections, so narrow from VoiceProtocol.
        return cast(
            "discord.VoiceClient | None",
            discord.utils.get(self._client.voice_clients, guild=guild),
        )

    def mixer_for(self, guild: discord.Guild) -> MusicMixer | None:
        """Return the mixer if music is claimed here, voice is connected and the mixer is attached.

        Restart and stop paths check `vc.source` directly, because they must also see a voice
        client that is down.
        """
        if self.player is None or self._guild_id != guild.id:
            return None
        vc = self.voice_client(guild)
        if vc is None or not vc.is_connected() or vc.source is not self.player.mixer:
            return None
        return self.player.mixer

    def claim(self, guild: discord.Guild) -> bool:
        """Claim music ownership for `guild`; return whether `guild` already owned it.

        The caller holds `lock`.
        """
        was_on = self._guild_id == guild.id
        self._guild_id = guild.id
        return was_on

    def play(self, vc: discord.VoiceClient) -> None:
        """Give the mixer a fresh AudioPlayer, tagging its `after` hook with a new generation.

        The caller holds `lock`.
        """
        assert self.player is not None
        # Runs on the event loop (join and restart both call it there); the player thread's
        # `after` hops back to this loop.
        loop = asyncio.get_running_loop()
        self._generation += 1
        self.player.buffer.clear()  # audio queued while nothing played is stale
        vc.play(
            self.player.mixer,
            after=functools.partial(self._on_player_end, loop, self._generation),
        )

    async def stop(self, guild: discord.Guild) -> bool:
        """Stop music if this guild owns it; the ownership check runs under the lock."""
        async with self.lock:
            if self._guild_id != guild.id:
                return False
            await self.stop_locked(guild)
            return True

    async def stop_locked(
        self, guild: discord.Guild | None, *, leave_voice: bool = True
    ) -> None:
        """Drop the Sendspin player (MA then shows it unavailable) and, by default, leave voice.

        The caller holds `lock`; `stop()` takes it.
        """
        self._guild_id = None
        self._generation += 1  # the player stop below fires an `after` that must not restart
        self._quick_restarts, self._last_restart = 0, float("-inf")  # the budget is per session
        task = self._restart_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if self.player is not None:
            await self.player.stop()
        vc = self.voice_client(guild) if guild is not None else None
        walk_on_playing = (
            vc is not None and vc.is_playing()
            and (self.player is None or vc.source is not self.player.mixer)
        )
        if vc is not None and leave_voice and not walk_on_playing:
            # force: a voice client mid-reconnect reports not connected but would finish
            # reconnecting. disconnect() stops the music's AudioPlayer first.
            await vc.disconnect(force=True)
        if self.player is not None:
            # Releases a walk-on handed to the mixer that no player will read any more.
            self.player.mixer.release_overlay()
        logger.info("Music stopped in %s", guild.name if guild is not None else "a removed guild")

    def _on_player_end(
        self,
        loop: asyncio.AbstractEventLoop,
        generation: int,
        error: Exception | None,
    ) -> None:
        """AudioPlayer `after` hook (player thread): restart music if this is the current player."""
        if error:
            logger.error("Music playback stopped with error: %s", error)
        loop.call_soon_threadsafe(self._schedule_restart, generation)

    def _schedule_restart(self, generation: int) -> None:
        if self._guild_id is None or generation != self._generation:
            return  # music was stopped, or this is an older player's late callback
        task = self._restart_task
        if task is not None and not task.done() and self._restart_generation == generation:
            return  # already restarting this player; a task for an older one exits on its own
        self._restart_generation = generation
        self._restart_task = asyncio.create_task(self._restart(self._guild_id, generation))

    async def _restart(self, guild_id: int, generation: int) -> None:
        """Re-attach the mixer once voice is connected again; see RESTART_WINDOW_SECONDS."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.RESTART_WINDOW_SECONDS
        while True:
            await asyncio.sleep(self.RESTART_POLL_SECONDS)
            async with self.lock:
                if (
                    self.player is None
                    or self._guild_id != guild_id
                    or generation != self._generation
                ):
                    return  # stopped, or restarted by /music join meanwhile
                guild = self._client.get_guild(guild_id)
                vc = self.voice_client(guild) if guild is not None else None
                # discord.py drops the voice client only on a real disconnect (kick, channel
                # deleted); its own reconnects keep it. A client whose source isn't the mixer was
                # made since for a walk-on, so it isn't the music's to take over.
                if vc is None or vc.source is not self.player.mixer:
                    logger.warning("Bot left the music voice channel; stopping music")
                    await self.stop_locked(guild, leave_voice=False)
                    return
                if not vc.is_connected():
                    if loop.time() >= deadline:
                        logger.warning(
                            "Voice not back within %.0fs; stopping music",
                            self.RESTART_WINDOW_SECONDS,
                        )
                        await self.stop_locked(guild)
                        return
                    continue
                quick = loop.time() - self._last_restart < self.RESTART_HEALTHY_SECONDS
                self._quick_restarts = self._quick_restarts + 1 if quick else 1
                self._last_restart = loop.time()
                if self._quick_restarts > self.MAX_QUICK_RESTARTS:
                    logger.error("Music audio player keeps failing; stopping music")
                    await self.stop_locked(guild)
                    return
                vc.stop()  # drops the dead AudioPlayer, which still reports is_playing()
                try:
                    self.play(vc)
                except discord.ClientException as e:
                    logger.error("Music restart failed (%s); stopping music", e)
                    await self.stop_locked(guild)
                    return
                logger.warning("Music audio player ended unexpectedly; restarted it")
                return
