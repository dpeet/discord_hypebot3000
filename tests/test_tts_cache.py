"""generate_tts_cache.py must reuse existing clips only while the cache metadata still matches."""

from __future__ import annotations

import json
from pathlib import Path

import generate_tts_cache as gen


def _write_meta(path: Path, **meta: str) -> Path:
    meta_path = path / ".cache_meta.json"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta_path


def test_reuse_only_when_hash_model_and_voice_match(tmp_path: Path) -> None:
    meta = _write_meta(tmp_path, hash="h1", model="qwen3-tts", voice="sports-caster")
    assert gen.existing_clips_reusable(meta, "h1", "qwen3-tts", "sports-caster")
    assert not gen.existing_clips_reusable(meta, "h2", "qwen3-tts", "sports-caster")
    assert not gen.existing_clips_reusable(meta, "h1", "kokoro", "sports-caster")
    assert not gen.existing_clips_reusable(meta, "h1", "qwen3-tts", "af_bella")


def test_missing_or_corrupt_meta_is_not_reusable(tmp_path: Path) -> None:
    assert not gen.existing_clips_reusable(tmp_path / ".cache_meta.json", "h1", "m", "v")
    bad = tmp_path / ".cache_meta.json"
    bad.write_text("{not json", encoding="utf-8")
    assert not gen.existing_clips_reusable(bad, "h1", "m", "v")


def test_cache_dir_is_the_bots_cache_dir() -> None:
    import hypebot3000

    assert gen.CACHE_DIR == hypebot3000.TTS_CACHE_DIR
