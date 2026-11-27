"""Characterization tests for `MusicMixer` overlay and ducking behavior."""

from __future__ import annotations

import struct
from unittest.mock import MagicMock

import audioop
import pytest

from music import (
    FRAME_BYTES,
    GAIN_STEP_PER_FRAME,
    PREBUFFER_BYTES,
    SAMPLE_WIDTH,
    SILENCE,
    MusicMixer,
    PcmBuffer,
)
from tests.fakes import FakeAudioSource


def _constant_pcm_frame(amplitude: int) -> bytes:
    """Return one 20 ms s16le stereo PCM frame with every sample set to `amplitude`."""
    sample_count = FRAME_BYTES // SAMPLE_WIDTH
    return struct.pack("<h", amplitude) * sample_count


def test_cleanup_leaves_playing_overlay_alone() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    frame1 = _constant_pcm_frame(1_000)
    frame2 = _constant_pcm_frame(2_000)
    overlay = FakeAudioSource([frame1, frame2])
    on_done = MagicMock()

    mixer.play_overlay(overlay, on_done)
    mixer.cleanup()

    assert on_done.call_count == 0
    assert overlay.cleanup_count == 0
    assert mixer.read() == frame1
    assert mixer.read() == frame2
    assert on_done.call_count == 0
    assert mixer.read() == SILENCE
    on_done.assert_called_once()
    assert overlay.cleanup_count == 1


def test_release_overlay_ends_overlay_and_runs_on_done() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    overlay = FakeAudioSource([_constant_pcm_frame(1_000), _constant_pcm_frame(2_000)])
    on_done = MagicMock()

    mixer.play_overlay(overlay, on_done)
    mixer.release_overlay()

    on_done.assert_called_once()
    assert overlay.cleanup_count == 1
    assert mixer.read() == SILENCE

    mixer.release_overlay()
    assert on_done.call_count == 1


def test_stale_overlay_eof_does_not_end_newer_overlay() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    frame2 = _constant_pcm_frame(3_000)
    overlay2 = FakeAudioSource([frame2])
    on_done1 = MagicMock()
    on_done2 = MagicMock()

    def _swap_during_read() -> None:
        # Simulate release_overlay + a new walk-on taking the slot while overlay1 is mid-read.
        mixer.release_overlay()
        mixer.play_overlay(overlay2, on_done2)

    overlay1 = FakeAudioSource([], on_read=_swap_during_read)
    mixer.play_overlay(overlay1, on_done1)

    mixer.read()

    on_done1.assert_called_once()
    assert overlay1.cleanup_count == 1
    assert on_done2.call_count == 0
    assert overlay2.cleanup_count == 0
    assert mixer.read() == frame2


def test_music_ducks_while_overlay_plays() -> None:
    buf = PcmBuffer()
    duck_gain = 0.25
    mixer = MusicMixer(buf, duck_gain=duck_gain)
    mixer.set_music_gain(1.0)

    music_frame = _constant_pcm_frame(10_000)
    frames_needed = (PREBUFFER_BYTES // FRAME_BYTES) + 40
    buf.feed(music_frame * frames_needed)

    # Ramp music gain up to full level with no overlay.
    unducked_frame = SILENCE
    for _ in range(12):
        unducked_frame = mixer.read()
    unducked_rms = audioop.rms(unducked_frame, SAMPLE_WIDTH)
    assert unducked_rms == pytest.approx(10_000, rel=0.02)

    # Play a silent overlay long enough for gain to ramp down to `duck_gain`.
    on_done = MagicMock()
    overlay = FakeAudioSource([SILENCE] * 10)
    mixer.play_overlay(overlay, on_done)

    ducked_frame = SILENCE
    for _ in range(10):
        ducked_frame = mixer.read()
    ducked_rms = audioop.rms(ducked_frame, SAMPLE_WIDTH)
    assert ducked_rms == pytest.approx(unducked_rms * duck_gain, rel=0.05)

    # Finish the overlay and verify music ramps back up.
    mixer.read()
    on_done.assert_called_once()
    restored_frame = SILENCE
    for _ in range(12):
        restored_frame = mixer.read()
    restored_rms = audioop.rms(restored_frame, SAMPLE_WIDTH)
    assert restored_rms == pytest.approx(unducked_rms, rel=0.02)


def test_play_overlay_raises_while_another_overlay_is_playing() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    frame1 = _constant_pcm_frame(1_000)
    overlay1 = FakeAudioSource([frame1])
    overlay2 = FakeAudioSource([_constant_pcm_frame(2_000)])
    on_done1 = MagicMock()
    on_done2 = MagicMock()

    mixer.play_overlay(overlay1, on_done1)
    with pytest.raises(RuntimeError, match="already playing"):
        mixer.play_overlay(overlay2, on_done2)

    assert on_done1.call_count == 0
    assert on_done2.call_count == 0
    assert overlay1.cleanup_count == 0
    assert overlay2.cleanup_count == 0
    assert mixer.read() == frame1
    assert mixer.read() == SILENCE
    on_done1.assert_called_once()
    assert overlay1.cleanup_count == 1
    assert on_done2.call_count == 0


def test_overlay_read_exception_ends_overlay_and_keeps_music_playing() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    mixer.set_music_gain(1.0)
    music_frame = _constant_pcm_frame(8_000)
    frames_needed = (PREBUFFER_BYTES // FRAME_BYTES) + 20
    buf.feed(music_frame * frames_needed)
    for _ in range(12):
        mixer.read()

    def _boom() -> None:
        raise OSError("ffmpeg pipe closed")

    overlay = FakeAudioSource([], on_read=_boom)
    on_done = MagicMock()
    mixer.play_overlay(overlay, on_done)

    frame_on_error = mixer.read()
    next_frame = mixer.read()

    on_done.assert_called_once()
    assert overlay.cleanup_count == 1
    assert audioop.rms(frame_on_error, SAMPLE_WIDTH) > 0
    assert audioop.rms(next_frame, SAMPLE_WIDTH) > 0


def test_music_gain_ramps_gradually_by_gain_step_per_frame() -> None:
    buf = PcmBuffer()
    mixer = MusicMixer(buf, duck_gain=0.25)
    amplitude = 10_000
    music_frame = _constant_pcm_frame(amplitude)
    frames_needed = (PREBUFFER_BYTES // FRAME_BYTES) + 30
    buf.feed(music_frame * frames_needed)

    # Ramp up from 0.0 to 1.0: each frame must move by at most GAIN_STEP_PER_FRAME.
    mixer.set_music_gain(1.0)
    up_gains = [audioop.rms(mixer.read(), SAMPLE_WIDTH) / amplitude for _ in range(12)]
    assert up_gains[0] == pytest.approx(GAIN_STEP_PER_FRAME, abs=0.01)
    prev = 0.0
    for gain in up_gains:
        assert gain - prev <= GAIN_STEP_PER_FRAME + 0.01
        prev = gain
    assert up_gains[-1] == pytest.approx(1.0, abs=0.01)

    # Ramp down from 1.0 to 0.0: per-frame drop must also stay clamped.
    mixer.set_music_gain(0.0)
    down_gains = [audioop.rms(mixer.read(), SAMPLE_WIDTH) / amplitude for _ in range(12)]
    assert down_gains[0] == pytest.approx(1.0 - GAIN_STEP_PER_FRAME, abs=0.01)
    prev = 1.0
    for gain in down_gains:
        assert prev - gain <= GAIN_STEP_PER_FRAME + 0.01
        prev = gain
    assert down_gains[-1] == pytest.approx(0.0, abs=0.01)
